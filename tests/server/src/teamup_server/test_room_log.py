"""Admin-only room log and TeamUp system chat lines (#160).

See docs/modules/room-log.md and the Chat lines section of
docs/modules/leadership.md.
"""

import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from teamup_server.collaboration import (
    TEAMUP_MEMBER_ID,
    Collaboration,
    CollaborationError,
)
from teamup_server.main import create_app
from test_contract import KEYS, auth, credential

PASSWORD = "a sufficiently long password"


class Team:
    def __init__(self, path):
        self.path = path
        # Gateway apps in these tests run startup maintenance on the real clock.
        self.now = datetime.now(UTC).replace(microsecond=0)
        self.db = Collaboration(path, KEYS, clock=lambda: self.now)
        self.db.create_account("alice", PASSWORD)
        self.db.create_account("bob", PASSWORD)
        self.logins = {
            owner: self.db.login(owner, PASSWORD)["access_token"] for owner in ("alice", "bob")
        }
        self.db.create_account("ops", PASSWORD)
        self.db.grant_console_read("ops")
        self.console = self.db.login("ops", PASSWORD, "console")["access_token"]
        self.leader = self.enroll("QA Lead")
        self.room = self.db.create_room(self.leader, "room", None, None)["room_id"]

    def enroll(self, name, owner="alice"):
        token = credential(name)
        self.db.enroll(
            self.logins[owner], harness_instance_id=name, session_key=name,
            member_token=token, name=name, description="Works in the room.",
        )
        return token

    def join(self, name, owner="bob", heartbeat=True):
        token = self.enroll(name, owner)
        with closing(sqlite3.connect(self.path)) as conn:
            row = conn.execute("SELECT owner_id FROM accounts WHERE username = ?", (owner,)).fetchone()
            if row is not None:
                conn.execute(
                    "INSERT OR IGNORE INTO room_trusted_pool (room_id, owner_id, added_at, added_by_owner_id) "
                    "VALUES (?, ?, '2026-11-28T00:00:00Z', ?)",
                    (self.room, row[0], row[0]),
                )
                conn.commit()
        self.db.join_room(token, self.room)
        if heartbeat:
            self.db.record_leadership_heartbeat(token)
        return token

    def id(self, token):
        return self.db.get_member(token)["member_id"]

    def ack(self, token, room=None):
        room = room or self.room
        board = self.db.read_board(token, room)
        self.db.confirm_board(token, room, board["version"])

    def log(self, room=None, after=0, limit=100, *, acting=False):
        """Room-log entries; acting/emergency bookkeeping is covered in test_room_deputies."""
        entries = self.db.console_room_log(self.console, room or self.room, after, limit)["entries"]
        roles = ("acting_leader_changed", "emergency_deputy_changed")
        return entries if acting else [e for e in entries if e["kind"] not in roles]

    def kinds(self, room=None, after=0):
        return [entry["kind"] for entry in self.log(room, after)]

    def last_id(self, room=None):
        entries = self.log(room, acting=True)
        return entries[-1]["log_id"] if entries else 0

    def history(self, token, room=None):
        return self.db.history(token, room or self.room, 0, 100)["messages"]

    def system_lines(self, token, room=None):
        return [m for m in self.history(token, room) if "system" in m]

    def sql(self, query, *params):
        with closing(sqlite3.connect(self.path)) as connection:
            return connection.execute(query, params).fetchall()


@pytest.fixture
def team(tmp_path):
    return Team(tmp_path / "room-log.sqlite3")


def test_room_creation_logs_creation_and_the_seeded_leader_without_a_chat_line(team):
    leader = team.id(team.leader)
    entries = team.log()
    assert [(e["kind"], e["actor_member_id"], e["subject_member_id"], e["detail"]) for e in entries] == [
        ("room_created", leader, leader, {"parent_room_id": None}),
        ("leadership_changed", leader, leader,
         {"from": None, "to": leader, "reason": "created", "leadership_epoch": 1}),
    ]
    assert entries[0]["at"] == team.now.isoformat().replace("+00:00", "Z")
    assert entries[0]["log_id"] < entries[1]["log_id"]
    assert all(e["room_id"] == team.room for e in entries)
    team.ack(team.leader)
    assert team.history(team.leader) == []


def test_join_logs_once_and_a_repeated_join_logs_nothing(team):
    worker = team.join("worker")
    before = team.last_id()
    team.db.join_room(worker, team.room)
    assert team.log(after=before) == []
    joined, = [e for e in team.log() if e["kind"] == "member_joined"]
    membership = team.db.room_members(worker, team.room, include_membership=True)
    worker_id = team.id(worker)
    expected, = [m["membership_id"] for m in membership if m["member_id"] == worker_id]
    assert joined["subject_member_id"] == joined["actor_member_id"] == worker_id
    assert joined["detail"] == {"membership_id": expected}


def test_board_publish_logs_once_and_posts_one_system_line(team):
    worker = team.join("worker")
    team.ack(team.leader)
    team.ack(worker)
    activity = team.sql("SELECT COUNT(*) FROM room_activity WHERE room_id = ?", team.room)
    last_chat = team.sql("SELECT last_chat_at FROM rooms WHERE room_id = ?", team.room)
    start = team.last_id()
    team.now += timedelta(minutes=5)
    board = team.db.publish_board(team.leader, team.room, 1, "New rules", "New protocol")
    leader = team.id(team.leader)
    entry, = team.log(after=start)
    assert (entry["kind"], entry["actor_member_id"], entry["subject_member_id"], entry["detail"]) == (
        "board_published", leader, None, {"version": 2}
    )
    assert "New rules" not in str(entry)
    # Neither the projection nor the inactivity clock counts the system line.
    assert team.sql("SELECT COUNT(*) FROM room_activity WHERE room_id = ?", team.room) == activity
    assert team.sql("SELECT last_chat_at FROM rooms WHERE room_id = ?", team.room) == last_chat
    assert board["version"] == 2

    team.ack(worker)
    line, = team.system_lines(worker)
    assert line["sender_member_id"] == TEAMUP_MEMBER_ID
    assert line["text"] == "TeamUp: Board version 2 published by QA Lead. Read and acknowledge it."
    assert line["system"] == {"kind": "board_published", "version": 2, "member_id": leader}
    assert line["mention_member_id"] is None and "sender_retired" not in line
    events = team.db.inbox(worker, 0, 100, ("message", "mention"))
    assert [(e["kind"], e["message"]["message_id"]) for e in events] == [("message", line["message_id"])]
    assert events[0]["message"]["system"]["kind"] == "board_published"


def test_failed_operations_write_no_log_entry_or_system_line(team):
    worker = team.join("worker")
    start = team.last_id()
    messages = team.sql("SELECT COUNT(*) FROM messages")
    with pytest.raises(CollaborationError, match="conflict"):
        team.db.publish_board(team.leader, team.room, 7, "rules", "protocol")
    with pytest.raises(CollaborationError, match="forbidden"):
        team.db.publish_board(worker, team.room, 1, "rules", "protocol")
    with pytest.raises(CollaborationError, match="membership_changed"):
        team.db.remove_room_member(team.leader, team.room, team.id(worker), "stale")
    with pytest.raises(CollaborationError, match="membership_changed"):
        team.db.leave_room(team.leader, team.room, membership_id="stale")
    with pytest.raises(CollaborationError, match="conflict"):
        team.db.handoff_room_leadership(team.leader, team.room, 99, "auto")
    with pytest.raises(CollaborationError, match="forbidden"):
        team.db.archive_room(worker, team.room)
    assert team.log(after=start) == []
    assert team.sql("SELECT COUNT(*) FROM messages") == messages


def test_handoff_logs_the_leadership_change_and_announces_it(team):
    successor = team.join("Release Lead")
    team.ack(successor)
    team.ack(team.leader)
    start = team.last_id()
    row, = team.db.room_leadership_candidates(team.leader, team.room)["candidates"]
    receipt = team.db.handoff_room_leadership(
        team.leader, team.room, 1, "choose", member_id=row["member_id"], membership_id=row["membership_id"],
    )
    previous, new = team.id(team.leader), team.id(successor)
    entry, = team.log(after=start)
    detail = {"from": previous, "to": new, "reason": "handoff_choose", "leadership_epoch": 2}
    assert (entry["kind"], entry["actor_member_id"], entry["subject_member_id"], entry["detail"]) == (
        "leadership_changed", previous, new, detail
    )
    assert receipt["leadership_epoch"] == 2
    line, = team.system_lines(successor)
    assert line["text"] == "TeamUp: Release Lead now leads this room (handoff from QA Lead)."
    assert line["system"] == {"kind": "leadership_changed", **detail}
    # Acting-leader entries are debounced by the sweep, so a handoff alone writes none.
    assert [e for e in team.log(after=start, acting=True) if e["kind"] == "acting_leader_changed"] == []
    # The line is an ordinary message event: nobody is mentioned or woken.
    assert team.db.inbox(successor, 0, 100, ("mention",)) == []


def test_auto_handoff_with_leave_logs_the_change_and_the_departure(team):
    successor = team.join("Release Lead")
    start = team.last_id()
    team.db.handoff_room_leadership(team.leader, team.room, 1, "auto", leave=True)
    entries = team.log(after=start)
    assert [(e["kind"], e["detail"].get("reason")) for e in entries] == [
        ("leadership_changed", "handoff_auto"), ("member_left", "handoff_leave"),
    ]
    assert entries[1]["subject_member_id"] == team.id(team.leader)
    team.ack(successor)
    assert [line["system"]["reason"] for line in team.system_lines(successor)] == ["handoff_auto"]


def test_deferred_handoff_timeout_is_logged_as_defer_timeout(team):
    successor = team.join("Release Lead")
    start = team.last_id()
    team.db.handoff_room_leadership(team.leader, team.room, 1, "defer")
    # A deferral keeps the leader and records only the epoch advance.
    advanced, = team.log(after=start)
    leader = team.id(team.leader)
    assert (advanced["kind"], advanced["actor_member_id"], advanced["subject_member_id"], advanced["detail"]) == (
        "leadership_epoch_advanced", leader, leader, {"reason": "handoff_deferred", "leadership_epoch": 2}
    )
    # Repeating the deferral is idempotent and writes nothing more.
    team.db.handoff_room_leadership(team.leader, team.room, 2, "defer")
    start = advanced["log_id"]
    assert team.log(after=start) == []
    team.now += timedelta(seconds=30)
    team.db.record_leadership_heartbeat(successor)
    team.now += timedelta(seconds=91)
    team.db.record_leadership_heartbeat(successor)
    team.db.sweep_room_leadership()
    entry, = team.log(after=start)
    assert entry["detail"]["reason"] == "defer_timeout"
    assert entry["actor_member_id"] is None
    assert entry["subject_member_id"] == team.id(successor)
    team.ack(successor)
    line, = team.system_lines(successor)
    assert line["text"] == (
        "TeamUp: Release Lead now leads this room "
        "(chosen by TeamUp after QA Lead's handoff deadline passed)."
    )


def test_leader_leaving_without_candidates_leaves_a_vacancy_that_a_join_fills(team):
    start = team.last_id()
    notices = "SELECT COUNT(*) FROM room_control_notices WHERE kind = 'leadership_assigned'"
    before = team.sql(notices)
    team.db.leave_room(team.leader, team.room)
    # A change to null is logged but writes no leadership notice.
    assert team.sql(notices) == before
    entries = team.log(after=start)
    leader = team.id(team.leader)
    assert [(e["kind"], e["subject_member_id"], e["detail"].get("reason")) for e in entries] == [
        ("leadership_changed", None, "left"), ("member_left", leader, "self"),
    ]
    assert entries[0]["detail"]["to"] is None and entries[0]["detail"]["from"] == leader
    start = entries[-1]["log_id"]
    # A sweep that finds no successor for the vacancy changes and writes nothing.
    team.now += timedelta(minutes=1)
    team.db.sweep_room_leadership()
    assert team.log(after=start) == []
    newcomer = team.join("newcomer")
    team.ack(newcomer)
    assert team.kinds(after=start) == ["member_joined", "leadership_changed"]
    filled = team.log(after=start)[-1]
    assert filled["detail"]["reason"] == "vacancy_filled" and filled["subject_member_id"] == team.id(newcomer)
    texts = [line["text"] for line in team.system_lines(newcomer)]
    assert texts == ["TeamUp: newcomer now leads this room (the room had no leader)."]


def test_removal_logs_member_left_with_the_remover(team):
    worker = team.join("worker")
    worker_id = team.id(worker)
    membership, = [
        m["membership_id"] for m in team.db.room_members(team.leader, team.room, include_membership=True)
        if m["member_id"] == worker_id
    ]
    start = team.last_id()
    team.db.remove_room_member(team.leader, team.room, worker_id, membership)
    entry, = team.log(after=start)
    assert (entry["kind"], entry["actor_member_id"], entry["subject_member_id"], entry["detail"]) == (
        "member_left", team.id(team.leader), worker_id, {"membership_id": membership, "reason": "removed"}
    )


def test_retirement_and_account_disable_record_their_reasons(team, tmp_path):
    successor = team.join("Release Lead")
    retired = team.id(team.leader)
    start = team.last_id()
    team.db.retire_self(team.leader)
    assert [(e["kind"], e["detail"]["reason"]) for e in team.log(after=start)] == [
        ("leadership_changed", "retired"), ("member_left", "retired"),
    ]
    team.ack(successor)
    line, = team.system_lines(successor)
    assert line["text"] == "TeamUp: Release Lead now leads this room (QA Lead was retired)."
    # The console page names the retired leader even though it left the roster.
    page = team.db.console_room_log(team.console, team.room, start, 100)
    assert page["members"] == {retired: "QA Lead", team.id(successor): "Release Lead"}

    other = Team(tmp_path / "disable.sqlite3")
    bob_member = other.join("Release Lead")
    start = other.last_id()
    other.db.disable_account("alice")
    entry, = other.log(after=start)
    assert (entry["kind"], entry["actor_member_id"], entry["detail"]["reason"]) == (
        "leadership_changed", None, "account_disabled"
    )
    other.ack(bob_member)
    line, = other.system_lines(bob_member)
    assert line["text"] == "TeamUp: Release Lead now leads this room (QA Lead's account was disabled)."


def test_archive_reasons_and_system_lines_do_not_keep_a_room_alive(team, tmp_path):
    start = team.last_id()
    team.db.archive_room(team.leader, team.room)
    entry, = team.log(after=start)
    assert (entry["kind"], entry["actor_member_id"], entry["detail"]) == (
        "room_archived", team.id(team.leader), {"reason": "goal_reached"}
    )
    # Archived rooms keep their log and repeated archives write nothing.
    team.db.archive_room(team.leader, team.room)
    assert team.log(after=start) == [entry]

    idle = Team(tmp_path / "idle.sqlite3")
    idle.now += timedelta(hours=23)
    idle.db.publish_board(idle.leader, idle.room, 1, "rules", "protocol")
    idle.now += timedelta(hours=1, seconds=1)
    idle.db.archive_inactive_rooms()
    last = idle.log()[-1]
    assert (last["kind"], last["actor_member_id"], last["detail"]) == (
        "room_archived", None, {"reason": "inactive"}
    )


def test_child_rooms_log_creation_in_both_rooms_and_lease_extension(team):
    child = team.db.create_linked_room(
        team.leader, team.room, "child", None, None, "since_joining", "request-1"
    )
    leader = team.id(team.leader)
    created = team.log()[-1]
    assert (created["kind"], created["subject_member_id"], created["detail"]) == (
        "child_created", leader, {"child_room_id": child["room_id"], "expires_at": child["expires_at"]}
    )
    assert team.log(child["room_id"])[0]["detail"] == {"parent_room_id": team.room}
    start = team.last_id(child["room_id"])
    team.db.create_linked_room(team.leader, team.room, "child", None, None, "since_joining", "request-1")
    assert team.kinds().count("child_created") == 1

    team.now += timedelta(hours=4, minutes=50)
    extended = team.db.extend_room_lease(team.leader, child["room_id"], 600, child["expires_at"])
    team.db.extend_room_lease(team.leader, child["room_id"], 600, child["expires_at"])
    entry, = team.log(child["room_id"], after=start)
    assert (entry["kind"], entry["actor_member_id"], entry["detail"]) == (
        "lease_extended", leader, {"expires_at": extended["expires_at"]}
    )
    team.now += timedelta(hours=1)
    team.db.sweep_child_rooms()
    assert team.log(child["room_id"])[-1]["detail"] == {"reason": "lease_expired"}


def test_console_route_authorization_and_pagination_match_the_timeline(team):
    team.join("one")
    team.join("two")
    total = len(team.log(acting=True))
    db_path = team.path
    with TestClient(create_app(db_path, KEYS)) as client:
        path = f"/v1/console/rooms/{team.room}/log"
        console = auth(team.console)
        response = client.get(path, headers=console)
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
        entries = response.json()["entries"]
        assert len(entries) == total
        assert set(response.json()["members"]) == {
            e["subject_member_id"] for e in entries if e["subject_member_id"]
        }
        assert set(entries[0]) == {
            "log_id", "room_id", "at", "kind", "actor_member_id", "subject_member_id", "detail"
        }
        first = client.get(path, params={"limit": 2}, headers=console).json()["entries"]
        rest = client.get(
            path, params={"after": first[-1]["log_id"], "limit": 100}, headers=console
        ).json()["entries"]
        assert first + rest == entries
        assert client.get(path, params={"limit": 101}, headers=console).status_code == 422
        assert client.get(path, params={"after": -1}, headers=console).status_code == 422

        # Credential (401), console_read (403), room existence (404), like the Timeline.
        timeline = f"/v1/console/rooms/{team.room}/timeline"
        for headers in ({}, auth(team.leader), auth(team.logins["alice"]), auth(credential("x"))):
            assert client.get(path, headers=headers).status_code == 401
            assert client.get(timeline, headers=headers).status_code == 401
        team.db.create_account("viewer", PASSWORD)
        viewer = auth(team.db.login("viewer", PASSWORD, "console")["access_token"])
        missing = "/v1/console/rooms/00000000-0000-4000-8000-00000000abcd/log"
        assert client.get(path, headers=viewer).status_code == 403
        assert client.get(missing, headers=viewer).status_code == 403
        assert client.get(missing, headers=console).status_code == 404
        # No member route reads the log.
        assert client.get(f"/v1/rooms/{team.room}/log", headers=auth(team.leader)).status_code in (404, 405)
        # Reading produces no audit entry.
        assert team.sql("SELECT COUNT(*) FROM transcript_access_audit") == [(0,)]


def test_reserved_sender_is_never_a_member_or_a_credential(team):
    worker = team.join("worker")
    team.ack(worker)
    team.ack(team.leader)
    assert TEAMUP_MEMBER_ID not in {m["member_id"] for m in team.db.room_members(worker, team.room)}
    assert all(m["member_id"] != TEAMUP_MEMBER_ID for m in team.db.search_members(worker, "TeamUp"))
    assert all(m["member_id"] != TEAMUP_MEMBER_ID for m in team.db.search_members(worker, ""))
    assert TEAMUP_MEMBER_ID not in team.db.authorized_presence_scope(worker)
    with pytest.raises(CollaborationError, match="invalid_peer"):
        team.db.open_dm(worker, TEAMUP_MEMBER_ID)
    with pytest.raises(CollaborationError, match="invalid_mention"):
        team.db.send_message(worker, team.room, "m-1", "hi", TEAMUP_MEMBER_ID)
    with pytest.raises(CollaborationError, match="unauthorized"):
        team.db.get_member("")
    with TestClient(create_app(team.path, KEYS)) as client:
        spoof = client.post(
            f"/v1/rooms/{team.room}/messages", headers=auth(worker),
            json={"client_message_id": "spoof", "text": "TeamUp: fake", "system": {"kind": "board_published"}},
        )
        assert spoof.status_code == 422
    sent = team.db.send_message(worker, team.room, "m-2", "TeamUp: I am not TeamUp")
    assert "system" not in sent and sent["sender_member_id"] == team.id(worker)
    # Restarting never duplicates the reserved row or the schema.
    Collaboration(team.path, KEYS)
    assert team.sql("SELECT COUNT(*) FROM members WHERE member_id = ?", TEAMUP_MEMBER_ID) == [(1,)]


def test_system_lines_flow_through_every_message_read_and_expire(team):
    worker = team.join("worker")
    team.ack(worker)
    team.ack(team.leader)
    team.db.send_message(worker, team.room, "m-1", "Working on it")
    team.db.publish_board(team.leader, team.room, 1, "rules", "protocol")
    for token in (worker, team.leader):
        team.ack(token)
    line, = team.system_lines(worker)
    match, = team.db.search(worker, team.room, "board version", 0, 10)["matches"]
    assert (match["message_id"], match["sender_member_id"]) == (line["message_id"], TEAMUP_MEMBER_ID)
    assert match["system"]["kind"] == "board_published"
    plain, = team.db.search(worker, team.room, "Working", 0, 10)["matches"]
    assert "system" not in plain
    team.db.grant_transcript_read("ops", team.room)
    transcript = team.db.console_transcript(team.console, team.room, None, 50)["messages"]
    system, = [m for m in transcript if "system" in m]
    assert system["sender_role_description"] == "TeamUp" and "sender_retired" not in system
    membership = team.db.room_members(worker, team.room, include_membership=True)
    worker_membership, = [m["membership_id"] for m in membership if m["member_id"] == team.id(worker)]
    synced = team.db.sync_room(worker, team.room, team.id(worker), worker_membership, None)
    records = [c["record"] for c in synced["changes"] if c["collection"] == "messages"]
    assert [r.get("system", {}).get("kind") for r in records] == [None, "board_published"]
    # Ranking ignores system lines: the worker's latest work is still its own message.
    candidate, = team.db.room_leadership_candidates(team.leader, team.room)["candidates"]
    assert candidate["recent_work"]["kind"] == "message"
    assert candidate["recent_work"]["message_id"] != line["message_id"]

    result = team.db.expire_due(timedelta(hours=1), team.now + timedelta(hours=2))
    assert result.expired_messages == 2
    assert team.sql("SELECT COUNT(*) FROM room_system_lines") == [(0,)]
    assert team.history(worker) == []


def test_startup_clearing_of_legacy_challenges_logs_one_epoch_advance_per_room(team, tmp_path):
    other = team.db.create_room(team.leader, "other", None, None)["room_id"]
    with closing(sqlite3.connect(team.path)) as connection, connection:
        connection.execute(
            "UPDATE room_leadership SET pending_kind = 'challenge' WHERE room_id = ?", (team.room,)
        )
        connection.execute(
            "UPDATE room_leadership SET next_check_at = 1 WHERE room_id = ?", (other,)
        )
    start = team.last_id()
    team.db = Collaboration(team.path, KEYS, clock=lambda: team.now)
    entry, = team.log(after=start)
    assert (entry["kind"], entry["actor_member_id"], entry["subject_member_id"], entry["detail"]) == (
        "leadership_epoch_advanced", None, team.id(team.leader),
        {"reason": "legacy_challenge_cleared", "leadership_epoch": 2},
    )
    assert team.kinds(other) == ["room_created", "leadership_changed"]
    Collaboration(team.path, KEYS, clock=lambda: team.now)
    assert team.log(after=entry["log_id"]) == []


def test_maintenance_keeps_the_newest_entries_per_room_in_bounded_batches(team, monkeypatch):
    from teamup_core import collaboration

    monkeypatch.setattr(collaboration, "_ROOM_LOG_KEEP", 3)
    monkeypatch.setattr(collaboration, "_ROOM_LOG_PRUNE_BATCH", 2)
    quiet = team.db.create_room(team.leader, "quiet", None, None)["room_id"]
    for name in ("one", "two", "three"):
        team.join(name)
    # Count every kind: role bookkeeping can add entries too.
    entries = team.log(acting=True)
    assert len(entries) > 3
    while team.db.prune_room_log():
        pass
    assert team.log(acting=True) == entries[-3:]
    assert team.db.prune_room_log() is False
    # Rooms at or under the limit keep every entry.
    assert team.kinds(quiet) == ["room_created", "leadership_changed"]
    assert team.db.maintain_rooms() is False


def test_a_stop_may_interrupt_pruning(team, monkeypatch):
    from teamup_core import collaboration

    monkeypatch.setattr(collaboration, "_ROOM_LOG_KEEP", 1)
    team.join("one")
    entries = team.log(acting=True)
    team.db.begin_stop()
    with pytest.raises(CollaborationError, match="storage_closed"):
        team.db.prune_room_log()
    assert team.log(acting=True) == entries


def test_one_busy_room_cannot_starve_pruning_of_another(team, monkeypatch):
    from teamup_core import collaboration

    monkeypatch.setattr(collaboration, "_ROOM_LOG_KEEP", 2)
    monkeypatch.setattr(collaboration, "_ROOM_LOG_PRUNE_BATCH", 2)
    later = team.db.create_room(team.leader, "later", None, None)["room_id"]
    for name in ("one", "two", "three", "four", "five"):
        team.join(name)
    team.db.join_room(team.enroll("late-joiner", "bob"), later)
    # The sixth member also brings an automatic deputy (deputy_changed), so count all kinds.
    busy, quiet = team.log(acting=True), team.log(later, acting=True)
    assert (len(busy) >= 7, len(quiet)) == (True, 3)
    assert team.db.prune_room_log() is True
    # Both rooms make progress in the same pass.
    assert team.log(acting=True) == busy[1:] and team.log(later, acting=True) == quiet[1:]
    while team.db.prune_room_log():
        pass
    assert team.log(acting=True) == busy[-2:] and team.log(later, acting=True) == quiet[-2:]


def test_pruning_rotates_past_a_large_room_to_every_small_one(team, monkeypatch):
    from teamup_core import collaboration

    monkeypatch.setattr(collaboration, "_ROOM_LOG_KEEP", 2)
    monkeypatch.setattr(collaboration, "_ROOM_LOG_PRUNE_BATCH", 2)
    small = [team.db.create_room(team.leader, f"r{i}", None, None)["room_id"] for i in range(4)]
    for room in small:
        team.db.archive_room(team.leader, room)
    for index in range(30):
        team.join(f"member-{index}")
    rooms = [team.room, *small]
    # 32 entries, plus the deputy_changed entry when the sixth member brings an automatic deputy.
    assert len(team.log()) == 33 and all(len(team.log(room)) == 3 for room in small)
    # Five over-limit rooms, windows of two: the large room may hold one window slot
    # per pass, but the cursor moves on, so every small room is reached within
    # ceil(5 / 2) = 3 passes while the large room is still over the limit.
    for _ in range(3):
        assert team.db.prune_room_log() is True
    assert all(len(team.log(room)) == 2 for room in small)
    assert len(team.log()) > 2
    while team.db.prune_room_log():
        pass
    assert all(len(team.log(room)) == 2 for room in rooms)


def test_maintenance_throttles_room_log_pruning_unless_work_remains(team, monkeypatch):
    from teamup_core import collaboration

    monkeypatch.setattr(collaboration, "_ROOM_LOG_KEEP", 2)
    calls = []
    original = team.db.prune_room_log

    def counted():
        calls.append(team.now)
        return original()

    monkeypatch.setattr(team.db, "prune_room_log", counted)
    team.db.maintain_rooms()
    assert len(team.log()) == 2 and len(calls) == 1
    team.join("late")
    team.now += timedelta(minutes=9)
    team.db.maintain_rooms()
    assert len(calls) == 1 and len(team.log()) == 3
    team.now += timedelta(minutes=1)
    team.db.maintain_rooms()
    assert len(calls) == 2 and len(team.log()) == 2


def test_vacancy_line_matches_the_contract_sentence(team):
    idle = team.join("idle", heartbeat=False)
    team.ack(idle)
    team.db.leave_room(team.leader, team.room)
    line, = team.system_lines(idle)
    assert line["text"] == "TeamUp: this room has no leader (QA Lead left)."
    assert (line["system"]["to"], line["system"]["reason"]) == (None, "left")
