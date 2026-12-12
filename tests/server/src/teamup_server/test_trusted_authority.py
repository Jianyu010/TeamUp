"""Trusted pool, authority separation, human confirmation, and recovery (#289)."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta
from threading import Barrier

import pytest
from starlette.testclient import TestClient
from teamup_server.collaboration import Collaboration, CollaborationError
from teamup_server.gateway import Gateway
from teamup_server.presence import Presence
from test_contract import KEYS, credential

PASSWORD = "a sufficiently long password"


class AuthorityFixture:
    def __init__(self, path):
        self.path = path
        self.now = datetime(2026, 12, 12, 10, 0, tzinfo=UTC)
        self.db = Collaboration(self.path, KEYS, clock=lambda: self.now)
        self.accounts: dict[str, str] = {}
        self.owner_ids: dict[str, str] = {}
        self.members: dict[str, str] = {}
        self.member_ids: dict[str, str] = {}

    def restart(self):
        self.db = Collaboration(self.path, KEYS, clock=lambda: self.now)
        return self.db

    def account(self, username: str) -> str:
        if username not in self.accounts:
            self.db.create_account(username, PASSWORD)
            self.accounts[username] = self.db.login(username, PASSWORD)["access_token"]
            with closing(sqlite3.connect(self.path)) as conn:
                row = conn.execute(
                    "SELECT owner_id FROM accounts WHERE username = ?", (username,)
                ).fetchone()
                self.owner_ids[username] = row[0]
        return self.accounts[username]

    def enroll(self, name: str, owner: str) -> str:
        token = credential(name)
        auth = self.account(owner)
        profile = self.db.enroll(
            auth,
            harness_instance_id=f"harness-{name}",
            session_key=f"session-{name}",
            member_token=token,
            name=name,
            description=f"{name} role.",
        )
        self.members[name] = token
        self.member_ids[name] = profile["member_id"]
        return token

    def member_id(self, name: str) -> str:
        return self.member_ids[name]

    def join(self, name: str, room_id: str, *, beat: bool = True, ack: bool = True) -> None:
        token = self.members[name]
        if beat:
            self.db.record_leadership_heartbeat(token)
        self.db.join_room(token, room_id)
        if ack:
            board = self.db.read_board(token, room_id)
            self.db.confirm_board(token, room_id, board["version"])

    def beat(self, *names: str) -> None:
        for name in names:
            self.db.record_leadership_heartbeat(self.members[name])

    def membership(self, name: str, room_id: str) -> str:
        return next(
            r for r in self.db.list_rooms(self.members[name], include_membership=True)
            if r["room_id"] == room_id
        )["membership_id"]

    def leadership(self, name: str, room_id: str) -> dict:
        return next(
            r for r in self.db.list_rooms(self.members[name]) if r["room_id"] == room_id
        )["leadership"]

    def trust(self, room_id: str, lead_name: str, lead_owner: str, *, add=(), remove=()) -> dict:
        pool = self.db.room_trusted_pool(self.members[lead_name], room_id)
        add_ids = [self.owner_ids[u] for u in add]
        remove_ids = [self.owner_ids[u] for u in remove]
        prop = self.db.propose_trusted_pool_change(
            self.members[lead_name],
            room_id,
            pool["policy_revision"],
            add_owner_ids=add_ids,
            remove_owner_ids=remove_ids,
        )
        return self.db.confirm_trusted_pool_change(
            self.account(lead_owner),
            room_id,
            prop["proposal_id"],
            prop["policy_revision"],
            add_owner_ids=add_ids,
            remove_owner_ids=remove_ids,
        )


@pytest.fixture
def env(tmp_path):
    return AuthorityFixture(tmp_path / "authority.sqlite3")


def test_public_coordination_continues_with_vacant_privileged_role_and_outsider_denied(env):
    alice = env.enroll("Lead Alice", "alice")
    outsider = env.enroll("Outsider Bob", "bob")
    env.enroll("Peer Carol", "carol")
    env.beat("Lead Alice", "Outsider Bob", "Peer Carol")
    room = env.db.create_room(alice, "Public Room", None, None)["room_id"]
    board = env.db.read_board(alice, room)
    env.db.confirm_board(alice, room, board["version"])
    env.join("Outsider Bob", room)

    # Lead leaves with no other trusted account in the room -> privileged role becomes vacant.
    env.db.leave_room(alice, room)
    proj = env.leadership("Outsider Bob", room)
    assert proj["leader"] is None
    assert proj["deputy"] is None

    # Sweep selects Outsider Bob as emergency deputy after the 60s hold.
    env.db.sweep_room_leadership()
    for _ in range(2):
        env.now += timedelta(seconds=31)
        env.beat("Outsider Bob")
        env.db.sweep_room_leadership()
    proj = env.leadership("Outsider Bob", room)
    assert proj["leader"] is None
    assert proj["emergency_deputy"]["member_id"] == env.member_id("Outsider Bob")
    assert proj["acting_member_id"] == env.member_id("Outsider Bob")

    # Coordination continues: outsider sends messages and creates/finishes tasks.
    msg = env.db.send_message(outsider, room, "coord-1", "Coordinating while lead is away")
    assert msg["text"] == "Coordinating while lead is away"
    task = env.db.create_task(outsider, room, "t-1", "Follow up", "Coordinate work", None)
    assert task["title"] == "Follow up"

    # Emergency deputy / outsider is denied all privileged writes.
    assert env.db.view_board(outsider, room)["can_edit"] is False
    summary = next(r for r in env.db.list_rooms(outsider, include_membership=True) if r["room_id"] == room)
    assert summary["can_remove_members"] is False
    assert summary["can_invite"] is False
    with pytest.raises(CollaborationError, match="forbidden"):
        env.db.publish_board(outsider, room, 1, "New rules", "New protocol")
    with pytest.raises(CollaborationError, match="forbidden"):
        env.db.invite_to_room(outsider, room, env.member_id("Peer Carol"), "inv-1")
    with pytest.raises(CollaborationError, match="forbidden"):
        env.db.archive_room(outsider, room)
    with pytest.raises(CollaborationError, match="forbidden"):
        env.db.remove_room_member(outsider, room, env.member_id("Outsider Bob"), env.membership("Outsider Bob", room))
    with pytest.raises(CollaborationError, match="forbidden"):
        env.db.propose_trusted_pool_change(outsider, room, 1, add_owner_ids=[env.owner_ids["bob"]])


def test_concurrent_trusted_deputy_invitations_and_immediate_revocation(env):
    alice = env.enroll("Lead Alice", "alice")
    bob = env.enroll("Deputy Bob", "bob")
    env.enroll("Lead Carol", "carol")
    env.enroll("Guest One", "guest1")
    env.enroll("Guest Two", "guest2")
    env.beat("Lead Alice", "Deputy Bob", "Lead Carol")

    room = env.db.create_room(alice, "Trusted Room", None, None)["room_id"]
    env.join("Deputy Bob", room)
    env.join("Lead Carol", room)

    # Untrusted Bob cannot be appointed deputy or invited to handoff.
    with pytest.raises(CollaborationError, match="conflict"):
        env.db.appoint_room_deputy(alice, room, 1, env.member_id("Deputy Bob"), env.membership("Deputy Bob", room))
    assert env.db.room_leadership_candidates(alice, room)["candidates"] == []

    # Add Bob and Carol to the trusted pool via human confirmation.
    env.trust(room, "Lead Alice", "alice", add=("bob", "carol"))
    env.db.appoint_room_deputy(alice, room, 1, env.member_id("Deputy Bob"), env.membership("Deputy Bob", room))

    # Both Alice (active lead) and Bob (trusted deputy) can issue invitations concurrently!
    inv1 = env.db.invite_to_room(alice, room, env.member_id("Guest One"), "inv-alice-1")
    inv2 = env.db.invite_to_room(bob, room, env.member_id("Guest Two"), "inv-bob-1")
    assert inv1["message_id"] > 0 and inv2["message_id"] > 0

    # Narrower authority preserved: while Alice is available, Bob still cannot publish Board or remove members.
    assert env.db.view_board(bob, room)["can_edit"] is False
    with pytest.raises(CollaborationError, match="forbidden"):
        env.db.publish_board(bob, room, 1, "Attempt", "Attempt")

    # Handoff Alice -> Carol: Alice loses issuance authority immediately, Bob keeps it while Carol is available!
    env.db.handoff_room_leadership(
        alice, room, 1, "choose",
        member_id=env.member_id("Lead Carol"),
        membership_id=env.membership("Lead Carol", room),
    )
    with pytest.raises(CollaborationError, match="forbidden"):
        env.db.invite_to_room(alice, room, env.member_id("Guest One"), "inv-alice-after-handoff")
    inv3 = env.db.invite_to_room(bob, room, env.member_id("Guest One"), "inv-bob-after-handoff")
    assert inv3["message_id"] > 0

    # Removing Bob from the trusted pool clears his deputy role and revokes invitation authority immediately!
    env.trust(room, "Lead Carol", "carol", remove=("bob",))
    assert env.leadership("Lead Carol", room)["deputy"] is None
    with pytest.raises(CollaborationError, match="forbidden"):
        env.db.invite_to_room(bob, room, env.member_id("Guest Two"), "inv-bob-after-pool-remove")


def test_pool_proposal_single_use_expiry_private_guard_and_commit_orders(env):
    alice = env.enroll("Lead Alice", "alice")
    env.enroll("Bob", "bob")
    env.enroll("Carol", "carol")
    env.enroll("Dave", "dave")
    env.beat("Lead Alice", "Bob", "Carol", "Dave")
    room = env.db.create_room(alice, "Pool Room", None, None)["room_id"]
    env.join("Bob", room)
    env.join("Carol", room)

    # Proposal includes consequences and requires lead's own human account to confirm.
    prop = env.db.propose_trusted_pool_change(
        alice, room, 1, add_owner_ids=[env.owner_ids["bob"]]
    )
    assert prop["consequences"]
    # Member token cannot confirm (401 unauthorized).
    with pytest.raises(CollaborationError, match="unauthorized"):
        env.db.confirm_trusted_pool_change(
            alice, room, prop["proposal_id"], 1, add_owner_ids=[env.owner_ids["bob"]]
        )
    # Wrong human account cannot confirm (403 forbidden).
    with pytest.raises(CollaborationError, match="forbidden"):
        env.db.confirm_trusted_pool_change(
            env.account("bob"), room, prop["proposal_id"], 1, add_owner_ids=[env.owner_ids["bob"]]
        )
    # Mismatched change fails (409 conflict).
    with pytest.raises(CollaborationError, match="conflict"):
        env.db.confirm_trusted_pool_change(
            env.account("alice"), room, prop["proposal_id"], 1, add_owner_ids=[env.owner_ids["carol"]]
        )

    # Valid confirmation commits once; replay fails with conflict.
    confirmed = env.db.confirm_trusted_pool_change(
        env.account("alice"), room, prop["proposal_id"], 1, add_owner_ids=[env.owner_ids["bob"]]
    )
    assert confirmed["policy_revision"] == 2
    assert confirmed["approved_by_owner_id"] == env.owner_ids["alice"]
    with pytest.raises(CollaborationError, match="conflict"):
        env.db.confirm_trusted_pool_change(
            env.account("alice"), room, prop["proposal_id"], 1, add_owner_ids=[env.owner_ids["bob"]]
        )

    # Verify room_log recorded trusted_pool_changed with approving account.
    with closing(sqlite3.connect(env.path)) as conn:
        log_row = conn.execute(
            "SELECT detail FROM room_log WHERE room_id = ? AND kind = 'trusted_pool_changed'",
            (room,),
        ).fetchone()
        assert log_row is not None
        assert env.owner_ids["alice"] in log_row[0]

    # Expired proposal fails with conflict.
    expiring = env.db.propose_trusted_pool_change(
        alice, room, 2, add_owner_ids=[env.owner_ids["carol"]]
    )
    env.now += timedelta(minutes=6)
    with pytest.raises(CollaborationError, match="conflict"):
        env.db.confirm_trusted_pool_change(
            env.account("alice"), room, expiring["proposal_id"], 2, add_owner_ids=[env.owner_ids["carol"]]
        )

    # Forced commit order 1: Pool confirmation vs competing policy change.
    env.beat("Lead Alice", "Bob", "Carol")
    p1 = env.db.propose_trusted_pool_change(alice, room, 2, add_owner_ids=[env.owner_ids["carol"]])
    p2 = env.db.propose_trusted_pool_change(alice, room, 2, add_owner_ids=[env.owner_ids["dave"]])
    env.db.confirm_trusted_pool_change(
        env.account("alice"), room, p1["proposal_id"], 2, add_owner_ids=[env.owner_ids["carol"]]
    )
    with pytest.raises(CollaborationError, match="conflict"):
        env.db.confirm_trusted_pool_change(
            env.account("alice"), room, p2["proposal_id"], 2, add_owner_ids=[env.owner_ids["dave"]]
        )

    # Forced commit order 2: Handoff commits first -> pending proposal for old lead fails.
    p3 = env.db.propose_trusted_pool_change(alice, room, 3, add_owner_ids=[env.owner_ids["dave"]])
    env.db.handoff_room_leadership(
        alice, room, 1, "choose",
        member_id=env.member_id("Bob"),
        membership_id=env.membership("Bob", room),
    )
    with pytest.raises(CollaborationError, match="conflict"):
        env.db.confirm_trusted_pool_change(
            env.account("alice"), room, p3["proposal_id"], 3, add_owner_ids=[env.owner_ids["dave"]]
        )

    # Private room rejects removing the last enabled owner from the pool.
    private_room = env.db.create_room(alice, "Private Room", None, None)["room_id"]
    with closing(sqlite3.connect(env.path)) as conn:
        conn.execute("UPDATE rooms SET visibility = 'private' WHERE room_id = ?", (private_room,))
        conn.commit()
    with pytest.raises(CollaborationError, match="conflict"):
        env.db.propose_trusted_pool_change(
            alice, private_room, 1, remove_owner_ids=[env.owner_ids["alice"]]
        )


def test_trusted_human_recovery_with_replacement_agent_and_denials(env):
    alice1 = env.enroll("Alice Original", "alice")
    alice2 = env.enroll("Alice Replacement", "alice")
    env.enroll("Outsider Bob", "bob")
    env.enroll("Disabled Carol", "carol")
    env.beat("Alice Original", "Outsider Bob")

    room = env.db.create_room(alice1, "Recovery Room", None, None, "since_joining")["room_id"]
    board = env.db.read_board(alice1, room)
    env.db.confirm_board(alice1, room, board["version"])
    env.db.send_message(alice1, room, "before-1", "Earlier message")
    env.join("Outsider Bob", room)

    # Add Carol to pool then disable Carol's account; Alice Original leaves -> room vacant.
    env.trust(room, "Alice Original", "alice", add=("carol",))
    carol_account = env.account("carol")
    env.db.disable_account("carol")
    env.db.leave_room(alice1, room)
    assert env.leadership("Outsider Bob", room)["leader"] is None

    # Disabled account cannot recover (401 unauthorized).
    with pytest.raises(CollaborationError, match="unauthorized"):
        env.db.recover_room_leadership(carol_account, room, env.member_id("Disabled Carol"))

    # Unrelated human cannot recover (403 forbidden).
    with pytest.raises(CollaborationError, match="forbidden"):
        env.db.recover_room_leadership(env.account("bob"), room, env.member_id("Outsider Bob"))

    # Trusted human cannot recover using someone else's agent (404 not_found).
    with pytest.raises(CollaborationError, match="not_found"):
        env.db.recover_room_leadership(env.account("alice"), room, env.member_id("Outsider Bob"))

    # Agent member token cannot call recovery (401 unauthorized).
    with pytest.raises(CollaborationError, match="unauthorized"):
        env.db.recover_room_leadership(alice2, room, env.member_id("Alice Replacement"))

    # Trusted human recovers through replacement agent not yet in the room!
    recovered = env.db.recover_room_leadership(
        env.account("alice"), room, env.member_id("Alice Replacement")
    )
    assert recovered["joined"] is True
    assert recovered["leadership"]["leader"]["member_id"] == env.member_id("Alice Replacement")

    # Board & history rules apply to the replacement's new membership!
    with pytest.raises(CollaborationError, match="board_ack_required"):
        env.db.history(alice2, room, 0, 50)
    b = env.db.read_board(alice2, room)
    env.db.confirm_board(alice2, room, b["version"])
    # since_joining hides messages sent before replacement joined!
    assert [
        m for m in env.db.history(alice2, room, 0, 50)["messages"]
        if m.get("text") == "Earlier message"
    ] == []
    # Replacement now holds privileged authority!
    published = env.db.publish_board(alice2, room, 1, "Recovered rules", "Recovered protocol")
    assert published["version"] == 2


def test_legacy_room_migration_without_verifiable_account_leaves_privileged_vacant(tmp_path):
    db_path = tmp_path / "legacy.sqlite3"
    db = Collaboration(db_path, KEYS)
    legacy_token = credential("legacy-lead")
    db.enroll(
        KEYS["alice"],
        harness_instance_id="h1",
        session_key="s1",
        member_token=legacy_token,
        name="Legacy Lead",
        description="Legacy member.",
    )
    room = db.create_room(legacy_token, "Legacy Room", None, None)["room_id"]
    proj = next(r for r in db.list_rooms(legacy_token) if r["room_id"] == room)["leadership"]
    assert proj["leader"] is None
    assert proj["deputy"] is None
    # Coordination still works (read/ack board, send message), privileged writes denied.
    b = db.read_board(legacy_token, room)
    db.confirm_board(legacy_token, room, b["version"])
    assert db.send_message(legacy_token, room, "m1", "Hello")["text"] == "Hello"
    with pytest.raises(CollaborationError, match="forbidden"):
        db.publish_board(legacy_token, room, 1, "Rules", "Protocol")


def test_http_routes_for_trusted_pool_and_recovery(tmp_path):
    db = Collaboration(tmp_path / "http.sqlite3", KEYS)
    db.create_account("alice", PASSWORD)
    db.create_account("bob", PASSWORD)
    alice_acct = db.login("alice", PASSWORD)["access_token"]
    bob_acct = db.login("bob", PASSWORD)["access_token"]
    alice_tok = credential("http-alice")
    alice_rep_tok = credential("http-alice-rep")
    bob_tok = credential("http-bob")
    db.enroll(alice_acct, harness_instance_id="h1", session_key="s1", member_token=alice_tok, name="Alice", description="Lead")
    rep_id = db.enroll(alice_acct, harness_instance_id="h2", session_key="s2", member_token=alice_rep_tok, name="Alice2", description="Replacement")["member_id"]
    db.enroll(bob_acct, harness_instance_id="h3", session_key="s3", member_token=bob_tok, name="Bob", description="Peer")
    room_id = db.create_room(alice_tok, "HTTP Room", None, None)["room_id"]
    db.join_room(bob_tok, room_id)

    with TestClient(Gateway(db, Presence(db)).app) as client:
        # Read trusted pool
        res = client.get(f"/v1/rooms/{room_id}/trusted-pool", headers={"Authorization": f"Bearer {alice_tok}"})
        assert res.status_code == 200
        body = res.json()
        assert body["policy_revision"] == 1
        assert body["can_propose"] is True
        assert len(body["accounts"]) == 1
        bob_owner = next(c["owner_id"] for c in body["candidate_accounts"] if c["username"] == "bob")

        # Propose adding bob
        prop_res = client.post(
            f"/v1/rooms/{room_id}/trusted-pool/proposals",
            headers={"Authorization": f"Bearer {alice_tok}"},
            json={"policy_revision": 1, "add_owner_ids": [bob_owner], "remove_owner_ids": []},
        )
        assert prop_res.status_code == 200
        prop = prop_res.json()

        # Confirm as alice's human account
        conf_res = client.post(
            f"/v1/account/rooms/{room_id}/trusted-pool/proposals/{prop['proposal_id']}/confirm",
            headers={"Authorization": f"Bearer {alice_acct}"},
            json={"policy_revision": 1, "add_owner_ids": [bob_owner], "remove_owner_ids": []},
        )
        assert conf_res.status_code == 200
        assert conf_res.json()["policy_revision"] == 2

        # Alice leaves -> recover via replacement agent over HTTP
        db.leave_room(alice_tok, room_id)
        rec_res = client.post(
            f"/v1/account/rooms/{room_id}/recover-leadership",
            headers={"Authorization": f"Bearer {alice_acct}"},
            json={"member_id": rep_id},
        )
        assert rec_res.status_code == 200
        assert rec_res.json()["joined"] is True
        assert rec_res.json()["leadership"]["leader"]["member_id"] == rep_id


def test_concurrent_pool_confirmation_races_and_concurrent_invitations(env):
    alice = env.enroll("Lead Alice", "alice")
    bob = env.enroll("Deputy Bob", "bob")
    env.enroll("Carol", "carol")
    env.enroll("Dave", "dave")
    env.enroll("Guest A", "guesta")
    env.enroll("Guest B", "guestb")
    env.beat("Lead Alice", "Deputy Bob", "Carol", "Dave")
    room = env.db.create_room(alice, "Race Room", None, None)["room_id"]
    env.join("Deputy Bob", room)
    env.join("Carol", room)

    # Race 1: Two competing pool confirmations at the same policy_revision -> exactly one commits.
    p1 = env.db.propose_trusted_pool_change(alice, room, 1, add_owner_ids=[env.owner_ids["bob"]])
    p2 = env.db.propose_trusted_pool_change(alice, room, 1, add_owner_ids=[env.owner_ids["carol"]])
    gate = Barrier(2)

    def confirm(prop, owner_id):
        gate.wait()
        try:
            env.db.confirm_trusted_pool_change(
                env.account("alice"), room, prop["proposal_id"], 1, add_owner_ids=[owner_id]
            )
            return "ok"
        except CollaborationError as exc:
            return exc.code

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = sorted(
            f.result()
            for f in (
                pool.submit(confirm, p1, env.owner_ids["bob"]),
                pool.submit(confirm, p2, env.owner_ids["carol"]),
            )
        )
    assert outcomes == ["conflict", "ok"]

    # Ensure both bob and carol are trusted, then appoint bob as deputy.
    current = env.db.room_trusted_pool(alice, room)
    present = {a["owner_id"] for a in current["accounts"]}
    missing = [u for u in ("bob", "carol") if env.owner_ids[u] not in present]
    if missing:
        env.trust(room, "Lead Alice", "alice", add=missing)
    env.db.appoint_room_deputy(alice, room, 1, env.member_id("Deputy Bob"), env.membership("Deputy Bob", room))

    # Race 2: Trusted leader and trusted deputy issue invitations concurrently!
    inv_gate = Barrier(2)

    def invite(tok, target, key):
        inv_gate.wait()
        return env.db.invite_to_room(tok, room, target, key)["message_id"]

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_lead = pool.submit(invite, alice, env.member_id("Guest A"), "race-inv-lead")
        f_dep = pool.submit(invite, bob, env.member_id("Guest B"), "race-inv-dep")
        assert f_lead.result() > 0
        assert f_dep.result() > 0

    # Race 3: Pool confirmation vs leadership handoff -> both orders serialize cleanly.
    rev = env.db.room_trusted_pool(alice, room)["policy_revision"]
    p3 = env.db.propose_trusted_pool_change(alice, room, rev, add_owner_ids=[env.owner_ids["dave"]])
    race_gate = Barrier(2)

    def do_confirm():
        race_gate.wait()
        try:
            env.db.confirm_trusted_pool_change(
                env.account("alice"), room, p3["proposal_id"], rev, add_owner_ids=[env.owner_ids["dave"]]
            )
            return "confirmed"
        except CollaborationError as exc:
            return exc.code

    def do_handoff():
        race_gate.wait()
        env.db.handoff_room_leadership(
            alice, room, 1, "choose",
            member_id=env.member_id("Carol"),
            membership_id=env.membership("Carol", room),
        )
        return "handed_off"

    with ThreadPoolExecutor(max_workers=2) as pool:
        c_res = pool.submit(do_confirm)
        h_res = pool.submit(do_handoff)
        assert h_res.result() == "handed_off"
        # Either confirmation committed before handoff ("confirmed"), or after handoff ("conflict").
        assert c_res.result() in ("confirmed", "conflict")


def test_direct_human_pool_update_subset_confirm_and_reject(tmp_path):
    """Direct human trusted-pool updates, subset proposal confirmation, and proposal disapproval (#302)."""
    env = AuthorityFixture(tmp_path / "team.db")
    alice = env.enroll("Lead Alice", "alice")
    bob = env.enroll("Bob", "bob")
    env.enroll("Carol", "carol")
    env.enroll("Dave", "dave")
    room = env.db.create_room(alice, "Direct Pool", None, None)["room_id"]
    env.db.join_room(bob, room)
    env.beat("Lead Alice", "Bob")

    # Non-trusted human cannot update pool directly.
    with pytest.raises(CollaborationError, match="forbidden"):
        env.db.update_trusted_pool_directly(
            env.account("bob"), room, 1, add_owner_ids=[env.owner_ids["carol"]]
        )

    # Lead's human adds Bob and Carol in a single direct multi-add without a proposal.
    updated = env.db.update_trusted_pool_directly(
        env.account("alice"),
        room,
        1,
        add_owner_ids=[env.owner_ids["bob"], env.owner_ids["carol"]],
    )
    assert updated["policy_revision"] == 2
    assert {a["owner_id"] for a in updated["accounts"]} == {
        env.owner_ids["alice"],
        env.owner_ids["bob"],
        env.owner_ids["carol"],
    }

    # Appoint Bob as trusted deputy -> Bob's human can now directly remove Carol.
    env.db.appoint_room_deputy(alice, room, 1, env.member_id("Bob"), env.membership("Bob", room))
    after_deputy_edit = env.db.update_trusted_pool_directly(
        env.account("bob"),
        room,
        2,
        remove_owner_ids=[env.owner_ids["carol"]],
    )
    assert after_deputy_edit["policy_revision"] == 3
    assert {a["owner_id"] for a in after_deputy_edit["accounts"]} == {
        env.owner_ids["alice"],
        env.owner_ids["bob"],
    }

    # Agent proposes adding Carol and Dave -> human approves ONLY Carol (checked subset).
    prop = env.db.propose_trusted_pool_change(
        alice,
        room,
        3,
        add_owner_ids=[env.owner_ids["carol"], env.owner_ids["dave"]],
    )
    subset = env.db.confirm_trusted_pool_change(
        env.account("alice"),
        room,
        prop["proposal_id"],
        3,
        add_owner_ids=[env.owner_ids["carol"]],
    )
    assert subset["policy_revision"] == 4
    assert {a["owner_id"] for a in subset["accounts"]} == {
        env.owner_ids["alice"],
        env.owner_ids["bob"],
        env.owner_ids["carol"],
    }

    # Agent proposes adding Dave -> human disapproves/rejects it.
    prop2 = env.db.propose_trusted_pool_change(
        alice, room, 4, add_owner_ids=[env.owner_ids["dave"]]
    )
    rejected = env.db.reject_trusted_pool_proposal(
        env.account("alice"), room, prop2["proposal_id"]
    )
    assert rejected["rejected"] is True
    pool = env.db.room_trusted_pool(alice, room)
    assert pool["pending_proposals"] == []
    with pytest.raises(CollaborationError, match="conflict"):
        env.db.confirm_trusted_pool_change(
            env.account("alice"), room, prop2["proposal_id"], 4, add_owner_ids=[env.owner_ids["dave"]]
        )
