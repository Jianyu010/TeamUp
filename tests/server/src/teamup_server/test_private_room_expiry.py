"""Tests for private-room 24-hour production expiry and FK-safe purge (#315)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from secrets import token_urlsafe
from types import SimpleNamespace

import pytest
from teamup_server.collaboration import Collaboration, CollaborationError


class _Clock:
    def __init__(self, start: datetime) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kwargs: float) -> datetime:
        self.now = self.now + timedelta(**kwargs)
        return self.now


def _setup_service(tmp_path: Path):
    clock = _Clock(datetime(2026, 12, 13, 12, 0, 0, tzinfo=UTC))
    svc = Collaboration(tmp_path / "teamup.db", {}, clock=clock)
    svc.create_account("alice", "a sufficiently long password")
    svc.create_account("bob", "a sufficiently long password")
    with svc._transaction() as conn:
        alice = {"owner_id": conn.execute("SELECT owner_id FROM accounts WHERE username = 'alice'").fetchone()[0]}
        bob = {"owner_id": conn.execute("SELECT owner_id FROM accounts WHERE username = 'bob'").fetchone()[0]}
    alice_enroll = svc.login("alice", "a sufficiently long password", purpose="enrollment")["access_token"]
    bob_enroll = svc.login("bob", "a sufficiently long password", purpose="enrollment")["access_token"]
    alice_console = svc.login("alice", "a sufficiently long password", purpose="console")["access_token"]
    lead_token = token_urlsafe(32)
    peer_token = token_urlsafe(32)
    lead_prof = svc.enroll(
        alice_enroll,
        harness_instance_id="h-lead",
        session_key="s-lead",
        member_token=lead_token,
        name="Lead",
        description="Lead role",
    )
    peer_prof = svc.enroll(
        bob_enroll,
        harness_instance_id="h-peer",
        session_key="s-peer",
        member_token=peer_token,
        name="Peer",
        description="Peer role",
    )
    lead = {"member_id": lead_prof["member_id"], "token": lead_token}
    peer = {"member_id": peer_prof["member_id"], "token": peer_token}
    with svc._transaction(write=True) as conn:
        conn.execute(
            "INSERT OR IGNORE INTO operator_grants (owner_id, scope, room_id) VALUES (?, 'console_read', NULL)",
            (alice["owner_id"],),
        )
        conn.execute(
            "INSERT OR IGNORE INTO operator_maintenance_grants (owner_id, scope) VALUES (?, 'maintenance_read')",
            (alice["owner_id"],),
        )
    return SimpleNamespace(
        svc=svc,
        clock=clock,
        alice=alice,
        bob=bob,
        alice_console=alice_console,
        lead=lead,
        peer=peer,
    )


def _create_private_room_with_directed_assignment(env: SimpleNamespace, name: str = "Secret Room") -> dict:
    svc = env.svc
    created = svc.create_room(
        env.lead["token"],
        name,
        rules="Keep secrets",
        protocol="Report status",
        visibility="private",
        retention_choice="ordinary_backups",
    )
    room_id = created["room_id"]
    svc.read_board(env.lead["token"], room_id)
    svc.confirm_board(env.lead["token"], room_id, 1)
    svc.invite_to_room(
        env.lead["token"], room_id, env.peer["member_id"], f"inv-{name}"
    )
    svc.join_room(env.peer["token"], room_id)
    svc.read_board(env.peer["token"], room_id)
    svc.confirm_board(env.peer["token"], room_id, 1)
    msg = svc.send_message(env.lead["token"], room_id, f"msg-{name}", "Confidential update")
    task = svc.create_task(
        env.lead["token"],
        room_id,
        f"task-{name}",
        "Investigate leak",
        "Check production expiry",
        [env.peer["member_id"]],
        assignment={"closing_criteria": "Purge passes cleanly", "eta": "2026-12-14T00:00:00Z"},
    )
    svc.join_task(env.peer["token"], room_id, task["task_id"])
    return {"room_id": room_id, "message_id": msg["message_id"], "task_id": task["task_id"]}


def test_schema_room_dependencies_are_covered_by_purge(tmp_path: Path) -> None:
    """Every table with an FK to rooms, tasks, or messages is purged or explicitly retained."""
    svc = Collaboration(tmp_path / "teamup.db", {})
    purged_tables = {
        "inbox_events",
        "room_message_additional_mentions",
        "room_system_lines",
        "liveness_alert_marks",
        "liveness_alerts",
        "liveness_memberships",
        "messages",
        "message_chat_marks",  # goes with its message
        "task_origins",
        "task_assignments",
        "task_outcomes",
        "task_reminders",
        "task_retries",
        "task_events",
        "task_participants",
        "task_addressees",
        "tasks",
        "room_invitations",
        "room_invitation_requests",
        "room_shares",
        "room_share_fences",
        "room_share_owner_fences",
        "room_pool_proposals",
        "room_trusted_pool",
        "room_visible_to",
        "room_visible_to_fences",
        "room_visible_to_decisions",
        "room_leadership",
        "room_activity",
        "room_log",
        "room_departures",
        "retired_room_access",
        "room_changes",
        "room_change_heads",
        "room_membership_revisions",
        "operator_grants",
        "room_members",
    }
    explicitly_retained = {
        "rooms",  # scrubbed minimal expiry tombstone (purged_at)
        "room_control_notices",  # keeps only kind='private_room_closed'
        "private_room_archives",  # independent opt-in indefinite archive policy
        "private_retention_approvals",  # creator retention approval metadata
        "transcript_access_audit",  # operator audit log
        "child_rooms",  # structural linkage without content
    }
    with svc._transaction() as conn:
        tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        unhandled: list[str] = []
        for table in tables:
            fks = conn.execute(f"PRAGMA foreign_key_list({table})").fetchall()
            if (
                any(fk[2] in ("rooms", "tasks", "messages") for fk in fks)
                and table not in purged_tables
                and table not in explicitly_retained
            ):
                unhandled.append(table)
    assert unhandled == [], f"Tables referencing rooms/tasks/messages missing from purge: {unhandled}"


def test_directed_assignment_room_purges_cleanly_at_deadline(tmp_path: Path) -> None:
    env = _setup_service(tmp_path)
    info = _create_private_room_with_directed_assignment(env)
    room_id = info["room_id"]
    with env.svc._transaction(write=True) as conn:
        conn.execute(
            "INSERT INTO operator_grants (owner_id, scope, room_id) VALUES (?, 'transcript_read', ?)",
            (env.alice["owner_id"], room_id),
        )

    env.svc.archive_room(env.lead["token"], room_id)
    env.clock.advance(hours=24)

    env.svc.sweep_private_rooms()

    with env.svc._transaction() as conn:
        room = conn.execute(
            "SELECT name, rules, protocol, archive_roster, frozen_trusted_pool, purged_at FROM rooms WHERE room_id = ?",
            (room_id,),
        ).fetchone()
        assert room["purged_at"] is not None
        assert room["name"] == ""
        assert room["rules"] == ""
        assert room["protocol"] == ""
        assert room["archive_roster"] is None
        assert room["frozen_trusted_pool"] is None
        assert conn.execute("SELECT COUNT(*) FROM tasks WHERE room_id = ?", (room_id,)).fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM task_assignments WHERE task_id = ?", (info["task_id"],)).fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM messages WHERE room_id = ?", (room_id,)).fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM room_members WHERE room_id = ?", (room_id,)).fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM operator_grants WHERE room_id = ?", (room_id,)).fetchone()[0] == 0
        notices = conn.execute(
            "SELECT member_id, kind FROM room_control_notices WHERE room_id = ?",
            (room_id,),
        ).fetchall()
        assert len(notices) == 2
        assert all(n["kind"] == "private_room_closed" for n in notices)


def test_production_expiry_enforced_at_equality_with_cleanup_held(tmp_path: Path) -> None:
    env = _setup_service(tmp_path)
    info = _create_private_room_with_directed_assignment(env)
    room_id = info["room_id"]
    with env.svc._transaction(write=True) as conn:
        conn.execute(
            "INSERT INTO operator_grants (owner_id, scope, room_id) VALUES (?, 'transcript_read', ?)",
            (env.alice["owner_id"], room_id),
        )
    # Record a room command receipt while active so we can verify retry denial at expiry.
    caps = env.svc.sync_capabilities(env.lead["token"])
    rooms = env.svc.list_rooms(env.lead["token"], include_membership=True)
    membership_id = next(r["membership_id"] for r in rooms if r["room_id"] == room_id)
    cmd_args = (
        env.lead["token"],
        "op-private-msg-1",
        env.lead["member_id"],
        caps["server_generation"],
        "send_message",
        room_id,
        {
            "text": "Commanded message",
            "client_message_id": "cmd-msg-1",
            "membership_id": membership_id,
            "expected_board_version": 1,
        },
    )
    receipt = env.svc.submit_room_command(*cmd_args)
    assert receipt["operation_id"] == "op-private-msg-1"

    env.svc.archive_room(env.lead["token"], room_id)

    # Just before the 24-hour deadline: reads still succeed.
    env.clock.advance(hours=23, minutes=59, seconds=59)
    assert any(r["room_id"] == room_id for r in env.svc.list_console_rooms(env.alice_console)["rooms"])
    assert env.svc.console_room_detail(env.alice_console, room_id)["room"]["room_id"] == room_id
    assert env.svc.console_room_load(env.alice_console, room_id)["room"]["room_id"] == room_id
    assert len(env.svc.console_transcript(env.alice_console, room_id, None, 20)["messages"]) >= 1
    assert len(env.svc.search(env.lead["token"], room_id, "Confidential", 0, 10)["matches"]) == 1

    # At exact 24-hour deadline with sweep_private_rooms() NOT called: all reads and retries are denied.
    env.clock.advance(seconds=1)
    assert all(r["room_id"] != room_id for r in env.svc.list_console_rooms(env.alice_console)["rooms"])
    for call in (
        lambda: env.svc.console_room_detail(env.alice_console, room_id),
        lambda: env.svc.console_transcript(env.alice_console, room_id, None, 20),
        lambda: env.svc.console_timeline(env.alice_console, room_id, 0, 20),
        lambda: env.svc.console_room_log(env.alice_console, room_id, 0, 20),
        lambda: env.svc.console_room_load(env.alice_console, room_id),
        lambda: env.svc.history(env.lead["token"], room_id, 0, None, 20),
        lambda: env.svc.search(env.lead["token"], room_id, "Confidential", 0, 10),
        lambda: env.svc.list_tasks(env.lead["token"], room_id, "open", 0, 20),
        lambda: env.svc.submit_room_command(*cmd_args),
    ):
        with pytest.raises(CollaborationError) as exc_info:
            call()
        assert exc_info.value.code == "not_found"


def test_multi_room_expiry_idempotent_and_isolated_on_failure(tmp_path: Path) -> None:
    env = _setup_service(tmp_path)
    r1 = _create_private_room_with_directed_assignment(env, "Room 1")["room_id"]
    r2 = _create_private_room_with_directed_assignment(env, "Room 2")["room_id"]
    r3 = _create_private_room_with_directed_assignment(env, "Room 3")["room_id"]
    for rid in (r1, r2, r3):
        env.svc.archive_room(env.lead["token"], rid)
    env.clock.advance(hours=24)

    # Inject a trigger failure on r2 only; r1 and r3 must still purge cleanly.
    with env.svc._transaction(write=True) as conn:
        conn.execute(
            f"""
            CREATE TRIGGER fail_r2_purge BEFORE DELETE ON messages
            WHEN OLD.room_id = '{r2}'
            BEGIN
                SELECT RAISE(ABORT, 'simulated purge failure');
            END
            """
        )

    env.svc.sweep_private_rooms()
    with env.svc._transaction() as conn:
        states = {
            row["room_id"]: row["purged_at"]
            for row in conn.execute(
                "SELECT room_id, purged_at FROM rooms WHERE room_id IN (?, ?, ?)", (r1, r2, r3)
            ).fetchall()
        }
        assert states[r1] is not None
        assert states[r2] is None
        assert states[r3] is not None
        conn.execute("DROP TRIGGER fail_r2_purge")

    # Repeat sweep after transient failure clears: r2 purges and r1/r3 stay idempotent.
    env.svc.sweep_private_rooms()
    env.svc.sweep_private_rooms()
    with env.svc._transaction() as conn:
        states = {
            row["room_id"]: row["purged_at"]
            for row in conn.execute(
                "SELECT room_id, purged_at FROM rooms WHERE room_id IN (?, ?, ?)", (r1, r2, r3)
            ).fetchall()
        }
        assert all(v is not None for v in states.values())
