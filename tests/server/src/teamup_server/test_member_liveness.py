"""Member liveness: reply and idle timers, check-ins, alerts and roster fields."""

import json
import sqlite3
import subprocess
from contextlib import closing
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from teamup_core import liveness as liveness_module
from teamup_server.collaboration import Collaboration, CollaborationError
from teamup_server.liveness import SYSTEM_SENDER, LivenessPolicy
from teamup_server.main import create_app
from test_contract import (
    KEYS,
    auth,
    credential,
    live_server,
    server_command,
    server_env,
)

POLICY = LivenessPolicy(
    enabled=True, reply_after=600, check_grace=300, idle_after=3600, idle_grace=600,
    alert_interval=600,
)


class Live:
    def __init__(self, path, policy=POLICY, **options):
        self.path = path
        self.now = datetime(2026, 11, 28, 15, 30, tzinfo=UTC)
        self.db = Collaboration(path, KEYS, clock=lambda: self.now, liveness=policy, **options)
        self.db.create_account("alice", "a sufficiently long password")
        self.db.create_account("bob", "a sufficiently long password")
        self.login = self.db.login("alice", "a sufficiently long password")["access_token"]
        self._logins = {
            "alice": self.login,
            "bob": self.db.login("bob", "a sufficiently long password")["access_token"],
        }
        self.online: set[str] = set()
        self.reports: dict[str, dict] = {}
        self.leader = self.enroll("Lead")
        self.room = self.create("R1 State-Home-Bee")
        self.beat(self.leader)
        self.keys = 0

    def enroll(self, name, owner="alice"):
        token = credential(name)
        self.db.enroll(
            self._logins.get(owner, KEYS[owner]), harness_instance_id=name,
            session_key=name, member_token=token, name=name, description="Works on things.",
        )
        return token

    def create(self, name, token=None):
        token = token or self.leader
        room = self.db.create_room(token, name, None, None)["room_id"]
        board = self.db.read_board(token, room)
        self.db.confirm_board(token, room, board["version"])
        return room

    def member(self, name, owner="bob", room=None):
        token = self.enroll(name, owner)
        self.enter(token, room or self.room)
        self.beat(token)
        return token

    def enter(self, token, room):
        self.db.join_room(token, room)
        board = self.db.read_board(token, room)
        self.db.confirm_board(token, room, board["version"])

    def id(self, token):
        return self.db.get_member(token)["member_id"]

    def beat(self, *tokens):
        for token in tokens:
            self.online.add(token)
        for token in self.online:
            self.db.record_leadership_heartbeat(token, self.reports.get(token))

    def offline(self, token):
        self.online.discard(token)

    def advance(self, seconds, step=30):
        """Move the clock, heartbeating online members every ``step`` seconds."""
        remaining = seconds
        while remaining > 0:
            delta = min(step, remaining)
            self.now += timedelta(seconds=delta)
            remaining -= delta
            for token in self.online:
                self.db.record_leadership_heartbeat(token, self.reports.get(token))
            self.sweep()

    def sweep(self):
        while self.db.sweep_liveness():
            pass

    def send(self, token, text="hello", mention=None, mentions=None, room=None):
        self.keys += 1
        return self.db.send_message(
            token, room or self.room, f"m{self.keys}", text,
            mention_member_id=None if mention is None else self.id(mention),
            mention_member_ids=None if mentions is None else [self.id(item) for item in mentions],
        )

    def notices(self, token, kind=None):
        rows = self.db.room_notices(token)["notices"]
        return [row for row in rows if kind is None or row["kind"] == kind]

    def liveness(self, token, viewer=None, room=None):
        members = self.db.room_members(viewer or self.leader, room or self.room, include_membership=True)
        return next(row for row in members if row["member_id"] == self.id(token))["liveness"]

    def rows(self, table):
        with closing(sqlite3.connect(self.path)) as connection:
            return connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


@pytest.fixture
def live(tmp_path):
    return Live(tmp_path / "liveness.sqlite3")


LIVENESS_KINDS = {"liveness_check", "idle_check", "member_unresponsive"}


def test_reply_record_moves_through_every_stage_and_a_post_clears_it(live):
    peer = live.member("Peer")
    message = live.send(live.leader, "the secret body", mention=peer)
    record = live.liveness(peer)
    assert record == {
        "stage": "waiting", "since": record["since"], "message_id": message["message_id"],
        "pending_pings": 1, "cause": None, "quiet_since": record["since"], "last_check_in": None,
    }
    live.advance(599)
    assert live.liveness(peer)["stage"] == "waiting"
    assert live.notices(peer) == []
    live.advance(1)
    assert live.liveness(peer)["stage"] == "checked"
    [check] = live.notices(peer, "liveness_check")
    assert check["room_id"] == live.room
    assert check["message_id"] == message["message_id"]
    assert check["sender_member_id"] == live.id(live.leader)
    assert check["due_at"] == "2026-11-28T15:45:00.000000Z"
    assert check["text"] == (
        'TeamUp check-in · room "R1 State-Home-Bee" · '
        f"msg-{message['message_id']} from Lead at 15:30 (10 min ago) is still waiting for you. "
        "Within 5 minutes, post a short progress report in this room: your status, plus an ETA "
        "if you can estimate one. Any post in this room, or teamup_check_in, clears this check. "
        "If you need the sender, mention them; that starts a separate check for them."
    )
    assert "secret" not in str(check)
    live.advance(299)
    assert live.liveness(peer)["stage"] == "checked"
    live.advance(1)
    flagged = live.liveness(peer)
    assert flagged["stage"] == "flagged" and flagged["cause"] == "no_reply"
    assert flagged["since"] == "2026-11-28T15:45:00.000000Z"
    [alert] = live.notices(live.leader, "member_unresponsive")
    assert alert["member_ids"] == [live.id(peer)]
    assert f"Peer: no reply to msg-{message['message_id']} for 15 min" in alert["text"]
    assert "secret" not in alert["text"]
    live.advance(3600)
    assert live.liveness(peer)["stage"] == "flagged"
    assert len(live.notices(peer, "liveness_check")) == 1
    live.send(peer, "back")
    assert live.liveness(peer) == {
        "stage": "clear", "since": None, "message_id": None, "pending_pings": 0,
        "cause": None, "quiet_since": None, "last_check_in": None,
    }


def test_repeated_pings_only_count_and_never_move_the_due_time(live):
    peer = live.member("Peer")
    first = live.send(live.leader, mention=peer)
    for _ in range(3):
        live.advance(150)
        live.send(live.leader, mention=peer)
    record = live.liveness(peer)
    assert record["pending_pings"] == 4 and record["message_id"] == first["message_id"]
    live.advance(150)
    assert live.liveness(peer)["stage"] == "checked"
    live.send(live.leader, mentions=[peer])
    live.advance(300)
    assert live.liveness(peer)["stage"] == "flagged"
    assert live.liveness(peer)["pending_pings"] == 5
    live.send(live.leader, mention=peer)
    live.advance(3600)
    assert len(live.notices(peer, "liveness_check")) == 1
    assert live.liveness(peer)["stage"] == "flagged"


def test_offline_member_at_waiting_due_is_flagged_without_a_check(live):
    peer = live.member("Peer")
    live.send(live.leader, mention=peer)
    live.offline(peer)
    live.advance(600)
    record = live.liveness(peer)
    assert record["stage"] == "flagged" and record["cause"] == "offline"
    assert live.notices(peer) == []
    [alert] = live.notices(live.leader, "member_unresponsive")
    assert "Peer: offline with msg-" in alert["text"]


@pytest.mark.parametrize("report", [
    {"state": "disabled", "rooms": None},
    {"state": "restricted", "rooms": None},
    {"state": "ready", "rooms": ["00000000-0000-4000-8000-0000000000ff"]},
])
def test_deaf_member_at_waiting_due_is_flagged_directly(live, report):
    peer = live.member("Peer")
    live.send(live.leader, mention=peer)
    live.reports[peer] = report
    live.advance(600)
    record = live.liveness(peer)
    assert record["stage"] == "flagged" and record["cause"] == "deaf"
    assert live.notices(peer) == []


@pytest.mark.parametrize("form", ["message", "create", "join", "progress", "finish", "check_in"])
def test_every_post_form_clears_the_reply_record(live, form):
    peer = live.member("Peer")
    task = live.db.create_task(live.leader, live.room, "t1", "Task", None, None)
    if form in ("progress", "finish"):
        live.db.join_task(peer, live.room, task["task_id"])
    live.send(live.leader, mention=peer)
    live.advance(900)
    assert live.liveness(peer)["stage"] == "flagged"
    if form == "message":
        live.send(peer)
    elif form == "create":
        live.db.create_task(peer, live.room, "t2", "Other", None, None)
    elif form == "join":
        live.db.join_task(peer, live.room, task["task_id"])
    elif form == "progress":
        live.db.report_progress(peer, live.room, task["task_id"], "p1", "Halfway")
    elif form == "finish":
        live.db.finish_task(peer, live.room, task["task_id"])
    else:
        live.db.check_in(peer, live.room, "Working on the parser")
    assert live.liveness(peer)["stage"] == "clear"
    assert live.rows("liveness_alerts") == 0


def test_task_assignment_messages_are_pings(live):
    peer = live.member("Peer")
    live.db.create_task(
        live.leader, live.room, "t1", "Assigned", None, [live.id(peer)],
        {"closing_criteria": "Done", "eta": None},
    )
    assert live.liveness(peer)["stage"] == "waiting"
    assert live.liveness(live.leader)["stage"] == "clear"


def test_posts_in_another_room_and_dms_do_not_clear_the_reply_record(live):
    peer = live.member("Peer")
    other = live.create("R2")
    live.enter(peer, other)
    live.send(live.leader, mention=peer)
    live.send(peer, room=other)
    dm = live.db.open_dm(peer, live.id(live.leader))
    live.db.send_dm(peer, dm["dm_id"], "d1", "private")
    assert live.liveness(peer)["stage"] == "waiting"
    assert live.liveness(live.leader, room=other)["stage"] == "clear"


def test_system_lines_dms_notices_and_check_ins_never_arm_a_timer(live):
    peer = live.member("Peer")
    peer_id = live.id(peer)
    now = int((live.now - datetime(1970, 1, 1, tzinfo=UTC)).total_seconds() * 1_000_000)
    with live.db._transaction(write=True) as connection:
        live.db._liveness.room_message(connection, live.room, SYSTEM_SENDER, 1, [peer_id], now)
    assert live.liveness(peer)["stage"] == "clear"
    dm = live.db.open_dm(live.leader, peer_id)
    live.db.send_dm(live.leader, dm["dm_id"], "d1", "hello")
    live.db.check_in(live.leader, live.room, "available")
    assert live.liveness(peer)["stage"] == "clear"
    live.send(live.leader, mention=peer)
    live.advance(900)
    assert live.liveness(peer)["stage"] == "flagged"
    # The check, the flag and the alert armed nobody else.
    assert live.liveness(live.leader)["stage"] == "clear"
    assert live.notices(live.leader, "liveness_check") == []


def test_alerts_batch_per_room_and_recipient_within_the_interval(live):
    first, second, third = (live.member(name) for name in ("First", "Second", "Third"))
    live.send(live.leader, mentions=[first, second])
    live.advance(120)
    live.send(live.leader, mention=third)
    live.advance(780)
    [batch] = live.notices(live.leader, "member_unresponsive")
    assert set(batch["member_ids"]) == {live.id(first), live.id(second)}
    assert "First: no reply" in batch["text"] and "Second: no reply" in batch["text"]
    live.advance(120)
    assert live.liveness(third)["stage"] == "flagged"
    live.advance(479)
    assert len(live.notices(live.leader, "member_unresponsive")) == 1
    live.advance(1)
    alerts = live.notices(live.leader, "member_unresponsive")
    assert len(alerts) == 2 and alerts[1]["member_ids"] == [live.id(third)]
    live.advance(3600)
    assert len(live.notices(live.leader, "member_unresponsive")) == 2
    assert live.rows("liveness_alerts") == 0
    # Collaboration connections enforce foreign keys, so deliveries cascade away.
    assert live.rows("liveness_alert_deliveries") == 0


def test_alert_recipients_include_the_sender_only_for_no_reply(live):
    asker, quiet, gone = (live.member(name) for name in ("Asker", "Quiet", "Gone"))
    live.send(asker, mention=quiet)
    live.send(asker, mention=gone)
    live.offline(gone)
    live.advance(600)
    assert live.liveness(gone)["cause"] == "offline"
    assert [row["member_ids"] for row in live.notices(live.leader, "member_unresponsive")] == [
        [live.id(gone)]
    ]
    # An offline flag is not an unanswered reply: the sender hears nothing.
    assert live.notices(asker) == []
    live.advance(300)
    assert live.liveness(quiet)["cause"] == "no_reply"
    [to_asker] = live.notices(asker, "member_unresponsive")
    assert to_asker["member_ids"] == [live.id(quiet)]
    # The leader's interval has not passed yet; the next alert batches Quiet.
    assert len(live.notices(live.leader, "member_unresponsive")) == 1
    live.advance(300)
    leader_alerts = live.notices(live.leader, "member_unresponsive")
    assert [row["member_ids"] for row in leader_alerts][1] == [live.id(quiet)]
    for token in (quiet, gone):
        assert live.notices(token, "member_unresponsive") == []


def test_a_flagged_leader_is_never_alerted_about_itself(live):
    peer = live.member("Peer")
    live.send(peer, mention=live.leader)
    live.advance(900)
    assert live.liveness(live.leader)["stage"] == "flagged"
    assert live.notices(live.leader, "member_unresponsive") == []
    [alert] = live.notices(peer, "member_unresponsive")
    assert alert["member_ids"] == [live.id(live.leader)]


def test_one_record_per_membership_and_rejoin_starts_clean(live):
    peer = live.member("Peer")
    for _ in range(5):
        live.send(live.leader, mention=peer)
    live.db.check_in(peer, live.room, "here")
    assert live.rows("liveness_memberships") == 2
    live.send(live.leader, mention=peer)
    live.db.leave_room(peer, live.room)
    assert live.rows("liveness_memberships") == 1
    live.enter(peer, live.room)
    assert live.liveness(peer)["stage"] == "clear"
    assert live.liveness(peer)["last_check_in"] is None


def test_check_in_validation_retry_and_roster(live):
    peer = live.member("Peer")
    for status, eta in (
        ("", None), ("   ", None), ("x" * 281, None), (5, None),
        ("ok", "tomorrow"), ("ok", "2026-11-28T16:00:00+08:00"), ("ok", "2026-11-28"), ("ok", 3),
    ):
        with pytest.raises(CollaborationError, match="invalid_request"):
            live.db.check_in(peer, live.room, status, eta)
    receipt = live.db.check_in(peer, live.room, "x" * 280, "2026-11-28T17:00:00Z")
    assert receipt == {"room_id": live.room, "at": "2026-11-28T15:30:00.000000Z"}
    live.now += timedelta(seconds=59)
    assert live.db.check_in(peer, live.room, "x" * 280, "2026-11-28T17:00:00Z") == receipt
    changed = live.db.check_in(peer, live.room, "parsing", None)
    assert changed["at"] == "2026-11-28T15:30:59.000000Z"
    live.now += timedelta(seconds=61)
    again = live.db.check_in(peer, live.room, "parsing", None)
    assert again["at"] == "2026-11-28T15:32:00.000000Z"
    assert live.liveness(peer, viewer=peer)["last_check_in"] == {
        "status": "parsing", "eta": None, "at": again["at"],
    }
    assert live.notices(peer) == [] and live.notices(live.leader) == []


def test_check_in_authorization(live):
    outsider = live.enroll("Outsider", "bob")
    with pytest.raises(CollaborationError, match="not_found"):
        live.db.check_in(outsider, live.room, "hi")
    with pytest.raises(CollaborationError, match="unauthorized"):
        live.db.check_in(credential("nobody"), live.room, "hi")
    unacked = live.enroll("Unacked", "bob")
    live.db.join_room(unacked, live.room)
    with pytest.raises(CollaborationError, match="board_ack_required"):
        live.db.check_in(unacked, live.room, "hi")
    live.db.archive_room(live.leader, live.room)
    with pytest.raises(CollaborationError, match="room_archived"):
        live.db.check_in(live.leader, live.room, "hi")


def idle_ready(live):
    peer = live.member("Peer")
    live.advance(3000)
    live.send(live.leader, "status update")
    return peer


def test_idle_check_then_flag_then_activity_clears(live):
    peer = idle_ready(live)
    live.advance(599)
    assert live.notices(peer) == []
    live.advance(1)
    [check] = live.notices(peer, "idle_check")
    assert check["room_id"] == live.room and check["room_ids"] == [live.room]
    assert check["text"] == (
        'TeamUp idle check · You have been quiet for 60+ min in "R1 State-Home-Bee". '
        'Call teamup_check_in with one line on what you are doing, or "available". '
        "If you do not answer within 10 minutes, the leaders of those rooms are notified."
    )
    live.advance(599)
    assert live.liveness(peer)["stage"] == "clear"
    live.advance(1)
    record = live.liveness(peer)
    assert record["stage"] == "flagged" and record["cause"] == "idle"
    assert record["quiet_since"] == "2026-11-28T15:30:00.000000Z"
    [alert] = live.notices(live.leader, "member_unresponsive")
    assert "Peer: no activity for 70 min" in alert["text"]
    live.advance(7200)
    assert len(live.notices(peer, "idle_check")) == 1
    dm = live.db.open_dm(peer, live.id(live.leader))
    live.db.send_dm(peer, dm["dm_id"], "d1", "still here")
    assert live.liveness(peer)["stage"] == "clear"


def test_idle_check_lists_up_to_five_rooms_most_recent_first(live):
    peer = live.member("Peer")
    rooms = [live.room]
    for index in range(6):
        room = live.create(f"Extra {index}")
        live.enter(peer, room)
        rooms.append(room)
    live.advance(3000)
    for room in rooms:
        live.advance(5)
        live.send(live.leader, room=room)
    live.advance(600)
    [check] = live.notices(peer, "idle_check")
    assert check["room_ids"] == list(reversed(rooms))[:5]
    assert check["room_id"] == rooms[-1]
    assert '"Extra 5", "Extra 4", "Extra 3", "Extra 2" and "Extra 1"' in check["text"]


def test_idle_check_requires_another_members_post_within_the_window(live):
    peer = live.member("Peer")
    live.advance(3600 + 600)
    assert live.notices(peer) == []
    live.send(live.leader)
    live.advance(30)
    assert len(live.notices(peer, "idle_check")) == 1


def test_idle_check_requires_continuous_online_time(live):
    peer = live.member("Peer")
    live.advance(1800)
    live.offline(peer)
    live.advance(60)
    live.beat(peer)
    live.advance(1800)
    live.send(live.leader)
    live.advance(30)
    assert live.notices(peer) == []
    live.advance(1800)
    assert len(live.notices(peer, "idle_check")) == 1


def test_offline_member_receives_no_idle_check_and_no_idle_flag(live):
    peer = idle_ready(live)
    live.offline(peer)
    live.advance(1200)
    assert live.notices(peer) == []
    live.beat(peer)
    live.advance(30)
    assert live.liveness(peer)["stage"] == "clear"


def test_offline_at_idle_grace_does_not_flag(live):
    peer = idle_ready(live)
    live.advance(600)
    assert len(live.notices(peer, "idle_check")) == 1
    live.offline(peer)
    live.advance(600)
    assert live.liveness(peer)["stage"] == "clear"
    assert live.notices(live.leader, "member_unresponsive") == []


def test_sweep_processes_a_bounded_batch_per_pass(live, monkeypatch):
    members = [live.member(f"M{index}") for index in range(5)]
    live.send(live.leader, mentions=members)
    monkeypatch.setattr(liveness_module, "SWEEP_BATCH", 2)
    live.now += timedelta(seconds=600)
    live.beat()
    assert live.db.sweep_liveness() is True
    checked = [token for token in members if live.liveness(token)["stage"] == "checked"]
    assert len(checked) == 2
    while live.db.sweep_liveness():
        pass
    assert all(live.liveness(token)["stage"] == "checked" for token in members)


def test_due_rows_are_selected_through_indexes(live):
    with closing(sqlite3.connect(live.path)) as connection:
        for table, index in (
            ("liveness_memberships", "liveness_memberships_due"),
            ("liveness_idle", "liveness_idle_due"),
        ):
            plan = " ".join(
                str(row[-1]) for row in connection.execute(
                    f"EXPLAIN QUERY PLAN SELECT * FROM {table} "
                    "WHERE due_at IS NOT NULL AND due_at <= 5 ORDER BY due_at LIMIT 200"
                )
            )
            assert index in plan, plan


def test_stall_reminders_skip_checked_and_flagged_members(tmp_path):
    live = Live(tmp_path / "stall.sqlite3", task_stall_after=60, task_reminder_interval=60)
    peer = live.member("Peer")
    task = live.db.create_task(live.leader, live.room, "t1", "Task", None, None)
    live.db.join_task(peer, live.room, task["task_id"])
    live.send(live.leader, mention=peer)
    live.advance(600)
    assert live.liveness(peer)["stage"] == "checked"
    assert live.id(peer) not in live.db.scan_task_reminders()
    live.send(peer)
    live.now += timedelta(seconds=120)
    assert live.id(peer) in live.db.scan_task_reminders()


def test_without_the_flag_records_stay_clear_and_no_notices_are_sent(tmp_path):
    live = Live(tmp_path / "off.sqlite3", policy=LivenessPolicy())
    peer = live.member("Peer")
    live.send(live.leader, mention=peer)
    live.advance(7200)
    live.send(live.leader)
    live.advance(3600)
    assert live.liveness(peer)["stage"] == "clear"
    assert live.notices(peer) == [] and live.notices(live.leader) == []
    live.db.check_in(peer, live.room, "here")
    assert live.liveness(peer)["last_check_in"]["status"] == "here"
    assert live.rows("liveness_idle") == 0


def test_policy_rejects_non_positive_durations():
    with pytest.raises(ValueError):
        LivenessPolicy(enabled=True, reply_after=0)


def test_check_in_route_and_roster_over_http(tmp_path):
    now = datetime(2026, 11, 28, 15, 30, tzinfo=UTC)
    app = create_app(tmp_path / "http.sqlite3", KEYS, clock=lambda: now, liveness=POLICY)
    with TestClient(app) as client:
        token = credential("http-member")
        assert client.post(
            "/v1/members", headers=auth(KEYS["alice"]),
            json={"harness_instance_id": "h", "session_key": "s", "name": "Lead",
                  "description": "Leads.", "member_token": token},
        ).status_code == 200
        room = client.post("/v1/rooms", headers=auth(token), json={"name": "R"}).json()["room_id"]
        assert client.get(f"/v1/rooms/{room}/board", headers=auth(token)).status_code == 200
        client.post(f"/v1/rooms/{room}/board/ack", headers=auth(token), json={"version": 1})
        path = f"/v1/rooms/{room}/check-in"
        response = client.post(path, headers=auth(token), json={"status": "ok", "eta": None})
        assert response.status_code == 200, response.text
        assert response.json() == {"room_id": room, "at": "2026-11-28T15:30:00.000000Z"}
        for body in (
            {"status": ""}, {"status": "x" * 281}, {"eta": None}, {"status": "ok", "extra": 1},
            {"status": "ok", "eta": "soon"}, {"status": "ok", "eta": "2026-11-28T16:00:00+01:00"},
        ):
            failed = client.post(path, headers=auth(token), json=body)
            assert failed.status_code == 422, body
            assert failed.json()["error"]["code"] == "invalid_request"
        roster = client.get(
            f"/v1/rooms/{room}/members?include_membership=true", headers=auth(token)
        ).json()["members"]
        assert roster[0]["liveness"]["last_check_in"]["status"] == "ok"
        plain = client.get(f"/v1/rooms/{room}/members", headers=auth(token)).json()["members"]
        assert "liveness" not in plain[0]


def test_server_flags_parse_and_reject_invalid_durations(tmp_path):
    rejected = subprocess.run(
        [*server_command(tmp_path / "flags.sqlite3"), "--liveness", "--liveness-reply-after", "0"],
        check=False, env=server_env(), capture_output=True, text=True, timeout=60,
    )
    assert rejected.returncode == 2 and "--liveness-reply-after" in rejected.stderr
    extra = (
        "--liveness", "--liveness-reply-after", "60", "--liveness-check-grace", "30",
        "--liveness-idle-after", "120", "--liveness-idle-grace", "30",
        "--liveness-alert-interval", "60",
    )
    with live_server(tmp_path / "flags.sqlite3", extra=extra) as (client, _):
        assert client.get("/v1/health").status_code in (200, 404)


def test_deaf_member_receives_no_idle_check(live):
    peer = live.member("Peer")
    live.reports[peer] = {"state": "no_driver", "rooms": None}
    live.advance(3000)
    live.send(live.leader)
    live.advance(1800)
    assert live.notices(peer) == []


def test_activity_in_another_room_ends_an_idle_flag_but_not_an_unanswered_one(live):
    peer = live.member("Peer")
    other = live.create("R2")
    live.enter(peer, other)
    live.advance(3000)
    live.send(live.leader)
    live.send(live.leader, room=other)
    live.advance(1200)
    assert live.liveness(peer)["cause"] == "idle"
    assert live.liveness(peer, room=other)["cause"] == "idle"
    live.send(peer, room=other)
    assert live.liveness(peer)["stage"] == "clear"
    assert live.liveness(peer, room=other)["stage"] == "clear"
    live.send(live.leader, mention=peer)
    live.advance(3600 + 600)
    assert live.liveness(peer)["stage"] == "flagged"
    live.send(peer, room=other)
    assert live.liveness(peer)["stage"] == "flagged"


def test_heartbeat_gap_restarts_the_idle_window(live):
    peer = live.member("Peer")
    live.advance(3000)
    live.offline(peer)
    live.advance(45)
    live.beat(peer)
    live.send(live.leader)
    live.advance(1200)
    assert live.notices(peer) == []
    live.advance(3600)
    assert len(live.notices(peer, "idle_check")) == 1


def test_ready_report_admitting_the_room_gets_a_check(live):
    peer = live.member("Peer")
    live.reports[peer] = {"state": "ready", "rooms": [live.room]}
    live.send(live.leader, mention=peer)
    live.advance(600)
    assert live.liveness(peer)["stage"] == "checked"
    assert len(live.notices(peer, "liveness_check")) == 1


def test_becoming_unreachable_restarts_the_idle_window(live):
    peer = live.member("Peer")
    live.advance(1800)
    live.reports[peer] = {"state": "failing", "rooms": None}
    live.advance(60)
    del live.reports[peer]
    live.advance(1800)
    live.send(live.leader)
    live.advance(30)
    assert live.notices(peer) == []
    live.advance(1800)
    assert len(live.notices(peer, "idle_check")) == 1


def log_entries(live, kinds=None):
    with closing(sqlite3.connect(live.path)) as connection:
        rows = connection.execute(
            "SELECT kind, actor_member_id, subject_member_id, detail FROM room_log ORDER BY log_id"
        ).fetchall()
    return [row for row in rows if kinds is None or row[0] in kinds]


LOG_KINDS = {
    "check_in_sent", "idle_check_sent", "check_in_answered", "member_flagged",
    "member_unflagged", "leader_alerted",
}


def test_liveness_writes_metadata_only_room_log_entries(live):
    peer = live.member("Peer")
    peer_id, leader_id = live.id(peer), live.id(live.leader)
    message = live.send(live.leader, "secret body", mention=peer)
    live.advance(900)
    live.db.check_in(peer, live.room, "secret status", "2026-11-28T18:00:00Z")
    entries = [(kind, actor, subject, json.loads(detail)) for kind, actor, subject, detail in
               log_entries(live, LOG_KINDS)]
    assert entries == [
        ("check_in_sent", None, peer_id,
         {"message_id": message["message_id"], "sender_member_id": leader_id, "pending_pings": 1}),
        ("member_flagged", None, peer_id, {"cause": "no_reply", "message_id": message["message_id"]}),
        ("leader_alerted", None, leader_id, {"member_ids": [peer_id]}),
        ("member_unflagged", peer_id, peer_id, {}),
        ("check_in_answered", peer_id, peer_id, {"eta": "2026-11-28T18:00:00Z"}),
    ]
    assert "secret" not in str(log_entries(live))


def test_idle_check_is_logged_in_the_addressed_room(live):
    peer = idle_ready(live)
    live.advance(600)
    [entry] = log_entries(live, {"idle_check_sent"})
    assert entry[2] == live.id(peer)
    assert json.loads(entry[3]) == {"room_ids": [live.room]}


def test_system_lines_never_arm_or_clear_a_timer(live):
    peer = live.member("Peer")
    live.send(live.leader, mention=peer)
    board = live.db.read_board(live.leader, live.room)
    live.db.publish_board(live.leader, live.room, board["version"], "New rules", "New protocol")
    assert live.liveness(peer)["stage"] == "waiting"
    assert live.liveness(live.leader)["stage"] == "clear"
    assert live.liveness(peer)["pending_pings"] == 1
    assert live.rows("room_system_lines") >= 1


def appoint(live, token):
    member_id = live.id(token)
    with closing(sqlite3.connect(live.path)) as conn:
        row = conn.execute(
            "SELECT m.owner_id FROM members AS m JOIN accounts AS a ON a.owner_id = m.owner_id WHERE m.member_id = ?",
            (member_id,),
        ).fetchone()
        if row is not None:
            conn.execute(
                "INSERT OR IGNORE INTO room_trusted_pool (room_id, owner_id, added_at, added_by_owner_id) "
                "VALUES (?, ?, '2026-11-28T00:00:00Z', ?)",
                (live.room, row[0], row[0]),
            )
            conn.commit()
    row = next(
        item for item in live.db.room_members(live.leader, live.room, include_membership=True)
        if item["member_id"] == member_id
    )
    epoch = live.db.room_leadership_candidates(live.leader, live.room)["leadership_epoch"]
    return live.db.appoint_room_deputy(live.leader, live.room, epoch, member_id, row["membership_id"])


def leadership(live):
    rooms = live.db.list_rooms(live.leader)
    return next(room for room in rooms if room["room_id"] == live.room)["leadership"]


def test_flagged_leader_alerts_go_to_the_acting_deputy(live):
    deputy, asker = live.member("Deputy"), live.member("Asker", "alice")
    appoint(live, deputy)
    live.send(asker, mention=live.leader)
    live.advance(900)
    assert live.liveness(live.leader)["stage"] == "flagged"
    assert leadership(live)["leader"]["available"] is False
    assert live.notices(live.leader, "member_unresponsive") == []
    for token in (deputy, asker):
        [alert] = live.notices(token, "member_unresponsive")
        assert alert["member_ids"] == [live.id(live.leader)]
    live.send(live.leader)
    assert leadership(live)["leader"]["available"] is True


def test_alerts_follow_the_acting_leader_while_the_leader_is_offline(live):
    deputy, peer = live.member("Deputy"), live.member("Peer")
    appoint(live, deputy)
    live.send(deputy, mention=peer)
    live.offline(live.leader)
    live.offline(peer)
    live.advance(600)
    assert live.liveness(peer)["cause"] == "offline"
    assert live.notices(live.leader, "member_unresponsive") == []
    [alert] = live.notices(deputy, "member_unresponsive")
    assert alert["member_ids"] == [live.id(peer)]


def test_a_flagged_nominal_leader_routes_to_the_next_role(live):
    deputy = live.member("Deputy")
    appoint(live, deputy)
    live.send(deputy, mention=live.leader)
    live.offline(deputy)
    live.offline(live.leader)
    live.advance(600)
    assert live.liveness(live.leader)["cause"] == "offline"
    # Nobody is available, so the flagged leader acts nominally; the deputy is next.
    assert live.notices(live.leader, "member_unresponsive") == []
    assert len(live.notices(deputy, "member_unresponsive")) == 1


def test_an_alert_without_a_recipient_waits_for_one(live):
    peer = live.member("Peer")
    live.offline(peer)
    live.send(peer, mention=live.leader)  # sent before going offline counts as a ping
    live.offline(live.leader)
    live.advance(600)
    assert live.liveness(live.leader)["cause"] == "offline"
    # Nobody but the flagged nominal leader holds a role, and offline is not no_reply.
    assert live.rows("liveness_alerts") == 1
    deputy = live.member("Deputy")
    appoint(live, deputy)
    live.advance(30)
    [alert] = live.notices(deputy, "member_unresponsive")
    assert alert["member_ids"] == [live.id(live.leader)]
    assert live.rows("liveness_alerts") == 0


def test_a_new_recipient_still_receives_an_older_alert(live, monkeypatch):
    early, first, second, other = (live.member(name) for name in ("Early", "First", "Second", "Other"))
    leader_id, other_id = live.id(live.leader), live.id(other)
    routes = {live.id(early): [leader_id], live.id(first): [leader_id], live.id(second): [other_id]}
    host = live.db._liveness._host
    monkeypatch.setattr(live.db._liveness, "_host", host.__class__(
        presence=host.presence,
        alert_recipients=lambda connection, room_id, member_id, now: routes[member_id],
        add_notice=host.add_notice, write_log=host.write_log,
    ))
    live.send(live.leader, mention=early)
    live.advance(120)
    live.send(live.leader, mention=first)
    live.advance(120)
    live.send(live.leader, mention=second)
    live.advance(660)  # 900: Early flagged; the leader is alerted
    live.advance(120)  # 1020: First flagged; the leader waits for its interval
    live.advance(120)  # 1140: Second flagged; Other is alerted at once
    assert [row["member_ids"] for row in live.notices(other, "member_unresponsive")][-1] == [
        live.id(second)
    ]
    routes[live.id(first)] = [other_id]  # First becomes Other's responsibility
    live.advance(600)
    alerts = live.notices(other, "member_unresponsive")
    assert alerts[-1]["member_ids"] == [live.id(first)]


def test_alert_rows_count_toward_the_sweep_budget(live, monkeypatch):
    members = [live.member(f"M{index}") for index in range(4)]
    live.send(live.leader, mentions=members)
    live.advance(900)
    assert live.rows("liveness_alerts") == 0
    monkeypatch.setattr(liveness_module, "SWEEP_BATCH", 2)
    with live.db._transaction(write=True) as connection:
        for token in members:
            connection.execute(
                """
                INSERT INTO liveness_alerts (
                    room_id, member_id, cause, message_id, sender_member_id, since, queued_at
                ) VALUES (?, ?, 'idle', NULL, NULL, 0, 0)
                """,
                (live.room, live.id(token)),
            )
    live.now += timedelta(seconds=600)
    live.beat()
    assert live.db.sweep_liveness() is True
    # Two rows fit the budget and reach the leader in one batched notice.
    assert live.rows("liveness_alerts") == 2
    while live.db.sweep_liveness():
        pass
    assert live.rows("liveness_alerts") == 2  # The leader's interval has not passed.
    live.now += timedelta(seconds=600)
    live.beat()
    while live.db.sweep_liveness():
        pass
    assert live.rows("liveness_alerts") == 0


def test_a_server_started_without_timers_clears_earlier_flags(tmp_path):
    live = Live(tmp_path / "restart.sqlite3")
    peer = live.member("Peer")
    live.send(live.leader, mention=peer)
    live.db.check_in(peer, live.room, "earlier")
    live.send(live.leader, mention=peer)
    live.advance(900)
    assert live.liveness(peer)["stage"] == "flagged"
    app = create_app(live.path, KEYS, clock=lambda: live.now)
    with TestClient(app):
        pass
    live.db = Collaboration(live.path, KEYS, clock=lambda: live.now, liveness=LivenessPolicy())
    record = live.liveness(peer)
    assert record["stage"] == "clear" and record["last_check_in"]["status"] == "earlier"
    assert live.rows("liveness_alerts") == 0 and live.rows("liveness_idle") == 0


def test_tools_opening_the_database_never_touch_a_running_servers_timers(tmp_path):
    live = Live(tmp_path / "shared.sqlite3")
    peer = live.member("Peer")
    live.send(live.leader, mention=peer)
    live.advance(300)
    before = live.liveness(peer)
    assert before["stage"] == "waiting"
    idle_rows = live.rows("liveness_idle")
    # The accounts CLI and other tools build a default Collaboration on the same file.
    tool = Collaboration(live.path, {})
    tool.list_accounts()
    assert not tool.sweep_liveness()
    assert live.liveness(peer) == before
    assert live.rows("liveness_idle") == idle_rows
    live.advance(300)
    assert live.liveness(peer)["stage"] == "checked"
    assert len(live.notices(peer, "liveness_check")) == 1


def test_the_accounts_cli_leaves_liveness_state_intact(tmp_path):
    live = Live(tmp_path / "cli.sqlite3")
    peer = live.member("Peer")
    live.send(live.leader, mention=peer)
    result = subprocess.run(
        [*server_command(live.path)[:-2], "accounts", "--db", str(live.path), "list"],
        check=False, env=server_env(), capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert live.liveness(peer)["stage"] == "waiting"
    live.advance(600)
    assert live.liveness(peer)["stage"] == "checked"


def test_heartbeat_room_ids_compare_without_regard_to_case(tmp_path):
    now = datetime(2026, 11, 28, 15, 30, tzinfo=UTC)
    app = create_app(tmp_path / "case.sqlite3", KEYS, clock=lambda: now, liveness=POLICY)
    with TestClient(app) as client:
        token = credential("case-member")
        assert client.post(
            "/v1/members", headers=auth(KEYS["alice"]),
            json={"harness_instance_id": "h", "session_key": "s", "name": "Lead",
                  "description": "Leads.", "member_token": token},
        ).status_code == 200
        room = client.post("/v1/rooms", headers=auth(token), json={"name": "R"}).json()["room_id"]
        beat = client.post(
            "/v1/presence/heartbeat", headers=auth(token),
            json={"reachability": {"state": "ready", "rooms": [room.upper()]}},
        )
        assert beat.status_code == 200, beat.text
        duplicate = client.post(
            "/v1/presence/heartbeat", headers=auth(token),
            json={"reachability": {"state": "ready", "rooms": [room, room.upper()]}},
        )
        assert duplicate.status_code == 422
        with closing(sqlite3.connect(tmp_path / "case.sqlite3")) as connection:
            stored = connection.execute("SELECT reachability FROM leadership_heartbeats").fetchone()[0]
        assert json.loads(stored)["rooms"] == [room]


def test_a_member_that_turns_deaf_during_the_idle_grace_is_still_flagged(live):
    peer = idle_ready(live)
    live.advance(600)
    assert len(live.notices(peer, "idle_check")) == 1
    live.reports[peer] = {"state": "disabled", "rooms": None}
    live.advance(600)
    record = live.liveness(peer)
    assert record["stage"] == "flagged" and record["cause"] == "idle"
    [alert] = live.notices(live.leader, "member_unresponsive")
    assert "Peer: no activity for" in alert["text"]


def member_rows(live, member_id):
    with closing(sqlite3.connect(live.path)) as connection:
        return {
            table: connection.execute(
                f"SELECT COUNT(*) FROM {table} WHERE member_id = ?", (member_id,)
            ).fetchone()[0]
            for table in ("liveness_memberships", "liveness_alerts", "liveness_idle")
        }


@pytest.mark.parametrize("end", ["retire", "disable"])
def test_a_retired_or_disabled_member_loses_every_liveness_record(tmp_path, end):
    live = Live(tmp_path / f"{end}.sqlite3")
    live.db.create_account("carol", "another sufficiently long password")
    carol = live.db.login("carol", "another sufficiently long password")["access_token"]
    quiet, asker = credential("Quiet"), live.member("Asker")
    live.db.enroll(
        carol, harness_instance_id="Quiet", session_key="Quiet", member_token=quiet,
        name="Quiet", description="Works on things.",
    )
    live.enter(quiet, live.room)
    live.beat(quiet)
    other = live.create("R2")
    live.enter(quiet, other)
    live.send(asker, mention=quiet)
    live.advance(900)
    quiet_id = live.id(quiet)
    assert live.liveness(quiet)["stage"] == "flagged"
    live.send(live.leader, mention=quiet, room=other)
    # The leader's interval has passed for the asker's alert; queue one more by hand.
    with live.db._transaction(write=True) as connection:
        connection.execute(
            """
            INSERT INTO liveness_alerts (
                room_id, member_id, cause, message_id, sender_member_id, since, queued_at
            ) VALUES (?, ?, 'idle', NULL, NULL, 0, 0)
            """,
            (other, quiet_id),
        )
    assert all(member_rows(live, quiet_id).values())
    live.offline(quiet)
    if end == "retire":
        live.db.retire_self(quiet)
    else:
        live.db.disable_account("carol")
    assert member_rows(live, quiet_id) == {
        "liveness_memberships": 0, "liveness_alerts": 0, "liveness_idle": 0,
    }
    def about_quiet():
        return [
            row["notice_id"] for token in (live.leader, asker)
            for row in live.notices(token, "member_unresponsive") if quiet_id in row["member_ids"]
        ]

    before = about_quiet()
    if end == "disable":
        # A disabled account's member is removed from live room rosters (#293) and cannot be mentioned.
        with pytest.raises(CollaborationError, match="invalid_mention"):
            live.db.send_message(asker, live.room, "after-disable", "still there?", quiet_id)
    live.advance(7200)
    assert about_quiet() == before
    assert member_rows(live, quiet_id)["liveness_memberships"] == 0


def test_an_idle_flag_never_overwrites_a_pending_reply_timer(live):
    peer = live.member("Peer")
    asker = live.member("Asker", "alice")
    other = live.create("R2")
    live.enter(peer, other)
    live.enter(asker, other)
    live.advance(3000)
    live.send(live.leader)
    live.send(live.leader, room=other)
    live.advance(600)
    [check] = live.notices(peer, "idle_check")
    assert set(check["room_ids"]) == {live.room, other}
    message = live.send(asker, mention=peer)  # A ping during the idle grace
    live.advance(600)
    # The idle flag marks only the room without an unanswered message.
    assert live.liveness(peer, room=other)["cause"] == "idle"
    pending = live.liveness(peer)
    assert pending["stage"] == "checked" and pending["message_id"] == message["message_id"]
    live.advance(300)
    record = live.liveness(peer)
    assert (record["stage"], record["cause"]) == ("flagged", "no_reply")
    assert record["quiet_since"] == "2026-11-28T16:30:00.000000Z"
    [alert] = live.notices(asker, "member_unresponsive")
    assert alert["member_ids"] == [live.id(peer)]
    # Activity elsewhere ends the idle flag; the unanswered ping keeps its flag.
    live.send(peer, room=other)
    assert live.liveness(peer, room=other)["stage"] == "clear"
    assert live.liveness(peer)["stage"] == "flagged"


def test_a_malformed_stored_report_counts_as_reachable(live):
    peer = live.member("Peer")
    live.send(live.leader, mention=peer)
    for value in ("not json", "[1, 2]", '{"rooms": null}'):
        with live.db._transaction(write=True) as connection:
            connection.execute(
                "UPDATE leadership_heartbeats SET reachability = ? WHERE member_id = ?",
                (value, live.id(peer)),
            )
            assert live.db._liveness_reachable(connection, None, live.id(peer), 0) is True
    live.reports.pop(peer, None)
    live.advance(600)
    assert live.liveness(peer)["stage"] == "checked"


def test_inactive_members_get_no_idle_record_from_heartbeats_or_sweeps(live):
    peer = live.member("Peer")
    peer_id = live.id(peer)
    with live.db._transaction(write=True) as connection:
        connection.execute("UPDATE members SET retired = 1 WHERE member_id = ?", (peer_id,))
        connection.execute("DELETE FROM liveness_idle WHERE member_id = ?", (peer_id,))
        live.db._liveness.observe_heartbeat(connection, peer_id, None, 10**15)
    assert member_rows(live, peer_id)["liveness_idle"] == 0
    with live.db._transaction(write=True) as connection:
        connection.execute(
            "INSERT INTO liveness_idle (member_id, last_activity_at, due_at) VALUES (?, 0, 0)",
            (peer_id,),
        )
    live.sweep()
    assert member_rows(live, peer_id)["liveness_idle"] == 0


@pytest.mark.parametrize("end", ["retire", "disable"])
def test_ended_alert_recipient_does_not_erase_others_pending_alerts(live, end):
    asker = live.member("Asker")
    other = live.member("Other", owner="alice")
    first, second, third = (live.member(name, owner="alice") for name in ("A", "B", "C"))
    # The leader receives the first alert, then is rate-limited when the next
    # two arrive. Their respective senders receive them immediately.
    live.send(live.leader, mention=first)
    live.advance(120)
    live.send(asker, mention=second)
    live.send(other, mention=third)
    live.advance(900)

    def recipients():
        with closing(sqlite3.connect(live.path)) as db:
            return tuple(
                {row[0] for row in db.execute(f"SELECT recipient_member_id FROM {table}")}
                for table in ("liveness_alert_marks", "liveness_alert_deliveries")
            )

    a, b, leader = map(live.id, (asker, other, live.leader))
    assert recipients() == ({a, b, leader}, {a, b})
    live.offline(asker)
    if end == "retire":
        live.db.retire_self(asker)
    else:
        live.db.disable_account("bob")
    assert recipients() == ({b, leader}, {b})
    assert live.rows("liveness_alerts") == 2
    live.advance(480)
    assert set(live.notices(live.leader, "member_unresponsive")[-1]["member_ids"]) == {
        live.id(second), live.id(third),
    }
    assert len(live.notices(other, "member_unresponsive")) == 1
