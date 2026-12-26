"""NS-46: hidden rooms through a restore, on a real Server process.

Contract: docs/modules/room-visibility.md (Closure, purge, revival and archives; Backup
restore). ``teamup-server`` runs with its reconciliation ledger. A snapshot is taken, more
decisions follow, and ``teamup-server reconcile-restore`` brings the snapshot up to the
newer ledger. A Server started on the result gives a revoked account the answers for an
unused ID, keeps a removed account out, and writes nothing for a closed or a purged room.

A Server process has no clock to set. Where a room must be a day older, the Server is
stopped and that room's deadline is moved; the Server then closes or purges it by itself.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

import pytest
from teamup_core.reconciliation_ledger import (
    ReconciliationLedger,
    load_and_verify_ledger,
)
from teamup_server.collaboration import Collaboration

from tests.scenarios._stack import (
    Api,
    Member,
    Server,
    allow,
    clean_env,
    command,
    run_process,
    wait_for,
)
from tests.server.src.teamup_server.visibility_world import (
    ACCOUNT_SESSION_ROUTES,
    GHOST,
    PASSWORD,
    room_requests,
)

ACCOUNTS = ("alice", "carol", "dave", "erin")
VISIBILITY = ("room_visible_to", "room_visible_to_fences", "room_visible_to_decisions")
DECISIONS = ("visible_to_revoked", "visible_to_fenced")


@dataclass
class _Rooms:
    main: str  # open: carol is revoked and dave removed after the snapshot
    side: str  # its child, closed by hand; both had joined and hold its closed notice
    purged: str  # its list, fence and decisions went with the purge, before the snapshot
    purged_side: str
    lost: str  # closed because its leader went away, and revived before the snapshot
    lost_side: str  # its child, closed the same way: carol is trusted in it
    revived: str = ""


class _Deployment:
    """One database at a time behind a real Server process, and one ledger."""

    def __init__(self, ws) -> None:
        self.ws, self.db = ws, ws.path("server.db")
        self.ledger = ws.path("reconciliation.jsonl")
        self.sessions: dict[str, str] = {}
        with closing(Collaboration(self.db, {})) as core:
            for name in ACCOUNTS:
                core.create_account(name, PASSWORD)
                self.sessions[name] = core.login(name, PASSWORD, purpose="enrollment")["access_token"]
            self.owners = {row["username"]: row["owner_id"] for row in core.list_accounts()}
        self.start()

    def start(self) -> None:
        self.server = Server(
            self.ws, {}, db=self.db, server_args=("--reconciliation-ledger", str(self.ledger))
        ).start()
        self.api = Api(self.server.url)

    def stop(self) -> None:
        self.api.close()
        self.server.stop()

    def rows(self, sql: str, *values: object) -> list[tuple]:
        with closing(sqlite3.connect(self.db)) as connection:
            return connection.execute(sql, values).fetchall()

    def change(self, sql: str, *values: object) -> None:
        """A change that no request can make; the Server is stopped."""
        with closing(sqlite3.connect(self.db)) as connection, connection:
            assert connection.execute(sql, values).rowcount == 1

    def snapshot(self, name: str) -> Path:
        target = self.ws.path(name)
        with closing(sqlite3.connect(self.db)) as live, closing(sqlite3.connect(target)) as copy:
            live.backup(copy)
        return target

    def reconcile(self, snapshot: Path, name: str, ledger: Path) -> dict:
        """Run the operator's command on a copy of ``snapshot`` and work with it from here on."""
        self.db = self.ws.path(name)
        shutil.copyfile(snapshot, self.db)
        argv, env = command("server")
        done = run_process(
            [*argv, "reconcile-restore", "--db", str(self.db), "--ledger", str(ledger)],
            capture_output=True, text=True, env=clean_env() | env, timeout=allow(60),
        )
        assert done.returncode == 0, done.stderr[-1500:]
        return json.loads(done.stdout)

    def visibility(self, *room_ids: str) -> dict[str, list[tuple]]:
        marks = ",".join("?" for _ in room_ids)
        return {
            table: sorted(self.rows(f"SELECT * FROM {table} WHERE room_id IN ({marks})", *room_ids), key=repr)
            for table in VISIBILITY
        }

    def human(self, name: str, room_id: str, path: str, body: dict):
        return self.api.raw("POST", f"/v1/account/rooms/{room_id}/{path}", self.sessions[name], json=body)

    def decide(self, room_id: str, path: str, username: str) -> None:
        answer = self.human("alice", room_id, path, {"username": username})
        assert answer.status_code == 200, answer.text

    def membership(self, room_id: str, member: Member) -> str:
        ((membership_id,),) = self.rows(
            "SELECT membership_id FROM room_members WHERE room_id = ? AND member_id = ?", room_id, member.member_id
        )
        return membership_id

    def remove(self, leader: Member, room_id: str, member: Member) -> None:
        self.api.call(
            "POST", f"/v1/rooms/{room_id}/members/{member.member_id}/remove", leader.token,
            json={"membership_id": self.membership(room_id, member)},
        )


class _Cast:
    def __init__(self, world: _Deployment) -> None:
        def enroll(account: str, name: str) -> Member:
            return world.api.enroll(world.sessions[account], name, harness=f"h-{name}", session=f"s-{name}")

        self.lead = enroll("alice", "Lead")
        self.carol, self.carol_two = enroll("carol", "Carol"), enroll("carol", "Carol Two")
        self.dave, self.dave_two = enroll("dave", "Dave"), enroll("dave", "Dave Two")
        self.erin = enroll("erin", "Erin")


def _family(world: _Deployment, cast: _Cast, name: str) -> tuple[str, str]:
    """A hidden root and child that carol and dave have joined."""
    api, lead = world.api, cast.lead
    root = api.create_room(lead, name, visible_to=["carol", "dave"])
    api.read_and_ack_board(lead, root)
    child = api.call(
        "POST", f"/v1/rooms/{root}/children", lead.token,
        json={"name": f"{name} side", "client_request_id": str(uuid4())},
    )["room_id"]
    api.read_and_ack_board(lead, child)
    for room_id in (root, child):
        for member in (cast.carol, cast.dave):
            api.join(member, room_id)
    return root, child


def _before_the_snapshot(world: _Deployment, cast: _Cast) -> _Rooms:
    api, lead = world.api, cast.lead
    rooms = _Rooms(
        *_family(world, cast, "Secret plan"), *_family(world, cast, "Secret purged"),
        *_family(world, cast, "Secret lost"),
    )
    for member in (cast.carol_two, cast.dave_two):
        api.call(
            "POST", f"/v1/rooms/{rooms.main}/invitations", lead.token,
            json={"member_id": member.member_id, "client_request_id": str(uuid4())},
        )
    api.call("POST", f"/v1/rooms/{rooms.side}/archive", lead.token)
    # The rooms to purge hold a list, a fence each, a first entry and three decisions.
    for room_id in (rooms.purged_side, rooms.purged):
        world.remove(lead, room_id, cast.dave)
        api.call("POST", f"/v1/rooms/{room_id}/leave", cast.carol.token)
    world.decide(rooms.purged, "visible-to/revoke", "carol")
    assert [len(rows) for rows in world.visibility(rooms.purged, rooms.purged_side).values()] == [2, 2, 4]
    for room_id in (rooms.purged_side, rooms.purged):
        api.call("POST", f"/v1/rooms/{room_id}/archive", lead.token)
    pool = api.call("GET", f"/v1/rooms/{rooms.lost_side}/trusted-pool", lead.token)
    trusted = world.human("alice", rooms.lost_side, "trusted-pool", {
        "policy_revision": pool["policy_revision"], "add_owner_ids": [world.owners["carol"]],
    })
    assert trusted.status_code == 200, trusted.text

    world.stop()
    for room_id in (rooms.purged_side, rooms.purged):
        world.change("UPDATE rooms SET production_expires_us = 1 WHERE room_id = ?", room_id)
    for order, room_id in enumerate((rooms.lost_side, rooms.lost), 1):
        world.change("UPDATE rooms SET leadership_grace_deadline_us = ? WHERE room_id = ?", order, room_id)
    world.start()
    wait_for(
        lambda: world.rows("SELECT COUNT(*) FROM rooms WHERE purged_at IS NOT NULL") == [(2,)],
        world.server.proc, allow(30), "the purge of two rooms",
    )
    assert world.rows(
        "SELECT DISTINCT archive_reason FROM rooms WHERE room_id IN (?, ?)", rooms.lost, rooms.lost_side
    ) == [("trusted_leadership_lost",)]
    return rooms


def _assert_closed_rooms_take_nothing(world: _Deployment, cast: _Cast, rooms: _Rooms) -> None:
    """Every way to change who sees a closed or purged room is refused and writes nothing."""
    closed = (rooms.side, rooms.purged, rooms.purged_side, rooms.lost, rooms.lost_side)
    before, ledger = world.visibility(*closed), world.ledger.read_bytes()
    tombstones = world.visibility(rooms.purged, rooms.purged_side)
    assert tombstones == {table: [] for table in VISIBILITY}, tombstones
    for room_id in (rooms.lost, rooms.lost_side, rooms.side, rooms.purged):
        revision = world.rows("SELECT policy_revision FROM rooms WHERE room_id = ?", room_id)[0][0]
        members = world.rows(
            "SELECT membership_id FROM room_members WHERE room_id = ? AND member_id = ?", room_id, cast.dave.member_id
        )
        answers = [
            world.human("alice", room_id, "visible-to", {"username": "erin"}),
            world.human("alice", room_id, "visible-to/revoke", {"username": "dave"}),
            world.human("alice", room_id, "trusted-pool", {
                "policy_revision": revision, "add_owner_ids": [world.owners["dave"]],
            }),
            world.api.raw(
                "POST", f"/v1/rooms/{room_id}/visible-to", cast.lead.token, json={"username": "erin"}
            ),
            world.api.raw(
                "POST", f"/v1/rooms/{room_id}/members/{cast.dave.member_id}/remove", cast.lead.token,
                json={"membership_id": members[0][0] if members else GHOST.replace("-", "")},
            ),
        ]
        assert [answer.status_code in (403, 404, 409) for answer in answers] == [True] * 5, (
            room_id, [(answer.status_code, answer.text) for answer in answers]
        )
    assert world.visibility(*closed) == before
    assert world.ledger.read_bytes() == ledger


def _assert_unused(world: _Deployment, member: Member, account: str, hidden_ids: tuple[str, ...]) -> None:
    """Every request that names a room gets the answer for an ID that was never used."""
    ids = {
        "self": member.member_id, "self_owner": world.owners[account], "self_username": account,
        "member_id": member.member_id, "task_id": GHOST, "invitation_id": GHOST, "proposal_id": GHOST,
    }
    compared = 0
    for route, variants in room_requests(ids).items():
        method, template = route.split(" ", 1)
        human = template.startswith("/v1/account/") or route in ACCOUNT_SESSION_ROUTES
        token = world.sessions[account] if human else member.token
        for query, body in variants:
            answers = []
            for room_id in (str(uuid4()), *hidden_ids):
                path = template.format(room_id=room_id, share_id=GHOST, **ids) + query
                answer = world.api.raw(method, path, token, json=body)
                answers.append((answer.status_code, answer.text.replace(room_id, "<room>")))
            assert answers[0][0] not in (401, 422), (route, query, answers[0])
            assert set(answers) == {answers[0]}, (route, query, answers)
            compared += len(hidden_ids)
    assert compared > 50 * len(hidden_ids)
    for path in ("/v1/rooms", "/v1/rooms/archive", "/v1/room-directory", "/v1/invitations", "/v1/room-notices",
                 "/v1/inbox", "/v1/presence"):
        seen = world.api.raw("GET", path, member.token)
        assert seen.status_code == 200, seen.text
        assert "Secret plan" not in seen.text and not [room for room in hidden_ids if room in seen.text], (path, seen.text)


def _closed_notices(world: _Deployment, member: Member) -> set[str]:
    notices = world.api.call("GET", "/v1/room-notices", member.token)["notices"]
    return {notice["room_id"] for notice in notices if notice["kind"] == "private_room_closed"}


def _assert_removed(world: _Deployment, cast: _Cast, room_id: str) -> None:
    """dave stays listed. His account reads nothing and joins with no old invitation."""
    for member in (cast.dave, cast.dave_two):
        assert world.api.raw("GET", f"/v1/rooms/{room_id}/messages", member.token).status_code == 404
        refused = world.api.raw("POST", f"/v1/rooms/{room_id}/join", member.token)
        assert refused.status_code == 403, refused.text
        invited = world.api.call("GET", "/v1/invitations", member.token)["invitations"]
        assert room_id not in {invitation["room_id"] for invitation in invited}


def _assert_decisions_hold(world: _Deployment, cast: _Cast, rooms: _Rooms) -> None:
    for member in (cast.carol, cast.carol_two):
        _assert_unused(world, member, "carol", (rooms.main, rooms.side, rooms.revived, rooms.purged))
    _assert_removed(world, cast, rooms.main)
    _assert_closed_rooms_take_nothing(world, cast, rooms)


@pytest.mark.scenario(
    "NS-46",
    "Restored with a newer ledger, a real Server keeps every later revoke and removal in hidden rooms",
)
def test_a_restore_keeps_what_was_decided_about_hidden_rooms_after_the_snapshot(ws):
    world = _Deployment(ws)
    cast = _Cast(world)
    rooms = _before_the_snapshot(world, cast)
    _assert_closed_rooms_take_nothing(world, cast, rooms)
    revived = world.human("alice", rooms.lost, "revive", {"member_id": cast.lead.member_id})
    assert revived.status_code == 200, revived.text
    rooms.revived = revived.json()["successor_room_id"]
    world.api.read_and_ack_board(cast.lead, rooms.revived)
    assert rooms.side in _closed_notices(world, cast.carol)
    snapshot = world.snapshot("snapshot.db")
    ledger_then = world.ledger.read_bytes()  # holds the first entry of every room in the snapshot
    ((frozen,),) = world.rows("SELECT frozen_trusted_pool FROM rooms WHERE room_id = ?", rooms.lost_side)
    assert world.owners["carol"] in frozen

    # 1. Decisions after the snapshot, on the live Server.
    world.api.call("POST", f"/v1/rooms/{rooms.main}/leave", cast.carol.token)
    world.decide(rooms.main, "visible-to/revoke", "carol")
    world.decide(rooms.revived, "visible-to/revoke", "carol")
    world.remove(cast.lead, rooms.main, cast.dave)

    def agent_grants(username: str) -> None:
        world.api.call(
            "POST", f"/v1/rooms/{rooms.main}/visible-to", cast.lead.token, json={"username": username}
        )

    agent_grants("erin")
    world.api.join(cast.erin, rooms.main)
    agent_grants("carol")  # listed again, without the notice that the revoke deleted
    assert rooms.side not in _closed_notices(world, cast.carol)
    world.decide(rooms.main, "visible-to/revoke", "carol")
    _assert_decisions_hold(world, cast, rooms)
    world.stop()

    # 2. The later decisions alone suffice. On a live Server each also ends the pending
    #    invitations with entries of their own, which would hide a replay that does not.
    deployment_id = json.loads(world.ledger.read_text().splitlines()[0])["deployment_id"]
    entries = load_and_verify_ledger(world.ledger, expected_deployment_id=deployment_id)
    ws.path("decisions.jsonl").write_bytes(ledger_then)
    alone = ReconciliationLedger(ws.path("decisions.jsonl"), deployment_id)
    pending = "SELECT invitee_member_id FROM room_invitations WHERE status = 'pending' AND room_id = ?"
    applied = {digest for (digest,) in world.rows("SELECT digest FROM room_visible_to_decisions")}
    for entry in entries[len(ledger_then.splitlines()):]:
        if entry.kind in DECISIONS and entry.digest in applied:
            alone.append(entry.kind, entry.payload, entry.recorded_at)
    world.db = snapshot
    assert {row[0] for row in world.rows(pending, rooms.main)} == {cast.carol_two.member_id, cast.dave_two.member_id}
    world.reconcile(snapshot, "decisions-only.db", ws.path("decisions.jsonl"))
    assert world.rows(pending, rooms.main) == []

    # 3. The restore an operator runs, with the whole ledger. The closed child's own record
    #    of whom it trusted is put back, so that the list has to refuse carol by itself.
    summary = world.reconcile(snapshot, "restored.db", world.ledger)
    assert summary["applied_visibility_revocations"] == 2 and summary["applied_visibility_fences"] == 1, summary
    assert frozen != world.rows("SELECT frozen_trusted_pool FROM rooms WHERE room_id = ?", rooms.lost_side)[0][0]
    world.change("UPDATE rooms SET frozen_trusted_pool = ? WHERE room_id = ?", frozen, rooms.lost_side)
    for restart in (False, True):
        world.start()
        _assert_decisions_hold(world, cast, rooms)
        # A grant made after the snapshot is lost, and fails closed.
        _assert_unused(world, cast.erin, "erin", (rooms.main, rooms.side, rooms.lost_side, rooms.purged))
        # carol may still read the old family that closed while she was listed, and not lead it.
        refused = world.human("carol", rooms.lost_side, "revive", {"member_id": cast.carol.member_id})
        assert refused.status_code == 403, refused.text
        if not restart:
            world.stop()

    # 4. Listed again by an agent, carol finds the room, and nothing from before the revoke.
    agent_grants("carol")
    assert rooms.side not in _closed_notices(world, cast.carol)
    world.api.join(cast.carol, rooms.main)
    world.stop()
