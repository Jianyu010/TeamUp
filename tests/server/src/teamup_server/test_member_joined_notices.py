"""Arrival rows are bound to the recipient's membership and current board."""

from concurrent.futures import ThreadPoolExecutor

import pytest
from test_contract import api, confirm, enroll, error, get, join, member, post, room


@pytest.fixture
def team(tmp_path):
    with api(tmp_path / "team.sqlite3") as client:
        for name in ("sender", "target", "reader", "outsider"):
            assert enroll(client, name).is_success
        yield client


def arrivals(team, actor="sender", suffix=""):
    response = get(team, actor, "/inbox?kinds=member_joined" + suffix)
    assert response.is_success
    return response.json()["events"]


def test_concurrent_arrival_board_ack_and_control_boundaries(team):
    path = room(team, rules="Read this")
    with ThreadPoolExecutor(max_workers=3) as pool:
        list(pool.map(lambda _: join(team, "target", path), range(3)))
    assert arrivals(team) == []
    confirm(team, "sender", path)
    confirm(team, "target", path)
    for actor in ("target", "outsider"):
        assert arrivals(team, actor) == []
    (event,) = arrivals(team)
    event_id = event["event_id"]
    assert event == {
        "event_id": event_id,
        "kind": "member_joined",
        "member_id": member(team, "target"),
        "room_id": path.split("/")[-1],
        "role_description": "target",
        "recipient_membership_id": get(
            team, "sender", "/rooms?include_membership=true"
        ).json()["rooms"][0]["membership_id"],
        "same_account": False,
    }
    assert get(team, "sender", "/inbox").json()["events"] == []
    error(post(team, "target", f"/inbox/{event_id}/ack"), 404, "not_found")
    error(
        post(team, "sender", "/inbox/ack", json={"event_ids": [event_id]}),
        404,
        "not_found",
    )
    error(post(team, "sender", f"/inbox/{event_id}/complete"), 404, "not_found")
    update = {"version": 1, "rules": "Updated", "protocol": "Again"}
    assert post(team, "sender", path + "/board", json=update).is_success
    assert arrivals(team) == []
    error(post(team, "sender", f"/inbox/{event_id}/ack"), 404, "not_found")
    assert get(team, "sender", path + "/board").is_success
    assert post(team, "sender", path + "/board/ack", json={"version": 2}).is_success
    assert arrivals(team) == [event]
    for _ in range(2):
        assert post(team, "sender", f"/inbox/{event_id}/ack").json() == {
            "event_id": event_id
        }
    assert arrivals(team) == []


def test_rejoin_fanout_mixed_paging_and_cleanup(team):
    path = room(team)
    confirm(team, "sender", path)
    join(team, "target", path)
    confirm(team, "target", path)
    assert post(
        team,
        "target",
        path + "/messages",
        json={"client_message_id": "id", "text": "Hello"},
    ).is_success
    join(team, "reader", path)
    first, second = arrivals(team)
    assert arrivals(team, suffix="&limit=1") == [first]
    assert arrivals(team, suffix=f"&after={first['event_id']}") == [second]
    events = get(team, "sender", "/inbox?kinds=message,member_joined").json()["events"]
    assert [x["kind"] for x in events] == ["member_joined", "message", "member_joined"]
    assert [x["event_id"] for x in events] == sorted(x["event_id"] for x in events)
    (other,) = arrivals(team, "target")
    assert other["member_id"] == second["member_id"]
    assert post(team, "target", path + "/leave").is_success
    join(team, "target", path)
    confirm(team, "target", path)
    assert arrivals(team, "target") == []
    error(post(team, "target", f"/inbox/{other['event_id']}/ack"), 404, "not_found")
    third = arrivals(team)[-1]
    assert arrivals(team) == [first, second, third]
    assert third["member_id"] == first["member_id"]
    assert third["event_id"] > second["event_id"]
    assert post(team, "sender", path + "/archive").is_success
    assert arrivals(team) == []
    error(post(team, "sender", f"/inbox/{first['event_id']}/ack"), 404, "not_found")


@pytest.mark.parametrize("end", ["remove", "retire", "disable"])
def test_private_arrival_after_commit_and_recipient_cleanup(tmp_path, end):
    from contextlib import closing
    from sqlite3 import connect

    from teamup_core import Collaboration, CollaborationError
    from test_private_room_races import _setup_account_and_member

    database = tmp_path / "room.sqlite3"
    core = Collaboration(database, {})
    _, _, _, lead = _setup_account_and_member(core, "leader", "Leader")
    _, owner, target_id, target = _setup_account_and_member(core, "target", "Target")
    _, peer_owner, peer_id, peer = _setup_account_and_member(core, "peer", "Peer")
    room_id = core.create_room(lead, "Test", "Rules", "Protocol", visibility="private")[
        "room_id"
    ]

    def invite(member_id, token):
        receipt = core.invite_to_room(lead, room_id, member_id, "invite-" + member_id)
        core.join_room(token, room_id, invitation_id=receipt["invitation_id"])

    invite(target_id, target)
    core.read_board(target, room_id)
    core.confirm_board(target, room_id, 1)

    def pending():
        return core.inbox(target, 0, 100, ["member_joined"])

    with pytest.raises(CollaborationError):
        core.join_room(peer, room_id)
    assert pending() == []
    observed = []
    with core.inbox_changes(target)(lambda: observed.extend(pending())):
        invite(peer_id, peer)
    (event,) = observed
    assert event["member_id"] == peer_id
    core.rename_member(peer_owner, peer_id, "Different")
    core = Collaboration(database, {})
    assert pending() == [event]
    assert event["role_description"] == "Peer"
    if end == "remove":
        core.remove_room_member(
            lead, room_id, target_id, event["recipient_membership_id"]
        )
        assert pending() == []
    elif end == "retire":
        core.retire_member(owner, target_id)
    else:
        core.disable_account("target")
    with pytest.raises(CollaborationError, match="not_found|unauthorized"):
        core.acknowledge_event(target, event["event_id"])
    with closing(connect(database)) as db:
        assert (
            db.execute(
                "SELECT 1 FROM member_joined_events WHERE recipient_member_id = ?",
                (target_id,),
            ).fetchall()
            == []
        )


def test_legacy_memberships_are_not_backfilled_and_existing_event_ids_survive(tmp_path):
    from contextlib import closing
    from sqlite3 import connect

    database = tmp_path / "legacy.db"
    with api(database) as client:
        for name in ("sender", "target", "reader"):
            assert enroll(client, name).is_success
        path = room(client)
        confirm(client, "sender", path)
        join(client, "target", path)
        confirm(client, "target", path)
        assert post(
            client,
            "target",
            path + "/messages",
            json={"client_message_id": "old", "text": "old"},
        ).is_success
        original = get(client, "sender", "/inbox").json()["events"]
        assert len(original) == 1
    with closing(connect(database)) as db, db:
        db.execute("DROP TRIGGER arrivals_end_with_membership")
        db.execute("DROP TABLE member_joined_events")
    with api(database) as client:
        assert arrivals(client) == []
        assert get(client, "sender", "/inbox").json()["events"] == original
        join(client, "reader", path)
        (event,) = arrivals(client)
        assert event["event_id"] > original[0]["event_id"]


def test_board_ack_signals_newly_readable_arrival_once_after_commit(tmp_path):
    from teamup_core import Collaboration
    from test_private_room_races import _setup_account_and_member

    core = Collaboration(tmp_path / "room.sqlite3", {})
    _, _, _, lead = _setup_account_and_member(core, "leader", "Leader")
    _, _, peer_id, peer = _setup_account_and_member(core, "peer", "Peer")
    room_id = core.create_room(lead, "Test", "Rules", "Protocol")["room_id"]
    core.join_room(peer, room_id)
    kinds = ["member_joined", "mention", "message"]
    assert core.inbox(lead, 0, 100, kinds) == []
    observed = []

    def observe():
        observed.append(core.inbox(lead, 0, 100, kinds))

    with core.inbox_changes(lead)(observe):
        core.read_board(lead, room_id)
        assert observed == []
        core.confirm_board(lead, room_id, 1)
        core.confirm_board(lead, room_id, 1)
    [(event,)] = observed
    assert event["kind"] == "member_joined"
    assert event["member_id"] == peer_id
    assert event["room_id"] == room_id
