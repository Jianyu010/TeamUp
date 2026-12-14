"""Deputy and emergency-deputy leadership (docs/modules/leadership.md)."""

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import timedelta
from threading import Barrier

import pytest
from teamup_server.collaboration import (
    TEAMUP_MEMBER_ID,
    CollaborationError,
    _acting_room_leader,
    _member_available,
    _utc_micros,
)
from test_contract import (
    KEYS,
    api,
    enroll,
    error,
    get,
    heartbeat,
    join,
    member,
    post,
    room,
)
from test_room_leadership import Team, race

PASSWORD = "a sufficiently long password"


class Roles(Team):
    """A room led by ``original`` on account alice with helpers for other accounts."""

    def __init__(self, path):
        super().__init__(path)
        self.accounts: dict[str, str] = {}
        self.usernames: dict[str, str] = {}
        self.tokens: dict[str, str] = {"original": self.leader}

    def account(self, name):
        if name not in self.accounts:
            username = f"account{len(self.accounts)}"
            self.db.create_account(username, PASSWORD)
            self.accounts[name] = self.db.login(username, PASSWORD)["access_token"]
            self.usernames[name] = username
        return self.accounts[name]

    def add(self, name, account=None, *, beat=True, room_id=None, trusted=True):
        owner = "alice" if account == "alice" else self.account(account or f"acct-{name}")
        token = self.enroll(name, owner)
        target_room = room_id or self.room
        if trusted:
            self.trust_member_owner(token, target_room)
        if beat:  # A connected Client heartbeats before and after it joins.
            self.db.record_leadership_heartbeat(token)
        self.db.join_room(token, target_room)
        self.tokens[name] = token
        return token

    def beat(self, *names):
        for name in names:
            self.db.record_leadership_heartbeat(self.tokens[name])

    def tick(self, *available):
        """Let every heartbeat go stale, then refresh only ``available`` members."""
        self.now += timedelta(seconds=46)
        self.beat(*available)

    def leadership(self, name="original", room_id=None):
        room_id = room_id or self.room
        return next(r for r in self.db.list_rooms(self.tokens[name]) if r["room_id"] == room_id)["leadership"]

    def role_ids(self, room_id=None):
        projection = self.leadership(room_id=room_id)
        return tuple(
            (projection[key] or {}).get("member_id") for key in ("leader", "deputy", "emergency_deputy")
        )

    def membership(self, name, room_id=None):
        token = self.tokens[name]
        return next(
            r for r in self.db.list_rooms(token, include_membership=True)
            if r["room_id"] == (room_id or self.room)
        )["membership_id"]

    def appoint(self, name, *, by="original", epoch=None, room_id=None):
        room_id = room_id or self.room
        if epoch is None:
            epoch = self.leadership(by, room_id)["leadership_epoch"]
        return self.db.appoint_room_deputy(
            self.tokens[by], room_id, epoch, self.id(self.tokens[name]), self.membership(name, room_id)
        )

    def can_edit(self, name, room_id=None):
        return self.db.view_board(self.tokens[name], room_id or self.room)["can_edit"]

    def settle(self, *available):
        """Sweep, then let 61 s pass with ``available`` heartbeating, and sweep again, so
        debounced acting-leader and emergency-deputy entries are written."""
        self.db.sweep_room_leadership()
        for _ in range(2):
            self.now += timedelta(seconds=31)
            self.beat(*available)
            self.db.sweep_room_leadership()

    def rows(self):
        with closing(sqlite3.connect(self.path)) as connection:
            return connection.execute("SELECT * FROM room_leadership ORDER BY room_id").fetchall()


@pytest.fixture
def roles(tmp_path):
    return Roles(tmp_path / "deputies.sqlite3")


def test_projection_shape_and_member_roles(roles):
    leader = roles.id(roles.leader)
    projection = roles.leadership()
    assert projection == {
        "leadership_epoch": 1,
        "leader": {
            "member_id": leader, "role_description": "original",
            "description": "Working on implementation.", "available": False,
        },
        "deputy": None,
        "emergency_deputy": None,
        "acting_member_id": leader,
    }
    roles.beat("original")
    roles.add("helper")
    roles.db.set_room_responsibility(
        roles.login, roles.room, leader, roles.membership("original"), "Coordinates releases"
    )
    roles.appoint("helper")
    projection = roles.leadership()
    assert projection["leader"]["available"] is True
    assert projection["leader"]["description"] == "Coordinates releases"
    assert projection["deputy"] == {
        "member_id": roles.id(roles.tokens["helper"]), "role_description": "helper",
        "description": "Working on implementation.", "available": True, "source": "appointed",
    }
    summary = roles.db.list_rooms(roles.leader, include_membership=True)[0]
    assert summary["leadership"] == projection and summary["can_remove_members"] is True
    assert roles.db.list_rooms(roles.tokens["helper"], include_membership=True)[0]["can_remove_members"] is False
    members = {m["member_id"]: m["leadership_role"] for m in roles.db.room_members(roles.leader, roles.room)}
    assert members == {leader: "leader", roles.id(roles.tokens["helper"]): "deputy"}


def test_vacant_leadership_projects_a_null_leader(roles):
    roles.add("peer", beat=False)
    roles.db.leave_room(roles.leader, roles.room)
    projection = roles.leadership("peer")
    assert projection["leader"] is None and projection["acting_member_id"] is None


def test_automatic_deputy_at_the_sixth_member_excludes_the_leaders_account(roles):
    roles.beat("original")
    roles.add("Sibling Lead", "alice")  # Same account as the leader: never a deputy.
    for index in range(3):
        roles.add(f"worker{index}")
    assert roles.leadership()["deputy"] is None  # Five members.
    roles.add("QA Lead")
    deputy = roles.leadership()["deputy"]
    assert (deputy["member_id"], deputy["source"]) == (roles.id(roles.tokens["QA Lead"]), "auto")
    epoch = roles.leadership()["leadership_epoch"]
    assert epoch == 1
    # Dropping to five members keeps the deputy.
    roles.db.leave_room(roles.tokens["worker0"], roles.room)
    assert roles.leadership()["deputy"]["member_id"] == deputy["member_id"]


def test_automatic_deputy_waits_for_an_available_candidate(roles):
    for index in range(5):
        roles.add(f"worker{index}", beat=False)
    assert roles.leadership()["deputy"] is None
    roles.db.sweep_room_leadership()
    assert roles.leadership()["deputy"] is None
    roles.beat("worker3")
    assert roles.db.sweep_room_leadership() is False
    deputy = roles.leadership()["deputy"]
    assert (deputy["member_id"], deputy["source"]) == (roles.id(roles.tokens["worker3"]), "auto")


def test_appointment_errors_retries_and_epoch(roles):
    roles.add("helper")
    roles.add("other")
    roles.add("sibling", "alice")
    roles.add("offline", beat=False)
    helper = roles.id(roles.tokens["helper"])
    with pytest.raises(CollaborationError, match="forbidden"):
        roles.appoint("other", by="helper")
    with pytest.raises(CollaborationError, match="conflict"):
        roles.appoint("helper", epoch=2)
    for name in ("sibling", "original"):
        with pytest.raises(CollaborationError, match="conflict"):
            roles.appoint(name)
    with pytest.raises(CollaborationError, match="conflict"):
        roles.db.appoint_room_deputy(roles.leader, roles.room, 1, helper, "0" * 32)
    with pytest.raises(CollaborationError, match="invalid_request"):
        roles.db.appoint_room_deputy(roles.leader, roles.room, 0, helper, roles.membership("helper"))
    first = roles.appoint("helper")
    assert roles.appoint("helper") == first
    assert first["leadership_epoch"] == 1 and first["deputy"]["member_id"] == helper
    # Availability is not required for an explicit pick, and it replaces the deputy.
    offline = roles.appoint("offline")["deputy"]
    assert (offline["member_id"], offline["available"], offline["source"]) == (
        roles.id(roles.tokens["offline"]), False, "appointed",
    )
    # A member that left cannot be appointed, even with its old membership ID.
    stale = roles.membership("other")
    roles.db.leave_room(roles.tokens["other"], roles.room)
    with pytest.raises(CollaborationError, match="not_found|conflict"):
        roles.db.appoint_room_deputy(roles.leader, roles.room, 1, roles.id(roles.tokens["other"]), stale)


def test_appointment_replaces_an_automatic_deputy(roles):
    for index in range(4):
        roles.add(f"worker{index}")
    roles.add("Chief Lead")
    assert roles.leadership()["deputy"]["source"] == "auto"
    deputy = roles.appoint("worker2")["deputy"]
    assert (deputy["member_id"], deputy["source"]) == (roles.id(roles.tokens["worker2"]), "appointed")


@pytest.mark.parametrize(
    ("available", "authorized", "acting"),
    [
        # Only the acting privileged leader/deputy holds privileged writes (#289);
        # emergency deputy acts for coordination only, never privileged writes.
        (("original", "deputy", "spare"), {"original"}, "original"),
        (("original",), {"original"}, "original"),
        (("deputy", "spare"), {"deputy"}, "deputy"),
        (("spare",), {"original"}, "spare"),
        ((), {"original"}, "original"),  # Nobody is available: the leader acts nominally.
    ],
)
def test_authority_follows_availability(roles, available, authorized, acting):
    roles.add("deputy")
    roles.add("spare")
    roles.add("bystander", beat=False)
    roles.appoint("deputy")
    roles.tick(*available)
    roles.settle(*available)
    for name in ("original", "deputy", "spare", "bystander"):
        assert roles.can_edit(name) is (name in authorized), name
    projection = roles.leadership()
    assert projection["acting_member_id"] == roles.id(roles.tokens[acting])
    assert projection["leader"]["member_id"] == roles.id(roles.leader)  # Never replaced.
    with closing(roles.db._connect()) as connection:
        now = _utc_micros(roles.now)
        assert _acting_room_leader(connection, roles.room, now) == roles.id(roles.tokens[acting])
        assert _member_available(connection, roles.room, roles.id(roles.leader), now) is (
            "original" in available
        )
    # A returning leader takes effect immediately, before any sweep.
    roles.beat("original")
    assert roles.can_edit("deputy") is False and roles.can_edit("spare") is False


def test_acting_roles_cannot_hand_off_appoint_or_remove_the_leader_or_deputy(roles):
    roles.add("deputy")
    roles.add("spare")
    roles.add("member")
    roles.appoint("deputy")
    roles.tick("deputy", "spare", "member")
    roles.settle("deputy", "spare", "member")
    assert roles.can_edit("deputy")
    deputy = roles.tokens["deputy"]
    with pytest.raises(CollaborationError, match="forbidden"):
        roles.db.room_leadership_candidates(deputy, roles.room)
    with pytest.raises(CollaborationError, match="forbidden"):
        roles.db.handoff_room_leadership(deputy, roles.room, 1, "auto")
    with pytest.raises(CollaborationError, match="forbidden"):
        roles.appoint("spare", by="deputy")
    with pytest.raises(CollaborationError, match="forbidden"):
        roles.db.remove_room_member(deputy, roles.room, roles.id(roles.leader), roles.membership("original"))
    # The acting deputy removes an ordinary member and publishes the Board.
    removed = roles.db.remove_room_member(
        deputy, roles.room, roles.id(roles.tokens["member"]), roles.membership("member")
    )
    assert removed["member_id"] == roles.id(roles.tokens["member"])
    assert roles.db.publish_board(deputy, roles.room, 1, "rules", "protocol")["version"] == 2
    # With the deputy also away, the emergency deputy acts but cannot remove the deputy.
    roles.tick("spare")
    roles.settle("spare")
    assert roles.leadership()["emergency_deputy"]["member_id"] == roles.id(roles.tokens["spare"])
    with pytest.raises(CollaborationError, match="forbidden"):
        roles.db.remove_room_member(
            roles.tokens["spare"], roles.room, roles.id(deputy), roles.membership("deputy")
        )
    # A deputy that is not acting has no leader authority.
    roles.beat("original", "deputy")
    with pytest.raises(CollaborationError, match="forbidden"):
        roles.db.publish_board(deputy, roles.room, 2, "rules", "protocol")
    with pytest.raises(CollaborationError, match="forbidden"):
        roles.db.archive_room(deputy, roles.room)


@pytest.mark.parametrize("departure", ["leave", "retire", "disable"])
def test_succession_prefers_an_available_deputy(roles, departure):
    roles.add("Chief Lead")  # Ranked first, but the deputy succeeds.
    roles.add("deputy")
    roles.appoint("deputy")
    if departure == "leave":
        roles.db.leave_room(roles.leader, roles.room)
    elif departure == "retire":
        roles.db.retire_self(roles.leader)
    else:
        roles.db.disable_account("alice")
    projection = roles.leadership("deputy")
    assert projection["leader"]["member_id"] == roles.id(roles.tokens["deputy"])
    assert projection["deputy"] is None and projection["leadership_epoch"] == 2
    # The earlier deputy_assigned notice stays; the succession adds leadership_assigned.
    kinds = [n["kind"] for n in roles.db.room_notices(roles.tokens["deputy"])["notices"]]
    assert kinds == ["deputy_assigned", "leadership_assigned"]


def test_succession_ranks_when_the_deputy_is_unavailable(roles):
    roles.add("Chief Lead")
    roles.add("deputy", beat=False)
    roles.appoint("deputy")
    roles.db.leave_room(roles.leader, roles.room)
    projection = roles.leadership("deputy")
    assert projection["leader"]["member_id"] == roles.id(roles.tokens["Chief Lead"])
    assert projection["deputy"]["member_id"] == roles.id(roles.tokens["deputy"])


def test_succession_through_the_deputy_reassigns_an_automatic_deputy(roles):
    for index in range(4):
        roles.add(f"worker{index}")
    roles.add("deputy")
    roles.appoint("deputy")
    roles.db.leave_room(roles.leader, roles.room)
    # Five members remain, so no automatic deputy yet.
    assert roles.leadership("deputy")["deputy"] is None
    roles.add("QA Lead")
    deputy = roles.leadership("deputy")["deputy"]
    assert (deputy["member_id"], deputy["source"]) == (roles.id(roles.tokens["QA Lead"]), "auto")


@pytest.mark.parametrize("cause", ["leave", "removed", "retired", "disabled", "became_leader", "leader_account"])
def test_deputy_clearing_rules(roles, cause):
    roles.add("deputy", "dep-account")
    roles.add("sibling", "dep-account")
    roles.add("peer")
    roles.appoint("deputy")
    deputy = roles.tokens["deputy"]
    if cause == "leave":
        roles.db.leave_room(deputy, roles.room)
    elif cause == "removed":
        roles.beat("original")  # Removal needs the acting leader.
        roles.db.remove_room_member(roles.leader, roles.room, roles.id(deputy), roles.membership("deputy"))
    elif cause == "retired":
        roles.db.retire_self(deputy)
    elif cause == "disabled":
        roles.db.disable_account(roles.usernames["dep-account"])
    else:
        target = "deputy" if cause == "became_leader" else "sibling"
        row = next(
            r for r in roles.candidates()["candidates"] if r["member_id"] == roles.id(roles.tokens[target])
        )
        roles.handoff(1, "choose", member_id=row["member_id"], membership_id=row["membership_id"])
    assert roles.leadership("peer")["deputy"] is None


def test_an_unavailable_deputy_stays_deputy(roles):
    roles.add("deputy")
    roles.appoint("deputy")
    roles.tick("original")
    roles.settle("original")
    deputy = roles.leadership()["deputy"]
    assert deputy["member_id"] == roles.id(roles.tokens["deputy"]) and deputy["available"] is False


def test_emergency_deputy_is_sticky_and_recalculated(roles):
    roles.add("deputy")
    roles.add("sibling Lead", "alice")  # Leader's account: never emergency deputy.
    roles.add("helper")
    roles.add("Chief Lead", beat=False)
    roles.appoint("deputy")
    roles.tick("helper", "sibling Lead")
    roles.settle("helper", "sibling Lead")
    helper, chief = roles.id(roles.tokens["helper"]), roles.id(roles.tokens["Chief Lead"])
    assert roles.role_ids()[2] == helper
    # A higher-ranked member becoming available does not displace the sticky choice.
    roles.beat("Chief Lead")
    roles.db.sweep_room_leadership()
    assert roles.role_ids()[2] == helper
    # An unavailable choice stays (without acting) until it has been away for 60 seconds …
    roles.tick("Chief Lead", "sibling Lead")
    roles.db.sweep_room_leadership()
    assert roles.role_ids()[2] == helper
    assert roles.leadership()["acting_member_id"] == roles.id(roles.leader)
    roles.now += timedelta(seconds=30)
    roles.beat("Chief Lead", "sibling Lead")
    roles.db.sweep_room_leadership()
    assert roles.role_ids()[2] == helper
    # … and the sweep then recalculates it.
    roles.now += timedelta(seconds=31)
    roles.beat("Chief Lead", "sibling Lead")
    roles.db.sweep_room_leadership()
    assert roles.role_ids()[2] == chief
    assert roles.leadership()["acting_member_id"] == chief
    # Once the deputy is back it acts at once; the emergency deputy is cleared after 60 s.
    roles.beat("deputy")
    assert roles.leadership()["acting_member_id"] == roles.id(roles.tokens["deputy"])
    roles.db.sweep_room_leadership()
    assert roles.role_ids()[2] == chief
    roles.settle("deputy", "Chief Lead")
    with closing(sqlite3.connect(roles.path)) as connection:
        stored = connection.execute(
            "SELECT emergency_member_id FROM room_leadership WHERE room_id = ?", (roles.room,)
        ).fetchone()[0]
    assert stored is None


def test_emergency_deputy_exists_without_any_deputy(roles):
    roles.add("helper")
    roles.tick("helper")
    roles.settle("helper")
    assert roles.role_ids() == (roles.id(roles.leader), None, roles.id(roles.tokens["helper"]))
    assert not roles.can_edit("helper")  # Emergency deputy is coordination-only (#289).
    assert roles.leadership()["acting_member_id"] == roles.id(roles.tokens["helper"])


def test_sweep_is_bounded_and_idempotent(roles):
    for index in range(105):
        roles.db.create_room(roles.leader, f"room {index}", None, None)
    assert roles.db.sweep_room_leadership() is True
    assert roles.db.sweep_room_leadership() is False
    before = roles.rows()
    for _ in range(3):
        assert roles.db.sweep_room_leadership() in (True, False)
    assert roles.rows() == before


def test_acting_leader_changes_are_recorded_by_the_sweep_after_60_seconds(roles):
    roles.add("helper")
    roles.beat("original")
    roles.db.sweep_room_leadership()

    def recorded():
        with closing(sqlite3.connect(roles.path)) as connection:
            return connection.execute(
                "SELECT acting_member_id FROM room_leadership WHERE room_id = ?", (roles.room,)
            ).fetchone()[0]

    helper = roles.id(roles.tokens["helper"])
    roles.settle("original", "helper")  # The deputy is missing, so helper becomes emergency.
    assert recorded() == roles.id(roles.leader)
    roles.tick("helper")
    roles.db.sweep_room_leadership()
    # Coordination acting leader follows live state at once; emergency deputy never gets privileged writes.
    assert roles.leadership()["acting_member_id"] == helper and not roles.can_edit("helper")
    assert recorded() == roles.id(roles.leader)
    roles.now += timedelta(seconds=30)
    roles.beat("helper")
    roles.db.sweep_room_leadership()
    assert recorded() == roles.id(roles.leader)
    roles.now += timedelta(seconds=31)
    roles.beat("helper")
    roles.db.sweep_room_leadership()
    assert recorded() == helper
    roles.beat("original")
    roles.settle("original", "helper")
    assert recorded() == roles.id(roles.leader)


def test_a_flapping_acting_leader_writes_no_room_log_entries(roles):
    roles.add("helper")
    roles.beat("original")
    roles.settle("original", "helper")

    def acting_entries():
        with closing(sqlite3.connect(roles.path)) as connection:
            return connection.execute(
                "SELECT COUNT(*) FROM room_log WHERE kind IN ('acting_leader_changed', 'emergency_deputy_changed')"
            ).fetchone()[0]

    before = acting_entries()
    for _ in range(6):
        roles.tick("helper")  # The leader drops out for one sweep …
        roles.db.sweep_room_leadership()
        roles.beat("original")  # … and is back before 60 seconds pass.
        roles.db.sweep_room_leadership()
    assert acting_entries() == before


def test_lease_offer_goes_to_the_acting_leader(roles):
    child = roles.db.create_linked_room(
        roles.leader, roles.room, "Child", None, None, "since_joining", "lease"
    )
    room_id = child["room_id"]
    roles.add("deputy", room_id=room_id)
    roles.appoint("deputy", room_id=room_id)
    roles.now += timedelta(hours=4, minutes=45)
    roles.beat("deputy")
    roles.db.maintain_rooms()

    def offers(name):
        return [
            n for n in roles.db.room_notices(roles.tokens[name])["notices"]
            if n["kind"] == "child_lease_due" and n["room_id"] == room_id
        ]

    assert len(offers("deputy")) == 1 and offers("original") == []
    renewed = roles.db.extend_room_lease(roles.tokens["deputy"], room_id, 60, child["expires_at"])
    assert renewed["expires_at"] != child["expires_at"]
    # A new window: the leader is back, so the leader receives the new offer.
    roles.now += timedelta(seconds=60)
    roles.beat("original", "deputy")
    roles.db.maintain_rooms()
    [offer] = offers("original")
    assert offer["expires_at"] == renewed["expires_at"]
    # The acting leader changes during the window: the deputy receives the offer too,
    # and the leader's earlier notice stays readable.
    roles.tick("deputy")
    roles.db.maintain_rooms()
    # Only the offer for the current lease is listed; the first one is stale.
    assert [n["expires_at"] for n in offers("deputy")] == [renewed["expires_at"]]
    assert offers("original") == [offer]
    # A repeated pass sends nothing new.
    count = len(offers("deputy"))
    roles.db.maintain_rooms()
    assert len(offers("deputy")) == count


def test_candidates_list_only_available_members(roles):
    roles.add("online")
    roles.add("offline", beat=False)
    assert [r["member_id"] for r in roles.candidates()["candidates"]] == [roles.id(roles.tokens["online"])]


def test_concurrent_appointment_and_departure_never_leave_a_departed_deputy(roles):
    roles.add("deputy")
    roles.add("other")
    membership = roles.membership("deputy")
    deputy = roles.id(roles.tokens["deputy"])
    together = Barrier(2)
    with ThreadPoolExecutor(max_workers=2) as pool:
        appointing = pool.submit(
            race, together, lambda: roles.db.appoint_room_deputy(roles.leader, roles.room, 1, deputy, membership)
        )
        leaving = pool.submit(race, together, lambda: roles.db.leave_room(roles.tokens["deputy"], roles.room))
        appointed, left = appointing.result(), leaving.result()
    assert left == {"room_id": roles.room}
    assert appointed == "conflict" or isinstance(appointed, dict)
    assert roles.leadership()["deputy"] is None


def test_concurrent_appointments_settle_on_one_deputy(roles):
    roles.add("first")
    roles.add("second")
    together = Barrier(2)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(
            lambda name: race(together, lambda: roles.appoint(name, epoch=1)), ("first", "second")
        ))
    assert all(isinstance(result, dict) for result in results)
    assert roles.leadership()["deputy"]["member_id"] in {
        roles.id(roles.tokens["first"]), roles.id(roles.tokens["second"])
    }


def test_upgrade_adds_role_columns_once(roles):
    roles.add("deputy")
    roles.appoint("deputy")
    with closing(sqlite3.connect(roles.path)) as connection, connection:
        connection.execute("ALTER TABLE room_leadership DROP COLUMN emergency_member_id")
    for _ in range(2):
        roles.restart()
    assert roles.leadership()["deputy"]["member_id"] == roles.id(roles.tokens["deputy"])


def test_deputy_route(tmp_path):
    with api(tmp_path / "routes.sqlite3") as client:
        for label, owner in (("sender", "alice"), ("target", "bob"), ("sibling", "alice"), ("reader", "bob")):
            assert enroll(client, label, owner=owner).status_code == 200
        path = room(client)
        join(client, "target", path)
        join(client, "sibling", path)
        deputy = f"{path}/leadership/deputy"
        rooms = get(client, "target", "/rooms").json()["rooms"]
        membership = get(client, "target", "/rooms?include_membership=true").json()["rooms"][0]["membership_id"]
        assert rooms[0]["leadership"]["leader"]["member_id"] == member(client, "sender")
        target = member(client, "target")
        body = {"leadership_epoch": 1, "member_id": target, "membership_id": membership}
        for invalid in (
            {"leadership_epoch": 1, "member_id": target},
            {**body, "leadership_epoch": 0},
            {**body, "membership_id": "x"},
            {**body, "extra": 1},
        ):
            error(post(client, "sender", deputy, json=invalid), 422, "invalid_request")
        error(post(client, "target", deputy, json=body), 403, "forbidden")
        error(post(client, "reader", deputy, json=body), 404, "not_found")
        error(post(client, "sender", deputy, json={**body, "leadership_epoch": 2}), 409, "conflict")
        sibling = get(client, "sibling", "/rooms?include_membership=true").json()["rooms"][0]
        error(post(client, "sender", deputy, json={
            "leadership_epoch": 1, "member_id": member(client, "sibling"),
            "membership_id": sibling["membership_id"],
        }), 409, "conflict")
        heartbeat(client, "target")
        # Add bob's account to the trusted pool before appointing target as deputy (#289).
        pool = get(client, "sender", f"{path}/trusted-pool").json()
        bob_owner = next(c["owner_id"] for c in pool["candidate_accounts"] if c["username"] == "bob")
        prop = post(
            client, "sender", f"{path}/trusted-pool/proposals",
            json={"policy_revision": pool["policy_revision"], "add_owner_ids": [bob_owner]},
        ).json()
        assert client.post(
            f"/v1/account{path}/trusted-pool/proposals/{prop['proposal_id']}/confirm",
            headers={"Authorization": f"Bearer {client._teamup_accounts['alice']}"},
            json={"policy_revision": prop["policy_revision"], "add_owner_ids": [bob_owner]},
        ).status_code == 200
        response = post(client, "sender", deputy, json=body)
        assert response.status_code == 200, response.text
        receipt = response.json()
        assert set(receipt) == {"leadership_epoch", "leader", "deputy", "emergency_deputy", "acting_member_id"}
        assert receipt["deputy"]["member_id"] == target and receipt["deputy"]["source"] == "appointed"
        assert post(client, "sender", deputy, json=body).json() == receipt
        roles = {
            row["member_id"]: row["leadership_role"]
            for row in get(client, "sender", f"{path}/members").json()["members"]
        }
        assert roles[target] == "deputy" and roles[member(client, "sender")] == "leader"
        assert get(client, "sender", "/rooms").json()["rooms"][0]["leadership"] == receipt


def test_role_changes_write_room_log_entries_with_contract_reasons(roles):
    def entries():
        with closing(sqlite3.connect(roles.path)) as connection:
            rows = connection.execute(
                "SELECT kind, detail FROM room_log WHERE room_id = ? ORDER BY log_id", (roles.room,)
            ).fetchall()
        return [
            (kind, detail["reason"], detail.get("source"))
            for kind, detail in ((kind, json.loads(text)) for kind, text in rows)
            if kind.endswith("_changed") and kind != "trusted_pool_changed"
        ]

    roles.beat("original")
    roles.add("deputy")
    roles.add("spare")
    roles.settle("original", "deputy", "spare")  # An emergency deputy after a 60 s hold.
    roles.appoint("deputy")
    assert ("deputy_changed", "appointed", "appointed") in entries()
    roles.tick("spare")
    roles.settle("spare")  # The emergency deputy appears after a 60 s hold …
    roles.settle("spare")  # … and the sweep records it as acting leader 60 s later.
    assert ("emergency_deputy_changed", "deputy_unavailable", None) in entries()
    # The leader was already acting only nominally when the emergency deputy appeared.
    assert ("acting_leader_changed", "emergency_deputy_available", None) in entries()
    roles.beat("deputy")
    roles.settle("spare", "deputy")
    assert ("emergency_deputy_changed", "deputy_available", None) in entries()
    assert ("acting_leader_changed", "deputy_available", None) in entries()
    roles.beat("original")
    roles.settle("spare", "deputy", "original")
    assert entries()[-1] == ("acting_leader_changed", "leader_available", None)
    count = len(entries())
    roles.settle("spare", "deputy", "original")
    assert len(entries()) == count  # A correct room writes nothing.
    roles.db.leave_room(roles.leader, roles.room)
    later = entries()[count:]
    assert ("leadership_changed", "left", None) in later
    assert ("deputy_changed", "became_leader", "cleared") in later
    roles.settle("spare", "deputy")
    assert ("acting_leader_changed", "leadership_changed", None) in entries()[count:]
    with closing(sqlite3.connect(roles.path)) as connection:
        detail = json.loads(connection.execute(
            "SELECT detail FROM room_log WHERE kind = 'deputy_changed' ORDER BY log_id LIMIT 1"
        ).fetchone()[0])
    assert set(detail) == {"from", "to", "source", "reason", "leadership_epoch"}


def test_deputy_changes_post_system_lines(roles):
    roles.add("deputy")
    roles.add("helper")
    roles.ack(roles.leader)
    roles.appoint("deputy")
    roles.appoint("deputy")  # An idempotent retry posts nothing.
    roles.db.leave_room(roles.tokens["deputy"], roles.room)
    texts = [
        m["text"] for m in roles.db.history(roles.leader, roles.room, 0, 50)["messages"]
        if m["sender_member_id"] == TEAMUP_MEMBER_ID and m.get("system", {}).get("kind") == "deputy_changed"
    ]
    assert texts == [
        "TeamUp: deputy is now the deputy (appointed by original).",
        "TeamUp: this room has no deputy.",
    ]
    # Emergency-deputy and acting-leader changes write no chat line.
    roles.tick("helper")
    roles.settle("helper")
    kinds = {
        m.get("system", {}).get("kind")
        for m in roles.db.history(roles.leader, roles.room, 0, 50)["messages"]
    }
    assert kinds <= {None, "deputy_changed", "leadership_changed", "board_published"}


def test_a_deaf_member_is_not_available(roles):
    roles.add("deputy")
    roles.add("spare")
    roles.appoint("deputy")
    roles.tick("spare")
    for _ in range(3):
        roles.db.record_leadership_heartbeat(
            roles.tokens["deputy"], reachability={"state": "disabled", "rooms": None}
        )
        roles.beat("spare")
        roles.db.sweep_room_leadership()
        roles.now += timedelta(seconds=31)
    roles.beat("spare")
    roles.db.record_leadership_heartbeat(
        roles.tokens["deputy"], reachability={"state": "disabled", "rooms": None}
    )
    projection = roles.leadership()
    assert projection["deputy"]["available"] is False
    assert projection["emergency_deputy"]["member_id"] == roles.id(roles.tokens["spare"])
    assert projection["acting_member_id"] == roles.id(roles.tokens["spare"])
    # A report that admits only another room is deaf here too; a ready report restores it.
    roles.db.record_leadership_heartbeat(
        roles.tokens["deputy"], reachability={"state": "ready", "rooms": [roles.room]}
    )
    roles.db.sweep_room_leadership()
    assert roles.leadership()["acting_member_id"] == roles.id(roles.tokens["deputy"])
    # The emergency deputy stays stored (not acting) until the deputy has been back 60 s.
    assert roles.leadership()["emergency_deputy"]["member_id"] == roles.id(roles.tokens["spare"])
    roles.settle("spare", "deputy")
    assert roles.leadership()["emergency_deputy"] is None


@pytest.mark.parametrize("change", ["appointed_deputy", "leader_account"])
def test_emergency_deputy_is_replaced_in_the_same_transaction_as_a_role_change(roles, change):
    roles.add("deputy", beat=False)
    roles.add("Helper Lead", "helper-account")  # Ranked first for emergency deputy.
    roles.add("sibling", "helper-account")
    roles.add("other")
    roles.tick("Helper Lead", "other", "sibling")
    roles.settle("Helper Lead", "other", "sibling")
    helper = roles.id(roles.tokens["Helper Lead"])
    assert roles.role_ids()[2] == helper
    if change == "appointed_deputy":
        roles.beat("original")
        roles.appoint("Helper Lead")  # The emergency deputy becomes the deputy …
    else:
        row = next(r for r in roles.candidates()["candidates"] if r["member_id"] == roles.id(roles.tokens["sibling"]))
        roles.handoff(1, "choose", member_id=row["member_id"], membership_id=row["membership_id"])
    with closing(sqlite3.connect(roles.path)) as connection:
        stored = connection.execute(
            "SELECT emergency_member_id FROM room_leadership WHERE room_id = ?", (roles.room,)
        ).fetchone()[0]
        detail = json.loads(connection.execute(
            "SELECT detail FROM room_log WHERE room_id = ? AND kind = 'emergency_deputy_changed' "
            "ORDER BY log_id DESC LIMIT 1", (roles.room,)
        ).fetchone()[0])
    assert detail["from"] == helper
    reason = detail["reason"]
    # … or now shares the leader's account, and is recalculated without waiting for a sweep.
    if change == "appointed_deputy":
        # The new deputy is available, so no emergency deputy is needed at all.
        assert (stored, reason) == (None, "ineligible")
    else:
        # The deputy is still away, so the next available candidate replaces it.
        assert (stored, reason) == (roles.id(roles.tokens["other"]), "leadership_changed")


def _log(roles, kind):
    with closing(sqlite3.connect(roles.path)) as connection:
        rows = connection.execute(
            "SELECT detail FROM room_log WHERE room_id = ? AND kind = ? ORDER BY log_id", (roles.room, kind)
        ).fetchall()
    return [json.loads(row[0]) for row in rows]


def test_emergency_deputy_transitions_wait_for_a_60_second_hold(roles):
    roles.add("deputy")
    roles.add("helper")
    roles.appoint("deputy")
    roles.tick("helper")  # Leader and deputy are now unavailable.
    roles.db.sweep_room_leadership()
    assert roles.role_ids()[2] is None  # Create only after the deputy has been away 60 s.
    roles.now += timedelta(seconds=59)
    roles.beat("helper")
    roles.db.sweep_room_leadership()
    assert roles.role_ids()[2] is None
    roles.now += timedelta(seconds=2)
    roles.beat("helper")
    roles.db.sweep_room_leadership()
    helper = roles.id(roles.tokens["helper"])
    assert roles.role_ids()[2] == helper
    assert _log(roles, "emergency_deputy_changed")[-1]["reason"] == "deputy_unavailable"
    # A deputy that flaps back for less than 60 s does not clear it.
    roles.beat("deputy", "helper")
    roles.db.sweep_room_leadership()
    roles.tick("helper")
    roles.db.sweep_room_leadership()
    assert roles.role_ids()[2] == helper
    # Its membership ending recalculates at once, without a hold.
    roles.db.leave_room(roles.tokens["helper"], roles.room)
    assert roles.role_ids()[2] is None
    assert _log(roles, "emergency_deputy_changed")[-1]["reason"] == "ineligible"


def test_acting_leader_reasons_cover_emergency_and_role_changes(roles):
    roles.add("helper")
    roles.add("deputy")
    roles.settle("original", "helper", "deputy")
    # No deputy yet: helper is emergency deputy. Everyone leaves but the emergency deputy.
    assert roles.role_ids()[2] is not None
    emergency = roles.role_ids()[2]
    name = next(n for n, t in roles.tokens.items() if roles.id(t) == emergency)
    roles.tick(name)
    roles.settle(name)
    assert _log(roles, "acting_leader_changed")[-1]["reason"] == "leader_unavailable"
    # The emergency deputy drops out too: the leader acts nominally.
    roles.tick()
    roles.settle()
    assert _log(roles, "acting_leader_changed")[-1]["reason"] == "emergency_deputy_unavailable"
    # It comes back while the leader is still away.
    roles.beat(name)
    roles.settle(name)  # Recreated after the hold …
    roles.settle(name)  # … and recorded as acting 60 s later.
    assert _log(roles, "acting_leader_changed")[-1]["reason"] == "emergency_deputy_available"
    # The leader appoints a deputy; the acting emergency deputy loses its role.
    other = "deputy" if name == "helper" else "helper"
    roles.beat("original", other, name)
    roles.appoint(other)
    roles.tick(other)
    roles.settle(other)
    assert _log(roles, "acting_leader_changed")[-1]["reason"] in {"role_changed", "deputy_available"}


DEAF = {"state": "no_driver", "rooms": None}


def deaf_beat(roles, name="original", report=DEAF):
    roles.db.record_leadership_heartbeat(roles.tokens[name], reachability=report)


def leader_deaf_since(roles):
    with closing(sqlite3.connect(roles.path)) as connection:
        return connection.execute(
            "SELECT leader_deaf_since FROM room_leadership WHERE room_id = ?", (roles.room,)
        ).fetchone()[0]


def test_a_deaf_leader_gets_one_notice_and_a_log_entry_when_the_grace_starts(roles):
    roles.add("peer")
    deaf_beat(roles)
    roles.db.sweep_room_leadership()
    since = leader_deaf_since(roles)
    assert since is not None
    [notice] = [n for n in roles.db.room_notices(roles.leader)["notices"] if n["kind"] == "leadership_at_risk"]
    assert roles.room in notice["text"] and "30 minutes" in notice["text"]
    [entry] = _log(roles, "leader_deaf")
    assert set(entry) == {"since", "grace_until"}
    # Later sweeps inside the grace write nothing more and keep the leader.
    roles.now += timedelta(minutes=10)
    deaf_beat(roles)
    roles.beat("peer")
    roles.db.sweep_room_leadership()
    assert leader_deaf_since(roles) == since
    assert len(_log(roles, "leader_deaf")) == 1
    assert roles.role_ids()[0] == roles.id(roles.leader)


@pytest.mark.parametrize(
    ("report", "blocker", "action"),
    [
        (
            {"state": "disabled", "rooms": []},
            "wake is turned off for this session or its wake permission admits no rooms",
            "teamup-client wake --room {room}",
        ),
        (
            {"state": "ready", "rooms": ["00000000-0000-4000-8000-0000000000ff"]},
            "this room is not in the session's wake permission",
            "teamup-client wake --room {room}",
        ),
        (DEAF, "nothing is attached that TeamUp could wake", "Reopen or resume the harness"),
        (
            {"state": "restricted", "rooms": None},
            "wake admits only selected senders",
            "remove the sender restriction",
        ),
        (
            {"state": "failing", "rooms": None},
            "the last 3 wake attempts failed",
            "Check that the harness session is running and can accept input",
        ),
    ],
    ids=["no-grant", "room-excluded", "no-driver", "restricted", "failing"],
)
def test_leadership_at_risk_names_the_blocker_and_the_action_that_clears_it(
    roles, report, blocker, action
):
    """#336: a bound leader with wake connected but no room grant learns the real blocker."""
    roles.add("peer")
    deaf_beat(roles, report=report)
    roles.db.sweep_room_leadership()
    [notice] = [
        n for n in roles.db.room_notices(roles.leader)["notices"] if n["kind"] == "leadership_at_risk"
    ]
    text = notice["text"]
    assert blocker in text
    assert action.format(room=roles.room) in text
    assert "teamup_connect_wake alone does not grant room wake permission" in text
    assert "Enable wake for this room" not in text


@pytest.mark.parametrize("recovery", ["reachable", "offline"])
def test_the_deaf_grace_restarts_when_the_leader_is_reachable_or_offline(roles, recovery):
    roles.add("peer")
    deaf_beat(roles)
    roles.db.sweep_room_leadership()
    roles.now += timedelta(minutes=20)
    if recovery == "reachable":
        deaf_beat(roles, report={"state": "ready", "rooms": None})
    # Offline: no heartbeat for 20 minutes, so the leader is offline and protected.
    roles.beat("peer")
    roles.db.sweep_room_leadership()
    assert leader_deaf_since(roles) is None
    roles.now += timedelta(minutes=1)
    deaf_beat(roles)
    roles.beat("peer")
    roles.db.sweep_room_leadership()  # A new grace starts here …
    roles.now += timedelta(minutes=20)
    deaf_beat(roles)
    roles.beat("peer")
    roles.db.sweep_room_leadership()
    assert roles.role_ids()[0] == roles.id(roles.leader)  # … so 41 minutes in, it still leads.


def test_a_leader_deaf_for_the_grace_hands_leadership_to_the_deputy(roles):
    roles.add("Chief Lead")  # Ranked first, but the deputy succeeds.
    roles.add("deputy")
    roles.appoint("deputy")
    deaf_beat(roles)
    roles.db.sweep_room_leadership()
    roles.now += timedelta(minutes=30)
    deaf_beat(roles)
    roles.beat("Chief Lead", "deputy")
    roles.db.sweep_room_leadership()
    deputy = roles.id(roles.tokens["deputy"])
    assert roles.role_ids()[0] == deputy
    [change] = [e for e in _log(roles, "leadership_changed") if e["reason"] == "leader_unreachable"]
    assert (change["from"], change["to"]) == (roles.id(roles.leader), deputy)
    roles.ack(roles.tokens["deputy"])
    lines = [
        m["text"] for m in roles.db.history(roles.tokens["deputy"], roles.room, 0, 50)["messages"]
        if m.get("system", {}).get("kind") == "leadership_changed"
    ]
    assert lines[-1] == "TeamUp: deputy now leads this room (original could not be woken for 30 min)."
    assert [n["kind"] for n in roles.db.room_notices(roles.tokens["deputy"])["notices"]] == [
        "deputy_assigned", "leadership_assigned",
    ]
    # The deaf leader's at-risk notice is no longer current.
    assert [n for n in roles.db.room_notices(roles.leader)["notices"] if n["kind"] == "leadership_at_risk"] == []


def test_a_deaf_creator_without_a_deputy_hands_leadership_to_the_top_ranked_member(roles):
    roles.add("worker")
    roles.add("Chief Lead")
    deaf_beat(roles)  # The creator never enabled wake: its setup time is the grace.
    roles.db.sweep_room_leadership()
    roles.now += timedelta(minutes=31)
    deaf_beat(roles)
    roles.beat("worker", "Chief Lead")
    roles.db.sweep_room_leadership()
    assert roles.role_ids()[0] == roles.id(roles.tokens["Chief Lead"])


def test_a_deaf_leader_with_no_available_candidate_keeps_leadership_and_the_sweep_retries(roles):
    roles.add("peer", beat=False)
    deaf_beat(roles)
    roles.db.sweep_room_leadership()
    roles.now += timedelta(minutes=31)
    deaf_beat(roles)
    roles.db.sweep_room_leadership()
    assert roles.role_ids()[0] == roles.id(roles.leader)
    roles.beat("peer")
    roles.db.sweep_room_leadership()
    assert roles.role_ids()[0] == roles.id(roles.tokens["peer"])


def test_a_leader_whose_client_reports_no_reachability_is_never_revoked(roles):
    roles.add("peer")
    for _ in range(4):
        roles.beat("original", "peer")  # An older Client sends no report.
        roles.db.sweep_room_leadership()
        roles.now += timedelta(minutes=20)
    roles.beat("original", "peer")
    roles.db.sweep_room_leadership()
    assert roles.role_ids()[0] == roles.id(roles.leader)
    assert leader_deaf_since(roles) is None


def test_a_leader_deaf_only_in_another_room_keeps_this_one(roles):
    roles.add("peer")
    other = roles.db.create_room(roles.leader, "other", None, None)["room_id"]
    deaf_beat(roles, report={"state": "ready", "rooms": [roles.room]})
    roles.db.sweep_room_leadership()
    roles.now += timedelta(minutes=31)
    deaf_beat(roles, report={"state": "ready", "rooms": [roles.room]})
    roles.beat("peer")
    roles.db.sweep_room_leadership()
    assert roles.role_ids()[0] == roles.id(roles.leader)
    with closing(sqlite3.connect(roles.path)) as connection:
        assert connection.execute(
            "SELECT leader_deaf_since IS NOT NULL FROM room_leadership WHERE room_id = ?", (other,)
        ).fetchone()[0] == 1


def test_the_deaf_grace_is_configurable(tmp_path):
    from teamup_server.collaboration import Collaboration
    from test_contract import KEYS

    roles = Roles(tmp_path / "grace.sqlite3")
    roles.db = Collaboration(roles.path, KEYS, clock=lambda: roles.now, leadership_deaf_grace=60)
    roles.add("peer")
    deaf_beat(roles)
    roles.db.sweep_room_leadership()
    roles.now += timedelta(seconds=61)
    deaf_beat(roles)
    roles.beat("peer")
    roles.db.sweep_room_leadership()
    assert roles.role_ids()[0] == roles.id(roles.tokens["peer"])


def test_appointing_an_available_deputy_clears_the_emergency_deputy_in_the_same_transaction(roles):
    roles.add("helper")
    roles.add("deputy")
    roles.settle("original", "helper", "deputy")  # No deputy yet: an emergency deputy exists.
    emergency = roles.role_ids()[2]
    assert emergency is not None
    name = next(n for n, t in roles.tokens.items() if roles.id(t) == emergency)
    other = "deputy" if name == "helper" else "helper"
    roles.beat("original", other, name)
    roles.appoint(other)  # The deputy is available, so the emergency deputy goes at once.
    with closing(sqlite3.connect(roles.path)) as connection:
        assert connection.execute(
            "SELECT emergency_member_id FROM room_leadership WHERE room_id = ?", (roles.room,)
        ).fetchone()[0] is None
    assert _log(roles, "emergency_deputy_changed")[-1] == {
        "from": emergency, "to": None, "reason": "deputy_available", "leadership_epoch": 1,
    }


def test_the_recorded_acting_leader_tracks_whether_it_really_acts(roles):
    roles.add("deputy")
    roles.appoint("deputy")
    roles.tick()  # Nobody available: the leader acts nominally.
    roles.settle()
    roles.beat("original", "deputy")
    roles.settle("original", "deputy")  # Same acting member, now really available.
    roles.tick("deputy")  # The leader drops out while the deputy is available.
    roles.settle("deputy")
    assert _log(roles, "acting_leader_changed")[-1]["reason"] == "leader_unavailable"


def test_stored_acting_leader_lag_never_reaches_authority(roles):
    """Issue #205: the recorded acting leader lags the live resolver by up to one sweep
    (leadership.md#recorded-and-live-acting-leader). Every authorization, projection and
    notice-routing path must follow the live acting leader before the next sweep."""
    roles.add("deputy")
    roles.add("member")
    roles.add("other")
    roles.appoint("deputy")
    leader, deputy = roles.id(roles.leader), roles.id(roles.tokens["deputy"])
    member = roles.id(roles.tokens["member"])

    def recorded():
        with closing(sqlite3.connect(roles.path)) as connection:
            return connection.execute(
                "SELECT COALESCE(acting_pending_member_id, acting_member_id) FROM room_leadership"
                " WHERE room_id = ?", (roles.room,)
            ).fetchone()[0]

    def live(expected, stale):
        assert recorded() == stale  # No sweep has run since the change.
        assert roles.leadership()["acting_member_id"] == expected
        for name, member_id in (("original", leader), ("deputy", deputy)):
            token = roles.tokens[name]
            acting = member_id == expected
            assert roles.can_edit(name) is acting, name
            summary = roles.db.list_rooms(token, include_membership=True)[0]
            assert summary["can_remove_members"] is acting, name
        roles_by_id = {m["member_id"]: m["leadership_role"] for m in roles.db.room_members(roles.leader, roles.room)}
        assert (roles_by_id[leader], roles_by_id[deputy]) == ("leader", "deputy")
        with closing(roles.db._connect()) as connection:
            now = _utc_micros(roles.now)
            assert _acting_room_leader(connection, roles.room, now) == expected
            assert roles.db._liveness_alert_recipients(connection, roles.room, member, now) == [expected]

    def forbidden(name):
        token = roles.tokens[name]
        version = roles.db.view_board(token, roles.room)["version"]
        with pytest.raises(CollaborationError, match="forbidden"):
            roles.db.publish_board(token, roles.room, version, "rules", "protocol")
        with pytest.raises(CollaborationError, match="forbidden"):
            roles.db.remove_room_member(token, roles.room, roles.id(roles.tokens["other"]), roles.membership("other"))
        with pytest.raises(CollaborationError, match="forbidden"):
            roles.db.archive_room(token, roles.room)

    roles.settle("original", "deputy", "member", "other")
    assert recorded() == leader
    # The leader goes stale; the record still names it, but the deputy acts at once.
    roles.tick("deputy", "member", "other")
    live(deputy, stale=leader)
    forbidden("original")
    version = roles.db.view_board(roles.tokens["deputy"], roles.room)["version"]
    assert roles.db.publish_board(roles.tokens["deputy"], roles.room, version, "rules", "protocol")
    # Once the sweep records the deputy, the leader returns: the record now names the
    # deputy, but authority is back with the leader before any sweep.
    roles.settle("deputy", "member", "other")
    assert recorded() == deputy
    roles.beat("original")
    live(leader, stale=deputy)
    forbidden("deputy")
    version = roles.db.view_board(roles.leader, roles.room)["version"]
    assert roles.db.publish_board(roles.leader, roles.room, version, "rules", "protocol")


def _role_notices(roles, name, kind):
    return [
        notice for notice in roles.db.room_notices(roles.tokens[name])["notices"]
        if notice["kind"] == kind and notice["room_id"] == roles.room
    ]


def test_becoming_deputy_writes_one_deputy_assigned_notice(roles):
    """#336: the Client grants room wake on this notice (mcp-client-v1.md)."""
    roles.add("helper")
    roles.add("spare")
    roles.appoint("helper")
    [notice] = _role_notices(roles, "helper", "deputy_assigned")
    assert roles.room in notice["text"] and "deputy" in notice["text"]
    assert "leadership_epoch" not in notice
    # Appointing the current deputy again writes nothing more.
    roles.appoint("helper")
    assert len(_role_notices(roles, "helper", "deputy_assigned")) == 1
    roles.appoint("spare")
    assert len(_role_notices(roles, "spare", "deputy_assigned")) == 1
    # Automatic assignment writes the same notice.
    for index in range(4):
        roles.add(f"worker{index}")
    before = {name: len(_role_notices(roles, name, "deputy_assigned")) for name in roles.tokens}
    roles.db.leave_room(roles.tokens["spare"], roles.room)
    auto = roles.leadership()["deputy"]
    assert auto["source"] == "auto"
    name = next(n for n, token in roles.tokens.items() if roles.id(token) == auto["member_id"])
    assert len(_role_notices(roles, name, "deputy_assigned")) == before[name] + 1


def test_every_new_membership_writes_a_room_joined_notice_for_grant_readers(roles):
    """The Client adds the room to an owner wake record on it (mcp-client-v1.md)."""

    def grants(token):
        return [
            (n["room_id"], n.get("invitation_id"))
            for n in roles.db.room_notices(token, include_grants=True)["notices"]
            if n["kind"] == "room_joined"
        ]

    created = roles.db.create_room(roles.leader, "second", None, None)
    second = created["room_id"]
    assert set(created) == {"room_id", "name", "history_policy", "visibility"}
    assert (second, None) in grants(roles.leader)
    # Readers that do not ask, such as older Clients, never see it.
    assert all(n["kind"] != "room_joined" for n in roles.db.room_notices(roles.leader)["notices"])

    guest = roles.enroll("guest", roles.account("acct-guest"))
    roles.db.join_room(guest, roles.room)  # An open join.
    assert grants(guest) == [(roles.room, None)]
    invitation = roles.db.invite_to_room(
        roles.leader, second, roles.id(guest), "invite-guest"
    )["invitation_id"]
    assert set(roles.db.join_room(guest, second)) == {"room_id", "name"}
    assert grants(guest) == [(roles.room, None), (second, invitation)]
    # A repeat join starts nothing new.
    roles.db.join_room(guest, second)
    assert len(grants(guest)) == 2
    # A creator without a human account (enrollment key) gets it too.
    legacy = roles.enroll("legacy", KEYS["bob"])
    unled = roles.db.create_room(legacy, "unled", None, None)["room_id"]
    assert grants(legacy) == [(unled, None)]


def test_room_joined_rows_stay_bounded_by_current_memberships(roles):
    """Review F7 on #339: readers without include_grants never ack these rows."""

    def rows(member_id):
        with closing(sqlite3.connect(roles.path)) as connection:
            return connection.execute(
                "SELECT COUNT(*) FROM room_control_notices WHERE member_id = ? AND kind = 'room_joined'",
                (member_id,),
            ).fetchone()[0]

    guest = roles.enroll("guest", roles.account("acct-guest"))
    guest_id = roles.id(guest)
    for _ in range(3):
        roles.db.join_room(guest, roles.room)
        assert rows(guest_id) == 1  # One row per membership.
        roles.db.leave_room(guest, roles.room)
        assert rows(guest_id) == 0  # Ending the membership deletes it.



POLLING = {"state": "polling", "rooms": None}


def test_a_polling_leader_is_reachable_and_never_replaced_as_deaf(roles):
    """#341: a leader whose harness cannot be woken but who polls keeps the room."""
    roles.add("peer")
    deaf_beat(roles)
    roles.db.sweep_room_leadership()
    assert leader_deaf_since(roles) is not None
    # Polling clears the deaf mark at the next sweep.
    deaf_beat(roles, report=POLLING)
    roles.beat("peer")
    roles.db.sweep_room_leadership()
    assert leader_deaf_since(roles) is None
    # Well past the grace period it is still the leader and never at risk again.
    for _ in range(4):
        roles.now += timedelta(minutes=15)
        deaf_beat(roles, report=POLLING)
        roles.beat("peer")
        roles.db.sweep_room_leadership()
    assert leader_deaf_since(roles) is None
    assert roles.role_ids()[0] == roles.id(roles.leader)
    assert len(_log(roles, "leader_deaf")) == 1


def test_a_polling_report_excluding_the_room_is_still_deaf_there(roles):
    roles.add("peer")
    other = "00000000-0000-4000-8000-0000000000ff"
    deaf_beat(roles, report={"state": "polling", "rooms": [other]})
    roles.db.sweep_room_leadership()
    assert leader_deaf_since(roles) is not None
