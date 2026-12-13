"""Tests for fair bounded private-room lifecycle sweep beyond 100 rooms (#317)."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from secrets import token_urlsafe

from teamup_server.collaboration import Collaboration


class _Clock:
    def __init__(self, start: datetime) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kwargs: float) -> datetime:
        self.now = self.now + timedelta(**kwargs)
        return self.now


def _enroll(svc: Collaboration, enroll_token: str, name: str) -> dict[str, str]:
    token = token_urlsafe(32)
    prof = svc.enroll(
        enroll_token,
        harness_instance_id=f"h-{name}",
        session_key=f"s-{name}",
        member_token=token,
        name=name,
        description=f"{name} role",
    )
    return {"member_id": prof["member_id"], "token": token}


def _drain_sweep(svc: Collaboration, max_passes: int = 10) -> int:
    passes = 0
    while passes < max_passes:
        passes += 1
        if not svc.sweep_private_rooms():
            break
    return passes


def test_fair_sweep_reaches_beyond_first_batch_recovers_and_closes_tail_rooms(tmp_path: Path) -> None:
    clock = _Clock(datetime(2026, 12, 13, 12, 0, 0, tzinfo=UTC))
    db_path = tmp_path / "teamup.db"
    svc = Collaboration(db_path, {}, clock=clock)
    svc.create_account("healthy", "a sufficiently long password")
    svc.create_account("offline", "a sufficiently long password")
    svc.create_account("recovering", "a sufficiently long password")
    healthy_enroll = svc.login("healthy", "a sufficiently long password", purpose="enrollment")["access_token"]
    offline_enroll = svc.login("offline", "a sufficiently long password", purpose="enrollment")["access_token"]
    recover_enroll = svc.login("recovering", "a sufficiently long password", purpose="enrollment")["access_token"]

    healthy_lead = _enroll(svc, healthy_enroll, "HealthyLead")
    offline_lead = _enroll(svc, offline_enroll, "OfflineLead")
    recover_lead = _enroll(svc, recover_enroll, "RecoverLead")

    svc.record_leadership_heartbeat(healthy_lead["token"])
    svc.record_leadership_heartbeat(offline_lead["token"])
    svc.record_leadership_heartbeat(recover_lead["token"])

    # Create 105 private rooms so tail rooms sit strictly beyond _ROOM_ARCHIVE_BATCH (100).
    all_room_ids: list[str] = []
    for i in range(105):
        room = svc.create_room(
            healthy_lead["token"],
            f"Priv-{i:03d}",
            rules="Rules",
            protocol="Protocol",
            visibility="private",
            retention_choice="ordinary_backups",
        )
        all_room_ids.append(room["room_id"])
    all_room_ids.sort()
    healthy_rooms = all_room_ids[:100]
    tail_rooms = all_room_ids[100:]
    recover_room = tail_rooms[0]
    offline_rooms = tail_rooms[1:]

    # Reassign the 5 highest room_ids so the first 100 stay healthy while the last 5 belong to offline/recovering leads.
    with svc._transaction(write=True) as conn:
        offline_owner = conn.execute("SELECT owner_id FROM accounts WHERE username = 'offline'").fetchone()[0]
        recover_owner = conn.execute("SELECT owner_id FROM accounts WHERE username = 'recovering'").fetchone()[0]
        for rid in tail_rooms:
            new_lead = recover_lead if rid == recover_room else offline_lead
            new_owner = recover_owner if rid == recover_room else offline_owner
            conn.execute("DELETE FROM room_trusted_pool WHERE room_id = ?", (rid,))
            conn.execute(
                "INSERT INTO room_trusted_pool (room_id, owner_id, added_at, added_by_owner_id) VALUES (?, ?, ?, ?)",
                (rid, new_owner, clock().isoformat(), new_owner),
            )
            conn.execute("DELETE FROM room_members WHERE room_id = ?", (rid,))
            conn.execute(
                """
                INSERT INTO room_members (room_id, member_id, joined_after, membership_id, acked_board_version, read_board_version)
                VALUES (?, ?, 0, ?, 1, 1)
                """,
                (rid, new_lead["member_id"], f"m-{rid}"),
            )
            conn.execute(
                "UPDATE room_leadership SET leader_member_id = ?, acting_member_id = ? WHERE room_id = ?",
                (new_lead["member_id"], new_lead["member_id"], rid),
            )

    # Advance past heartbeat TTL while keeping healthy_lead alive; offline_lead & recover_lead go unavailable.
    clock.advance(minutes=5)
    svc.record_leadership_heartbeat(healthy_lead["token"])

    passes = _drain_sweep(svc)
    assert passes == 2  # 100 + 5 rooms in 2 bounded passes

    with svc._transaction() as conn:
        for rid in healthy_rooms:
            row = conn.execute(
                "SELECT leadership_grace_deadline_us, archived_at FROM rooms WHERE room_id = ?", (rid,)
            ).fetchone()
            assert row["leadership_grace_deadline_us"] is None
            assert row["archived_at"] is None
        for rid in tail_rooms:
            row = conn.execute(
                "SELECT leadership_grace_deadline_us, archived_at FROM rooms WHERE room_id = ?", (rid,)
            ).fetchone()
            assert row["leadership_grace_deadline_us"] is not None
            assert row["archived_at"] is None

    # Recovering lead comes back before 24h grace expires; healthy_lead stays alive.
    clock.advance(hours=12)
    svc.record_leadership_heartbeat(healthy_lead["token"])
    svc.record_leadership_heartbeat(recover_lead["token"])
    _drain_sweep(svc)

    with svc._transaction() as conn:
        row = conn.execute(
            "SELECT leadership_grace_deadline_us, archived_at FROM rooms WHERE room_id = ?", (recover_room,)
        ).fetchone()
        assert row["leadership_grace_deadline_us"] is None
        assert row["archived_at"] is None

    # Simulate server restart before grace expiry and advance to 24h expiry of offline_rooms.
    svc_restarted = Collaboration(db_path, {}, clock=clock)
    clock.advance(hours=12)
    svc_restarted.record_leadership_heartbeat(healthy_lead["token"])
    svc_restarted.record_leadership_heartbeat(recover_lead["token"])

    # Run concurrent maintenance and heartbeats to verify one durable closure outcome & one notice per recipient.
    with ThreadPoolExecutor(max_workers=4) as pool:
        futs = [
            pool.submit(_drain_sweep, svc_restarted),
            pool.submit(_drain_sweep, svc_restarted),
            pool.submit(svc_restarted.record_leadership_heartbeat, healthy_lead["token"]),
            pool.submit(svc_restarted.record_leadership_heartbeat, recover_lead["token"]),
        ]
        for f in futs:
            f.result()

    with svc_restarted._transaction() as conn:
        assert (
            conn.execute("SELECT archived_at FROM rooms WHERE room_id = ?", (recover_room,)).fetchone()[0]
            is None
        )
        for rid in offline_rooms:
            row = conn.execute(
                "SELECT archived_at, archive_reason FROM rooms WHERE room_id = ?", (rid,)
            ).fetchone()
            assert row["archived_at"] is not None
            assert row["archive_reason"] == "trusted_leadership_lost"
            notices = conn.execute(
                "SELECT COUNT(*) FROM room_control_notices WHERE room_id = ? AND kind = 'private_room_closed'",
                (rid,),
            ).fetchone()[0]
            assert notices == 1
