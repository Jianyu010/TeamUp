"""A restore replays a removal only over the membership it ended (#825).

See docs/modules/server-backup.md#which-removals-a-restore-replays.
"""

from __future__ import annotations

import random
import shutil
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from secrets import token_urlsafe

import pytest
from teamup_core import collaboration
from teamup_server.collaboration import Collaboration, CollaborationError
from teamup_server.reconciliation_ledger import load_and_verify_ledger

from tests.server.src.teamup_server.visibility_world import Clock, prepared_database


@dataclass(frozen=True)
class Backup:
    path: Path
    decisions: int  # ledger entries written before it
    memberships: dict[tuple[str, str], str]


class Deployment:
    """A Server with a ledger; alice leads a private and a public room."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.clock = Clock()
        self.ledger = root / "reconciliation.jsonl"
        self.ledger.touch()
        self.count = 0
        self.live = root / "live.db"
        database, accounts = prepared_database()
        self.live.write_bytes(database)
        self.serve(self.live)
        self.members = {}
        for user in ("alice", "bobby", "carol"):
            token = token_urlsafe(32)
            profile = self.svc.enroll(
                accounts[user].session, harness_instance_id=f"h-{user}", session_key=f"s-{user}",
                member_token=token, name=user, description="A role",
            )
            self.members[user] = (profile["member_id"], token)
        self.rooms = {}
        for name in ("private", "public"):
            choice = {"retention_choice": "ordinary_backups"} if name == "private" else {}
            room_id = self.svc.create_room(
                self.members["alice"][1], name, "R", "P", visibility=name, **choice
            )["room_id"]
            self.svc.read_board(self.members["alice"][1], room_id)
            self.svc.confirm_board(self.members["alice"][1], room_id, 1)
            self.rooms[name] = room_id

    def serve(self, database: Path) -> None:
        self.live = database
        self.svc = Collaboration(database, {}, clock=self.clock, reconciliation_ledger_path=self.ledger)
        # The same Server after a start without --reconciliation-ledger.
        self.unrecorded = Collaboration(database, {}, clock=self.clock)

    def join(self, user: str, room: str) -> None:
        self.clock.advance(seconds=1)
        member_id, token = self.members[user]
        if room == "private":
            self.count += 1
            self.svc.invite_to_room(
                self.members["alice"][1], self.rooms[room], member_id, f"invite-{self.count}"
            )
        self.svc.join_room(token, self.rooms[room])

    def remove(self, user: str, room: str, svc: Collaboration | None = None) -> None:
        self.clock.advance(seconds=1)
        key = (self.rooms[room], self.members[user][0])
        (svc or self.svc).remove_room_member(
            self.members["alice"][1], *key, memberships(self.live)[key]
        )

    def fail_to_remove(self, user: str, room: str) -> None:
        """The ledger entry is written, and then the transaction fails."""
        record = self.svc._record_ledger

        def then_fail(kind, *decision):
            record(kind, *decision)
            if kind == "membership_revoked":
                raise CollaborationError("unavailable")

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(self.svc, "_record_ledger", then_fail)
            with pytest.raises(CollaborationError, match="unavailable"):
                self.remove(user, room)

    def entries(self) -> list:
        with closing(sqlite3.connect(self.live)) as connection:
            (deployment,) = connection.execute("SELECT deployment_id FROM deployment_identity").fetchone()
        return load_and_verify_ledger(self.ledger, expected_deployment_id=deployment)

    def backup(self) -> Backup:
        self.count += 1
        path = self.root / f"backup-{self.count}.db"
        with closing(sqlite3.connect(self.live)) as live, closing(sqlite3.connect(path)) as copy:
            live.backup(copy)
        return Backup(path, len(self.entries()), memberships(path))

    def restore(self, backup: Backup) -> dict:
        """Restore and reconcile it, and serve it from now on."""
        self.count += 1
        restored = self.root / f"restored-{self.count}.db"
        shutil.copy2(backup.path, restored)
        summary = Collaboration(restored, {}, clock=self.clock).reconcile_restored_database(
            ledger_path=self.ledger, require_ledger=True
        )
        self.serve(restored)
        return summary

    def inside(self, user: str, room: str) -> bool:
        listed = {entry["room_id"] for entry in self.svc.list_rooms(self.members[user][1])}
        return self.rooms[room] in listed

    def named(self, summary: dict) -> list[tuple[str, str]]:
        return [(entry["room_id"], entry["member_id"]) for entry in summary["members_to_check"]]


def memberships(database: Path) -> dict[tuple[str, str], str]:
    with closing(sqlite3.connect(database)) as connection:
        return {
            (room, member): membership for room, member, membership in connection.execute(
                "SELECT room_id, member_id, membership_id FROM room_members"
            )
        }


@pytest.mark.parametrize("room", ["private", "public"])
def test_only_a_removal_after_the_snapshot_is_replayed(tmp_path: Path, room: str) -> None:
    """The same history, restored from a backup taken after each step."""
    world = Deployment(tmp_path)
    world.join("carol", "private")
    world.join("carol", "public")
    steps = [world.join, world.remove, world.join, world.remove, world.join]
    backups = []
    for step in steps:
        step("bobby", room)
        backups.append(world.backup())
    kept = []
    for backup in backups:
        summary = world.restore(backup)
        kept.append(world.inside("bobby", room))
        assert world.named(summary) == []
        assert world.inside("carol", "private") and world.inside("carol", "public")
    # A join after the backup is not restored, and a later removal is applied again.
    assert kept == [False, False, False, False, True]


def test_a_removal_in_one_room_says_nothing_about_another(tmp_path: Path) -> None:
    world = Deployment(tmp_path)
    world.join("bobby", "private")
    world.join("bobby", "public")
    world.remove("bobby", "private")
    world.join("bobby", "private")
    backup = world.backup()
    world.remove("bobby", "public")
    summary = world.restore(backup)
    assert (world.inside("bobby", "private"), world.inside("bobby", "public")) == (True, False)
    assert (summary["applied_membership_revocations"], summary["members_to_check"]) == (1, [])


@pytest.mark.parametrize("proof", ["invitation", "removal", "hidden", "attestation"])
def test_a_later_decision_in_the_snapshot_proves_the_order(tmp_path: Path, monkeypatch, proof: str) -> None:
    """The room log no longer names the ended membership."""
    world = Deployment(tmp_path)
    room = "private" if proof == "invitation" else "public"
    world.join("bobby", room)
    world.join("carol", "private")
    world.remove("bobby", room)
    if proof == "attestation":
        world.restore(world.backup())
    world.join("bobby", room)
    with closing(sqlite3.connect(world.live)) as connection, connection:
        connection.execute("DELETE FROM room_log")
        connection.execute("UPDATE room_invitations SET resolved_at = 'x' WHERE ?", (proof != "invitation",))
    if proof == "removal":
        world.remove("carol", "private")
    elif proof == "hidden":
        hidden = world.svc.create_room(
            world.members["alice"][1], "hidden", "R", "P", visibility="private",
            retention_choice="ordinary_backups", visible_to=["carol"],
        )["room_id"]
        world.svc.join_room(world.members["carol"][1], hidden)
        world.rooms["hidden"] = hidden
        world.svc.read_board(world.members["alice"][1], hidden)
        world.svc.confirm_board(world.members["alice"][1], hidden, 1)
        world.remove("carol", "hidden")
        with closing(sqlite3.connect(world.live)) as connection, connection:
            connection.execute("DELETE FROM room_log")
    summary = world.restore(world.backup())
    assert world.inside("bobby", room)
    assert summary["members_to_check"] == []


def test_without_proof_the_member_is_removed_and_named(tmp_path: Path) -> None:
    """The first membership ended, and the second began, without the ledger."""
    world = Deployment(tmp_path)
    world.join("carol", "private")
    world.join("carol", "public")
    world.join("bobby", "public")
    world.remove("carol", "public")  # the last decision before the snapshot
    backup = world.backup()
    world.remove("bobby", "public", world.unrecorded)
    world.join("bobby", "public")
    world.remove("bobby", "public")  # the first one after it
    world.remove("carol", "private")
    summary = world.restore(backup)
    assert not world.inside("bobby", "public") and not world.inside("carol", "private")
    assert world.named(summary) == [(world.rooms["public"], world.members["bobby"][0])]
    assert summary["applied_membership_revocations"] == 2

    # The operator lets the member in again. Neither another run nor a restore
    # from a backup of this database removes the member a second time.
    world.join("bobby", "public")
    for _ in range(2):
        summary = world.svc.reconcile_restored_database(ledger_path=world.ledger, require_ledger=True)
        assert (summary["applied_membership_revocations"], summary["members_to_check"]) == (0, [])
    world.restore(world.backup())
    assert world.inside("bobby", "public")


def test_an_entry_that_names_no_membership_is_applied_and_reported(tmp_path: Path) -> None:
    world = Deployment(tmp_path)
    world.join("bobby", "public")
    room_id, member_id = world.rooms["public"], world.members["bobby"][0]
    world.svc._record_ledger("membership_revoked", {"room_id": room_id, "member_id": member_id}, "now")
    with closing(sqlite3.connect(world.live)) as connection, connection:
        connection.execute("UPDATE room_log SET detail = '{}'")
    summary = world.restore(world.backup())
    assert not world.inside("bobby", "public")
    assert world.named(summary) == [(room_id, member_id)]


def test_a_member_whose_own_removal_is_replayed_is_not_reported(tmp_path: Path) -> None:
    """An older removal without proof does not matter when a newer one decides."""
    world = Deployment(tmp_path)
    world.join("bobby", "public")
    world.remove("bobby", "public")
    world.join("bobby", "public")
    with closing(sqlite3.connect(world.live)) as connection, connection:
        connection.execute("DELETE FROM room_log")
    backup = world.backup()
    world.remove("bobby", "public")
    summary = world.restore(backup)
    assert not world.inside("bobby", "public")
    assert summary["members_to_check"] == []


def test_a_backup_served_without_reconciling_does_not_mislead(tmp_path: Path) -> None:
    """The ledger then holds two removals of one membership, from two histories."""
    world = Deployment(tmp_path)
    world.join("bobby", "public")
    world.join("carol", "public")
    first = world.backup()
    world.remove("bobby", "public")
    second = world.backup()
    world.serve(first.path)
    world.remove("carol", "public", world.unrecorded)
    world.join("carol", "public")
    world.remove("carol", "public")
    world.remove("bobby", "public")
    summary = world.restore(second)
    assert not world.inside("carol", "public")
    assert world.named(summary) == [(world.rooms["public"], world.members["carol"][0])]


def test_a_removal_whose_commit_failed_is_applied(tmp_path: Path) -> None:
    world = Deployment(tmp_path)
    world.join("bobby", "public")
    before = world.backup()
    world.fail_to_remove("bobby", "public")
    assert world.inside("bobby", "public")
    after = world.backup()
    world.remove("bobby", "public")
    world.join("bobby", "public")
    rejoined = world.backup()
    for backup, stays in ((before, False), (after, False), (rejoined, True)):
        summary = world.restore(backup)
        assert (world.inside("bobby", "public"), summary["members_to_check"]) == (stays, [])


def test_a_disabled_account_and_a_used_invitation_are_final(tmp_path: Path) -> None:
    """These decisions name an identity that is never used again, so nothing undoes them."""
    world = Deployment(tmp_path)
    world.join("bobby", "private")
    world.svc.disable_account("bobby")
    with pytest.raises(CollaborationError, match="conflict"):
        world.svc.create_account("bobby", "a sufficiently long password")
    member_id, token = world.members["carol"]
    first = world.svc.invite_to_room(world.members["alice"][1], world.rooms["private"], member_id, "one")
    world.svc.revoke_room_invitation(world.members["alice"][1], world.rooms["private"], first["invitation_id"])
    world.svc.invite_to_room(world.members["alice"][1], world.rooms["private"], member_id, "two")
    world.restore(world.backup())
    world.svc.join_room(token, world.rooms["private"])
    assert world.inside("carol", "private")
    assert (world.rooms["private"], world.members["bobby"][0]) not in memberships(world.live)


def check_history(root: Path, seed: int) -> set[str]:
    """Play one random history and compare every restore with the model."""
    choice = random.Random(seed)
    world = Deployment(root)
    # The model: a member of the snapshot is out if a recorded decision about it is newer
    # than the snapshot, or names the very membership it holds. Everybody else stays.
    decided: list[tuple[int, tuple[str, str], str]] = []
    backups: list[Backup] = []
    seen: set[str] = set()

    def act(step, *arguments) -> None:
        held = memberships(world.live)
        size = len(world.entries())
        step(*arguments)
        for entry in world.entries()[size:]:
            if entry.kind == "membership_revoked":
                key = (entry.payload["room_id"], entry.payload["member_id"])
                decided.append((entry.seq, key, held[key]))

    for _ in range(choice.randint(12, 24)):
        user, room = choice.choice(("bobby", "carol")), choice.choice(("private", "public"))
        action = choice.choice(("move", "move", "move", "move", "fail", "gap", "backup", "backup", "prune", "restore"))
        if action == "backup":
            backups.append(world.backup())
        elif action == "prune":
            world.svc._room_log_cursor = ""
            while world.svc.prune_room_log():
                pass
        elif action == "restore":
            if backups:
                compare(world, choice.choice(backups), decided, seen)
        elif not world.inside(user, room):
            act(world.join, user, room)
        elif action == "gap":
            act(world.remove, user, room, world.unrecorded)
        else:
            act(world.fail_to_remove if action == "fail" else world.remove, user, room)
    for backup in [*backups, world.backup()]:
        compare(world, backup, decided, seen)
    return seen


def compare(world: Deployment, backup: Backup, decided: list, seen: set[str]) -> None:
    named = world.named(world.restore(backup))
    after = memberships(world.live)
    for key, membership in backup.memberships.items():
        about = [(seq, ended) for seq, whose, ended in decided if whose == key]
        out = any(seq > backup.decisions or ended == membership for seq, ended in about)
        if out:
            assert key not in after
            seen.add("named, newer" if key in named else "removed")
        elif key in after:
            assert (after[key], key in named) == (membership, False)
            seen.add("rejoined" if about else "member")
        else:  # only where nothing proves the order, and never silently
            assert about and key in named
            seen.add("named, older")
    assert after.keys() <= backup.memberships.keys()


def test_generated_histories_agree_with_the_model(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(collaboration, "_ROOM_LOG_KEEP", 3)
    seen: set[str] = set()
    for seed in range(1, 7):
        root = tmp_path / str(seed)
        root.mkdir()
        seen |= check_history(root, seed)
    assert seen >= {"member", "rejoined", "removed", "named, newer"}
