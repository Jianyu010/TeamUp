"""A restore replays a removal only over the membership it ended (#825).

See docs/modules/server-backup.md#which-removals-a-restore-replays.
"""

from __future__ import annotations

import copy
import random
import shutil
import sqlite3
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from secrets import token_urlsafe

import pytest
from teamup_server.collaboration import Collaboration, CollaborationError
from teamup_server.reconciliation_ledger import load_and_verify_ledger

from tests.server.src.teamup_server.visibility_world import Clock, prepared_database


class TickingClock(Clock):
    """Two readings differ, as on a real Server."""

    def __call__(self) -> datetime:
        self.advance(microseconds=1)
        return super().__call__()


Key = tuple[str, str]  # room and member


@dataclass
class History:
    """What one database has been through; a restore continues that of its backup."""

    applied: set[int] = field(default_factory=set)  # ledger entries, by number
    tied: set[int] = field(default_factory=set)  # those the room log holds with the same time
    reconciled: int = 0
    # The size of the ledger when each member was let in, and for the newest accepted
    # invitation that the ledger knows, when it was issued.
    let_in: dict[Key, int] = field(default_factory=dict)
    invited: dict[Key, int] = field(default_factory=dict)


@dataclass(frozen=True)
class Backup:
    path: Path
    memberships: dict[Key, str]
    history: History


class Deployment:
    """A Server with a ledger; alice leads a private and a public room."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.clock = TickingClock()
        self.ledger = root / "reconciliation.jsonl"
        self.ledger.touch()
        self.count = 0
        self.recording = True  # False: started without --reconciliation-ledger
        self.released = False  # True: writes the two times of a removal as releases before #825 did
        self.history = History()
        self.live = root / "live.db"
        database, accounts = prepared_database()
        self.accounts = accounts
        self.live.write_bytes(database)
        self.open(self.live)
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

    def open(self, database: Path) -> None:
        self.live = database
        self.recorder = Collaboration(database, {}, clock=self.clock, reconciliation_ledger_path=self.ledger)
        self.silent = Collaboration(database, {}, clock=self.clock)
        for svc in (self.recorder, self.silent):
            svc._log_room_event = self._log_as_configured(svc._log_room_event)

    def _log_as_configured(self, log):
        def write(*arguments, at=None, **fields):
            return log(*arguments, at=None if self.released else at, **fields)

        return write

    @property
    def svc(self) -> Collaboration:
        return self.recorder if self.recording else self.silent

    def key(self, user: str, room: str) -> Key:
        return self.rooms[room], self.members[user][0]

    def invite(self, user: str, room: str) -> None:
        self.count += 1
        room_id, member_id = self.key(user, room)
        self.svc.invite_to_room(self.members["alice"][1], room_id, member_id, f"invite-{self.count}")

    def join(self, user: str, room: str, *, invite: bool = True) -> None:
        key, issued = self.key(user, room), len(self.entries())
        if room == "private" and invite:
            self.invite(user, room)
        self.svc.join_room(self.members[user][1], key[0])
        self.history.let_in[key] = issued
        if room == "private" and self.recording:
            self.history.invited[key] = issued
            self.history.applied.add(len(self.entries()))

    def remove(self, user: str, room: str) -> None:
        key = self.key(user, room)
        self.svc.remove_room_member(self.members["alice"][1], *key, memberships(self.live)[key])
        if self.recording:
            self.history.applied.add(len(self.entries()))
            if not self.released:
                self.history.tied.add(len(self.entries()))

    def fail_to_remove(self, user: str, room: str) -> None:
        """The ledger entry is written, and then the transaction fails."""
        record = self.recorder._record_ledger

        def then_fail(kind, *decision):
            record(kind, *decision)
            if kind == "membership_revoked":
                raise CollaborationError("unavailable")

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(self, "recording", True)
            patch.setattr(self.recorder, "_record_ledger", then_fail)
            with pytest.raises(CollaborationError, match="unavailable"):
                self.remove(user, room)

    def prune(self) -> None:
        """Forget the room log, as a busy room does."""
        with closing(sqlite3.connect(self.live)) as connection, connection:
            connection.execute("DELETE FROM room_log")
        self.history.tied.clear()

    def wake(self, user: str) -> None:
        """A heartbeat, which is what makes a member available."""
        self.svc.record_leadership_heartbeat(self.members[user][1])

    def trust(self, user: str, room: str) -> None:
        """Put the member's account into the room's trusted pool, as its leader does."""
        room_id = self.rooms[room]
        pool = self.svc.room_trusted_pool(self.members["alice"][1], room_id)
        self.svc.update_trusted_pool_directly(
            self.accounts["alice"].session, room_id, pool["policy_revision"],
            [self.accounts[user].owner_id], [],
        )

    def hand_over(self, user: str, room: str) -> None:
        """Make another member the leader, as the room's leader does."""
        room_id, member_id = self.key(user, room)
        self.wake(user)
        epoch = self.svc.room_leadership_candidates(self.members["alice"][1], room_id)["leadership_epoch"]
        self.svc.handoff_room_leadership(
            self.members["alice"][1], room_id, epoch, "choose",
            member_id=member_id, membership_id=memberships(self.live)[(room_id, member_id)],
        )

    def leave(self, user: str, room: str) -> None:
        """End a membership the way a leader's own membership ends."""
        self.svc.leave_room(self.members[user][1], self.rooms[room])

    def entries(self) -> list:
        with closing(sqlite3.connect(self.live)) as connection:
            (deployment,) = connection.execute("SELECT deployment_id FROM deployment_identity").fetchone()
        return load_and_verify_ledger(self.ledger, expected_deployment_id=deployment)

    def backup(self) -> Backup:
        self.count += 1
        path = self.root / f"backup-{self.count}.db"
        with closing(sqlite3.connect(self.live)) as live, closing(sqlite3.connect(path)) as target:
            live.backup(target)
        return Backup(path, memberships(path), copy.deepcopy(self.history))

    def serve(self, backup: Backup) -> None:
        """Serve a backup without reconciling it."""
        self.count += 1
        restored = self.root / f"restored-{self.count}.db"
        shutil.copy2(backup.path, restored)
        self.open(restored)
        self.history = copy.deepcopy(backup.history)

    def restore(self, backup: Backup) -> dict:
        """Restore and reconcile it, and serve it from now on."""
        self.serve(backup)
        summary = self.silent.reconcile_restored_database(ledger_path=self.ledger, require_ledger=True)
        self.history.reconciled = len(self.entries())
        self.history.applied = set(range(1, self.history.reconciled + 1))
        return summary

    def inside(self, user: str, room: str) -> bool:
        return self.key(user, room) in memberships(self.live)

    def named(self, summary: dict) -> list[Key]:
        return [(entry["room_id"], entry["member_id"]) for entry in summary["members_to_check"]]


def memberships(database: Path) -> dict[Key, str]:
    with closing(sqlite3.connect(database)) as connection:
        return {
            (room, member): membership for room, member, membership in connection.execute(
                "SELECT room_id, member_id, membership_id FROM room_members"
            )
        }


def roles(database: Path, room_id: str) -> tuple:
    """What one room's leadership row says: who leads, who led before it, the deputy and
    its source, the emergency deputy, the recorded acting leader and the epoch."""
    with closing(sqlite3.connect(database)) as connection:
        return connection.execute(
            """
            SELECT leader_member_id, previous_member_id, deputy_member_id, deputy_source,
                emergency_member_id, acting_member_id, leadership_epoch
            FROM room_leadership WHERE room_id = ?
            """,
            (room_id,),
        ).fetchone()


def named_leader(database: Path, room_id: str) -> str | None:
    return roles(database, room_id)[0]


def members_of(database: Path, room_id: str) -> set[str]:
    return {member for room, member in memberships(database) if room == room_id}


def lose_leader_row(database: Path, room_id: str, member_id: str) -> None:
    """Take the leader's membership row out of a database, as a restore before this fix left it."""
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute(
            "DELETE FROM room_members WHERE room_id = ? AND member_id = ?", (room_id, member_id)
        )


@pytest.mark.parametrize("room", ["private", "public"])
def test_only_a_removal_after_the_snapshot_is_replayed(tmp_path: Path, room: str) -> None:
    """The same history, restored from a backup taken after each step."""
    world = Deployment(tmp_path)
    world.join("carol", "private")
    world.join("carol", "public")
    backups = []
    for step in (world.join, world.remove, world.join, world.remove, world.join):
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


@pytest.mark.parametrize(
    ("room", "released", "then", "stays"),
    [
        ("public", False, None, True),  # the same time in the ledger and the room log
        ("public", True, None, False),
        ("public", False, "prune", False),
        ("public", True, "reconcile", True),
        ("private", True, None, True),  # the accepted invitation
        ("private", False, "prune", True),
    ],
)
def test_what_proves_that_a_member_rejoined(
    tmp_path: Path, room: str, released: bool, then: str | None, stays: bool
) -> None:
    world = Deployment(tmp_path)
    world.released = released
    world.join("bobby", room)
    world.remove("bobby", room)
    if then == "reconcile":
        world.restore(world.backup())
    world.join("bobby", room)
    if then == "prune":
        world.prune()
    summary = world.restore(world.backup())
    assert world.inside("bobby", room) == stays
    assert world.named(summary) == ([] if stays else [world.key("bobby", room)])


@pytest.mark.parametrize("room", ["private", "public"])
def test_another_ending_of_the_membership_proves_nothing(tmp_path: Path, room: str) -> None:
    """An older backup is served in between, and there the member is removed for good."""
    world = Deployment(tmp_path)
    world.recording = False
    world.join("bobby", room)
    world.join("carol", "public")
    first = world.backup()
    world.remove("bobby", room)
    world.join("bobby", room)
    world.recording = True
    world.remove("carol", "public")  # a decision that both sides know, but not this one
    second = world.backup()
    world.serve(first)
    world.remove("bobby", room)
    summary = world.restore(second)
    assert not world.inside("bobby", room)
    assert world.named(summary) == [world.key("bobby", room)]


def test_an_invitation_from_before_the_removal_proves_nothing(tmp_path: Path) -> None:
    """It is accepted later, but in a backup that was served without reconciling it."""
    world = Deployment(tmp_path)
    world.invite("bobby", "private")
    backup = world.backup()
    world.join("bobby", "private", invite=False)
    world.remove("bobby", "private")
    world.serve(backup)
    world.join("bobby", "private", invite=False)
    summary = world.restore(world.backup())
    assert world.named(summary) == [world.key("bobby", "private")]
    assert not world.inside("bobby", "private")


@pytest.mark.parametrize(("room", "somebody"), [("private", "carol"), ("public", "bobby")])
def test_an_admission_of_another_member_or_to_another_room_proves_nothing(
    tmp_path: Path, room: str, somebody: str
) -> None:
    """The database holds a newer entry, but never saw the removal before it."""
    world = Deployment(tmp_path)
    world.recording = False
    world.join("bobby", room)
    first = world.backup()
    world.remove("bobby", room)
    world.join("bobby", room)
    second = world.backup()
    world.recording = True
    world.serve(first)
    world.remove("bobby", room)
    world.serve(second)
    world.join(somebody, "private")
    summary = world.restore(world.backup())
    assert world.inside(somebody, "private") and not world.inside("bobby", room)
    assert world.named(summary) == [world.key("bobby", room)]


def test_an_acceptance_at_another_time_proves_nothing(tmp_path: Path) -> None:
    """The ledger holds the acceptance of the same invitation in another history."""
    world = Deployment(tmp_path)
    world.released = True
    world.join("bobby", "private")
    world.remove("bobby", "private")
    world.invite("bobby", "private")
    invited = world.backup()
    world.join("bobby", "private", invite=False)
    world.serve(invited)
    world.recording = False
    world.join("bobby", "private", invite=False)
    summary = world.restore(world.backup())
    assert world.named(summary) == [world.key("bobby", "private")]
    assert not world.inside("bobby", "private")


def test_a_clock_that_went_back_proves_nothing(tmp_path: Path) -> None:
    """The removal is newer in the ledger, although its time is older than the invitation."""
    world = Deployment(tmp_path)
    world.join("bobby", "private")
    first = world.backup()
    world.recording = False
    world.remove("bobby", "private")
    world.recording = True
    world.join("bobby", "private")
    second = world.backup()
    world.serve(first)
    world.clock.advance(minutes=-5)
    world.remove("bobby", "private")
    summary = world.restore(second)
    assert not world.inside("bobby", "private")
    assert world.named(summary) == [world.key("bobby", "private")]


def test_without_proof_the_member_is_removed_and_named_once(tmp_path: Path) -> None:
    """The first membership ended, and the second began, without the ledger."""
    world = Deployment(tmp_path)
    world.join("carol", "private")
    world.join("bobby", "public")
    backup = world.backup()
    world.recording = False
    world.remove("bobby", "public")
    world.join("bobby", "public")
    world.recording = True
    world.remove("bobby", "public")
    world.remove("carol", "private")
    summary = world.restore(backup)
    assert not world.inside("bobby", "public") and not world.inside("carol", "private")
    assert world.named(summary) == [world.key("bobby", "public")]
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
    room_id, member_id = world.key("bobby", "public")
    with world.svc._transaction(write=True) as connection:
        world.svc._record_ledger(
            "membership_revoked", {"room_id": room_id, "member_id": member_id}, "now", connection
        )
    summary = world.restore(world.backup())
    assert not world.inside("bobby", "public")
    assert world.named(summary) == [(room_id, member_id)]


def test_a_member_whose_own_removal_is_replayed_is_not_reported(tmp_path: Path) -> None:
    """An older removal without proof does not matter when a newer one decides."""
    world = Deployment(tmp_path)
    world.join("bobby", "public")
    world.remove("bobby", "public")
    world.join("bobby", "public")
    world.prune()
    backup = world.backup()
    world.remove("bobby", "public")
    summary = world.restore(backup)
    assert not world.inside("bobby", "public")
    assert summary["members_to_check"] == []


@pytest.mark.parametrize("room", ["private", "public"])
def test_a_removal_whose_commit_failed_is_applied(tmp_path: Path, room: str) -> None:
    world = Deployment(tmp_path)
    world.join("bobby", room)
    before = world.backup()
    world.fail_to_remove("bobby", room)
    assert world.inside("bobby", room)
    after = world.backup()
    world.remove("bobby", room)  # the retry has an entry and a time of its own
    failed, retried = [entry.payload for entry in world.entries() if entry.kind == "membership_revoked"]
    assert failed["membership_id"] == retried["membership_id"]
    assert failed["revoked_at"] < retried["revoked_at"]
    world.join("bobby", room)
    rejoined = world.backup()
    for backup in (before, after):
        summary = world.restore(backup)
        assert (world.inside("bobby", room), summary["members_to_check"]) == (False, [])
    # The database holds no trace of the failed one. Only an invitation is newer than it.
    summary = world.restore(rejoined)
    assert world.inside("bobby", room) == (room == "private")
    assert world.named(summary) == ([] if room == "private" else [world.key("bobby", room)])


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
    backups: list[Backup] = []
    seen: set[str] = set()
    # Mostly one member of one room, so that its histories cross often.
    usual = choice.choice(("private", "public"))

    def move() -> None:
        user, room = ("bobby", usual) if choice.random() < 0.8 else ("carol", "private")
        if not world.inside(user, room):
            world.join(user, room)
        elif choice.random() < 0.1:
            world.fail_to_remove(user, room)
        else:
            world.remove(user, room)
        if choice.random() < 0.1:
            world.prune()

    def restart() -> None:
        world.recording = choice.random() < 0.6
        world.released = choice.random() < 0.3

    for _ in range(choice.randint(1, 3)):
        restart()
        for _ in range(choice.randint(2, 4)):
            move()
            if choice.random() < 0.7:
                backups.append(world.backup())
        if backups and choice.random() < 0.3:
            compare(world, choice.choice(backups), seen)
    # Then every backup is served once, in any order, and goes its own way.
    for backup in choice.sample(backups, len(backups)):
        world.serve(backup)
        restart()
        move()
        backups.append(world.backup())
    for backup in choice.sample(backups, len(backups)):
        compare(world, backup, seen)
    return seen


def compare(world: Deployment, backup: Backup, seen: set[str]) -> None:
    removals = [entry for entry in world.entries() if entry.kind == "membership_revoked"]
    named = world.named(world.restore(backup))
    after, history = memberships(world.live), backup.history
    assert after.keys() <= backup.memberships.keys()
    for key, held in backup.memberships.items():
        about = [entry for entry in removals if (entry.payload["room_id"], entry.payload["member_id"]) == key]
        if key in after:
            # Right only if every removal was undone: this database applied it, or the
            # member was let in after it. Neither can be said of the held membership.
            for entry in about:
                assert entry.payload["membership_id"] != held, "a removed membership came back"
                assert entry.seq in history.applied or history.let_in[key] >= entry.seq, "silently kept"
            assert (after[key], key in named) == (held, False)
            seen.add("rejoined" if about else "member")
        elif any(entry.payload["membership_id"] == held for entry in about):
            assert key not in named
            seen.add("removed")
        else:
            assert key in named
            seen.add("named")
            unproven = [
                entry.seq for entry in about
                if entry.seq > history.reconciled and entry.seq not in history.tied
                and history.invited.get(key, 0) < entry.seq
            ]
            assert unproven, "every removal could be proven older"


def test_generated_histories_agree_with_the_model(tmp_path: Path) -> None:
    seen: set[str] = set()
    for seed in range(8):
        root = tmp_path / str(seed)
        root.mkdir()
        seen |= check_history(root, seed)
    assert seen == {"member", "rejoined", "removed", "named"}


# --- A removed leader is never left named (#836) ---------------------------------------


def test_a_replayed_removal_of_the_leader_ends_as_the_live_removal_does(tmp_path: Path) -> None:
    """The snapshot names bobby as leader; a later ledger entry revokes that membership."""
    world = Deployment(tmp_path)
    world.join("bobby", "public")
    world.trust("bobby", "public")
    world.hand_over("bobby", "public")
    world.wake("alice")
    room_id, removed = world.key("bobby", "public")
    assert named_leader(world.live, room_id) == removed
    backup = world.backup()

    world.leave("bobby", "public")
    live = roles(world.live, room_id)
    assert live[0] is not None and live[0] != removed

    summary = world.restore(backup)

    assert summary["applied_membership_revocations"] == 1
    assert removed not in members_of(world.live, room_id)
    leader = named_leader(world.live, room_id)
    assert leader is None or leader in members_of(world.live, room_id)
    assert roles(world.live, room_id) == live


def test_a_replayed_removal_without_a_successor_leaves_the_room_vacant(tmp_path: Path) -> None:
    """Nobody can succeed, so the room names nobody rather than a member who is gone."""
    world = Deployment(tmp_path)
    world.join("bobby", "public")
    world.trust("bobby", "public")
    world.hand_over("bobby", "public")
    world.leave("alice", "public")
    room_id, removed = world.key("bobby", "public")
    assert named_leader(world.live, room_id) == removed
    assert members_of(world.live, room_id) == {removed}
    backup = world.backup()

    world.leave("bobby", "public")
    live = roles(world.live, room_id)
    assert live[0] is None

    world.restore(backup)

    assert members_of(world.live, room_id) == set()
    assert named_leader(world.live, room_id) is None
    assert roles(world.live, room_id) == live


def test_a_removed_leader_who_joins_again_is_an_ordinary_member(tmp_path: Path) -> None:
    """An invitation after the restore admits the member again, and nothing more."""
    world = Deployment(tmp_path)
    world.join("bobby", "private")
    world.trust("bobby", "private")
    world.hand_over("bobby", "private")
    world.wake("alice")
    room_id, removed = world.key("bobby", "private")
    backup = world.backup()

    world.leave("bobby", "private")
    live = roles(world.live, room_id)

    world.restore(backup)
    assert removed not in members_of(world.live, room_id)
    assert named_leader(world.live, room_id) != removed
    assert roles(world.live, room_id) == live

    world.join("bobby", "private")

    assert world.inside("bobby", "private")
    assert named_leader(world.live, room_id) == live[0]
    assert named_leader(world.live, room_id) != removed


@pytest.mark.parametrize("recorded", [True, False])
def test_a_snapshot_that_already_lost_the_leader_is_put_right(tmp_path: Path, recorded: bool) -> None:
    """The replays see only the rows that are still there, so the room is put right at the end."""
    world = Deployment(tmp_path)
    world.join("bobby", "public")
    world.trust("bobby", "public")
    world.hand_over("bobby", "public")
    world.wake("alice")
    room_id, removed = world.key("bobby", "public")
    backup = world.backup()
    if recorded:
        world.leave("bobby", "public")  # the ledger entry of a removal the snapshot lacks
    lose_leader_row(backup.path, room_id, removed)

    summary = world.restore(backup)

    assert summary["applied_membership_revocations"] == 0
    leader = named_leader(world.live, room_id)
    assert leader is None or leader in members_of(world.live, room_id)
    assert leader == world.members["alice"][0]


def test_a_snapshot_whose_room_has_no_members_names_nobody(tmp_path: Path) -> None:
    """Nobody is left to succeed, so the room names nobody."""
    world = Deployment(tmp_path)
    world.join("bobby", "public")
    world.trust("bobby", "public")
    world.hand_over("bobby", "public")
    world.leave("alice", "public")
    room_id, removed = world.key("bobby", "public")
    backup = world.backup()
    lose_leader_row(backup.path, room_id, removed)

    world.restore(backup)

    assert members_of(world.live, room_id) == set()
    assert named_leader(world.live, room_id) is None


def test_a_vacant_room_is_filled_by_the_ranking_when_the_removed_leader_joins_again(
    tmp_path: Path,
) -> None:
    """The restore leaves no stale row, so the rejoin is an ordinary vacancy fill.

    With no eligible successor the room is vacant after the restore. The removed leader
    who joins again is then ranked like any other member, exactly as on the live Server:
    the leadership comes from the ranking, never from the row the restore took away.
    """
    world = Deployment(tmp_path)
    world.join("bobby", "public")
    world.trust("bobby", "public")
    world.hand_over("bobby", "public")
    world.leave("alice", "public")
    room_id, removed = world.key("bobby", "public")
    backup = world.backup()

    world.leave("bobby", "public")
    assert named_leader(world.live, room_id) is None
    world.wake("bobby")
    world.join("bobby", "public")
    live = roles(world.live, room_id)
    assert live[0] == removed

    world.restore(backup)
    assert named_leader(world.live, room_id) is None
    world.wake("bobby")
    world.join("bobby", "public")

    assert roles(world.live, room_id) == live


def test_a_replayed_removal_leaves_an_archived_room_alone(tmp_path: Path) -> None:
    """The live succession skips an archived room, and so does the replay of a removal.

    The leader left, rejoined, archived the room and the room log was pruned, so the entry
    for the membership he left proves nothing and is replayed over the one he holds; the
    later entry from the open history is replayed too. Neither may write a leadership line
    into the archived room.
    """
    world = Deployment(tmp_path)
    world.join("bobby", "public")
    world.trust("bobby", "public")
    world.hand_over("bobby", "public")
    room_id, removed = world.key("bobby", "public")
    world.leave("bobby", "public")
    world.join("bobby", "public")
    assert named_leader(world.live, room_id) == removed
    open_backup = world.backup()
    world.svc.archive_room(world.members["bobby"][1], room_id)
    world.prune()
    backup = world.backup()

    def state(database: Path) -> tuple:
        with closing(sqlite3.connect(database)) as connection:
            return (
                connection.execute(
                    "SELECT COUNT(*) FROM messages WHERE room_id = ?", (room_id,)
                ).fetchone()[0],
                connection.execute(
                    "SELECT COUNT(*) FROM room_log WHERE room_id = ?", (room_id,)
                ).fetchone()[0],
                connection.execute("SELECT COUNT(*) FROM inbox_events").fetchone()[0],
                tuple(connection.execute(
                    "SELECT leader_member_id, leadership_epoch FROM room_leadership WHERE room_id = ?",
                    (room_id,),
                ).fetchone()),
            )

    # Another history, in which the room is still open, writes the later revoke entry.
    world.serve(open_backup)
    world.leave("bobby", "public")
    before = state(backup.path)

    world.restore(backup)

    # The removal is applied; only the leadership line is not written into the archived room.
    assert removed not in members_of(world.live, room_id)
    assert state(world.live) == before


def without_the_final_sweep(monkeypatch: pytest.MonkeyPatch) -> None:
    """The sweep at the end of a restore repairs the same room; take it out of the way."""
    monkeypatch.setattr(Collaboration, "_repair_room_leadership", lambda *arguments, **fields: None)


def test_the_replayed_removal_hands_the_leader_on_by_itself(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the final sweep out of the way, the replay's own hand-over puts the room right."""
    world = Deployment(tmp_path)
    world.join("bobby", "public")
    world.trust("bobby", "public")
    world.hand_over("bobby", "public")
    world.wake("alice")
    room_id, removed = world.key("bobby", "public")
    backup = world.backup()
    world.leave("bobby", "public")
    live = roles(world.live, room_id)

    without_the_final_sweep(monkeypatch)
    summary = world.restore(backup)

    assert summary["applied_membership_revocations"] == 1
    assert removed not in members_of(world.live, room_id)
    leader = named_leader(world.live, room_id)
    assert leader is None or leader in members_of(world.live, room_id)
    assert roles(world.live, room_id) == live
