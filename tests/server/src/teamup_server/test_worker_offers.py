"""Only the current room leader may discover live, receiver-published offers."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from uuid import uuid4

import pytest
from teamup_server.collaboration import CollaborationError
from test_room_leadership import Team


@pytest.fixture
def members(tmp_path):
    team = Team(tmp_path / "offers.db")
    receiver = team.join("host", "alice", trusted=False)
    other = team.join("alternate", "alice")
    for member in (team.leader, receiver, other):
        team.ack(member)
    roster = team.db.room_members(team.leader, team.room, include_membership=True)
    generations = {m["member_id"]: m["membership_id"] for m in roster}
    offer = {
        "offer_id": str(uuid4()), "leader_member_id": team.id(team.leader),
        "leadership_epoch": team.candidates()["leadership_epoch"],
        "leader_membership_id": generations[team.id(team.leader)],
        "receiver_membership_id": generations[team.id(receiver)], "harnesses": ["dsh", "codex"],
        "remaining": 2, "max_followups": 1, "lease_seconds": 30,
    }
    return team, receiver, other, offer


def test_cross_account_publication_writes_no_offer_or_private_message(members):
    team, _, _, offer = members
    foreign = team.join("foreign-host", "bob", trusted=False)
    team.ack(foreign)
    roster = team.db.room_members(team.leader, team.room, include_membership=True)
    generation = next(r["membership_id"] for r in roster if r["member_id"] == team.id(foreign))
    with pytest.raises(CollaborationError) as denied:
        team.db.publish_worker_offer(foreign, team.room, **{**offer, "receiver_membership_id": generation})
    assert denied.value.code == "forbidden"
    assert team.db.list_worker_offers(team.leader, team.room) == {"offers": []}
    dm = team.db.open_dm(team.leader, team.id(foreign))["dm_id"]
    assert not team.db.dm_history(team.leader, dm, 0, 100)["messages"]


def test_concurrent_renewal_expiry_and_replacement(members):
    team, receiver, _, offer = members
    gate = Barrier(2)

    def publish():
        gate.wait()
        return team.db.publish_worker_offer(receiver, team.room, **offer)

    with ThreadPoolExecutor(2) as pool:
        a, b = pool.submit(publish), pool.submit(publish)
        assert a.result() == b.result() == {"active": True, "offer_id": offer["offer_id"]}
    db = team.restart()
    dm = db.open_dm(team.leader, team.id(receiver))["dm_id"]
    assert len(db.dm_history(team.leader, dm, 0, 100)["messages"]) == 1
    row, = db.list_worker_offers(team.leader, team.room)["offers"]
    assert row["harnesses"] == ["codex", "dsh"] and row["remaining"] == 2
    team.now += timedelta(seconds=30)
    assert db.list_worker_offers(team.leader, team.room) == {"offers": []}
    db.publish_worker_offer(receiver, team.room, **{**offer, "remaining": 1})
    for changes in ({}, {"harnesses": ["codex"]}, {"leadership_epoch": 99}):
        with pytest.raises(CollaborationError) as refused:
            db.publish_worker_offer(receiver, team.room, **{**offer, **changes})
        assert refused.value.code == "conflict"
    assert len(db.dm_history(team.leader, dm, 0, 100)["messages"]) == 1
    replacement = {**offer, "offer_id": str(uuid4()), "harnesses": ["claude-code"]}
    db.publish_worker_offer(receiver, team.room, **replacement)
    db.publish_worker_offer(receiver, team.room, **{**offer, "remaining": 0})
    with pytest.raises(CollaborationError):
        db.publish_worker_offer(receiver, team.room, **offer)
    fresh, = db.list_worker_offers(team.leader, team.room)["offers"]
    assert fresh["offer_id"] == replacement["offer_id"] and fresh["harnesses"] == ["claude-code"]
    db.publish_worker_offer(receiver, team.room, **{**replacement, "lease_seconds": 0})
    assert db.list_worker_offers(team.leader, team.room) == {"offers": []}


def test_handoff_never_transfers_permission_or_notifies_successor(members):
    team, receiver, other, offer = members
    db = team.db
    for member in (receiver, other):
        with pytest.raises(CollaborationError) as denied:
            db.list_worker_offers(member, team.room)
        assert denied.value.code == "forbidden"
    with pytest.raises(CollaborationError):
        db.publish_worker_offer(other, team.room, **offer)
    db.publish_worker_offer(receiver, team.room, **offer)
    candidate = next(c for c in team.candidates()["candidates"] if c["member_id"] == team.id(other))
    done = team.handoff(offer["leadership_epoch"], "choose", member_id=team.id(other),
                        membership_id=candidate["membership_id"])
    assert done["leader_member_id"] == team.id(other)
    with pytest.raises(CollaborationError):
        db.list_worker_offers(team.leader, team.room)
    assert db.list_worker_offers(other, team.room) == {"offers": []}
    with pytest.raises(CollaborationError):
        db.publish_worker_offer(receiver, team.room, **offer)
    dm = db.open_dm(other, team.id(receiver))["dm_id"]
    assert not db.dm_history(other, dm, 0, 100)["messages"]


def test_leave_and_rejoin_requires_fresh_offer(members):
    team, receiver, _, offer = members
    db = team.db
    db.publish_worker_offer(receiver, team.room, **offer)
    db.leave_room(receiver, team.room)
    db.join_room(receiver, team.room)
    team.ack(receiver)
    with pytest.raises(CollaborationError):
        db.publish_worker_offer(receiver, team.room, **offer)
    assert db.list_worker_offers(team.leader, team.room) == {"offers": []}
