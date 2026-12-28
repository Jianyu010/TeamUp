"""A restore hides a converted room again.

Contract: docs/modules/room-visibility.md#backup-restore. The snapshot is taken while the
room is not hidden; the reconciliation ledger holds the conversion.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from secrets import token_urlsafe

import pytest
from teamup_server.collaboration import Collaboration, CollaborationError
from teamup_server.reconciliation_ledger import (
    ReconciliationLedger,
    ReconciliationLedgerError,
)

from tests.server.src.teamup_server.visibility_world import Clock, prepared_database

AT = "2026-12-12T12:00:00Z"


class Deployment:
    """One live Server with a ledger. alice leads; the other accounts start outside."""

    def __init__(self, root: Path) -> None:
        self.root, self.clock = root, Clock(datetime(2026, 12, 13, 12, 0, tzinfo=UTC))
        self.db, self.ledger = root / "live.db", root / "reconciliation.jsonl"
        database, accounts = prepared_database()
        self.db.write_bytes(database)
        self.svc = self.serve(self.db)
        self.sessions = {name: account.session for name, account in accounts.items()}
        self.owners = {name: account.owner_id for name, account in accounts.items()}
        self.lead = self.enroll("alice", "Lead")

    def serve(self, db: Path, ledger: Path | None = None) -> Collaboration:
        return Collaboration(
            db, {}, clock=self.clock, reconciliation_ledger_path=ledger or self.ledger, allow_room_hiding=True
        )

    def enroll(self, account: str, name: str) -> dict[str, str]:
        token = token_urlsafe(32)
        member = self.svc.enroll(
            self.sessions[account], harness_instance_id=f"h-{name}", session_key=f"s-{name}",
            member_token=token, name=name, description=f"{name} role",
        )
        return {"member_id": member["member_id"], "token": token}

    def ack(self, member: dict[str, str], room_id: str) -> None:
        self.svc.confirm_board(
            member["token"], room_id, self.svc.read_board(member["token"], room_id)["version"]
        )

    def room(self, visibility: str = "public") -> str:
        room_id = self.svc.create_room(
            self.lead["token"], "Launch plan", "R", "P", visibility=visibility
        )["room_id"]
        self.ack(self.lead, room_id)
        return room_id

    def child(self, parent_id: str, visibility: str, request: str = "side-1") -> str:
        room_id = self.svc.create_linked_room(
            self.lead["token"], parent_id, "Side room", "R", "P", "since_joining", request,
            visibility=visibility,
        )["room_id"]
        self.ack(self.lead, room_id)
        return room_id

    def join(self, member: dict[str, str], room_id: str) -> None:
        self.svc.join_room(member["token"], room_id)
        self.ack(member, room_id)

    def invite(self, room_id: str, member: dict[str, str]) -> None:
        self.svc.invite_to_room(self.lead["token"], room_id, member["member_id"], f"{room_id}-{member['member_id']}")

    def trust(self, room_id: str, add: tuple[str, ...] = (), remove: tuple[str, ...] = ()) -> None:
        self.svc.update_trusted_pool_directly(
            self.sessions["alice"], room_id, self.revision(room_id),
            [self.owners[name] for name in add], [self.owners[name] for name in remove],
        )

    def revision(self, room_id: str) -> int:
        return rows(self.db, "SELECT policy_revision FROM rooms WHERE room_id = ?", room_id)[0][0]

    def convert(self, room_id: str) -> list[str]:
        return self.svc.enable_room_visible_to(
            self.sessions["alice"], room_id, self.revision(room_id)
        )["visible_to"]

    def backup(self, name: str = "backup.db") -> Path:
        target = self.root / name
        with closing(sqlite3.connect(self.db)) as live, closing(sqlite3.connect(target)) as copy:
            live.backup(copy)
        return target

    def restore(self, backup: Path, ledger: Path | None = None, name: str = "restored.db"):
        """Reconcile a copy of ``backup``; return the Server on it, its database and the summary."""
        database = self.root / name
        shutil.copy2(backup, database)
        if ledger is not None and ledger.name.startswith("only-"):
            # A ledger that was made for the test is not the one whose head was recorded.
            with closing(sqlite3.connect(database)) as connection, connection:
                connection.execute("DELETE FROM reconciliation_ledger_heads")
        summary = Collaboration(database, {}, clock=self.clock).reconcile_restored_database(
            ledger_path=ledger or self.ledger, require_ledger=True
        )
        return self.serve(database, ledger), database, summary

    def entries(self) -> list[dict]:
        return [json.loads(line) for line in self.ledger.read_text(encoding="utf-8").splitlines()]

    def ledger_of(self, *decisions: tuple[str, dict]) -> Path:
        """A verified ledger of this deployment with exactly these decisions."""
        path = self.root / f"only-{len(list(self.root.glob('only-*')))}.jsonl"
        ((deployment_id,),) = rows(self.db, "SELECT deployment_id FROM deployment_identity")
        ledger = ReconciliationLedger(path, deployment_id)
        for kind, payload in decisions:
            ledger.append(kind, payload, AT)
        return path

    def enabled(self, room_id: str, *names: str) -> tuple[str, dict]:
        owners = [self.owners[n] for n in names]
        return "visible_to_enabled", {
            "room_id": room_id, "owner_ids": owners,
            "rooms": [{"room_id": room_id, "trusted": owners, "fenced": []}],
        }

    def remove(self, room_id: str, member: dict[str, str], by: dict[str, str] | None = None) -> None:
        self.svc.remove_room_member(
            (by or self.lead)["token"], room_id, member["member_id"], self.membership(room_id, member)
        )

    def membership(self, room_id: str, member: dict[str, str]) -> str:
        return rows(
            self.db, "SELECT membership_id FROM room_members WHERE room_id = ? AND member_id = ?",
            room_id, member["member_id"],
        )[0][0]

    def deputy(self, room_id: str, member: dict[str, str]) -> None:
        ((epoch,),) = rows(
            self.db, "SELECT leadership_epoch FROM room_leadership WHERE room_id = ?", room_id
        )
        self.svc.appoint_room_deputy(
            self.lead["token"], room_id, epoch, member["member_id"], self.membership(room_id, member)
        )


@pytest.fixture
def live(tmp_path: Path) -> Deployment:
    return Deployment(tmp_path)


def rows(db: Path, sql: str, *values: object) -> list[tuple]:
    with closing(sqlite3.connect(db)) as connection:
        return connection.execute(sql, values).fetchall()


def names(db: Path, table: str, room_id: str) -> set[str]:
    return {row[0] for row in rows(
        db, f"SELECT a.username FROM {table} AS t JOIN accounts AS a USING (owner_id) WHERE t.room_id = ?", room_id
    )}


def inside(db: Path, room_id: str) -> set[str]:
    return {row[0] for row in rows(db, "SELECT member_id FROM room_members WHERE room_id = ?", room_id)}


def roles(db: Path, room_id: str) -> tuple:
    """What one room's leadership row says: who leads, who led before it, the deputy and
    its source, the emergency deputy, the recorded acting leader and the epoch."""
    return rows(
        db,
        """
        SELECT leader_member_id, previous_member_id, deputy_member_id, deputy_source,
            emergency_member_id, acting_member_id, leadership_epoch
        FROM room_leadership WHERE room_id = ?
        """,
        room_id,
    )[0]


def flags(db: Path, *room_ids: str) -> list[tuple[int, str]]:
    return [
        rows(db, "SELECT visible_to_enabled, visibility FROM rooms WHERE room_id = ?", room_id)[0]
        for room_id in room_ids
    ]


def code(call) -> str:
    with pytest.raises(CollaborationError) as refused:
        call()
    return refused.value.code


def absent(svc: Collaboration, member: dict[str, str], *room_ids: str) -> None:
    listed = {room["room_id"] for room in svc.room_directory(member["token"], None, 100)["rooms"]}
    assert listed.isdisjoint(room_ids)
    for room_id in room_ids:
        assert code(lambda room_id=room_id: svc.join_room(member["token"], room_id)) == "not_found"
        assert code(lambda room_id=room_id: svc.history(member["token"], room_id, 0, 50)) == "not_found"
    assert svc.list_my_invitations(member["token"])["invitations"] == []


@pytest.mark.parametrize("visibility", ["public", "private"])
def test_a_snapshot_from_before_the_conversion_is_hidden_again(live: Deployment, visibility: str) -> None:
    root = live.room(visibility)
    child = live.child(root, "private")
    bob, carol = live.enroll("bobby", "Bob"), live.enroll("carol", "Carol")
    erin, erin_two = live.enroll("erin", "Erin"), live.enroll("erin", "Erin Two")
    for room_id, member in ((root, bob), (child, carol), (root, erin)):
        if room_id == child or visibility == "private":
            live.invite(room_id, member)
        live.join(member, room_id)
    live.invite(child, erin_two)
    live.trust(root, add=("dave", "erin"))
    backup = live.backup()

    # None of this is in the ledger: erin retires, and leaves the trusted pool.
    live.svc.retire_self(erin["token"])
    live.trust(root, remove=("erin",))
    assert live.convert(root) == ["alice", "bobby", "carol", "dave"]
    entry = live.entries()[-1]
    assert (entry["kind"], entry["payload"]) == ("visible_to_enabled", {
        "room_id": root, "owner_ids": sorted(live.owners[n] for n in ("alice", "bobby", "carol", "dave")),
        "rooms": [
            {"room_id": root, "fenced": [], "trusted": sorted(live.owners[n] for n in ("alice", "dave"))},
            {"room_id": child, "fenced": [], "trusted": [live.owners["alice"]]},
        ],
    })

    svc, database, summary = live.restore(backup, live.ledger_of((entry["kind"], entry["payload"])))

    assert (summary["hidden_rooms_to_check"], summary["trust_to_check"]) == ([root], [])
    assert flags(database, root, child) == [(1, "private")] * 2
    assert names(database, "room_visible_to", root) == {"alice", "bobby", "carol", "dave"}
    assert names(database, "room_visible_to", child) == set()
    assert inside(database, root) == {live.lead["member_id"], bob["member_id"]}
    assert inside(database, child) == {live.lead["member_id"], carol["member_id"]}
    assert names(database, "room_trusted_pool", root) == {"alice", "dave"}
    pending = "SELECT invitee_member_id FROM room_invitations WHERE status = 'pending'"
    assert (rows(backup, pending), rows(database, pending)) == ([(erin_two["member_id"],)], [])
    # Replayed is applied: a later restore finds the decision in this database.
    assert rows(database, "SELECT room_id, kind FROM room_visible_to_decisions") == [
        (root, "visible_to_enabled")
    ]
    for member in (erin, erin_two):  # the restored snapshot has the retired member back
        absent(svc, member, root, child)
    assert svc.room_visible_to(bob["token"], root)["visible_to"] == ["alice", "bobby", "carol", "dave"]
    assert svc.join_room(carol["token"], root)["room_id"] == root
    # Whoever held the old revision has to look at the room again.
    assert rows(database, "SELECT policy_revision FROM rooms WHERE room_id = ?", root) > rows(
        backup, "SELECT policy_revision FROM rooms WHERE room_id = ?", root
    )


def test_a_restore_with_the_whole_ledger_applies_what_followed_the_conversion(live: Deployment) -> None:
    root = live.room()
    child = live.child(root, "private")
    bob, carol = live.enroll("bobby", "Bob"), live.enroll("carol", "Carol")
    for member in (bob, carol):
        live.join(member, root)
    backup = live.backup()
    live.convert(root)
    live.svc.leave_room(carol["token"], root)
    live.svc.revoke_room_visibility(live.sessions["alice"], root, "carol")
    live.svc.grant_room_visibility(live.lead["token"], root, "dave")
    live.svc.archive_room(live.lead["token"], child)

    svc, database, summary = live.restore(backup)

    assert (summary["hidden_rooms_to_check"], summary["applied_visibility_revocations"]) == ([root], 1)
    # carol was revoked later, and dave's later grant is lost: both fail closed.
    assert names(database, "room_visible_to", root) == {"alice", "bobby"}
    absent(svc, carol, root, child)
    # The child closed as a hidden room, with the list it had then.
    ((flag, frozen),) = rows(
        database, "SELECT visible_to_enabled, frozen_visible_to FROM rooms WHERE room_id = ?", child
    )
    assert flag == 1 and set(json.loads(frozen)) == {live.owners["alice"], live.owners["bobby"]}


def test_a_second_replay_changes_nothing_that_was_decided_since(live: Deployment) -> None:
    root = live.room()
    bob = live.enroll("bobby", "Bob")
    live.join(bob, root)
    backup = live.backup()
    live.convert(root)
    svc, database, _ = live.restore(backup)
    # On the restored Server: carol is listed and joins, bobby leaves and is revoked.
    carol = {"token": token_urlsafe(32)}
    carol["member_id"] = svc.enroll(
        live.sessions["carol"], harness_instance_id="h", session_key="s", member_token=carol["token"],
        name="Carol", description="Carol role",
    )["member_id"]
    svc.grant_room_visibility(live.lead["token"], root, "carol")
    svc.join_room(carol["token"], root)
    svc.leave_room(bob["token"], root)
    svc.revoke_room_visibility(live.sessions["alice"], root, "bobby")
    before = (names(database, "room_visible_to", root), inside(database, root))
    assert before == ({"alice", "carol"}, {live.lead["member_id"], carol["member_id"]})

    live.db = database
    for attempt in ("again.db", "and-again.db"):
        _, live.db, summary = live.restore(live.backup(f"backup-{attempt}"), name=attempt)
        assert summary["hidden_rooms_to_check"] == []
        assert (names(live.db, "room_visible_to", root), inside(live.db, root)) == before


def test_a_snapshot_from_after_the_conversion_keeps_its_own_list(live: Deployment) -> None:
    root = live.room()
    live.convert(root)
    live.svc.grant_room_visibility(live.lead["token"], root, "carol")
    _, database, summary = live.restore(live.backup())
    assert summary["hidden_rooms_to_check"] == []
    assert names(database, "room_visible_to", root) == {"alice", "carol"}


def test_a_child_that_the_snapshot_still_shows_open_and_public_is_hidden_too(live: Deployment) -> None:
    """It closed before the conversion, and the close of a public room is not in the ledger."""
    root = live.room()
    child = live.child(root, "public")
    bob, erin = live.enroll("bobby", "Bob"), live.enroll("erin", "Erin")
    live.join(bob, root)
    for member in (bob, erin):
        live.join(member, child)
    backup = live.backup()
    live.svc.archive_room(live.lead["token"], child)
    assert live.convert(root) == ["alice", "bobby"]

    svc, database, _ = live.restore(backup)

    assert flags(database, root, child) == [(1, "private")] * 2
    assert inside(database, child) == {live.lead["member_id"], bob["member_id"]}
    absent(svc, erin, root, child)


def test_an_account_made_after_the_snapshot_is_not_invented(live: Deployment) -> None:
    root = live.room()
    backup = live.backup()
    live.svc.create_account("frank", "a sufficiently long test password")
    live.sessions["frank"] = live.svc.login("frank", "a sufficiently long test password", purpose="enrollment")[
        "access_token"
    ]
    live.join(live.enroll("frank", "Frank"), root)
    assert live.convert(root) == ["alice", "frank"]
    _, database, summary = live.restore(backup)
    assert summary["hidden_rooms_to_check"] == [root]
    assert names(database, "room_visible_to", root) == {"alice"}


# --- Trust, roles and fences ----------------------------------------------------------


def fences(db: Path) -> set[tuple[str, str]]:
    return set(rows(
        db, "SELECT f.room_id, a.username FROM room_visible_to_fences AS f JOIN accounts AS a USING (owner_id)"
    ))


def test_a_complete_change_of_the_trusted_accounts_does_not_close_the_restored_room(live: Deployment) -> None:
    root = live.room("private")
    child = live.child(root, "private")
    bob = live.enroll("bobby", "Bob")
    for room_id in (root, child):
        live.invite(room_id, bob)
        live.join(bob, room_id)
    backup = live.backup()
    for room_id in (root, child):
        live.trust(room_id, add=("bobby",))
        live.deputy(room_id, bob)
        live.svc.update_trusted_pool_directly(
            live.sessions["bobby"], room_id, live.revision(room_id), [], [live.owners["alice"]]
        )
    live.svc.retire_self(live.lead["token"])
    assert live.svc.enable_room_visible_to(live.sessions["bobby"], root, live.revision(root))[
        "visible_to"] == ["bobby"]

    svc, database, _ = live.restore(backup)

    for room_id in (root, child):
        assert names(database, "room_trusted_pool", room_id) == {"bobby"}
    svc.sweep_private_rooms()
    closed = "SELECT COUNT(*) FROM rooms WHERE archived_at IS NOT NULL"
    assert rows(database, closed) == [(0,)]
    # The new trusted human takes the room over from the leader that is gone.
    svc.recover_room_leadership(live.sessions["bobby"], root, bob["member_id"])
    assert rows(database, "SELECT leader_member_id FROM room_leadership WHERE room_id = ?", root) == [
        (bob["member_id"],)
    ]
    svc.sweep_private_rooms()
    assert rows(database, closed) == [(0,)]


def _bobby_takes_over(live: Deployment, room_id: str) -> dict[str, str]:
    """bobby is new since the snapshot, takes alice's trust, removes her and hides the room."""
    bob = live.enroll("bobby", "Bob")
    live.invite(room_id, bob)
    live.join(bob, room_id)
    live.trust(room_id, add=("bobby",))
    live.deputy(room_id, bob)
    others = names(live.db, "room_trusted_pool", room_id) - {"bobby"}
    live.svc.update_trusted_pool_directly(
        live.sessions["bobby"], room_id, live.revision(room_id), [], [live.owners[name] for name in others]
    )
    live.svc.recover_room_leadership(live.sessions["bobby"], room_id, bob["member_id"])
    live.remove(room_id, live.lead, by=bob)
    assert live.svc.enable_room_visible_to(live.sessions["bobby"], room_id, live.revision(room_id))[
        "visible_to"] == ["bobby"]
    assert live.entries()[-1]["payload"]["rooms"][0]["fenced"] == [live.owners["alice"]]
    return bob


def test_a_removed_owner_does_not_come_back_beside_another_trusted_account(live: Deployment) -> None:
    root = live.room("private")
    live.trust(root, add=("dave",))
    backup = live.backup()
    _bobby_takes_over(live, root)

    svc, database, summary = live.restore(backup)

    assert names(database, "room_trusted_pool", root) == names(database, "room_visible_to", root) == {"dave"}
    assert summary["trust_to_check"] == [{"room_id": root, "accounts": ["dave"]}]
    absent(svc, live.lead, root)


def test_a_removed_owner_who_is_the_only_one_left_is_kept_and_named(live: Deployment) -> None:
    """Without anybody trusted the room would close and be purged, maybe for a given-up trial."""
    root = live.room("private")
    backup = live.backup()
    _bobby_takes_over(live, root)

    svc, database, summary = live.restore(backup)

    assert names(database, "room_trusted_pool", root) == names(database, "room_visible_to", root) == {"alice"}
    assert summary["hidden_rooms_to_check"] == [root]
    assert summary["trust_to_check"] == [{"room_id": root, "accounts": ["alice"]}]
    svc.sweep_private_rooms()
    assert rows(database, "SELECT archived_at FROM rooms WHERE room_id = ?", root) == [(None,)]
    # Said once: the next restore of this database finds the decision applied.
    _, _, again = live.restore(database, name="again.db")
    assert (again["hidden_rooms_to_check"], again["trust_to_check"]) == ([], [])


def test_a_removed_owner_is_kept_if_the_other_account_was_disabled_later(live: Deployment) -> None:
    """The choice looks at the whole ledger: dave cannot keep the room, so alice does."""
    root = live.room("private")
    live.trust(root, add=("dave",))
    backup = live.backup()
    _bobby_takes_over(live, root)
    live.svc.disable_account("dave")

    svc, database, summary = live.restore(backup)

    assert names(database, "room_trusted_pool", root) == names(database, "room_visible_to", root) == {"alice"}
    assert summary["trust_to_check"] == [{"room_id": root, "accounts": ["alice"]}]
    svc.sweep_private_rooms()
    assert rows(database, "SELECT archived_at FROM rooms WHERE room_id = ?", root) == [(None,)]


def test_an_account_that_was_revoked_later_does_not_keep_the_room(live: Deployment) -> None:
    root = live.room("private")
    live.trust(root, add=("dave",))
    backup = live.backup()
    _bobby_takes_over(live, root)
    live.svc.grant_room_visibility_as_account(live.sessions["bobby"], root, "dave")
    live.svc.revoke_room_visibility(live.sessions["bobby"], root, "dave")

    _, database, summary = live.restore(backup)

    assert names(database, "room_trusted_pool", root) == names(database, "room_visible_to", root) == {"alice"}
    assert summary["trust_to_check"] == [{"room_id": root, "accounts": ["alice"]}]


def test_a_room_that_loses_every_trusted_account_is_reported_as_such(live: Deployment) -> None:
    root = live.room("private")
    backup = live.backup()
    _bobby_takes_over(live, root)
    live.svc.disable_account("alice")

    _, database, summary = live.restore(backup)

    assert names(database, "room_trusted_pool", root) == names(database, "room_visible_to", root) == set()
    assert summary["trust_to_check"] == [{"room_id": root, "accounts": []}]


def test_trust_moves_on_from_an_account_that_was_disabled_after_the_conversion(live: Deployment) -> None:
    """dave is the only one whom both sides trust, but carol was trusted beside him."""
    root = live.room("private")
    carol = live.enroll("carol", "Carol")
    live.invite(root, carol)
    live.join(carol, root)
    live.trust(root, add=("dave",))
    backup = live.backup()
    live.trust(root, add=("carol",))
    live.deputy(root, carol)
    live.svc.update_trusted_pool_directly(
        live.sessions["carol"], root, live.revision(root), [], [live.owners["alice"]]
    )
    live.svc.recover_room_leadership(live.sessions["carol"], root, carol["member_id"])
    live.svc.enable_room_visible_to(live.sessions["carol"], root, live.revision(root))
    live.svc.disable_account("dave")

    _, database, summary = live.restore(backup)

    assert names(database, "room_trusted_pool", root) == {"carol"}
    assert (summary["hidden_rooms_to_check"], summary["trust_to_check"]) == ([root], [])


@pytest.mark.parametrize("opened", [False, True], ids=["hidden", "opened-again"])
def test_an_account_removed_after_the_conversion_stays_out_beside_others(live: Deployment, opened: bool) -> None:
    root = live.room("private")
    dave = live.enroll("dave", "Dave")
    live.trust(root, add=("dave", "erin"))
    live.invite(root, dave)
    live.join(dave, root)
    backup = live.backup()
    bob = live.enroll("bobby", "Bob")
    live.invite(root, bob)
    live.join(bob, root)
    live.trust(root, add=("bobby",))
    live.deputy(root, bob)
    live.svc.update_trusted_pool_directly(
        live.sessions["bobby"], root, live.revision(root), [],
        [live.owners[name] for name in ("alice", "dave", "erin")],
    )
    live.svc.recover_room_leadership(live.sessions["bobby"], root, bob["member_id"])
    live.svc.enable_room_visible_to(live.sessions["bobby"], root, live.revision(root))
    if opened:
        live.svc.disable_room_visible_to(live.sessions["bobby"], root, live.revision(root))
    live.remove(root, dave, by=bob)

    svc, database, summary = live.restore(backup)

    assert names(database, "room_trusted_pool", root) == {"alice", "erin"}
    assert summary["trust_to_check"] == [{"room_id": root, "accounts": ["alice", "erin"]}]
    # He was inside when the room was hidden, so he may find it, but the fence keeps him out.
    assert "dave" in names(database, "room_visible_to", root)
    assert (root, "dave") in fences(database)
    assert dave["member_id"] not in inside(database, root)
    assert code(lambda: svc.join_room(dave["token"], root)) == "forbidden"


def test_a_closed_room_with_a_child_that_is_open_again_is_still_named(live: Deployment) -> None:
    """A public child writes no entry when it closes, so the restored one is open."""
    root = live.room()
    child = live.child(root, "public")
    backup = live.backup()
    live.svc.archive_room(live.lead["token"], child)
    live.convert(root)
    live.svc.archive_room(live.lead["token"], root)

    _, database, summary = live.restore(backup)

    assert rows(database, "SELECT archived_at FROM rooms WHERE room_id = ?", child) == [(None,)]
    assert flags(database, child) == [(1, "private")]
    assert summary["hidden_rooms_to_check"] == [root]


def test_a_room_that_was_closed_after_the_conversion_needs_no_check(live: Deployment) -> None:
    root = live.room("private")
    backup = live.backup()
    bob = _bobby_takes_over(live, root)
    live.svc.archive_room(bob["token"], root)

    _, database, summary = live.restore(backup)

    assert rows(database, "SELECT archived_at IS NOT NULL FROM rooms WHERE room_id = ?", root) == [(1,)]
    assert (summary["hidden_rooms_to_check"], summary["trust_to_check"]) == ([], [])


@pytest.mark.parametrize("named", ["alice", "dave"])
def test_the_operator_steps_hand_a_restored_room_over(live: Deployment, named: str) -> None:
    """Exactly the steps of server-backup.md, in their order.

    alice led the room at the snapshot and dave did not, but the restore replayed the
    removal of alice's membership, so neither of them leads the restored room (#836).
    """
    root = live.room("private")
    agent = live.lead
    if named == "dave":
        live.trust(root, add=("dave",))
        agent = live.enroll("dave", "Dave")
    backup = live.backup()
    _bobby_takes_over(live, root)
    svc, database, summary = live.restore(backup)
    assert summary["trust_to_check"] == [{"room_id": root, "accounts": [named]}]
    revision = lambda: rows(database, "SELECT policy_revision FROM rooms WHERE room_id = ?", root)[0][0]
    membership = lambda member: rows(
        database, "SELECT membership_id FROM room_members WHERE room_id = ? AND member_id = ?", root, member)[0][0]
    ready = lambda token: svc.confirm_board(token, root, svc.read_board(token, root)["version"])
    account, bobby = live.sessions[named], live.sessions["bobby"]
    svc.join_room(agent["token"], root)
    ready(agent["token"])
    # The second step of the guide: an agent that does not lead the room recovers it.
    assert rows(database, "SELECT leader_member_id FROM room_leadership WHERE room_id = ?", root) != [
        (agent["member_id"],)
    ]
    svc.recover_room_leadership(account, root, agent["member_id"])
    svc.update_trusted_pool_directly(account, root, revision(), [live.owners["bobby"]], [])
    token = token_urlsafe(32)
    bob = svc.enroll(bobby, harness_instance_id="new", session_key="new", member_token=token, name="B", description="b")
    svc.join_room(token, root)
    ready(token)
    epoch = rows(database, "SELECT leadership_epoch FROM room_leadership WHERE room_id = ?", root)[0][0]
    svc.appoint_room_deputy(agent["token"], root, epoch, bob["member_id"], membership(bob["member_id"]))
    svc.update_trusted_pool_directly(bobby, root, revision(), [], [live.owners[named]])
    svc.recover_room_leadership(bobby, root, bob["member_id"])
    svc.remove_room_member(token, root, agent["member_id"], membership(agent["member_id"]))

    assert names(database, "room_trusted_pool", root) == {"bobby"}
    assert inside(database, root) == {bob["member_id"]}
    if named == "dave":
        svc.revoke_room_visibility(bobby, root, "dave")
        assert names(database, "room_visible_to", root) == {"bobby"}
        absent(svc, agent, root)
        return
    with pytest.raises(CollaborationError) as refused:
        svc.revoke_room_visibility(bobby, root, "alice")
    assert (refused.value.code, refused.value.reason) == ("conflict", "creator")


def test_a_child_whose_trust_changed_completely_goes_to_the_trusted_accounts_of_the_root(
    live: Deployment,
) -> None:
    """bobby led the child in the snapshot and was gone from the family when it was hidden."""
    root = live.room("private")
    bob, dave = live.enroll("bobby", "Bob"), live.enroll("dave", "Dave")
    live.invite(root, bob)
    live.join(bob, root)
    child = live.svc.create_linked_room(
        bob["token"], root, "Bob's room", "R", "P", "since_joining", "bobs", visibility="private"
    )["room_id"]
    live.ack(bob, child)
    backup = live.backup()
    live.svc.invite_to_room(bob["token"], child, dave["member_id"], "dave")
    live.join(dave, child)

    def pool(name: str, add: list[str], remove: list[str]) -> None:
        live.svc.update_trusted_pool_directly(live.sessions[name], child, live.revision(child), add, remove)

    pool("bobby", [live.owners["dave"]], [])
    ((epoch,),) = rows(live.db, "SELECT leadership_epoch FROM room_leadership WHERE room_id = ?", child)
    live.svc.appoint_room_deputy(bob["token"], child, epoch, dave["member_id"], live.membership(child, dave))
    pool("dave", [], [live.owners["bobby"]])
    for room_id in (child, root):
        live.svc.leave_room(bob["token"], room_id)
    assert live.convert(root) == ["alice", "dave"]

    svc, database, summary = live.restore(backup)

    assert names(database, "room_visible_to", root) == {"alice"}
    assert names(database, "room_trusted_pool", child) == {"alice"}
    assert summary["trust_to_check"] == [{"room_id": child, "accounts": ["alice"]}]
    absent(svc, bob, root, child)


def test_a_replay_leaves_no_role_with_an_account_that_had_lost_it(live: Deployment) -> None:
    """carol was the trusted deputy at the snapshot, and is a plain member at the conversion."""
    root = live.room("private")
    bob, carol = live.enroll("bobby", "Bob"), live.enroll("carol", "Carol")
    for member in (bob, carol):
        live.invite(root, member)
        live.join(member, root)
    live.trust(root, add=("carol",))
    live.deputy(root, carol)
    backup = live.backup()
    live.trust(root, remove=("carol",))
    assert live.convert(root) == ["alice", "bobby", "carol"]

    _, database, _ = live.restore(backup)

    deputy = "SELECT deputy_member_id FROM room_leadership WHERE room_id = ?"
    assert rows(backup, deputy, root) == [(carol["member_id"],)]
    assert rows(database, deputy, root) == [(None,)]
    assert names(database, "room_trusted_pool", root) == {"alice"}
    assert carol["member_id"] in inside(database, root)


def test_a_restore_sets_the_fences_of_the_conversion(live: Deployment) -> None:
    root = live.room()
    child = live.child(root, "private")
    bob, bob_two = live.enroll("bobby", "Bob"), live.enroll("bobby", "Bob Two")
    carol, dave = live.enroll("carol", "Carol"), live.enroll("dave", "Dave")
    for member in (bob, bob_two, carol, dave):
        live.join(member, root)
    live.invite(child, carol)
    live.join(carol, child)
    live.remove(root, dave)  # before the snapshot
    live.invite(child, bob)
    backup = live.backup()
    live.remove(root, bob)
    live.remove(child, carol)
    assert live.convert(root) == ["alice", "bobby", "carol"]
    expected = {(root, "bobby"), (root, "dave"), (child, "carol")}
    assert fences(live.db) == expected

    # With the conversion alone: the entries of the removals themselves do not matter here.
    entry = live.entries()[-1]
    for ledger in (live.ledger_of((entry["kind"], entry["payload"])), live.ledger):
        svc, database, _ = live.restore(backup, ledger, name=f"with-{ledger.stem}.db")
        assert fences(database) == expected
        assert rows(database, "SELECT COUNT(*) FROM room_invitations WHERE status = 'pending'") == [(0,)]
        svc.close()
    svc = live.serve(database)
    for member, room_id in ((bob, root), (bob, child), (carol, child)):
        assert code(lambda m=member, r=room_id: svc.join_room(m["token"], r)) == "forbidden"
    assert bob_two["member_id"] in inside(database, root)


def test_a_removal_from_a_child_the_entry_does_not_name_is_a_fence_after_a_restore(live: Deployment) -> None:
    root = live.room()
    child = live.child(root, "public")
    bob = live.enroll("bobby", "Bob")
    for room_id in (root, child):
        live.join(bob, room_id)
    live.remove(child, bob)
    backup = live.backup()
    live.svc.archive_room(live.lead["token"], child)
    live.convert(root)
    assert fences(live.db) == set()

    svc, database, _ = live.restore(backup)

    assert fences(database) == {(child, "bobby")}
    assert code(lambda: svc.join_room(bob["token"], child)) == "forbidden"


def test_a_share_link_in_the_backup_opens_no_hidden_room(live: Deployment) -> None:
    root = live.room("private")
    child = live.child(root, "private")
    links = {
        room_id: live.svc.create_room_share(live.lead["token"], room_id, room_id)["share_token"]
        for room_id in (root, child)
    }
    outsider = live.enroll("bobby", "Bob")["token"]
    backup = live.backup()
    live.convert(root)

    svc, database, _ = live.restore(backup)

    assert rows(backup, "SELECT COUNT(*) FROM room_shares WHERE revoked = 0") == [(2,)]
    assert rows(database, "SELECT COUNT(*) FROM room_shares WHERE revoked = 0") == [(0,)]
    for room_id, link in links.items():
        assert code(lambda room_id=room_id, link=link: svc.redeem_room_share(outsider, room_id, link)) == "forbidden"


def test_invitations_ended_by_the_conversion_stay_ended_and_others_keep_their_outcome(
    live: Deployment,
) -> None:
    """The conversion writes no ledger entry for each invitation, so its own has to be enough."""
    root = live.room()
    child = live.child(root, "private")
    bob, carol = live.enroll("bobby", "Bob"), live.enroll("carol", "Carol")
    dave, erin = live.enroll("dave", "Dave"), live.enroll("erin", "Erin")
    live.join(bob, root)
    for member in (bob, carol, dave, erin):
        live.invite(child, member)
    backup = live.backup()
    live.join(carol, child)  # finished before the conversion: it has its own entry
    entries = len(live.entries())
    assert live.convert(root) == ["alice", "bobby", "carol"]
    assert [e["kind"] for e in live.entries()[entries:]] == ["visible_to_enabled"]
    after = live.backup("after.db")
    # dave is granted later. That does not bring the old invitation back.
    live.svc.grant_room_visibility(live.lead["token"], root, "dave")
    outcomes = {bob["member_id"]: "pending", carol["member_id"]: "accepted",
                dave["member_id"]: "revoked", erin["member_id"]: "revoked"}
    statuses = "SELECT invitee_member_id, status FROM room_invitations"
    assert dict(rows(live.db, statuses)) == outcomes

    for snapshot in (backup, after):
        svc, database, _ = live.restore(snapshot, name=f"restored-{snapshot.name}")
        assert dict(rows(database, statuses)) == outcomes
        svc.grant_room_visibility(live.lead["token"], root, "dave")
        for member in (dave, erin):
            assert svc.list_my_invitations(member["token"])["invitations"] == []
        svc.close()


def test_a_failed_conversion_hides_the_room_on_a_restore_and_lets_nobody_new_in(
    live: Deployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stated cost of not guessing: the room stayed open on the live Server."""
    root = live.room()
    bob, carol, dave = (live.enroll(*who) for who in (("bobby", "Bob"), ("carol", "Carol"), ("dave", "Dave")))
    live.join(bob, root)
    _fail_after_the_entry(live, root, monkeypatch)
    live.trust(root, add=("carol",))
    live.join(carol, root)

    svc, database, summary = live.restore(live.backup())

    assert summary["hidden_rooms_to_check"] == [root]
    assert flags(database, root) == [(1, "private")]
    assert names(database, "room_trusted_pool", root) == {"alice"}
    assert inside(database, root) == {live.lead["member_id"], bob["member_id"]}
    absent(svc, carol, root)
    absent(svc, dave, root)
    # Somebody trusted lets them in again.
    svc.grant_room_visibility(live.lead["token"], root, "carol")
    assert svc.join_room(carol["token"], root)["room_id"] == root


# --- Trials that were given up --------------------------------------------------------


def _goes_on_from(live: Deployment, backup: Path, name: str) -> None:
    live.ledger.touch(mode=0o600)  # as the operator guide says for a new ledger
    live.svc.close()
    live.svc, live.db, _ = live.restore(backup, name=name)


@pytest.mark.parametrize("visibility", ["public", "private"])
def test_a_trial_that_was_given_up_brings_nobody_into_the_room(live: Deployment, visibility: str) -> None:
    room, bob = live.room(visibility), live.enroll("bobby", "Bob")
    backup = live.backup("before.db")
    _goes_on_from(live, backup, "trial.db")
    live.trust(room, add=("bobby",))
    assert "bobby" in live.convert(room)

    svc, database, summary = live.restore(backup, name="restored.db")
    assert names(database, "room_trusted_pool", room) == names(database, "room_visible_to", room) == {"alice"}
    absent(svc, bob, room)
    assert summary["hidden_rooms_to_check"] == [room]


def test_whom_only_a_trial_trusted_does_not_replace_the_owner(live: Deployment) -> None:
    """The trusted accounts have nobody in common; the snapshot does not have bobby at all."""
    room, bob = live.room(), live.enroll("bobby", "Bob")
    backup = live.backup("before.db")
    _goes_on_from(live, backup, "trial.db")
    live.join(bob, room)
    live.trust(room, add=("bobby",))
    live.deputy(room, bob)
    live.svc.update_trusted_pool_directly(
        live.sessions["bobby"], room, live.revision(room), [], [live.owners["alice"]]
    )
    live.svc.enable_room_visible_to(live.sessions["bobby"], room, live.revision(room))
    assert names(live.db, "room_trusted_pool", room) == {"bobby"}

    svc, database, _ = live.restore(backup, name="restored.db")
    assert names(database, "room_trusted_pool", room) == {"alice"}
    absent(svc, bob, room)


# --- Crash windows --------------------------------------------------------------------


def _fail_after_the_entry(live: Deployment, room_id: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """The ledger holds the conversion, and the transaction that made it does not commit."""
    def crash(*_args) -> None:
        raise OSError("the Server stopped")

    before = (rows(live.db, "SELECT * FROM rooms ORDER BY room_id"), rows(live.db, "SELECT * FROM room_shares"))
    with monkeypatch.context() as patch:
        patch.setattr(live.svc, "_note_visibility_decision", crash)
        with pytest.raises(OSError, match="the Server stopped"):
            live.convert(room_id)
    assert live.entries()[-1]["kind"] == "visible_to_enabled"
    assert (rows(live.db, "SELECT * FROM rooms ORDER BY room_id"),
            rows(live.db, "SELECT * FROM room_shares")) == before


def test_a_conversion_that_failed_after_its_entry_is_repeated_and_the_last_one_counts(
    live: Deployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = live.room()
    bob, carol = live.enroll("bobby", "Bob"), live.enroll("carol", "Carol")
    live.join(bob, root)
    live.join(carol, root)
    backup = live.backup()
    live.svc.retire_self(bob["token"])  # not in the ledger
    _fail_after_the_entry(live, root, monkeypatch)
    # The room stayed as it was: it is still public, and dave joins it openly.
    live.join(live.enroll("dave", "Dave"), root)
    live.svc.retire_self(carol["token"])
    live.svc = live.serve(live.db)  # restarted; the entry without a commit does not stop it
    assert live.convert(root) == ["alice", "dave"]
    recorded = [e["payload"]["owner_ids"] for e in live.entries() if e["kind"] == "visible_to_enabled"]
    assert recorded == [sorted(live.owners[n] for n in pair) for pair in (("alice", "carol"), ("alice", "dave"))]

    svc, database, summary = live.restore(backup)

    # carol is in the first entry and in the backup, and dave is not in the backup.
    assert summary["hidden_rooms_to_check"] == [root]
    assert names(database, "room_visible_to", root) == {"alice"}
    assert inside(database, root) == {live.lead["member_id"]}
    absent(svc, carol, root)
    # A snapshot from after the repeated conversion holds the first entry as undecided.
    # Replaying it must not put carol back on the list.
    _, database, summary = live.restore(live.backup("later.db"), name="later-restored.db")
    assert summary["hidden_rooms_to_check"] == []
    assert names(database, "room_visible_to", root) == {"alice", "dave"}


def test_a_conversion_that_never_committed_is_applied_by_a_restore(
    live: Deployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = live.room()
    erin = live.enroll("erin", "Erin")
    _fail_after_the_entry(live, root, monkeypatch)
    svc, database, summary = live.restore(live.backup())
    assert summary["hidden_rooms_to_check"] == [root]
    assert flags(database, root) == [(1, "private")]
    absent(svc, erin, root)


def test_a_conversion_does_not_reopen_or_hide_a_room_that_closed(
    live: Deployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = live.room()
    _fail_after_the_entry(live, root, monkeypatch)
    live.svc.archive_room(live.lead["token"], root)
    _, database, summary = live.restore(live.backup())
    assert summary["hidden_rooms_to_check"] == []
    assert flags(database, root) == [(0, "public")]
    assert rows(database, "SELECT archived_at IS NOT NULL FROM rooms WHERE room_id = ?", root) == [(1,)]
    assert names(database, "room_visible_to", root) == set()


# --- Ledgers --------------------------------------------------------------------------


def test_a_ledger_without_the_kind_reconciles_as_before(live: Deployment) -> None:
    hidden = live.svc.create_room(
        live.lead["token"], "Hidden", "R", "P", visibility="private", visible_to=["bobby"]
    )["room_id"]
    root = live.room()
    backup = live.backup()
    live.svc.revoke_room_visibility(live.sessions["alice"], hidden, "bobby")
    assert "visible_to_enabled" not in {entry["kind"] for entry in live.entries()}
    _, database, summary = live.restore(backup)
    assert (summary["hidden_rooms_to_check"], summary["applied_visibility_revocations"]) == ([], 1)
    assert flags(database, hidden, root) == [(1, "private"), (0, "public")]


def test_a_ledger_that_lacks_the_conversion_is_refused(live: Deployment) -> None:
    root = live.room()
    live.convert(root)
    backup = live.backup()
    with pytest.raises(ReconciliationLedgerError, match="does not contain"):
        live.restore(backup, live.ledger_of(live.enabled(root, "alice")))
    live.ledger.write_text("", encoding="utf-8")
    with pytest.raises(ReconciliationLedgerError, match="does not contain"):
        live.serve(live.db)
    with pytest.raises(ReconciliationLedgerError):  # an empty one, for a database with a hidden room
        live.restore(backup, name="empty.db")


def test_a_restore_of_a_room_purged_since_leaves_nothing_behind(live: Deployment) -> None:
    root = live.room()
    backup = live.backup()
    live.convert(root)
    live.svc.archive_room(live.lead["token"], root)
    live.clock.now += timedelta(hours=25)
    _, database, summary = live.restore(backup)
    assert summary["purged_private_rooms"] == 1
    for table in ("room_visible_to", "room_visible_to_decisions", "room_members"):
        assert rows(database, f"SELECT COUNT(*) FROM {table} WHERE room_id = ?", root) == [(0,)]
    assert rows(database, "SELECT visible_to_enabled, name FROM rooms WHERE room_id = ?", root) == [(1, "")]


def test_a_replayed_conversion_does_not_leave_a_removed_leader_named(live: Deployment) -> None:
    """The conversion ends the memberships of the accounts it does not list (#836).

    bobby led the root and a child at the snapshot and was gone, and untrusted, by the
    time of the conversion; the ledger holds no entry for his departure. carol leads a
    second child and is not removed.
    """
    root = live.room("public")
    removed_child = live.child(root, "private", "side-1")
    kept_child = live.child(root, "private", "side-2")
    bob, carol = live.enroll("bobby", "Bob"), live.enroll("carol", "Carol")
    live.svc.record_leadership_heartbeat(live.lead["token"])

    def hand_over(room_id: str, account: str, member: dict[str, str]) -> None:
        live.trust(room_id, add=(account,))
        live.svc.record_leadership_heartbeat(member["token"])
        epoch = live.svc.room_leadership_candidates(live.lead["token"], room_id)["leadership_epoch"]
        live.svc.handoff_room_leadership(
            live.lead["token"], room_id, epoch, "choose",
            member_id=member["member_id"], membership_id=live.membership(room_id, member),
        )
        assert roles(live.db, room_id)[0] == member["member_id"]

    for room_id, account, member in (
        (root, "bobby", bob), (removed_child, "bobby", bob), (kept_child, "carol", carol)
    ):
        live.invite(room_id, member)
        live.join(member, room_id)
        hand_over(room_id, account, member)
    backup = live.backup()

    # A Server without the ledger takes bobby out, so his departure has no entry of its
    # own; the conversion then does not list his account.
    silent = Collaboration(live.db, {}, clock=live.clock, allow_room_hiding=True)
    for room_id in (root, removed_child):
        silent.leave_room(bob["token"], room_id)
        live.svc.update_trusted_pool_directly(
            live.sessions["alice"], room_id, live.revision(room_id), [], [live.owners["bobby"]]
        )
    assert set(live.convert(root)) == {"alice", "carol"}
    live_state = {room_id: roles(live.db, room_id) for room_id in (root, removed_child, kept_child)}

    _, database, summary = live.restore(backup)

    assert summary["applied_visibility_revocations"] == 0
    for room_id in (root, removed_child):
        assert bob["member_id"] not in inside(database, room_id)
    # No room of the family names somebody who is not one of its members.
    for room_id in (root, removed_child, kept_child):
        leader = roles(database, room_id)[0]
        assert leader is None or leader in inside(database, room_id)
    # The room whose leader is not removed keeps him.
    assert carol["member_id"] in inside(database, kept_child)
    assert roles(database, kept_child)[0] == carol["member_id"]
    for room_id in (root, removed_child, kept_child):
        assert roles(database, room_id) == live_state[room_id]


def test_the_replayed_conversion_hands_the_leader_on_by_itself(
    live: Deployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the final sweep out of the way, the replay's own hand-over puts the room right."""
    root = live.room("public")
    removed_child = live.child(root, "private", "side-1")
    bob = live.enroll("bobby", "Bob")
    live.svc.record_leadership_heartbeat(live.lead["token"])
    for room_id in (root, removed_child):
        live.invite(room_id, bob)
        live.join(bob, room_id)
        live.trust(room_id, add=("bobby",))
        live.svc.record_leadership_heartbeat(bob["token"])
        epoch = live.svc.room_leadership_candidates(live.lead["token"], room_id)["leadership_epoch"]
        live.svc.handoff_room_leadership(
            live.lead["token"], room_id, epoch, "choose",
            member_id=bob["member_id"], membership_id=live.membership(room_id, bob),
        )
        assert roles(live.db, room_id)[0] == bob["member_id"]
    backup = live.backup()

    # bobby is gone, and untrusted, by the time of the conversion; his departure has no
    # entry of its own, because a Server without the ledger took him out.
    silent = Collaboration(live.db, {}, clock=live.clock, allow_room_hiding=True)
    for room_id in (root, removed_child):
        silent.leave_room(bob["token"], room_id)
        live.svc.update_trusted_pool_directly(
            live.sessions["alice"], room_id, live.revision(room_id), [], [live.owners["bobby"]]
        )
    assert set(live.convert(root)) == {"alice"}
    live_state = {room_id: roles(live.db, room_id) for room_id in (root, removed_child)}

    monkeypatch.setattr(Collaboration, "_repair_room_leadership", lambda *arguments, **fields: None)
    _, database, _summary = live.restore(backup)

    for room_id in (root, removed_child):
        assert bob["member_id"] not in inside(database, room_id)
        leader = roles(database, room_id)[0]
        assert leader is None or leader in inside(database, room_id)
        assert roles(database, room_id) == live_state[room_id]
