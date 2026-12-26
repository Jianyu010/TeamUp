"""An expired private room is purged in bounded, resumable batches (#824).

The world of every test is one database with a closed private room, its linked room, and
unrelated rooms. Every test runs twice: the closed family is ordinary, or hidden
(room-visibility.md). ``_Service`` stops after each write transaction, so a test can look at
the database, write to it, or "crash" at every batch boundary.
"""

from __future__ import annotations

import json
import logging
import re
import shutil
import sqlite3
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from pathlib import Path
from threading import Thread
from types import SimpleNamespace

import pytest
from teamup_core import collaboration as core
from teamup_core.collaboration import Collaboration, CollaborationError
from teamup_core.reconciliation_ledger import (
    ReconciliationLedger,
    ReconciliationLedgerError,
)
from test_private_room_races import _create_private_room, _setup_account_and_member

_START = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
_INDEXES = {name for name, _, _ in core._DELETE_INDEXES}


class _Clock:
    now = _START

    def __call__(self) -> datetime:
        return self.now


class _Service(Collaboration):
    """Records the cost of each write transaction and calls ``after_write`` behind it."""

    def __init__(self, path: Path, clock: _Clock, **options) -> None:
        self.after_write = None
        self.steps = 0
        self.writes: list[tuple[int, int]] = []
        self.page_limit = 0
        super().__init__(path, {}, clock=clock, **options)

    def _count_steps(self) -> int:
        self.steps += 1
        return 0

    def _configure(self, connection: sqlite3.Connection) -> None:
        super()._configure(connection)
        connection.set_progress_handler(self._count_steps, 1000)
        if self.page_limit:
            connection.execute(f"PRAGMA max_page_count = {self.page_limit}")

    @contextmanager
    def _transaction(self, *, write: bool = False):
        with super()._transaction(write=write) as connection:
            changes, steps = connection.total_changes, self.steps
            yield connection
            cost = connection.total_changes - changes, self.steps - steps
        if write:
            self.writes.append(cost)
            if self.after_write is not None:
                hook, self.after_write = self.after_write, None
                try:
                    hook()
                finally:
                    self.after_write = hook


class _Crash(BaseException):
    """Ends a sweep between two transactions, as a killed process would."""


def _query(path: Path, sql: str, *values: object) -> list[tuple]:
    with closing(sqlite3.connect(path)) as connection:
        return connection.execute(sql, values).fetchall()


def _purged(path: Path, room_id: str) -> bool:
    return _query(path, "SELECT purged_at FROM rooms WHERE room_id = ?", room_id)[0][0] is not None


@pytest.fixture(autouse=True)
def timer(monkeypatch) -> SimpleNamespace:
    """The core's stopwatch, which moves only when a test moves it."""
    timer = SimpleNamespace(now=1_000.0)
    monkeypatch.setattr(core, "monotonic", lambda: timer.now)
    monkeypatch.setattr(core, "sleep", lambda seconds: None)
    return timer


@pytest.fixture(scope="module")
def built(tmp_path_factory) -> SimpleNamespace:
    path = tmp_path_factory.mktemp("purge") / "teamup.db"
    clock = _Clock()
    svc = _Service(path, clock)
    _, account, lead_id, lead = _setup_account_and_member(svc, "alice", "Alice")
    _, _, peer_id, peer = _setup_account_and_member(svc, "bob", "Bob")
    _, _, extra_id, extra = _setup_account_and_member(svc, "carol", "Carol")
    room = _create_private_room(svc, lead, "Secret")
    child = svc.create_linked_room(lead, room, "Secret child", "", "", "since_joining", "child")["room_id"]
    svc.read_board(lead, child)
    svc.confirm_board(lead, child, 1)
    live = svc.create_room(lead, "Live", "", "")["room_id"]
    svc.read_board(lead, live)
    svc.confirm_board(lead, live, 1)
    share = svc.create_room_share(lead, room, "00000000-0000-4000-8000-000000000001")
    for member, token in ((peer_id, peer), (extra_id, extra)):
        svc.invite_to_room(lead, room, member, f"invite-{member}")
        svc.join_room(token, room)
        svc.read_board(token, room)
        svc.confirm_board(token, room, 1)
    for target in (room, child, live):
        for number in range(6):
            svc.send_message(
                lead, target, f"{target}-{number}", f"needle {number}",
                **({"mention_member_ids": [peer_id, extra_id]} if target == room else {}),
            )
        for number in range(3):
            task = svc.create_task(
                lead, target, f"{target}-task-{number}", f"Task {number}", "Work",
                [peer_id] if target == room else [],
            )
            if target == room:
                svc.join_task(peer, room, task["task_id"])
    membership = next(
        row["membership_id"] for row in svc.list_rooms(peer, include_membership=True)
        if row["room_id"] == room
    )
    with svc._transaction(write=True) as connection:
        tasks = [row[0] for row in connection.execute("SELECT task_id FROM tasks ORDER BY room_id, task_number")]
        connection.execute("INSERT INTO task_origins VALUES (?, ?)", (tasks[0], tasks[-1]))
    # A closure for lost leadership is the kind that a trusted human could revive.
    with svc._transaction(write=True) as connection:
        svc._archive_room(connection, room, svc._now(), "trusted_leadership_lost")
    svc.retire_self(extra)  # Keeps a retired member's access to both closed rooms.
    svc.grant_console_read("alice")
    svc.set_maintenance_grant("alice", "maintenance_read", True)
    svc.grant_transcript_read("alice", room)
    console = svc.login("alice", "Pass!alice-long-123", purpose="console")["access_token"]
    assert {row["room_id"] for row in svc.list_archived_rooms(lead, None, 10)["rooms"]} == {room, child}
    svc.close()
    return SimpleNamespace(
        path=path, account=account, console=console, lead=lead, lead_id=lead_id, peer=peer,
        peer_id=peer_id, extra_id=extra_id, room=room, child=child, live=live, share=share["share_token"],
        membership=membership, closed=clock.now,
    )


def _owner(connection: sqlite3.Connection, member_id: str) -> str:
    return connection.execute("SELECT owner_id FROM members WHERE member_id = ?", (member_id,)).fetchone()[0]


def _hide(world: SimpleNamespace, notices: int = 40, decisions: int = 40) -> None:
    """Make the closed family a hidden one, with much that its purge has to remove.

    alice and bobby were listed when it closed and still are. carol was listed then and
    is not now, so the notices held for her many agents are withheld.
    """
    with closing(sqlite3.connect(world.path)) as connection, connection:
        alice, bob, carol = (
            _owner(connection, member) for member in (world.lead_id, world.peer_id, world.extra_id)
        )
        connection.execute(
            "UPDATE rooms SET visible_to_enabled = 1, frozen_visible_to = ? WHERE room_id IN (?, ?)",
            (json.dumps([alice, bob, carol]), world.room, world.child),
        )
        connection.executemany(
            "INSERT INTO room_visible_to (room_id, owner_id, granted_at, source) VALUES (?, ?, '', 'grant')",
            [(world.room, alice), (world.room, bob)],
        )
        connection.executemany(
            "INSERT INTO room_visible_to_fences VALUES (?, ?, 1)", [(world.room, carol), (world.child, bob)]
        )
        connection.executemany(
            "INSERT INTO room_visible_to_decisions VALUES (?, ?, 'visible_to_revoked', ?)",
            [(f"{room}-{number}", room, number) for room in (world.room, world.child) for number in range(decisions)],
        )
        connection.executemany(
            "INSERT INTO members (member_id, owner_id, harness_instance_id, session_key, role_description, token_digest) "
            "VALUES (?, ?, 'h', ?, 'Carol', ?)",
            [(f"carol-{number}", carol, f"s{number}", f"d{number}".encode()) for number in range(notices)],
        )
        connection.executemany(
            "INSERT INTO room_control_notices (notice_id, member_id, room_id, kind, text) "
            "VALUES (?, ?, ?, 'private_room_closed', '')",
            [(first + number, f"carol-{number}", room)
             for first, room in ((3_000_000, world.room), (3_100_000, world.child)) for number in range(notices)],
        )


@pytest.fixture(params=["ordinary", "hidden"])
def world(request, built, tmp_path) -> SimpleNamespace:
    path = tmp_path / "teamup.db"
    shutil.copyfile(built.path, path)
    clock = _Clock()
    clock.now = built.closed + timedelta(hours=24, seconds=1)
    with closing(sqlite3.connect(path)) as connection, connection:  # Keep the live room open.
        connection.execute(
            "UPDATE rooms SET last_chat_at = ? WHERE room_id = ?",
            (int(clock.now.timestamp() * 1_000_000), built.live),
        )
        # A linked room closes in the same transition, but a moment after its parent.
        connection.execute(
            "UPDATE rooms SET production_expires_us = production_expires_us + 1 WHERE room_id = ?",
            (built.child,),
        )
    world = SimpleNamespace(**{**vars(built), "path": path, "clock": clock, "hidden": request.param == "hidden"})
    if world.hidden:
        _hide(world)
    return world


def _add_unrelated_rows(world: SimpleNamespace, count: int) -> None:
    """Fill the tables whose foreign keys point at messages and tasks.

    Foreign keys are off here, so the rows need no messages of their own.
    """
    with closing(sqlite3.connect(world.path)) as connection, connection:
        task = connection.execute(
            "SELECT MIN(task_id) FROM tasks WHERE room_id = ?", (world.live,)
        ).fetchone()[0]
        numbers = [(number,) for number in range(1_000_000, 1_000_000 + count)]
        pairs = [(number, number) for number, in numbers]
        connection.executemany(
            "INSERT INTO inbox_events (event_id, member_id, message_id, kind, acknowledged) "
            f"VALUES (?, '{world.peer_id}', ?, 'message', 1)", pairs,
        )
        connection.executemany(
            "INSERT INTO room_activity (activity_id, room_id, kind, actor_member_id, message_id) "
            f"VALUES (?, '{world.live}', 'delivery', '{world.peer_id}', ?)", pairs,
        )
        connection.executemany(
            "INSERT INTO task_retries VALUES "
            f"('{world.peer_id}', 'progress', ?, '{task}', '')", numbers,
        )
        connection.executemany(
            "INSERT INTO room_visible_to_decisions VALUES (?, ?, 'visible_to_revoked', 1)",
            [(f"live-{number}", world.live) for number, in numbers],
        )
        connection.executemany(
            "INSERT INTO room_control_notices (notice_id, member_id, room_id, kind, text) "
            "VALUES (?, ?, ?, 'private_room_closed', '')",
            [(number, f"other-{number}", world.live) for number, in numbers],
        )


def _add_room_rows(world: SimpleNamespace, messages: int, deliveries: int) -> None:
    """Grow the closed room itself, with every delivery on three of its messages."""
    with closing(sqlite3.connect(world.path)) as connection, connection:
        connection.executemany(
            "INSERT INTO messages (message_id, room_id, sender_member_id, client_message_id, text, created_at) "
            f"VALUES (?, '{world.room}', '{world.lead_id}', ?, 'bulk', '2026-06-01T12:00:00Z')",
            [(10_000 + number, f"bulk-{number}") for number in range(messages)],
        )
        connection.executemany(
            "INSERT INTO inbox_events (event_id, member_id, message_id, kind, acknowledged) "
            "VALUES (?, ?, ?, 'message', 1)",
            [(200_000 + number, f"m{number}", 10_000 + number % 3) for number in range(deliveries)],
        )


def _drain(svc: Collaboration) -> int:
    for passes in range(1, 200):
        if not svc.sweep_private_rooms():
            return passes
    raise AssertionError("the purge never finishes")


def _dump(path: Path) -> dict[str, list]:
    """Every row of the database, without the random values that each start or write draws."""
    dump = {}
    with closing(sqlite3.connect(path)) as connection:
        for (table,) in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall():
            if table == "server_sync_metadata":
                continue
            columns = [row[1] for row in connection.execute(f"PRAGMA table_info({table})")]
            kept = ", ".join(column for column in columns if column != "group_key")
            dump[table] = sorted(connection.execute(f"SELECT {kept} FROM {table}").fetchall(), key=repr)
    return dump


def _assert_consistent(world: SimpleNamespace) -> None:
    """No dependent row without its owner, and no parent purged before its linked room."""
    assert _query(world.path, "PRAGMA foreign_key_check") == []
    oldest = _query(
        world.path, "SELECT MIN(message_id) FROM messages WHERE room_id = ?", world.room
    )[0][0]
    first = _query(world.path, "SELECT MIN(task_number) FROM tasks WHERE room_id = ?", world.room)[0][0]
    # The newest go first: what is left always starts at the beginning of the room.
    assert oldest in (None, world.first_message)
    assert first in (None, 1)
    if (oldest, first) != (None, None):
        # The records that decide who may read outlive everything there is to read.
        for table in ("operator_grants", "retired_room_access", "room_trusted_pool", "room_members"):
            assert _query(
                world.path, f"SELECT COUNT(*) FROM {table} WHERE room_id = ?", world.room
            ) != [(0,)], table
    if _purged(world.path, world.room):
        assert _purged(world.path, world.child)


def _leave(world: SimpleNamespace, svc: Collaboration) -> None:
    """Leave the closed room; an answer for an unknown room, with no write, is a refusal too.

    A purged hidden room is listed for nobody. Leaving it answers as for an ID that no
    room has (room-visibility.md#two-guarantees), which is not an error.
    """
    before = _dump(world.path) if world.hidden and _purged(world.path, world.room) else None
    answer = svc.leave_room(world.peer, world.room)
    if before is not None:
        assert answer == {"room_id": world.room} and svc.leave_room(world.peer, "unused") == {"room_id": "unused"}
        assert _dump(world.path) == before
        raise CollaborationError("not_found")


# What a former member's write to the expired room may answer. The contract names these by room
# state (room-archive.md#member-interface, room-visibility.md#two-guarantees) and none for a
# room that has expired.
_BY_STATE = ("not_found", "forbidden", "conflict", "room_archived")


def _assert_gone(world: SimpleNamespace, svc: Collaboration) -> None:
    """The expired room answers like an unknown one, and nothing can reopen or change it.

    A call takes the code its contract names for it (#835), where it names one.
    """
    for codes, calls in (
        # 404 `not_found` for a caller outside the room
        # (focused-rooms.md#invite-only-room-admission-290, room-archive.md#member-interface). For
        # a member of an expired room the contract only says that these are denied
        # (room-archive.md#private-room-closure-expiry-and-revival-291). The code answers
        # `not_found` to them too.
        (("not_found",), (
            lambda: svc.revive_private_room_guidance(world.lead, world.room),
            lambda: svc.read_board(world.lead, world.room),
            lambda: svc.history(world.lead, world.room, 0, 20),
            lambda: svc.search(world.lead, world.room, "needle", 0, 10),
            lambda: svc.list_tasks(world.lead, world.room, "open", 0, 20),
            lambda: svc.list_child_rooms(world.lead, world.room, None, 10),
            lambda: svc.sync_room(world.peer, world.room, world.peer_id, world.membership, None),
            # For an operator with `console_read` (control-console.md), and so does
            # `grant-transcript` for an expired private room (its table of subcommands).
            lambda: svc.console_room_detail(world.console, world.room),
            lambda: svc.console_transcript(world.console, world.room, None, 20),
            lambda: svc.grant_transcript_read("alice", world.room),
        )),
        # A redemption never tells whether the room or the share exists (room-visibility.md#admission).
        (("forbidden",), (
            lambda: svc.redeem_room_share(world.peer, world.room, world.share),
        )),
        (_BY_STATE, (
            lambda: svc.revive_private_room(world.account, world.room, world.lead_id),
            lambda: svc.send_message(world.lead, world.room, "late", "late"),
            lambda: svc.create_task(world.lead, world.room, "late", "Late", "Late", []),
            lambda: svc.join_room(world.peer, world.room),
            lambda: svc.create_room_share(world.lead, world.room, "00000000-0000-4000-8000-000000000002"),
            lambda: svc.invite_to_room(world.lead, world.room, world.peer_id, "late"),
            lambda: svc.remove_room_member(world.lead, world.room, world.peer_id, world.membership),
            # A member of a closed room gets `room_archived` and one who has not joined `not_found`
            # (room-archive.md#member-interface, room-visibility.md#two-guarantees). The contract
            # names none for a member of an expired room.
            lambda: _leave(world, svc),
            lambda: svc.archive_room(world.lead, world.room),
        )),
    ):
        for call in calls:
            with pytest.raises(CollaborationError) as refused:
                call()
            assert refused.value.code in codes, (refused.value.code, codes)
    assert svc.list_archived_rooms(world.lead, None, 10)["rooms"] == []
    assert world.room not in {row["room_id"] for row in svc.list_console_rooms(world.console)["rooms"]}


def test_a_batch_is_bounded_by_rows_and_ignores_unrelated_rows(world, monkeypatch) -> None:
    """The work of one transaction follows the batch size, not the room or the database."""
    _add_unrelated_rows(world, 20_000)
    _add_room_rows(world, messages=400, deliveries=900)
    if world.hidden:  # The same bounds hold for everything that only a hidden room has.
        with closing(sqlite3.connect(world.path)) as connection, connection:
            connection.executemany(
                "INSERT INTO room_visible_to_decisions VALUES (?, ?, 'visible_to_revoked', 1)",
                [(f"more-{number}", world.room) for number in range(900)],
            )
            connection.executemany(
                "INSERT INTO room_control_notices (notice_id, member_id, room_id, kind, text) "
                "VALUES (?, ?, ?, 'private_room_closed', '')",
                [(3_200_000 + number, f"carol-{number % 40}", world.room) for number in range(900)],
            )
    monkeypatch.setattr(core, "_PURGE_BATCH_ROWS", 100)
    svc = _Service(world.path, world.clock)
    svc.writes.clear()
    _drain(svc)
    assert _purged(world.path, world.room)
    # Each removed row can add and remove one sync change; the tombstone adds its few rows.
    assert max(changes for changes, _ in svc.writes) <= 3 * 100 + 60
    # One scan of 20,000 rows takes at least 60,000 steps; without the indexes every
    # deleted message needs two of them.
    assert max(steps for _, steps in svc.writes) <= 60
    assert len(svc.writes) >= (13 + 18 if world.hidden else 13)


def test_other_writers_and_readers_get_their_turn_between_batches(world, monkeypatch) -> None:
    monkeypatch.setattr(core, "_PURGE_BATCH_ROWS", 10)
    svc = _Service(world.path, world.clock)
    turns = []

    def other_member() -> None:
        sent = svc.send_message(world.lead, world.live, f"turn-{len(turns)}", "hello")
        read = svc.history(world.lead, world.live, 0, 200)["messages"]
        if not _purged(world.path, world.room) and sent["message_id"] in {m["message_id"] for m in read}:
            turns.append(sent)

    def between() -> None:
        worker = Thread(target=other_member)
        worker.start()
        worker.join(20)
        assert not worker.is_alive()

    svc.after_write = between
    _drain(svc)
    assert _purged(world.path, world.room)
    assert len(turns) >= 5


@pytest.mark.parametrize(("held", "pause"), [(0.0, 0.01), (0.2, 0.2), (3.0, 0.5)])
def test_the_purge_leaves_the_write_lock_free_after_each_batch(
    world, monkeypatch, timer, held, pause
) -> None:
    monkeypatch.setattr(core, "_PURGE_BATCH_ROWS", 10)
    svc = _Service(world.path, world.clock)
    pauses = []

    def rest(seconds: float) -> None:
        assert not svc._write_lock.locked()
        pauses.append(seconds)

    def hold() -> None:
        timer.now += held

    monkeypatch.setattr(core, "sleep", rest)
    svc.after_write = hold
    svc.writes.clear()
    svc.sweep_private_rooms()
    assert len(pauses) == len(svc.writes) - 1  # The lifecycle step is not a batch.
    assert pauses == pytest.approx([pause] * len(pauses))


def test_one_pass_is_bounded_by_batches_and_by_time(world, monkeypatch, timer) -> None:
    _add_room_rows(world, messages=150, deliveries=0)
    monkeypatch.setattr(core, "_PURGE_BATCH_ROWS", 1)
    svc = _Service(world.path, world.clock)
    svc.writes.clear()
    assert svc.sweep_private_rooms()
    assert len(svc.writes) == 1 + 100

    def rest(seconds: float) -> None:
        timer.now += 0.5

    monkeypatch.setattr(core, "sleep", rest)
    svc.writes.clear()
    assert svc.sweep_private_rooms()
    assert len(svc.writes) == 1 + 4  # Two seconds.


def test_the_last_transaction_is_bounded_in_a_room_with_many_members(world, monkeypatch) -> None:
    with closing(sqlite3.connect(world.path)) as connection, connection:
        connection.executemany(
            "INSERT INTO room_members (room_id, member_id, joined_after, membership_id) VALUES (?, ?, 0, ?)",
            [(world.room, f"m{number}", f"s{number}") for number in range(600)],
        )
        connection.executemany(
            "INSERT OR REPLACE INTO room_membership_revisions VALUES (?, ?, 1)",
            [(world.room, f"m{number}") for number in range(5_000)],
        )
    monkeypatch.setattr(core, "_PURGE_BATCH_ROWS", 100)
    svc = _Service(world.path, world.clock)
    left = []
    svc.after_write = lambda: left.append(
        _query(world.path, "SELECT COUNT(*) FROM room_members WHERE room_id = ?", world.room)[0][0]
    )
    svc.writes.clear()
    _drain(svc)
    assert _purged(world.path, world.room)
    assert max(before - after for before, after in pairwise(left)) <= 250 + 100
    # A member costs its row, two sync changes and a new revision.
    assert max(changes for changes, _ in svc.writes) <= 6 * (100 + 250)


# What a purge leaves of a room on purpose (room-archive.md#private-room-closure-expiry-and-revival-291):
# its tombstone, its closed-room notices, and for a linked room its row in child_rooms, which
# names the room, its parent and member IDs and holds a fingerprint of the request that created
# the room, but no room content.
_LEFT_ON_PURPOSE = {"rooms", "room_control_notices", "child_rooms"}


def _rows_of_rooms(path: Path, *room_ids: str) -> dict[str, int]:
    """How many rows each table with a ``room_id`` column holds for these rooms."""
    rows = {}
    with closing(sqlite3.connect(path)) as connection:
        for (table,) in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall():
            if "room_id" in [column[1] for column in connection.execute(f"PRAGMA table_info({table})")]:
                marks = ", ".join("?" for _ in room_ids)
                rows[table] = connection.execute(
                    f"SELECT COUNT(*) FROM {table} WHERE room_id IN ({marks})", room_ids
                ).fetchone()[0]
    return rows


def _assert_nothing_left(world: SimpleNamespace, *room_ids: str) -> None:
    left = {table: count for table, count in _rows_of_rooms(world.path, *room_ids).items() if count}
    assert left.keys() == _LEFT_ON_PURPOSE, left
    for room in room_ids:
        (tombstone,) = _query(
            world.path,
            "SELECT name, rules, protocol, archive_roster, frozen_trusted_pool, frozen_visible_to, "
            "leadership_grace_deadline_us, purged_at, production_expires_us FROM rooms WHERE room_id = ?",
            room,
        )
        assert tombstone[:7] == ("", "", "", None, None, None, None) and tombstone[7] is not None
    assert _query(
        world.path,
        f"SELECT DISTINCT kind FROM room_control_notices WHERE room_id IN ({', '.join('?' for _ in room_ids)})",
        *room_ids,
    ) == [("private_room_closed",)]


def test_a_purged_room_leaves_nothing_but_the_tombstone_and_the_closed_notices(world) -> None:
    """The last members and the last update of the room make the sync triggers write once more (#834)."""
    with closing(sqlite3.connect(world.path)) as connection, connection:
        connection.executemany(
            "INSERT INTO room_members (room_id, member_id, joined_after, membership_id) VALUES (?, ?, 0, ?)",
            [(world.room, f"m{number}", f"s{number}") for number in range(600)],
        )
    svc = _Service(world.path, world.clock)
    _drain(svc)
    assert _purged(world.path, world.room) and _purged(world.path, world.child)
    _assert_nothing_left(world, world.room, world.child)


def test_the_last_transaction_takes_the_last_members_only(world) -> None:
    """(#834) The rows the triggers write for the other members go in an earlier batch, within the budget."""
    with closing(sqlite3.connect(world.path)) as connection, connection:
        connection.executemany(
            "INSERT INTO room_members (room_id, member_id, joined_after, membership_id) VALUES (?, ?, 0, ?)",
            [(world.room, f"m{number}", f"s{number}") for number in range(348)],  # With two: 350.
        )
    svc = _Service(world.path, world.clock)
    left = []
    svc.after_write = lambda: left.append(_query(
        world.path, "SELECT COUNT(*) FROM room_members WHERE room_id = ?", world.room
    )[0][0])
    _drain(svc)
    assert [before - after for before, after in pairwise(left) if before != after] == [100, 250]


def test_a_large_trusted_pool_goes_in_batches_too(world, monkeypatch) -> None:
    """(#834) A large pool goes in batches like the members, and outlives everything a member could read."""
    with closing(sqlite3.connect(world.path)) as connection, connection:
        connection.executemany(
            "INSERT INTO room_trusted_pool (room_id, owner_id, added_at) VALUES (?, ?, '')",
            [(world.room, f"owner-{number}") for number in range(300)],
        )
    monkeypatch.setattr(core, "_PURGE_BATCH_ROWS", 100)
    svc = _Service(world.path, world.clock)
    left = []

    def between() -> None:
        readable = _query(
            world.path,
            "SELECT (SELECT COUNT(*) FROM messages WHERE room_id = ?) "
            "+ (SELECT COUNT(*) FROM tasks WHERE room_id = ?)",
            world.room, world.room,
        )[0][0]
        pool = _query(
            world.path, "SELECT COUNT(*) FROM room_trusted_pool WHERE room_id = ?", world.room
        )[0][0]
        assert not readable or pool
        left.append(pool)

    svc.after_write = between
    _drain(svc)
    assert _purged(world.path, world.room)
    gone = [before - after for before, after in pairwise(left) if before != after]
    assert max(gone) <= 100 and len(gone) >= 3


def _leave_what_an_earlier_server_left(world: SimpleNamespace, room: str, members: int) -> None:
    """End the purge of ``room`` as an earlier Server did (#834): sync tables first, members last.

    The triggers filled them again, so the room keeps a roster change and a revision for each
    member, a change of the room and one of its Board, and the head. All in one change group,
    as in a Server transaction.
    """
    with closing(sqlite3.connect(world.path)) as connection, connection:
        connection.execute("INSERT INTO room_change_transaction VALUES (1, 'earlier')")
        connection.executemany(
            "INSERT INTO room_members (room_id, member_id, joined_after, membership_id) VALUES (?, ?, 0, ?)",
            [(room, f"m{number}", f"s{number}") for number in range(members)],
        )
        for table in core._PURGE_SYNC_TABLES:
            connection.execute(f"DELETE FROM {table} WHERE room_id = ?", (room,))
        connection.execute("DELETE FROM room_members WHERE room_id = ?", (room,))
        connection.execute("UPDATE rooms SET name = '', rules = '', protocol = '' WHERE room_id = ?", (room,))
        connection.execute("DELETE FROM room_change_transaction")


def _sync_rows(path: Path, *room_ids: str) -> int:
    """What an earlier Server left in purged rooms: the rows of the three sync tables."""
    return sum(
        _query(path, f"SELECT COUNT(*) FROM {table} WHERE room_id = ?", room)[0][0]
        for table in core._PURGE_SYNC_TABLES
        for room in room_ids
    )


def test_rows_that_an_earlier_server_left_in_a_purged_room_go_in_batches(world, monkeypatch) -> None:
    """(#834) A Server that starts on such a database removes them a batch at a time, and nothing else."""
    _drain(_Service(world.path, world.clock))
    before = _dump(world.path)
    _leave_what_an_earlier_server_left(world, world.room, members=2_500)
    assert _sync_rows(world.path, world.room) == 2 * 2_500 + 3
    monkeypatch.setattr(core, "_PURGE_BATCH_ROWS", 100)
    svc = _Service(world.path, world.clock)  # The Server that starts on this database.
    svc.writes.clear()
    assert svc.sweep_private_rooms()  # It reports more work: other purged rooms may have rows too.
    assert not svc.sweep_private_rooms()
    _assert_nothing_left(world, world.room, world.child)
    assert _dump(world.path) == before
    batches = [changes for changes, _ in svc.writes if changes]  # Without the lifecycle steps.
    assert max(batches) == 100 and len(batches) == 51


def test_the_search_for_those_rows_is_bounded_and_passes_over_the_tombstones_once(
    world, monkeypatch
) -> None:
    """(#834) A deployment keeps a tombstone for every purged room, so one pass looks at a few only."""
    _drain(_Service(world.path, world.clock))
    # Nine more tombstones; the rows are in the fifth of all tombstones by ID. The trigger on
    # rooms logs a change for each one that is inserted, as for any other room.
    with closing(sqlite3.connect(world.path)) as connection, connection:
        columns = [row[1] for row in connection.execute("PRAGMA table_info(rooms)")]
        others = [column for column in columns if column != "room_id"]
        for number in range(9):
            connection.execute(
                f"INSERT INTO rooms (room_id, {', '.join(others)}) "
                f"SELECT ?, {', '.join(others)} FROM rooms WHERE room_id = ?",
                (f"tombstone-{number}", world.room),
            )
        for table in core._PURGE_SYNC_TABLES:
            connection.execute(f"DELETE FROM {table} WHERE room_id LIKE 'tombstone-%'")
    filled = "tombstone-4"
    _leave_what_an_earlier_server_left(world, filled, members=1)
    monkeypatch.setattr(core, "_ROOM_ARCHIVE_BATCH", 4)
    tombstones = sorted([f"tombstone-{number}" for number in range(9)] + [world.room, world.child])
    found = tombstones.index(filled) // 4 + 1  # The pass whose four tombstones hold it.
    statements = []

    svc = _Service(world.path, world.clock)  # The Server that starts on this database.
    configure = svc._configure

    def trace(connection: sqlite3.Connection) -> None:
        configure(connection)
        connection.set_trace_callback(statements.append)

    def searches() -> int:
        return sum(
            "purged_at IS NOT NULL AND room_id >" in statement for statement in statements
        )

    svc._configure = trace
    svc.writes.clear()
    for _ in range(found - 1):
        assert not svc.sweep_private_rooms()
    assert len(svc.writes) == found - 1  # Only the lifecycle step of each pass.
    assert svc.sweep_private_rooms() and _sync_rows(world.path, filled) == 0
    for _ in range(len(tombstones) // 4 + 2):  # Enough passes to reach the last tombstone.
        assert not svc.sweep_private_rooms()
    looked = searches()
    for _ in range(3):
        assert not svc.sweep_private_rooms()
    assert searches() == looked  # Every tombstone was seen once: the search is over.


def test_a_crash_during_the_clean_up_changes_nothing_and_it_resumes(world, monkeypatch) -> None:
    """(#834) A restart begins the search again, and every batch that was committed is final."""
    _drain(_Service(world.path, world.clock))
    before = _dump(world.path)
    _leave_what_an_earlier_server_left(world, world.room, members=250)
    monkeypatch.setattr(core, "_PURGE_BATCH_ROWS", 100)

    def without_sync(dump: dict[str, list]) -> dict[str, list]:
        return {table: rows for table, rows in dump.items() if table not in core._PURGE_SYNC_TABLES}

    kept = without_sync(before)
    left = []
    for _ in range(10):
        if not _sync_rows(world.path, world.room):
            break
        assert without_sync(_dump(world.path)) == kept  # Nothing else changed in between.
        svc = _Service(world.path, world.clock)  # The restart after the crash.
        writes = []

        def stop(writes=writes) -> None:
            writes.append(True)
            if len(writes) == 2:
                raise _Crash

        svc.after_write = stop
        with pytest.raises(_Crash):
            svc.sweep_private_rooms()
        left.append(_sync_rows(world.path, world.room))
    assert left == [403, 303, 203, 103, 3, 0]  # One batch of at most 100 rows between two crashes.
    assert _dump(world.path) == before


def test_a_purged_room_whose_rows_do_not_go_does_not_hold_up_the_others(world, caplog) -> None:
    """(#834) Like a due room that fails: it is logged, it is tried after the healthy rooms, and it is found again."""
    svc = _Service(world.path, world.clock)
    _drain(svc)
    _leave_what_an_earlier_server_left(world, world.room, members=1)
    due = _create_private_room(svc, world.lead, "Due")
    failing = _create_private_room(svc, world.lead, "Failing")
    for room in (due, failing):
        svc.archive_room(world.lead, room)
    with svc._transaction(write=True) as connection:
        connection.execute(
            "UPDATE rooms SET production_expires_us = 1 WHERE room_id IN (?, ?)", (due, failing)
        )
        connection.execute(
            "CREATE TRIGGER stuck BEFORE DELETE ON room_changes WHEN OLD.room_id IN "
            f"('{world.room}', '{failing}') BEGIN SELECT RAISE(ABORT, 'stuck'); END"
        )
    svc = _Service(world.path, world.clock)  # A Server that starts on this database.
    svc.sweep_private_rooms()
    assert _purged(world.path, due) and _sync_rows(world.path, world.room) == 5
    assert not _purged(world.path, failing)
    caplog.clear()
    # Only failed rooms are left: wait for the next tick instead of trying again at once.
    assert not svc.sweep_private_rooms()

    def failures() -> list[str]:
        return [
            record.args[0] for record in caplog.records
            if record.getMessage().startswith("Failed to purge expired private room")
        ]

    assert failures() == [failing, world.room]  # A due room that failed is still tried first.
    with svc._transaction(write=True) as connection:
        connection.execute("DROP TRIGGER stuck")
    svc.sweep_private_rooms()
    _assert_nothing_left(world, world.room, world.child, due, failing)


def _logged_failures(caplog) -> list[str]:
    """The rooms whose purge batch failed, in the order the failures were logged."""
    return [
        record.args[0] for record in caplog.records
        if record.getMessage().startswith("Failed to purge expired private room")
    ]


def test_a_purged_room_whose_rows_do_not_go_does_not_hold_up_another_purged_room(world, caplog) -> None:
    """(#834) The purged rooms behind it are cleaned, near or far, and it is tried again every pass."""
    _drain(_Service(world.path, world.clock))
    # By ID: a room that fails, one behind it among the same hundred tombstones, a hundred
    # clean tombstones, and one far behind. The trigger on rooms logs a change for each new one.
    failing, behind, far = "purged-a-failing", "purged-b-behind", "purged-z-far"
    with closing(sqlite3.connect(world.path)) as connection, connection:
        columns = [row[1] for row in connection.execute("PRAGMA table_info(rooms)")]
        others = [column for column in columns if column != "room_id"]
        for room in (failing, behind, *(f"purged-y-{number:03d}" for number in range(100)), far):
            connection.execute(
                f"INSERT INTO rooms (room_id, {', '.join(others)}) "
                f"SELECT ?, {', '.join(others)} FROM rooms WHERE room_id = ?",
                (room, world.room),
            )
        for table in core._PURGE_SYNC_TABLES:
            connection.execute(f"DELETE FROM {table} WHERE room_id LIKE 'purged-%'")
    for room in (failing, behind, far):
        _leave_what_an_earlier_server_left(world, room, members=1)
    with closing(sqlite3.connect(world.path)) as connection, connection:
        connection.execute(
            f"CREATE TRIGGER stuck BEFORE DELETE ON room_changes WHEN OLD.room_id = '{failing}' "
            "BEGIN SELECT RAISE(ABORT, 'stuck'); END"
        )
    svc = _Service(world.path, world.clock)  # A Server that starts on this database.
    svc.sweep_private_rooms()
    assert _sync_rows(world.path, behind) == 0  # The sweep went on with the next room.
    assert _sync_rows(world.path, failing) == 5 and _sync_rows(world.path, far) == 5
    assert _logged_failures(caplog) == [failing]
    caplog.clear()
    # The next hundred tombstones hold nothing: only the failed room is left, and it waits
    # for the next tick, like a due room that failed.
    assert not svc.sweep_private_rooms() and _logged_failures(caplog) == [failing]
    caplog.clear()
    svc.sweep_private_rooms()  # The search went past the failed room to the far one.
    assert _sync_rows(world.path, far) == 0 and _logged_failures(caplog) == [failing]
    with closing(sqlite3.connect(world.path)) as connection, connection:
        connection.execute("DROP TRIGGER stuck")
    svc.sweep_private_rooms()
    left = {table: count for table, count in _rows_of_rooms(world.path, failing, behind, far).items() if count}
    assert left == {"rooms": 3}  # Their tombstones only.


def test_a_crash_at_every_batch_boundary_resumes_and_changes_nothing(world, tmp_path, monkeypatch) -> None:
    _add_room_rows(world, messages=25, deliveries=0)
    deadline = _query(world.path, "SELECT production_expires_us FROM rooms WHERE room_id = ?", world.room)
    whole = tmp_path / "whole.db"
    shutil.copyfile(world.path, whole)
    _drain(_Service(whole, world.clock))
    world.first_message = _query(
        world.path, "SELECT MIN(message_id) FROM messages WHERE room_id = ?", world.room
    )[0][0]
    monkeypatch.setattr(core, "_PURGE_BATCH_ROWS", 10)
    contents = " + ".join(
        f"(SELECT COUNT(*) FROM {table} WHERE room_id = :room)"
        for table in ("room_changes", "room_activity", "messages")
    )
    with closing(sqlite3.connect(world.path)) as connection:
        complete = connection.execute(f"SELECT {contents}", {"room": world.room}).fetchone()
    due = world.clock.now
    boundaries = 0
    while True:
        svc = _Service(world.path, world.clock)  # The restart after the crash.
        _assert_consistent(world)
        with closing(sqlite3.connect(world.path)) as connection:
            started = connection.execute(f"SELECT {contents}", {"room": world.room}).fetchone() != complete
        if started and not _purged(world.path, world.room):
            assert _query(
                world.path, "SELECT -production_expires_us FROM rooms WHERE room_id = ?", world.room
            ) == deadline
        # Even a clock that goes back before the deadline does not bring the room back.
        world.clock.now = due - timedelta(hours=1) if started else due
        _assert_gone(world, svc)
        world.clock.now = due
        if _purged(world.path, world.room):
            break
        lifecycle_done = []

        def stop(lifecycle_done=lifecycle_done) -> None:
            if lifecycle_done:
                raise _Crash
            lifecycle_done.append(True)

        svc.after_write = stop
        with pytest.raises(_Crash):
            svc.sweep_private_rooms()
        boundaries += 1
        assert boundaries < 100
    assert boundaries > 12
    assert _dump(world.path) == _dump(whole)
    assert _query(
        world.path, "SELECT production_expires_us FROM rooms WHERE room_id = ?", world.room
    ) == deadline
    assert _drain(_Service(world.path, world.clock)) == 1


def test_a_batch_leaves_a_room_alone_that_is_not_due(world) -> None:
    """Another purge can finish the room, or never had it, between the search and the batch."""
    svc = _Service(world.path, world.clock)
    _drain(svc)
    before = _dump(world.path)
    world.clock.now += timedelta(minutes=5)
    with svc._transaction(write=True) as connection:
        assert svc._purge_private_room_batch(connection, world.room, world.clock.now)
        assert svc._purge_private_room_batch(connection, world.live, world.clock.now)
    assert _dump(world.path) == before


def _step_back_after_listing(svc: Collaboration, clock: _Clock, monkeypatch, to: datetime) -> None:
    """Move ``clock`` to ``to`` once the rooms due for purge are listed, before the first batch."""
    listed = svc._expired_private_rooms

    def stepping(connection: sqlite3.Connection, now_us: int) -> list[str]:
        due = listed(connection, now_us)
        clock.now = to
        return due

    monkeypatch.setattr(svc, "_expired_private_rooms", stepping)


def test_a_clock_that_steps_back_after_the_rooms_due_were_listed_purges_them_anyway(
    world, monkeypatch
) -> None:
    """The first batch read the clock again, so it found the room not due, reported it complete
    without purging it, and the sweep took it up again on a later pass (#835)."""
    svc = _Service(world.path, world.clock)
    _step_back_after_listing(svc, world.clock, monkeypatch, world.closed + timedelta(hours=1))
    assert not svc.sweep_private_rooms()
    assert _purged(world.path, world.room) and _purged(world.path, world.child)


@pytest.mark.parametrize("world", ["ordinary"], indirect=True)  # A hidden room needs a ledger.
def test_a_restore_purges_the_rooms_it_counts_however_the_clock_moves(world, monkeypatch) -> None:
    """The same left the room closed and expired, and the restore counted it as purged (#835)."""
    svc = _Service(world.path, world.clock)
    _step_back_after_listing(svc, world.clock, monkeypatch, world.closed + timedelta(hours=1))
    summary = svc.reconcile_restored_database()
    assert summary["purged_private_rooms"] == 2
    assert _purged(world.path, world.room) and _purged(world.path, world.child)


def test_a_deadline_that_an_older_server_left_negative_is_accepted(world) -> None:
    svc = _Service(world.path, world.clock)
    _drain(svc)
    with svc._transaction(write=True) as connection:
        connection.execute(
            "UPDATE rooms SET production_expires_us = -production_expires_us WHERE purged_at IS NOT NULL"
        )
    before = _dump(world.path)["rooms"]
    _assert_gone(world, svc)
    _drain(svc)
    assert _dump(world.path)["rooms"] == before
    assert svc.reconcile_restored_database()["purged_private_rooms"] == 0


def test_rows_added_between_batches_are_purged_too(world, monkeypatch) -> None:
    """A member that retires during the purge writes to tables that are already empty."""
    monkeypatch.setattr(core, "_PURGE_BATCH_ROWS", 10)
    svc = _Service(world.path, world.clock)
    retired = []

    def retire() -> None:
        left = _query(world.path, "SELECT COUNT(*) FROM operator_grants WHERE room_id = ?", world.room)
        if not retired and left == [(0,)] and not _purged(world.path, world.room):
            retired.append(True)
            svc.retire_self(world.peer)
            # The room log gains an entry, but nobody gains access to the expired room.
            counts = [
                _query(world.path, f"SELECT COUNT(*) FROM {table} WHERE room_id = ?", world.room)[0][0]
                for table in ("room_log", "retired_room_access")
            ]
            assert counts[0] > 0 and counts[1] == 0

    svc.after_write = retire
    _drain(svc)
    assert retired and _purged(world.path, world.room)
    for table in ("retired_room_access", "room_departures", "room_log", "room_activity", "room_members"):
        assert _query(world.path, f"SELECT COUNT(*) FROM {table} WHERE room_id = ?", world.room) == [(0,)], table


def test_rooms_that_always_fail_do_not_hold_up_the_others(world, monkeypatch) -> None:
    """More failing rooms than one pass has batches still leave every healthy room its turn."""
    monkeypatch.setattr(core, "_PURGE_PASS_BATCHES", 2)
    svc = _Service(world.path, world.clock)
    failing = [_create_private_room(svc, world.lead, f"Failing {number}") for number in range(3)]
    for room in failing:
        svc.send_message(world.lead, room, room, "stuck")
        svc.archive_room(world.lead, room)
    with svc._transaction(write=True) as connection:
        rooms = ", ".join(f"'{room}'" for room in failing)
        connection.execute(
            f"UPDATE rooms SET production_expires_us = 1 WHERE room_id IN ({rooms})"
        )
        connection.execute(
            f"CREATE TRIGGER stuck BEFORE DELETE ON messages WHEN OLD.room_id IN ({rooms}) "
            "BEGIN SELECT RAISE(ABORT, 'stuck'); END"
        )
    for _ in range(4):
        svc.sweep_private_rooms()
    assert _purged(world.path, world.child) and _purged(world.path, world.room)
    assert not any(_purged(world.path, room) for room in failing)
    # Only failing rooms are left: wait for the next tick instead of trying again at once.
    assert not svc.sweep_private_rooms()
    with svc._transaction(write=True) as connection:
        connection.execute("DROP TRIGGER stuck")
    for _ in range(3):
        svc.sweep_private_rooms()
    assert all(_purged(world.path, room) for room in failing)


def _without_indexes(world: SimpleNamespace) -> None:
    with closing(sqlite3.connect(world.path)) as connection:
        for name in _INDEXES:
            connection.execute(f"DROP INDEX {name}")


def _index_pages(path: Path) -> dict[str, int]:
    return {
        name: page for name, page in _query(path, "SELECT name, rootpage FROM sqlite_master WHERE type = 'index'")
        if name in _INDEXES
    }


def test_an_existing_database_gains_the_indexes_after_the_start(world) -> None:
    _without_indexes(world)
    version = _query(world.path, "PRAGMA user_version")
    svc = _Service(world.path, world.clock)
    assert _index_pages(world.path) == {}  # The start must not wait for the build.
    svc.writes.clear()
    svc.sweep_private_rooms()
    pages = _index_pages(world.path)
    assert set(pages) == _INDEXES
    assert _query(world.path, "PRAGMA user_version") == version
    assert _purged(world.path, world.room)
    again = _Service(world.path, world.clock)
    again.writes.clear()
    again.sweep_private_rooms()
    assert len(again.writes) == 1  # Only the lifecycle step.
    assert _index_pages(world.path) == pages


def test_indexes_that_an_operator_already_created_are_kept(world) -> None:
    """Production got them by hand, on an older Server, with these names and columns."""
    _without_indexes(world)
    with closing(sqlite3.connect(world.path)) as connection:
        for index in (
            "inbox_events_by_message ON inbox_events (message_id)",
            "room_activity_by_message ON room_activity (message_id)",
            "task_retries_by_task ON task_retries (task_id)",
        ):
            connection.execute(f"CREATE INDEX IF NOT EXISTS {index}")
    pages = _index_pages(world.path)
    assert set(pages) == _INDEXES
    svc = _Service(world.path, world.clock)
    svc.writes.clear()
    svc.sweep_private_rooms()
    assert len(svc.writes) == 3  # The lifecycle step and one batch for each closed room.
    assert _index_pages(world.path) == pages
    assert _purged(world.path, world.room)


def test_an_interrupted_build_is_repeated(world) -> None:
    _without_indexes(world)
    svc = _Service(world.path, world.clock)
    calls = []

    def stop() -> None:
        calls.append(True)
        if len(calls) == 2:
            raise _Crash

    svc.after_write = stop
    with pytest.raises(_Crash):
        svc.sweep_private_rooms()
    assert len(_index_pages(world.path)) == 1
    assert not _purged(world.path, world.room)
    _Service(world.path, world.clock).sweep_private_rooms()
    assert set(_index_pages(world.path)) == _INDEXES
    assert _purged(world.path, world.room)


@pytest.mark.parametrize("wrong", [
    "room_activity_by_message ON room_activity (at)",
    "room_activity_by_message ON messages (message_id)",
    "room_activity_by_message ON room_activity (message_id) WHERE kind = 'message'",
    "task_retries_by_task ON task_retries (task_id COLLATE NOCASE)",
])
def test_an_index_with_the_right_name_but_the_wrong_rows_stops_the_purge(
    world, caplog, timer, wrong
) -> None:
    name = wrong.split()[0]
    with closing(sqlite3.connect(world.path)) as connection:
        connection.execute(f"DROP INDEX {name}")
        connection.execute(f"CREATE INDEX {wrong}")
    svc = _Service(world.path, world.clock)
    assert not svc.sweep_private_rooms()
    assert f"Index {name} is not a complete index" in caplog.text
    assert not _purged(world.path, world.room)
    before = _dump(world.path)
    with pytest.raises(ReconciliationLedgerError, match="lacks an index"):
        _Service(world.path, world.clock).reconcile_restored_database()
    assert _dump(world.path) == before
    with svc._transaction(write=True) as connection:
        connection.execute(f"DROP INDEX {name}")
    timer.now += 601
    _drain(svc)
    assert _purged(world.path, world.room)


def test_a_failed_build_keeps_the_indexes_built_before_it_and_applies_no_decision(
    world, monkeypatch, caplog
) -> None:
    """Two indexes are missing and only the second build fails. The first one stays, so the
    refusal cannot say that nothing was changed (#835)."""
    _without_indexes(world)
    create = core._create_delete_index

    def failing(connection: sqlite3.Connection, name: str, table: str, column: str) -> None:
        if name == "room_activity_by_message":
            raise sqlite3.OperationalError("database or disk is full")
        create(connection, name, table, column)

    monkeypatch.setattr(core, "_create_delete_index", failing)
    svc = _Service(world.path, world.clock)
    before = _dump(world.path)
    with pytest.raises(ReconciliationLedgerError, match="No decision was applied"):
        svc.reconcile_restored_database()
    assert "database or disk is full" in caplog.text
    assert set(_index_pages(world.path)) == {"inbox_events_by_message"}
    assert _dump(world.path) == before  # The expired room is still there.


@pytest.mark.parametrize(("other", "usable"), [
    ("INBOX_EVENTS_BY_MESSAGE ON inbox_events (member_id)", False),
    ("INBOX_EVENTS_BY_MESSAGE ON inbox_events (message_id) WHERE kind = 'message'", False),
    ("Inbox_Events_By_Message ON inbox_events (message_id)", True),
])
def test_an_index_counts_by_its_name_whatever_its_case(world, caplog, timer, other, usable) -> None:
    """SQLite ignores case in a name. Taken for missing, such an index stayed as it was after
    the build, and the purge ran without a usable index and without a log line (#835)."""
    with closing(sqlite3.connect(world.path)) as connection:
        connection.execute("DROP INDEX inbox_events_by_message")
        connection.execute(f"CREATE INDEX {other}")
    svc = _Service(world.path, world.clock)
    with caplog.at_level(logging.INFO):
        assert not svc.sweep_private_rooms()
    assert "Built index" not in caplog.text  # Neither the wrong one nor the right one is replaced.
    assert _purged(world.path, world.room) is usable
    assert ("is not a complete index" in caplog.text) is not usable
    if usable:
        return
    before = _dump(world.path)
    with pytest.raises(ReconciliationLedgerError, match="lacks an index"):
        _Service(world.path, world.clock).reconcile_restored_database()
    assert _dump(world.path) == before
    with svc._transaction(write=True) as connection:
        connection.execute("DROP INDEX INBOX_EVENTS_BY_MESSAGE")
    timer.now += 601
    _drain(svc)
    assert _purged(world.path, world.room)


def test_an_index_in_another_case_that_comes_before_the_build_is_seen_after_it(
    world, monkeypatch, caplog, timer
) -> None:
    """The look found no index of that name; one in another case is there when the build runs."""
    _without_indexes(world)
    svc = _Service(world.path, world.clock)
    create = core._create_delete_index

    def racing(connection: sqlite3.Connection, name: str, table: str, column: str) -> None:
        if name == "inbox_events_by_message":
            connection.execute(f"CREATE INDEX {name.upper()} ON {table} (member_id)")
        create(connection, name, table, column)

    monkeypatch.setattr(core, "_create_delete_index", racing)
    with caplog.at_level(logging.INFO):
        assert not svc.sweep_private_rooms()
    assert not _purged(world.path, world.room)
    assert set(_index_pages(world.path)) == _INDEXES - {"inbox_events_by_message"}
    # The build made nothing under that name, so no line says it did; the other two were built.
    assert [record.args[0] for record in caplog.records
            if record.getMessage().startswith("Built index")] == [
        name for name, _, _ in core._DELETE_INDEXES if name != "inbox_events_by_message"
    ]
    # That pass purged nothing and said nothing about it. The next pass reads the states first
    # and reports it like any wrong index.
    assert "is not a complete index" not in caplog.text
    assert not svc.sweep_private_rooms()
    assert "Index inbox_events_by_message is not a complete index" in caplog.text
    assert not _purged(world.path, world.room)
    monkeypatch.setattr(core, "_create_delete_index", create)
    with svc._transaction(write=True) as connection:
        connection.execute("DROP INDEX INBOX_EVENTS_BY_MESSAGE")
    timer.now += 601
    _drain(svc)
    assert _purged(world.path, world.room)


def test_a_wrong_index_holds_back_the_build_of_the_others(world, caplog, timer) -> None:
    """One index is wrong and two are missing: nothing is built until the wrong one is dropped,
    as on main. Then one attempt builds both, and the purge runs."""
    _without_indexes(world)
    with closing(sqlite3.connect(world.path)) as connection:
        connection.execute("CREATE INDEX INBOX_EVENTS_BY_MESSAGE ON inbox_events (member_id)")
    svc = _Service(world.path, world.clock)
    with caplog.at_level(logging.INFO):
        assert not svc.sweep_private_rooms()
    assert "Index inbox_events_by_message is not a complete index" in caplog.text
    assert _index_pages(world.path) == {}  # Not even the two that are missing.
    assert "Built index" not in caplog.text
    assert not _purged(world.path, world.room)
    with svc._transaction(write=True) as connection:
        connection.execute("DROP INDEX INBOX_EVENTS_BY_MESSAGE")
    timer.now += 601
    _drain(svc)
    assert set(_index_pages(world.path)) == _INDEXES
    assert _purged(world.path, world.room)


def test_a_busy_database_delays_the_build_for_one_minute_only(world, timer) -> None:
    _without_indexes(world)
    svc = _Service(world.path, world.clock)
    build = svc._transaction

    def busy(*, write: bool = False):
        if write:
            error = sqlite3.OperationalError("database is locked")
            error.sqlite_errorcode = sqlite3.SQLITE_BUSY
            raise error
        return build(write=write)

    svc._transaction = busy
    assert not svc._ensure_delete_indexes()
    svc._transaction = build
    timer.now += 59
    assert not svc._ensure_delete_indexes()
    timer.now += 2
    assert svc._ensure_delete_indexes()


def test_a_full_disk_during_the_build_leaves_the_server_working(world, timer, caplog) -> None:
    _without_indexes(world)
    _add_unrelated_rows(world, 5_000)
    svc = _Service(world.path, world.clock)
    before = _dump(world.path)["messages"]
    svc.page_limit = _query(world.path, "PRAGMA page_count")[0][0] + 4
    svc.writes.clear()
    assert not svc.sweep_private_rooms()
    assert "database or disk is full" in caplog.text
    assert _index_pages(world.path) == {}
    assert _query(world.path, "PRAGMA integrity_check") == [("ok",)]
    # Nothing is purged without the indexes, and the closed room stays closed.
    assert _dump(world.path)["messages"] == before
    with pytest.raises(CollaborationError):
        svc.read_board(world.lead, world.room)
    svc.send_message(world.lead, world.live, "still-working", "hello")
    svc.page_limit = 0
    assert not svc.sweep_private_rooms()
    assert _index_pages(world.path) == {}  # Not on every maintenance tick.
    timer.now += 601
    _drain(svc)
    assert set(_index_pages(world.path)) == _INDEXES
    assert _purged(world.path, world.room)


def test_the_new_index_does_not_slow_down_other_statements(world) -> None:
    """Closing a room reads the few open events, not the room's whole past, and the pending
    deliveries of one room are read through that room's messages, not through every pending
    event of the database."""
    svc = _Service(world.path, world.clock)
    statements = []
    configure = svc._configure

    def trace(connection: sqlite3.Connection) -> None:
        configure(connection)
        connection.set_trace_callback(statements.append)

    svc._configure = trace
    svc.record_leadership_heartbeat(world.lead, {"state": "ready", "rooms": None})
    svc.console_room_load(world.console, world.live)
    svc.archive_room(world.lead, world.live)
    checked = [
        statement for statement in statements
        if "pending_inbox_events" in statement or "SET wake_attempt_epoch = NULL" in statement
    ]
    assert len(checked) == 2
    with closing(sqlite3.connect(world.path)) as connection:
        connection.create_function("teamup_expiry_micros", 1, lambda value: 0)
        for statement in checked:
            plan = str(connection.execute(f"EXPLAIN QUERY PLAN {statement}").fetchall())
            # ``pending_inbox`` holds every never-acknowledged delivery of the database, and a
            # pin on it read them all for one room (#835).
            wanted = (
                ("room_history", "inbox_events_by_message")
                if "pending_inbox_events" in statement else ("outstanding_wake",)
            )
            assert all(f"INDEX {name}" in plan for name in wanted), plan


# Parents whose rows the core never deletes: SQLite then never looks for their children.
_PERMANENT_PARENTS = {"rooms", "members", "dms"}
# Children of an account. Deleting an account is rare, and each of these small tables is
# scanned once for it.
_ACCOUNT_CHILDREN = {
    ("log_access_audit", "owner_id"),
    ("transcript_access_audit", "owner_id"),
    ("room_pool_proposals", "lead_owner_id"),
    ("room_pool_proposals", "committed_by_owner_id"),
    ("room_trusted_pool", "added_by_owner_id"),
}


def _unindexed_foreign_keys(connection: sqlite3.Connection) -> set[tuple[str, str, str]]:
    """Every ``(parent, child, column)`` whose key has no index this guard accepts.

    The guard accepts a complete index whose leading columns are the key's columns, in the key's
    order and with the default collation, or whose columns are exactly the key's in another order.
    That is stricter than SQLite on purpose, because #835 asks for the collation and the order of
    the columns to be checked: SQLite also searches through an index that starts with only the
    first column of a key of two.
    """
    missing = set()
    tables = [row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
    for table in tables:
        leading = [
            [
                (column[2], column[4])
                for column in connection.execute(f"PRAGMA index_xinfo({name})")
                if column[5]
            ]
            for _, name, _, _, partial in connection.execute(f"PRAGMA index_list({table})").fetchall()
            if not partial
        ]
        primary = sorted(
            (column[5], column[1]) for column in connection.execute(f"PRAGMA table_info({table})")
            if column[5]
        )
        leading.append([(name, "BINARY") for _, name in primary])
        keys: dict[int, list[tuple[int, str, str]]] = {}
        for key in connection.execute(f"PRAGMA foreign_key_list({table})"):
            keys.setdefault(key[0], []).append((key[1], key[2], key[3]))
        for columns in keys.values():
            columns.sort()
            key = [(name, "BINARY") for _, _, name in columns]
            # SQLite also takes an index of exactly the key's columns in another order.
            if not any(
                index[:len(key)] == key or set(index) == set(key) for index in leading
            ):
                missing.add((columns[0][1], table, columns[0][2]))
    return missing


def test_every_foreign_key_that_a_delete_checks_has_an_index(world) -> None:
    source = "".join(path.read_text(encoding="utf-8") for path in Path(core.__file__).parent.glob("*.py"))
    for parent in _PERMANENT_PARENTS:
        assert not re.search(rf"(DELETE FROM|REPLACE INTO) {parent}\b", source), parent
    with closing(sqlite3.connect(world.path)) as connection:
        missing = {
            key for key in _unindexed_foreign_keys(connection)
            if key[0] not in _PERMANENT_PARENTS and key[1:] not in _ACCOUNT_CHILDREN
        }
        assert missing == set()
        # The check sees a new foreign key, and does not accept a partial index for it.
        connection.execute("CREATE TABLE added (message_id INTEGER REFERENCES messages(message_id), live INTEGER)")
        connection.execute("CREATE INDEX added_live ON added (message_id) WHERE live = 1")
        assert ("messages", "added", "message_id") in _unindexed_foreign_keys(connection)
        # Nor one in another collation.
        connection.execute("CREATE INDEX added_nocase ON added (message_id COLLATE NOCASE)")
        assert ("messages", "added", "message_id") in _unindexed_foreign_keys(connection)
        # Nor, for a key of two columns, one that does not start with both, in the key's order.
        connection.executescript(
            """
            CREATE TABLE pair (first TEXT, second TEXT, PRIMARY KEY (first, second));
            CREATE TABLE added_pair (
                one TEXT, two TEXT, other TEXT, FOREIGN KEY (one, two) REFERENCES pair(first, second)
            )
            """
        )
        assert ("pair", "added_pair", "one") in _unindexed_foreign_keys(connection)
        connection.execute("CREATE INDEX added_pair_one_other ON added_pair (one, other)")
        assert ("pair", "added_pair", "one") in _unindexed_foreign_keys(connection)
        connection.execute("CREATE INDEX added_pair_one_two ON added_pair (one, two, other)")
        assert ("pair", "added_pair", "one") not in _unindexed_foreign_keys(connection)
        # An index of exactly the key's columns is taken in any order.
        connection.execute(
            "CREATE TABLE added_pair_swapped (one TEXT, two TEXT, "
            "FOREIGN KEY (one, two) REFERENCES pair(first, second))"
        )
        connection.execute("CREATE INDEX added_pair_swapped_two_one ON added_pair_swapped (two, one)")
        assert ("pair", "added_pair_swapped", "one") not in _unindexed_foreign_keys(connection)


@pytest.mark.parametrize("indexed", [True, False])
def test_sqlite_uses_the_indexes_for_its_own_foreign_key_lookups(world, indexed) -> None:
    """EXPLAIN does not show these lookups, so count the steps of a delete without dependents."""
    _add_unrelated_rows(world, 5_000)
    if not indexed:
        _without_indexes(world)
    with closing(sqlite3.connect(world.path, isolation_level=None)) as connection:
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("BEGIN")
        for name in ("sync_message_delete", "sync_task_delete"):
            connection.execute(f"DROP TRIGGER {name}")
        connection.execute(
            "INSERT INTO messages (message_id, room_id, sender_member_id, client_message_id, text, created_at) "
            "VALUES (999999, ?, ?, 'x', 'x', 'x')", (world.live, world.lead_id),
        )
        connection.execute(
            "INSERT INTO tasks SELECT 'lonely', 999, room_id, creator_member_id, 'lonely', "
            "title, description, status, version, created_at, updated_at, started_at, "
            "last_progress_at, finished_at FROM tasks LIMIT 1"
        )
        for statement in (
            "DELETE FROM messages WHERE message_id = 999999", "DELETE FROM tasks WHERE task_id = 'lonely'",
        ):
            steps = []
            connection.set_progress_handler(lambda steps=steps: steps.append(1), 100)
            connection.execute(statement)
            connection.set_progress_handler(None, 0)
            assert (len(steps) < 20) is indexed, (statement, len(steps))


# --- What only a hidden family has (room-visibility.md#closure-purge-revival-and-archives) ---

_DECIDES_WHO_SEES = ("room_visible_to", "room_visible_to_fences")


_only_hidden = pytest.mark.parametrize("world", ["hidden"], indirect=True)


def _closed_notices(path: Path, room_id: str) -> set[str]:
    return {row[0] for row in _query(
        path, "SELECT member_id FROM room_control_notices WHERE room_id = ? AND kind = 'private_room_closed'",
        room_id,
    )}


def _count(path: Path, table: str, *room_ids: str) -> int:
    return sum(_query(path, f"SELECT COUNT(*) FROM {table} WHERE room_id = ?", room)[0][0] for room in room_ids)


@_only_hidden
def test_a_hidden_room_keeps_its_list_until_the_last_batch(world, monkeypatch) -> None:
    """Withheld notices go first and the list last, so nothing withheld is ever served."""
    monkeypatch.setattr(core, "_PURGE_BATCH_ROWS", 10)
    kept = {
        room: {member for member in _closed_notices(world.path, room) if not member.startswith("carol-")}
        - {world.extra_id}
        for room in (world.room, world.child)
    }
    assert world.lead_id in kept[world.room] and world.peer_id in kept[world.room]
    svc = _Service(world.path, world.clock)
    partly = set()

    def between() -> None:
        for room in (world.room, world.child):
            left = _closed_notices(world.path, room)
            assert left >= kept[room]
            ((frozen,),) = _query(world.path, "SELECT frozen_visible_to FROM rooms WHERE room_id = ?", room)
            if _purged(world.path, room):
                assert frozen is None and left == kept[room]
                assert not any(_count(world.path, table, room) for table in _DECIDES_WHO_SEES)
            else:
                assert frozen is not None
                assert _count(world.path, "room_visible_to_fences", room) == 1
                assert _count(world.path, "room_visible_to", world.room) == 2
                if len(left) < len(kept[room]) + 40:
                    partly.add(room)

    svc.after_write = between
    _drain(svc)
    assert partly == {world.room, world.child}  # The notices themselves went in batches.
    assert _purged(world.path, world.room) and _purged(world.path, world.child)
    assert _count(world.path, "room_visible_to_decisions", world.room, world.child) == 0


@_only_hidden
def test_a_child_purged_after_its_root_keeps_the_notices_of_the_list_at_closure(world) -> None:
    """The child's own purge failed, so its root went first and took the list along."""
    svc = _Service(world.path, world.clock)
    with svc._transaction(write=True) as connection:
        svc._purge_expired_private_room(connection, world.room, world.clock.now)
    before = _closed_notices(world.path, world.child)
    _drain(svc)
    assert _purged(world.path, world.child)
    assert _closed_notices(world.path, world.child) == before


@_only_hidden
def test_a_snapshot_from_any_moment_of_the_purge_is_restored_purged(world, tmp_path, monkeypatch) -> None:
    """The ledger holds a revoke of bobby, whom a later grant listed again."""
    ((deployment,),) = _query(world.path, "SELECT deployment_id FROM deployment_identity")
    ledger = tmp_path / "reconciliation.jsonl"
    at = "2026-06-01T12:00:00Z"
    with closing(sqlite3.connect(world.path)) as connection, connection:
        entry = ReconciliationLedger(ledger, deployment).append(
            "visible_to_revoked",
            {"room_id": world.room, "owner_id": _owner(connection, world.peer_id), "revoked_at": at}, at,
        )
        connection.execute("DELETE FROM room_visible_to_decisions")
        connection.execute(
            "INSERT INTO room_visible_to_decisions VALUES (?, ?, ?, ?)",
            (entry.digest, world.room, entry.kind, entry.seq),
        )
    monkeypatch.setattr(core, "_PURGE_BATCH_ROWS", 10)
    svc = _Service(world.path, world.clock, reconciliation_ledger_path=ledger)
    snapshots: list[Path] = []

    def snapshot() -> None:
        snapshots.append(tmp_path / f"snapshot-{len(snapshots)}.db")
        with closing(sqlite3.connect(world.path)) as live, closing(sqlite3.connect(snapshots[-1])) as copy:
            live.backup(copy)

    snapshot()
    svc.after_write = snapshot
    _drain(svc)
    rooms = (world.room, world.child)
    whole = {room: _closed_notices(world.path, room) for room in rooms}
    assert world.peer_id in whole[world.room]
    outcomes = set()
    for path in snapshots:
        done = _purged(path, world.room)
        noted = _count(path, "room_visible_to_decisions", *rooms) > 0
        restored = _Service(path, world.clock)
        restored.reconcile_restored_database(ledger_path=ledger, require_ledger=True)
        assert all(_purged(path, room) for room in rooms)
        assert not any(
            _count(path, table, *rooms) for table in (*_DECIDES_WHO_SEES, "room_visible_to_decisions", "messages")
        )
        assert _query(path, "PRAGMA foreign_key_check") == []
        for room in rooms:
            lost = whole[room] - _closed_notices(path, room)
            assert _closed_notices(path, room) <= whole[room]
            assert lost <= {world.peer_id} and not (noted and lost)
        outcomes.add((noted, done))
    assert outcomes == {(True, False), (False, False), (False, True)}


def test_a_stop_rolls_back_the_running_batch_and_the_next_start_resumes(world, monkeypatch, caplog) -> None:
    monkeypatch.setattr(core, "_PURGE_BATCH_ROWS", 10)
    svc = _Service(world.path, world.clock)
    svc._ensure_delete_indexes()
    real, batches = svc._purge_private_room_batch, []
    before = {}

    def stuck(connection, room_id, now_dt):
        batches.append(room_id)
        if len(batches) < 3:
            return real(connection, room_id, now_dt)
        before.update(_dump(world.path))
        real(connection, room_id, now_dt)  # Rolled back with the statement that is interrupted.
        stopper.start()
        return connection.execute(
            "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n) "
            "SELECT COUNT(*) FROM n"
        ).fetchone()

    def stop() -> None:
        while pass_running:
            svc.begin_stop()

    pass_running, stopper = [True], Thread(target=stop, daemon=True)
    monkeypatch.setattr(svc, "_purge_private_room_batch", stuck)
    assert svc.maintain_rooms() is False
    pass_running.clear()
    stopper.join(30)
    assert len(batches) == 3
    assert _dump(world.path) == before
    assert [r for r in caplog.records if r.levelname in ("WARNING", "ERROR")] == []
    assert svc.close(timeout=30)

    svc = _Service(world.path, world.clock)
    _drain(svc)
    _assert_gone(world, svc)
