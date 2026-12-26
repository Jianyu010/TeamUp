"""Every hidden room with a list of its own has a ledger entry from the start.

See docs/modules/room-visibility.md#the-first-entry-of-a-hidden-room.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import sys
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Barrier
from uuid import uuid4

import pytest
from teamup_server import main as server_main
from teamup_server.collaboration import Collaboration, CollaborationError
from teamup_server.reconciliation_ledger import (
    ReconciliationLedger,
    ReconciliationLedgerError,
)

from tests.server.src.teamup_server.test_room_visibility_revival import (
    _close,
    _family,
    _revive,
    _revive_room,
    _trust,
)
from tests.server.src.teamup_server.visibility_world import World, table_digests

LACKS_A_DECISION = "holds hidden-room decisions .* that the reconciliation ledger does not contain"


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path)


def _ledger(world: World) -> Path:
    return world.root / "reconciliation.jsonl"


def _entries(world: World) -> list[dict]:
    path = _ledger(world)
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def _first_entries(world: World, room_id: str) -> list[dict]:
    return [
        entry for entry in _entries(world)
        if entry["kind"] == "visible_to_trusted" and entry["payload"]["room_id"] == room_id
    ]


def _noted(world: World) -> set[tuple]:
    return set(world.rows("SELECT digest, room_id, kind, ledger_seq FROM room_visible_to_decisions"))


def _as_noted(entries: list[dict]) -> set[tuple]:
    return {
        (entry["digest"], entry["payload"]["room_id"], entry["kind"], entry["seq"])
        for entry in entries if entry["kind"].startswith("visible_to_")
    }


def _rooms(world: World) -> int:
    return world.rows("SELECT COUNT(*) FROM rooms")[0][0]


def _backup(world: World, name: str = "backup.db") -> Path:
    target = world.root / name
    with closing(sqlite3.connect(world.db_path)) as live, closing(sqlite3.connect(target)) as copy:
        live.backup(copy)
    return target


def _restore(world: World, backup: Path, ledger: Path) -> tuple[dict, Path]:
    restored = world.root / f"restored-{uuid4()}.db"
    shutil.copy2(backup, restored)
    core = Collaboration(restored, {}, clock=world.clock)
    try:
        return core.reconcile_restored_database(ledger_path=ledger, require_ledger=True), restored
    finally:
        core.close()


def _start(world: World, database: Path, ledger: Path) -> None:
    Collaboration(database, {}, clock=world.clock, reconciliation_ledger_path=ledger).close()


# --- What is written ----------------------------------------------------------------------


def test_a_new_hidden_room_writes_its_first_entry(world: World) -> None:
    alice = world.account("alice")
    lead = world.member(alice, "Lead")
    room_id = world.hidden_room(lead, visible_to=["bobby", "carol"])

    (entry,) = _entries(world)
    assert (entry["kind"], entry["payload"]) == (
        "visible_to_trusted",
        # Being on the list is not being trusted: only the creator is.
        {"room_id": room_id, "policy_revision": 1, "before": [], "trusted": [alice.owner_id]},
    )
    assert _noted(world) == _as_noted([entry])
    if sys.platform != "win32":
        assert _ledger(world).stat().st_mode & 0o777 == 0o600


def test_other_rooms_write_none(world: World) -> None:
    lead = world.member(world.account("alice"), "Lead")
    world.ok(lead, "POST", "/v1/rooms", {"name": "Public"})
    world.ok(lead, "POST", "/v1/rooms", {"name": "Plain", "visibility": "private"})
    assert _entries(world) == []

    # A child uses its parent's list and its parent's entry.
    room_id = world.hidden_room(lead)
    world.ok(
        lead, "POST", f"/v1/rooms/{room_id}/children", {"name": "Side", "client_request_id": str(uuid4())}
    )
    assert len(_entries(world)) == 1


@pytest.mark.parametrize("as_root", [True, False])
def test_a_revival_that_makes_a_root_writes_one_and_a_revived_child_none(world: World, as_root: bool) -> None:
    family = _family(world)
    before = _entries(world)
    revived = _revive(world, family, family.bob_two if as_root else family.bob)
    assert (revived["parent_room_id"] is None) is as_root

    written = _entries(world)[len(before):]
    if not as_root:
        assert written == []
        return
    (entry,) = written
    assert (entry["kind"], entry["payload"]) == (
        "visible_to_trusted",
        {
            "room_id": revived["successor_room_id"], "policy_revision": 1, "before": [],
            "trusted": [family.bob.account.owner_id],
        },
    )
    assert _as_noted([entry]) <= _noted(world)


def test_a_revived_root_records_everybody_whom_it_trusts(world: World) -> None:
    """Recording only the reviver would let a later restore take trust from the others."""
    lead, carol = world.member(world.account("alice"), "Lead"), world.member(world.account("carol"), "Carol")
    room_id = world.hidden_room(lead, visible_to=["carol"])
    world.join(carol, room_id)
    _trust(world, lead, room_id, carol)
    _close(world, room_id, lead)
    successor = _revive_room(world, room_id, lead)["successor_room_id"]

    (entry,) = _first_entries(world, successor)
    trusted = [owner for (owner,) in world.rows(
        "SELECT owner_id FROM room_trusted_pool WHERE room_id = ? ORDER BY owner_id", successor
    )]
    assert entry["payload"]["trusted"] == trusted
    assert set(trusted) == {lead.account.owner_id, carol.account.owner_id}


def test_two_creations_at_once_write_one_entry_each(world: World) -> None:
    creators = [world.member(world.account(name), name.title()) for name in ("alice", "bobby")]
    together = Barrier(2)

    def create(creator) -> str:
        core = Collaboration(world.db_path, {}, clock=world.clock, reconciliation_ledger_path=_ledger(world))
        try:
            together.wait(timeout=30)
            return core.create_room(
                creator.token, "Plan", "R", "P", visibility="private",
                retention_choice="ordinary_backups", visible_to=[],
            )["room_id"]
        finally:
            core.close()

    with ThreadPoolExecutor(2) as pool:
        rooms = list(pool.map(create, creators))

    entries = _entries(world)
    assert [entry["seq"] for entry in entries] == [1, 2]
    assert {entry["payload"]["room_id"]: entry["payload"]["trusted"] for entry in entries} == {
        room_id: [creator.account.owner_id] for room_id, creator in zip(rooms, creators, strict=True)
    }
    assert _noted(world) == _as_noted(entries)


def test_a_repeated_command_writes_one_entry(world: World) -> None:
    lead = world.member(world.account("alice"), "Lead")
    operation, request = str(uuid4()), {"name": "Plan", "visible_to": ["bobby"]}
    first = world.command(lead, operation, "create_room", request)
    assert first.status_code == 200, first.text
    again = world.command(lead, operation, "create_room", request)
    assert (again.status_code, again.content) == (200, first.content)
    assert len(_entries(world)) == len(_noted(world)) == _rooms(world) == 1


# --- No room without its entry ------------------------------------------------------------


def test_there_is_no_way_to_a_hidden_root_without_a_ledger(world: World) -> None:
    family = _family(world)
    entries, rooms = _entries(world), _rooms(world)
    world.ledger = False
    world.start()

    created = world.post(family.lead, "/v1/rooms", {"name": "Plan", "visible_to": []})
    assert (created.status_code, created.json()["error"]["code"]) == (422, "invalid_request")
    revived = world.post(
        family.bob_two.account, f"/v1/account/rooms/{family.child}/revive",
        {"member_id": family.bob_two.member_id},
    )
    assert (revived.status_code, revived.json()["error"]["reason"]) == (409, "reconciliation_ledger_required")
    assert (_entries(world), _rooms(world)) == (entries, rooms)


@pytest.mark.parametrize("way", ["creation", "revival"])
def test_a_ledger_that_cannot_be_written_refuses_the_room(world: World, way: str) -> None:
    family = _family(world)
    makes_a_room: Callable[[], object] = {
        "creation": lambda: world.core.create_room(
            family.lead.token, "Plan", "R", "P", visibility="private",
            retention_choice="ordinary_backups", visible_to=[],
        ),
        "revival": lambda: world.core.revive_private_room(
            family.bob_two.account.session, family.child, family.bob_two.member_id
        ),
    }[way]
    kept = world.root / "kept.jsonl"
    os.replace(_ledger(world), kept)
    _ledger(world).mkdir()  # nothing can be appended to a directory, on any platform
    before = table_digests(world.db_path)

    with pytest.raises((OSError, ReconciliationLedgerError, CollaborationError)):
        makes_a_room()
    assert table_digests(world.db_path) == before

    _ledger(world).rmdir()
    os.replace(kept, _ledger(world))
    makes_a_room()
    assert _noted(world) == _as_noted(_entries(world))


def test_a_stop_between_the_entry_and_the_commit_leaves_an_entry_without_effect(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    lead = world.member(world.account("alice"), "Lead")
    operation = str(uuid4())
    request = {
        "name": "Plan", "rules": "R", "protocol": "P", "visibility": "private",
        "retention_choice": "ordinary_backups", "visible_to": ["bobby"],
    }

    class Stopped(BaseException):
        """The process ends here: nothing after the ledger write happens."""

    def stop(*_) -> None:
        raise Stopped

    generation = world.ok(lead, "GET", "/v1/sync/capabilities")["server_generation"]
    with monkeypatch.context() as patch:
        patch.setattr(Collaboration, "_note_visibility_decision", staticmethod(stop))
        with pytest.raises(Stopped):
            world.core.submit_room_command(
                lead.token, operation, lead.member_id, generation, "create_room", None, request
            )
    (orphan,) = _entries(world)
    assert _rooms(world) == 0

    # The Server starts with the entry, and a restore replays it without any effect.
    world.start()
    summary, restored = _restore(world, _backup(world), _ledger(world))
    assert summary["ledger_entries_applied"] == 1
    with closing(sqlite3.connect(restored)) as connection:
        for table in ("rooms", "room_visible_to", "room_visible_to_decisions", "room_trusted_pool"):
            assert connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone() == (0,), table

    # The repeated command makes one room, with an entry of its own.
    assert world.command(lead, operation, "create_room", request).status_code == 200
    ((room_id,),) = world.rows("SELECT room_id FROM rooms")
    (_, entry) = _entries(world)
    assert room_id == entry["payload"]["room_id"] != orphan["payload"]["room_id"]
    assert _noted(world) == _as_noted([entry])


# --- What the entry is for ----------------------------------------------------------------


def test_a_failed_update_right_after_the_first_hidden_room_loses_nothing(world: World) -> None:
    """The case that an empty ledger made impossible: the backup is healthy and is accepted."""
    family_tables = ("rooms", "room_members", "room_visible_to", "room_visible_to_fences",
                     "room_visible_to_decisions", "room_trusted_pool", "room_leadership", "room_invitations")
    lead, bob = (world.member(world.account(name), name.title()) for name in ("alice", "bobby"))
    room_id = world.hidden_room(lead, visible_to=["bobby", "carol"])
    world.join(bob, room_id)
    backup = _backup(world)
    before = table_digests(backup)

    summary, restored = _restore(world, backup, _ledger(world))

    assert summary["ledger_entries_applied"] == 1
    after = table_digests(restored)
    assert {name: after[name] for name in family_tables} == {name: before[name] for name in family_tables}
    _start(world, restored, _ledger(world))


def test_a_backup_from_before_the_room_does_not_get_it_from_the_entry(world: World) -> None:
    lead = world.member(world.account("alice"), "Lead")
    backup = _backup(world)
    world.hidden_room(lead)
    _, restored = _restore(world, backup, _ledger(world))
    with closing(sqlite3.connect(restored)) as connection:
        assert connection.execute("SELECT COUNT(*) FROM rooms").fetchone() == (0,)
        assert connection.execute("SELECT COUNT(*) FROM room_visible_to_decisions").fetchone() == (0,)


def test_a_restore_takes_the_trusted_pool_of_the_snapshot(world: World) -> None:
    """Later changes of trust are in no ledger yet, and the first entry is not replayed as one."""
    lead, bob, carol = (world.member(world.account(name), name.title()) for name in ("alice", "bobby", "carol"))
    room_id = world.hidden_room(lead, visible_to=["bobby", "carol"])
    for member in (bob, carol):
        world.join(member, room_id)
    _trust(world, lead, room_id, bob)
    backup = _backup(world)
    _trust(world, lead, room_id, carol, drop=(bob,))

    _, restored = _restore(world, backup, _ledger(world))
    with closing(sqlite3.connect(restored)) as connection:
        pool = {owner for (owner,) in connection.execute(
            "SELECT owner_id FROM room_trusted_pool WHERE room_id = ?", (room_id,)
        )}
    assert pool == {lead.account.owner_id, bob.account.owner_id}


@pytest.mark.parametrize("damage", ["missing", "empty", "cut back", "replaced"])
def test_a_ledger_without_the_first_entry_is_refused(world: World, damage: str) -> None:
    lead = world.member(world.account("alice"), "Lead")
    world.hidden_room(lead, name="First")
    first_line = _ledger(world).read_bytes()
    world.hidden_room(lead, name="Second")
    backup = _backup(world)
    world.core.close()
    world.core = None

    wrong = world.root / "wrong.jsonl"
    if damage == "empty":
        wrong.touch()
    elif damage == "cut back":
        wrong.write_bytes(first_line)
    elif damage == "replaced":
        ((deployment,),) = world.rows("SELECT deployment_id FROM deployment_identity")
        for _ in range(2):  # the same sequence numbers, other decisions
            ReconciliationLedger(wrong, deployment).append(
                "account_disabled", {"owner_id": "nobody", "username": "nobody", "disabled_at": "x"},
                "2026-12-12T12:00:00Z",
            )

    with pytest.raises(ReconciliationLedgerError, match=LACKS_A_DECISION):
        _start(world, world.db_path, wrong)
    refusal = "ledger file is missing" if damage == "missing" else LACKS_A_DECISION
    with pytest.raises(ReconciliationLedgerError, match=refusal):
        _restore(world, backup, wrong)
    _start(world, world.db_path, _ledger(world))
    _restore(world, backup, _ledger(world))


def test_an_old_hidden_room_without_an_entry_gets_none_and_needs_a_ledger_that_is_not_empty(
    world: World,
) -> None:
    """Only development databases hold such a room."""
    lead = world.member(world.account("alice"), "Lead")
    world.hidden_room(lead)
    with closing(sqlite3.connect(world.db_path)) as connection, connection:
        connection.execute("DELETE FROM room_visible_to_decisions")
    _ledger(world).write_bytes(b"")
    world.start()  # the start cannot notice it, and writes nothing afterwards
    assert (_entries(world), _noted(world)) == ([], set())
    backup = _backup(world)
    with pytest.raises(ReconciliationLedgerError, match="ledger is empty.* only tried with a development version"):
        _restore(world, backup, _ledger(world))


@pytest.mark.parametrize("before", ["somebody", "missing"])
def test_a_later_change_of_trust_is_refused_and_not_skipped(world: World, before: str) -> None:
    """Only a newer release writes and replays one; ignoring it could give trust back."""
    lead = world.member(world.account("alice"), "Lead")
    room_id = world.hidden_room(lead)
    backup = _backup(world)
    ((deployment,),) = world.rows("SELECT deployment_id FROM deployment_identity")
    ledger = ReconciliationLedger(_ledger(world), deployment)
    owner = lead.account.owner_id
    later = {"room_id": room_id, "policy_revision": 2, "trusted": []}
    if before == "somebody":
        later["before"] = [owner]
    newer = "a change of trust that only a newer release can replay"
    with pytest.raises(ReconciliationLedgerError, match=newer):
        ledger.append("visible_to_trusted", later, "2026-12-13T12:00:00Z")
    assert len(_entries(world)) == 1

    # As the newer release writes it: a valid line with its own digest.
    fields = {
        "schema": 1, "deployment_id": deployment, "seq": 2,
        "recorded_at": "2026-12-13T12:00:00Z", "kind": "visible_to_trusted", "payload": later,
    }
    digest = hashlib.sha256(json.dumps(fields, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    line = json.dumps({**fields, "digest": digest}) + "\n"
    with _ledger(world).open("a", encoding="utf-8", newline="\n") as stream:
        stream.write(line)
    with pytest.raises(ReconciliationLedgerError, match=newer):
        _start(world, world.db_path, _ledger(world))
    with pytest.raises(ReconciliationLedgerError, match=newer):
        _restore(world, backup, _ledger(world))


def test_a_damaged_first_entry_is_reported_as_damaged(world: World) -> None:
    """Not as the work of a newer release, which would send the operator looking for one."""
    world.hidden_room(world.member(world.account("alice"), "Lead"))
    whole = _ledger(world).read_bytes()
    damaged = whole.replace(b'"before":[]', b'"before":[1]')
    assert damaged != whole
    _ledger(world).write_bytes(damaged)
    with pytest.raises(ReconciliationLedgerError, match="digest mismatch"):
        _start(world, world.db_path, _ledger(world))


def test_an_empty_ledger_is_accepted_again_when_every_hidden_room_is_purged(world: World) -> None:
    """The limit of the check: a purge removes the notes about its room."""
    lead = world.member(world.account("alice"), "Lead")
    room_id = world.hidden_room(lead)
    world.ok(lead, "POST", f"/v1/rooms/{room_id}/archive")
    world.clock.advance(hours=25)
    world.core.sweep_private_rooms()
    assert world.rows("SELECT purged_at IS NOT NULL FROM rooms") == [(1,)]
    assert _noted(world) == set()
    empty = world.root / "empty.jsonl"
    empty.touch()
    _restore(world, _backup(world), empty)
    _start(world, world.db_path, empty)


# --- The command line ---------------------------------------------------------------------


@pytest.mark.parametrize("empty", [True, False])
def test_the_command_warns_about_an_empty_ledger(
    world: World, empty: bool, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    lead = world.member(world.account("alice"), "Lead")
    backup = _backup(world)
    if empty:
        _ledger(world).touch()
    else:
        world.hidden_room(lead)
    monkeypatch.setattr(server_main, "_require_windows_database", lambda *_, **__: {})
    monkeypatch.setattr(server_main, "_storage_guard", lambda setup: None)
    monkeypatch.setattr(sys, "argv", [
        "teamup-server", "reconcile-restore", "--db", str(backup), "--ledger", str(_ledger(world)),
    ])
    server_main.main()

    printed = capsys.readouterr()
    assert json.loads(printed.out)["ledger_entries_applied"] == (0 if empty else 1)
    named = (
        "hidden room", "accounts that were disabled", "memberships that ended",
        "credentials and invitations that were revoked", "private rooms that were closed",
    )
    assert [text in printed.err for text in named] == [empty] * len(named)
