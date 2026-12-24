"""Tests for private-room closure, expiry, purge, and revival (#291)."""

import secrets
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

from fastapi.testclient import TestClient
from teamup_server.collaboration import Collaboration
from teamup_server.main import create_app


class _Clock:
    def __init__(self, start: datetime | None = None):
        self.now = start or datetime(2026, 12, 12, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kwargs: float) -> None:
        self.now += timedelta(**kwargs)


def _setup(tmp_path: Path, clock: _Clock) -> tuple[TestClient, Collaboration, Path]:
    db_path = tmp_path / "teamup.sqlite3"
    app = create_app(db_path, clock=clock, allow_private_room_creation=True)
    collab = Collaboration(db_path, {}, clock=clock, allow_private_room_creation=True)
    return TestClient(app), collab, db_path


def _register(
    collab: Collaboration,
    db_path: Path,
    username: str,
    name: str,
) -> tuple[str, str, str, str]:
    """Create enabled account + active member; returns (member_token, member_id, owner_id, account_token)."""
    password = f"{username}-pass-123456"
    collab.create_account(username, password)
    with sqlite3.connect(db_path) as con:
        owner_id = con.execute(
            "SELECT owner_id FROM accounts WHERE username = ?", (username,)
        ).fetchone()[0]
    account_token = collab.login(username, password)["access_token"]
    member_token = secrets.token_urlsafe(32)
    profile = collab.enroll(
        account_token,
        harness_instance_id=f"harness-{username}",
        session_key=f"session-{username}",
        member_token=member_token,
        name=name,
        description=f"{name} role.",
    )
    return member_token, profile["member_id"], owner_id, account_token


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_private_grace_window_return_vs_expiry_and_purge(tmp_path: Path) -> None:
    clock = _Clock()
    client, collab, db_path = _setup(tmp_path, clock)
    alice_tok, _alice_id, _, _ = _register(collab, db_path, "alice", "Alice")
    bob_tok, bob_id, _, _ = _register(collab, db_path, "bob", "Bob")

    # Alice creates a private room and invites Bob.
    room_id = client.post(
        "/v1/rooms",
        headers=_auth(alice_tok),
        json={"name": "Secret Ops", "visibility": "private", "rules": "Classified"},
    ).json()["room_id"]
    client.post(f"/v1/rooms/{room_id}/board/ack", headers=_auth(alice_tok), json={"version": 1})
    client.post(
        f"/v1/rooms/{room_id}/invitations",
        headers=_auth(alice_tok),
        json={"member_id": bob_id, "client_request_id": str(uuid4())},
    )
    assert client.post(f"/v1/rooms/{room_id}/join", headers=_auth(bob_tok)).status_code == 200
    assert client.get(f"/v1/rooms/{room_id}/board", headers=_auth(bob_tok)).status_code == 200
    assert client.post(f"/v1/rooms/{room_id}/board/ack", headers=_auth(bob_tok), json={"version": 1}).status_code == 200

    # Alice heartbeats initially so she is available, then goes offline (> 45s).
    collab.record_leadership_heartbeat(alice_tok)
    collab.maintain_rooms()
    clock.advance(minutes=2)
    collab.maintain_rooms()

    # Grace deadline should now be persisted (~24h from now).
    with sqlite3.connect(db_path) as con:
        deadline = con.execute(
            "SELECT leadership_grace_deadline_us FROM rooms WHERE room_id = ?", (room_id,)
        ).fetchone()[0]
    assert deadline is not None

    # Ordinary chat during grace continues and does NOT clear the grace deadline.
    clock.advance(hours=12)
    msg = client.post(
        f"/v1/rooms/{room_id}/messages",
        headers=_auth(bob_tok),
        json={"client_message_id": str(uuid4()), "text": "Working during grace"},
    )
    assert msg.status_code == 200
    collab.maintain_rooms()
    with sqlite3.connect(db_path) as con:
        deadline_after_chat = con.execute(
            "SELECT leadership_grace_deadline_us FROM rooms WHERE room_id = ?", (room_id,)
        ).fetchone()[0]
    assert deadline_after_chat == deadline

    # Advance to 23h59m: eligible return by Alice clears the grace deadline!
    clock.advance(hours=11, minutes=59)
    collab.record_leadership_heartbeat(alice_tok)
    with sqlite3.connect(db_path) as con:
        assert con.execute(
            "SELECT leadership_grace_deadline_us FROM rooms WHERE room_id = ?", (room_id,)
        ).fetchone()[0] is None

    # Now let Alice go offline again and let the FULL 24h grace elapse without return.
    clock.advance(minutes=2)
    collab.maintain_rooms()  # starts fresh 24h grace deadline
    clock.advance(hours=24)  # exact deadline!

    # Even BEFORE the next sweep, live writes are immediately rejected at the deadline.
    rejected = client.post(
        f"/v1/rooms/{room_id}/messages",
        headers=_auth(bob_tok),
        json={"client_message_id": str(uuid4()), "text": "Too late"},
    )
    assert rejected.status_code == 409
    assert rejected.json()["error"]["code"] == "room_archived"

    # Maintenance sweep closes the room with trusted_leadership_lost.
    collab.maintain_rooms()
    archived = client.get("/v1/rooms/archive", headers=_auth(bob_tok)).json()["rooms"]
    assert len(archived) == 1
    assert archived[0]["room_id"] == room_id
    assert archived[0]["archive_reason"] == "trusted_leadership_lost"
    assert archived[0]["revivable"] is True

    # Durable member-scoped closure notice reaches Bob (and contains no Board/secrets).
    notices = client.get("/v1/room-notices", headers=_auth(bob_tok)).json()["notices"]
    closed_notices = [n for n in notices if n["kind"] == "private_room_closed"]
    assert len(closed_notices) == 1
    assert closed_notices[0]["room_id"] == room_id
    assert "outside TeamUp" in closed_notices[0]["text"]
    assert "Classified" not in closed_notices[0]["text"]

    # Production copy is readable at 23h59m after closure.
    clock.advance(hours=23, minutes=59)
    assert client.get(f"/v1/rooms/{room_id}/board", headers=_auth(bob_tok)).status_code == 200

    # At exact 24h after closure, reads are denied immediately even BEFORE purge sweep.
    clock.advance(minutes=1)
    assert client.get(f"/v1/rooms/{room_id}/board", headers=_auth(bob_tok)).status_code == 404
    assert client.get("/v1/rooms/archive", headers=_auth(bob_tok)).json()["rooms"] == []

    # Purge sweep clears production content while preserving member-scoped closure notices.
    collab.maintain_rooms()
    with sqlite3.connect(db_path) as con:
        assert con.execute("SELECT COUNT(*) FROM messages WHERE room_id = ?", (room_id,)).fetchone()[0] == 0
        assert con.execute("SELECT COUNT(*) FROM room_members WHERE room_id = ?", (room_id,)).fetchone()[0] == 0
        purged_at, rules = con.execute(
            "SELECT purged_at, rules FROM rooms WHERE room_id = ?", (room_id,)
        ).fetchone()
        assert purged_at is not None and rules == ""

    # Closure notice STILL survives after purge and restart.
    restarted = Collaboration(db_path, {}, clock=clock, allow_private_room_creation=True)
    surviving = restarted.room_notices(bob_tok)["notices"]
    assert any(n["kind"] == "private_room_closed" and n["room_id"] == room_id for n in surviving)


def test_permanent_pool_loss_closes_immediately_and_blocks_revival(tmp_path: Path) -> None:
    clock = _Clock()
    client, collab, db_path = _setup(tmp_path, clock)
    alice_tok, _, _, _alice_acct = _register(collab, db_path, "alice", "Alice")
    bob_tok, bob_id, _, _ = _register(collab, db_path, "bob", "Bob")

    room_id = client.post(
        "/v1/rooms",
        headers=_auth(alice_tok),
        json={"name": "Single Trusted", "visibility": "private"},
    ).json()["room_id"]
    client.post(
        f"/v1/rooms/{room_id}/invitations",
        headers=_auth(alice_tok),
        json={"member_id": bob_id, "client_request_id": str(uuid4())},
    )
    assert client.post(f"/v1/rooms/{room_id}/join", headers=_auth(bob_tok)).status_code == 200

    # Permanently disable Alice (the last enabled trusted human account).
    collab.disable_account("alice")

    # Room closed immediately with trusted_pool_lost and is NOT revivable.
    archived = client.get("/v1/rooms/archive", headers=_auth(bob_tok)).json()["rooms"]
    assert len(archived) == 1
    assert archived[0]["archive_reason"] == "trusted_pool_lost"
    assert archived[0]["revivable"] is False

    # Member-only POST revival route is removed (405); GET returns read-only guidance only.
    assert client.post(f"/v1/rooms/{room_id}/revive", headers=_auth(bob_tok)).status_code == 405
    guide = client.get(f"/v1/rooms/{room_id}/revive", headers=_auth(bob_tok))
    assert guide.status_code == 200
    assert guide.json()["revivable"] is False
    assert guide.json()["requires_human_action"] is True


def test_revival_creates_one_successor_copies_tasks_and_invites_eligible_roster(tmp_path: Path) -> None:
    clock = _Clock()
    client, collab, db_path = _setup(tmp_path, clock)
    alice_tok, alice_id, _, alice_acct = _register(collab, db_path, "alice", "Alice")
    bob_tok, bob_id, _, _ = _register(collab, db_path, "bob", "Bob")
    carol_tok, carol_id, _, _ = _register(collab, db_path, "carol", "Carol")
    dave_tok, dave_id, _, _ = _register(collab, db_path, "dave", "Dave")

    room_id = client.post(
        "/v1/rooms",
        headers=_auth(alice_tok),
        json={"name": "Revivable Vault", "visibility": "private", "rules": "Vault rules", "history_policy": "retained"},
    ).json()["room_id"]
    assert client.get(f"/v1/rooms/{room_id}/board", headers=_auth(alice_tok)).status_code == 200
    assert client.post(f"/v1/rooms/{room_id}/board/ack", headers=_auth(alice_tok), json={"version": 1}).status_code == 200

    for mid, tok in ((bob_id, bob_tok), (carol_id, carol_tok), (dave_id, dave_tok)):
        client.post(
            f"/v1/rooms/{room_id}/invitations",
            headers=_auth(alice_tok),
            json={"member_id": mid, "client_request_id": str(uuid4())},
        )
        assert client.post(f"/v1/rooms/{room_id}/join", headers=_auth(tok)).status_code == 200

    # Create one unrestricted task and one restricted task addressed to Bob.
    client.post(
        f"/v1/rooms/{room_id}/tasks",
        headers=_auth(alice_tok),
        json={"client_task_id": str(uuid4()), "title": "General task"},
    )
    client.post(
        f"/v1/rooms/{room_id}/tasks",
        headers=_auth(alice_tok),
        json={"client_task_id": str(uuid4()), "title": "Restricted task", "addressed_member_ids": [bob_id]},
    )
    # One task was closed as stale, and one finished the old way, before the room closed.
    for title, body in (
        ("Paused task", {"outcome": "stale", "outcome_reason": "Waiting on budget", "expected_version": 1}),
        ("Plain task", None),
    ):
        made = client.post(
            f"/v1/rooms/{room_id}/tasks",
            headers=_auth(alice_tok),
            json={"client_task_id": str(uuid4()), "title": title},
        ).json()
        finished = client.post(
            f"/v1/rooms/{room_id}/tasks/{made['task_id']}/finish", headers=_auth(alice_tok), json=body
        )
        assert finished.status_code == 200, finished.text

    # Let Alice go offline and expire the 24h grace window.
    clock.advance(minutes=2)
    collab.maintain_rooms()
    clock.advance(hours=24)
    collab.maintain_rooms()

    # Before revival: Carol retires, Dave's account is disabled.
    collab.retire_self(carol_tok)
    collab.disable_account("dave")

    # Member-only POST cannot commit revival; GET guidance is read-only and does not mutate state.
    assert client.post(f"/v1/rooms/{room_id}/revive", headers=_auth(alice_tok)).status_code == 405
    guide = client.get(f"/v1/rooms/{room_id}/revive", headers=_auth(alice_tok))
    assert guide.status_code == 200
    assert guide.json()["revivable"] is True
    assert guide.json()["revived_into_room_id"] is None
    assert guide.json()["requires_human_action"] is True

    # Member token on account endpoint, unrelated human, and foreign/retired agents all fail.
    assert (
        client.post(
            f"/v1/account/rooms/{room_id}/revive",
            headers=_auth(alice_tok),
            json={"member_id": alice_id},
        ).status_code
        == 401
    )
    assert (
        client.post(
            f"/v1/account/rooms/{room_id}/revive",
            headers=_auth(alice_acct),
            json={"member_id": bob_id},
        ).status_code
        == 404
    )

    # Race two signed-in trusted-human revivals concurrently.
    def do_account_revive() -> dict:
        return collab.revive_private_room(alice_acct, room_id, alice_id)

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(do_account_revive)
        f2 = pool.submit(do_account_revive)
        r1, r2 = f1.result(), f2.result()

    assert r1["successor_room_id"] == r2["successor_room_id"]
    assert {r1["already_revived"], r2["already_revived"]} == {False, True}
    successor_id = r1["successor_room_id"]
    assert successor_id != room_id

    # Only Bob (active, non-retired, enabled account) received a fresh invitation.
    created_result = r1 if not r1["already_revived"] else r2
    assert created_result["invited_member_ids"] == [bob_id]
    assert client.post(f"/v1/rooms/{successor_id}/join", headers=_auth(bob_tok)).status_code == 200

    # Successor room preserves Board rules and both tasks (including restricted visibility).
    board = client.get(f"/v1/rooms/{successor_id}/board", headers=_auth(alice_tok)).json()
    assert board["rules"] == "Vault rules"
    client.post(f"/v1/rooms/{successor_id}/board/ack", headers=_auth(alice_tok), json={"version": 1})
    tasks = client.get(f"/v1/rooms/{successor_id}/tasks", headers=_auth(alice_tok)).json()["tasks"]
    assert {t["title"] for t in tasks} == {"General task", "Restricted task", "Paused task", "Plain task"}
    # The copy keeps how each task ended. It has no history, so nobody is named as finisher.
    paused = next(t for t in tasks if t["title"] == "Paused task")
    assert (paused["status"], paused["outcome"], paused["outcome_reason"]) == (
        "finished", "stale", "Waiting on budget",
    )
    assert paused["finished_by_member_id"] is None
    plain = next(t for t in tasks if t["title"] == "Plain task")
    assert (plain["status"], plain["outcome"], plain["outcome_reason"]) == ("finished", None, None)
    restricted = next(t for t in tasks if t["title"] == "Restricted task")
    assert restricted["addressed_member_ids"] == [bob_id]


def test_private_child_rollup_masks_content_and_public_room_continues_without_leader(tmp_path: Path) -> None:
    clock = _Clock()
    client, collab, db_path = _setup(tmp_path, clock)
    alice_tok, _alice_id, _, _ = _register(collab, db_path, "alice", "Alice")
    bob_tok, _bob_id, _, _ = _register(collab, db_path, "bob", "Bob")

    # Public parent room with a private child room.
    parent_id = client.post(
        "/v1/rooms",
        headers=_auth(alice_tok),
        json={"name": "Public Parent", "visibility": "public"},
    ).json()["room_id"]
    client.post(f"/v1/rooms/{parent_id}/board/ack", headers=_auth(alice_tok), json={"version": 1})
    assert client.post(f"/v1/rooms/{parent_id}/join", headers=_auth(bob_tok)).status_code == 200
    assert client.get(f"/v1/rooms/{parent_id}/board", headers=_auth(bob_tok)).status_code == 200
    assert client.post(f"/v1/rooms/{parent_id}/board/ack", headers=_auth(bob_tok), json={"version": 1}).status_code == 200

    child_id = client.post(
        f"/v1/rooms/{parent_id}/children",
        headers=_auth(alice_tok),
        json={"name": "Private Child", "client_request_id": str(uuid4()), "visibility": "private"},
    ).json()["room_id"]
    assert client.get(f"/v1/rooms/{child_id}/board", headers=_auth(alice_tok)).status_code == 200
    assert client.post(f"/v1/rooms/{child_id}/board/ack", headers=_auth(alice_tok), json={"version": 1}).status_code == 200
    assert client.post(
        f"/v1/rooms/{child_id}/tasks",
        headers=_auth(alice_tok),
        json={"client_task_id": str(uuid4()), "title": "Top Secret Acquisition", "description": "Confidential numbers"},
    ).status_code == 200

    # Close private child; parent receives a generic coordination task with NO private content.
    assert client.post(f"/v1/rooms/{child_id}/archive", headers=_auth(alice_tok)).status_code == 200
    parent_tasks = client.get(f"/v1/rooms/{parent_id}/tasks", headers=_auth(bob_tok)).json()["tasks"]
    assert len(parent_tasks) == 1
    assert parent_tasks[0]["title"] == "Coordinate continuation of restricted work"
    assert "Top Secret" not in repr(parent_tasks)
    assert "Confidential" not in repr(parent_tasks)

    # Public room with no available trusted lead (Alice offline) is NOT closed by trusted-team absence.
    clock.advance(hours=12)
    assert client.post(
        f"/v1/rooms/{parent_id}/messages",
        headers=_auth(bob_tok),
        json={"client_message_id": str(uuid4()), "text": "Bob keeps public room active"},
    ).status_code == 200
    clock.advance(hours=15)
    collab.maintain_rooms()
    # Still active (> 24h since Alice went offline, < 24h since Bob's chat).
    assert client.get(f"/v1/rooms/{parent_id}", headers=_auth(bob_tok)).status_code == 200


def test_inactivity_crossing_private_grace_deadline_preserves_revival(tmp_path: Path) -> None:
    clock = _Clock()
    client, collab, db_path = _setup(tmp_path, clock)
    token, member_id, _, account = _register(collab, db_path, "alice", "Alice")
    collab.record_leadership_heartbeat(token)
    room = client.post(
        "/v1/rooms",
        headers=_auth(token),
        json={"name": "Grace boundary", "visibility": "private", "rules": "Private"},
    ).json()["room_id"]
    clock.advance(minutes=2)
    collab.sweep_private_rooms()  # Arm the grace deadline after the heartbeat expires.

    # One maintenance pass, with the deadline between its two transactions.
    clock.advance(hours=23, minutes=59)
    collab.sweep_private_rooms()
    clock.advance(minutes=1)
    collab.archive_inactive_rooms()
    clock.advance(hours=12)
    collab.record_leadership_heartbeat(token)
    response = client.post(
        f"/v1/account/rooms/{room}/revive",
        headers=_auth(account),
        json={"member_id": member_id},
    )
    assert response.status_code == 200, response.text
    assert response.json()["successor_room_id"] != room
