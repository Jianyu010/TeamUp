"""A hidden room answers a non-listed account exactly as a room that does not exist.

Two guarantees (docs/modules/room-visibility.md#two-guarantees):

* an account that was never listed gets byte-identical answers for the hidden room's ID
  and for an unused ID, on every route that names a room, and nothing is written;
* an account that was revoked gets the same from the commit of the revoke on.

The sweep walks the Server's own route table, so a route added later is covered or the
test fails until it is given a request here.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from uuid import uuid4

import httpx
import pytest

from tests.server.src.teamup_server.visibility_sweep import (
    OTHER_ROUTES,
    Unused,
    _same,
    furnish,
    lists,
    operator_routes,
    own_room,
    published_routes,
    sweep,
    sweep_through_own_room,
    sweep_wrong_tokens,
)
from tests.server.src.teamup_server.visibility_world import (
    Account,
    World,
    room_rows,
)


@pytest.fixture
def cast(tmp_path: Path):
    world = World(tmp_path)
    accounts = {name: world.account(name) for name in ("alice", "bobby", "carol", "dave")}
    members = {
        "lead": world.member(accounts["alice"], "Lead"),
        "friend": world.member(accounts["bobby"], "Friend"),
        "friend_two": world.member(accounts["bobby"], "Friend Two"),
        "outsider": world.member(accounts["carol"], "Outsider"),
        "former": world.member(accounts["dave"], "Former"),
    }
    # Ordinary rooms the outsider can see, so list answers are not trivially empty.
    for index in range(3):
        room = world.ok(members["lead"], "POST", "/v1/rooms", {"name": f"Open {index}"})
        world.ack(members["lead"], room["room_id"])
    private = world.ok(members["lead"], "POST", "/v1/rooms", {"name": "Plain private", "visibility": "private"})
    world.ack(members["lead"], private["room_id"])
    return world, members


def _ids(*targets: dict) -> list[str]:
    return [target[key] for target in targets for key in ("room_id", "child_id")]


def test_every_published_route_is_covered_or_declared() -> None:
    """A route that takes or returns a room under another name must not slip past the sweep."""
    declared = [route for routes in OTHER_ROUTES.values() for route in routes]
    assert len(declared) == len(set(declared))
    other = {
        route for route in published_routes() if "{room_id}" not in route
    } - set(operator_routes())
    assert other == set(declared), (
        "Say in OTHER_ROUTES what each route has to do with rooms, and probe it if it takes one. "
        f"Missing: {sorted(other - set(declared))}; stale: {sorted(set(declared) - other)}"
    )


class _Answers:
    """Stands in for a World whose Server gives ``reply(sent_id)``."""

    def __init__(self, reply) -> None:
        self.reply = reply

    def written(self) -> list[str]:
        return []

    def send(self, method: str, path: str, **options) -> httpx.Response:
        body, headers = self.reply(path.rsplit("/", 1)[1])
        return httpx.Response(404, text=body, headers=headers)


@pytest.mark.parametrize("reply", [
    lambda sent: ("gone", {}),
    lambda sent: (f'{{"event_id":{sent},"limit":1}}', {"x-page": "1"}),  # of unequal length
    lambda sent: (f"event {sent} of 1", {"location": f"/v1/inbox/{sent}", "x-size": "111"}),
], ids=["no ID", "echoed in JSON", "echoed in a header"])
def test_an_echoed_short_id_is_not_taken_for_a_difference(reply) -> None:
    _same(_Answers(reply), "t", "GET", lambda v: f"/x/{v}", None, (str(2**40), "1"))


@pytest.mark.parametrize("reply", [
    lambda sent: ('{"count":2}' if sent == "1" else '{"count":0}', {}),
    lambda sent: ("gone", {"x-size": "101" if sent == "1" else "100"}),
    lambda sent: ("gone", {"x-room": "1"} if sent == "1" else {}),
    lambda sent: ("gone", {"x-event": "1" if sent == "1" else "none"}),
    lambda sent: ('{"a":1,"b":2}' if sent == "1" else '{"b":2,"a":1}', {}),
    lambda sent: ("gone " if sent == "1" else "gone", {}),
], ids=["number in the body", "number in a header", "a header more", "ID in a header", "order", "length"])
def test_a_real_difference_for_a_short_id_is_found(reply) -> None:
    with pytest.raises(AssertionError):
        _same(_Answers(reply), "t", "GET", lambda v: f"/x/{v}", None, (str(2**40), "1"))


def test_an_unused_id_whose_answer_changes_in_between_is_noticed() -> None:
    """The matrix asks for each unused-ID answer once, and again at the end."""
    replies = ["gone"]
    unused = Unused(_Answers(lambda sent: (replies[0], {})))
    request = ("t", "GET", f"/x/{unused.room_id}", None)
    first = unused.observed(*request)
    assert unused.recheck() == 0  # compared once, so there is nothing to ask again
    assert unused.observed(*request) == first
    assert unused.recheck() == 1
    assert unused.observed("other", *request[1:]) == first  # asked for each sender
    replies[0] = "found"
    with pytest.raises(AssertionError):
        unused.recheck()


@pytest.mark.parametrize("composed", [False, True])
def test_a_sweep_makes_no_event_loop_for_each_request(tmp_path, monkeypatch, composed) -> None:
    """On Windows each loop costs a TCP connection, whose set-up waits without a limit.

    The nightly matrix sends some 30,000 requests, so all of them share one loop.
    """
    world = World(tmp_path, composed=composed)
    member = world.member(world.account("alice"), "Lead")
    world.ok(member, "GET", "/v1/rooms")
    made = []
    init = asyncio.BaseEventLoop.__init__
    monkeypatch.setattr(asyncio.BaseEventLoop, "__init__", lambda loop: made.append(loop) or init(loop))
    lists(world, member)
    assert made == []


def test_never_listed_account_cannot_tell_a_hidden_room_from_a_missing_one(cast) -> None:
    world, who = cast
    outsider = who["outsider"]
    mine = own_room(world, outsider)
    lists_before = lists(world, outsider)

    live = furnish(world, who["lead"], who["friend"], who["friend_two"], "Launch plan")
    closed = furnish(world, who["lead"], who["friend"], who["friend_two"], "Old plan")
    world.ok(who["lead"], "POST", f"/v1/rooms/{closed['child_id']}/archive")
    world.ok(who["lead"], "POST", f"/v1/rooms/{closed['room_id']}/archive")

    # Nothing that lists rooms changed for the outsider, byte for byte.
    assert lists(world, outsider) == lists_before

    hidden_state = room_rows(world.db_path, _ids(live, closed))
    compared = 0
    for target in (live, closed):
        for room_id in (target["room_id"], target["child_id"]):
            compared += sweep(world, outsider, room_id, target)
    assert compared > 200
    events = {row[0] for row in world.rows(
        "SELECT e.event_id FROM inbox_events AS e JOIN messages AS m USING (message_id) "
        "JOIN rooms AS r ON r.room_id = m.room_id WHERE r.visible_to_enabled = 1"
    )}
    assert events
    for target in (live, closed):
        sweep_through_own_room(world, outsider, mine, target, events)
    # The whole sweep wrote nothing about the rooms, and the lists are still unchanged.
    assert room_rows(world.db_path, _ids(live, closed)) == hidden_state
    assert lists(world, outsider) == lists_before
    # No hint reached the outsider either.
    for ids in (live, closed):
        for value in (ids["room_id"], ids["child_id"]):
            for answer in lists(world, outsider).values():
                assert value.encode() not in answer[1]


def test_the_wrong_kind_of_token_is_refused_for_the_token(cast) -> None:
    """Not as a missing room: that answer would also come from a Server that takes the token."""
    world, who = cast
    target = furnish(world, who["lead"], who["friend"], who["friend_two"], "Launch plan")
    assert sweep_wrong_tokens(world, who["outsider"], target["room_id"], target) > 40


def test_revoked_account_gets_no_further_access_and_no_new_data(cast) -> None:
    world, who = cast
    lead, former = who["lead"], who["former"]
    target = furnish(world, lead, who["friend"], who["friend_two"], "Launch plan")
    room_id = target["room_id"]

    # The account is listed, takes part, and collects everything a member collects.
    world.ok(lead, "POST", f"/v1/rooms/{room_id}/visible-to", {"username": "dave"})
    world.join(former, room_id)
    world.join(former, target["child_id"])
    world.ok(
        lead, "POST", f"/v1/rooms/{room_id}/messages",
        {"client_message_id": str(uuid4()), "text": "for you", "mention_member_id": former.member_id},
    )
    world.ok(
        lead, "POST", f"/v1/rooms/{room_id}/tasks",
        {"client_task_id": str(uuid4()), "title": "Yours", "addressed_member_ids": [former.member_id]},
    )
    world.ok(former, "POST", f"/v1/rooms/{target['child_id']}/leave")
    world.remove(lead, room_id, former)  # leaves a `room_left` event and a fence behind
    revoked = world.post(
        lead.account, f"/v1/account/rooms/{room_id}/visible-to/revoke", {"username": "dave"}
    )
    assert revoked.status_code == 200, revoked.text

    # New activity after the revoke.
    world.ok(
        lead, "POST", f"/v1/rooms/{room_id}/messages",
        {"client_message_id": str(uuid4()), "text": "after the revoke"},
    )

    for hidden_id in (room_id, target["child_id"]):
        sweep(world, former, hidden_id, target)
    # Nothing it can list names the room or its child any more.
    for path, (status, content) in lists(world, former).items():
        assert status == 200 or path.endswith("/archive"), (path, content)
        for value in (room_id, target["child_id"], "after the revoke", "Launch plan"):
            assert value.encode() not in content, (path, value)
    # Retired history is closed as well.
    world.ok(former, "POST", "/v1/members/me/retire")
    successor = world.member(former.account, "Former Again")
    # These routes take the account session of the retired member's human.
    human = successor.account.session
    archive = world.get(human, f"/v1/members/{former.member_id}/archive")
    assert archive.status_code == 200, archive.text
    assert room_id.encode() not in archive.content
    assert target["child_id"].encode() not in archive.content
    for hidden_id in (room_id, target["child_id"]):
        history = world.get(human, f"/v1/members/{former.member_id}/archive/room/{hidden_id}/messages")
        unknown = world.get(human, f"/v1/members/{former.member_id}/archive/room/{uuid4()}/messages")
        assert history.status_code not in (200, 401), history.text
        assert (history.status_code, history.content) == (unknown.status_code, unknown.content)


def _unknown(world: World, who, method: str, path: str, value: object, unused: object) -> bool:
    """Whether ``value`` in the path is answered 404 exactly as ``unused`` is, and writes nothing."""
    status, _, _, wrote = _same(world, who.token, method, path.format, None, (str(unused), str(value)))
    return status == 404 and not wrote


def test_a_departure_from_a_hidden_room_is_not_acknowledged_after_the_revoke(cast) -> None:
    world, who = cast
    lead, former = who["lead"], who["former"]
    events = []
    for _ in range(2):
        room_id = world.hidden_room(lead, visible_to=["dave"])
        world.join(former, room_id)
        world.remove(lead, room_id, former)
        ((event_id,),) = world.rows("SELECT event_id FROM room_departures WHERE room_id = ?", room_id)
        events.append(event_id)
    # While the account is listed, its member acknowledges a removal.
    acknowledge = "/v1/inbox/{}/ack"
    assert world.request(former, "POST", acknowledge.format(events[0])).status_code == 200

    world.ok(lead.account, "POST", f"/v1/account/rooms/{room_id}/visible-to/revoke", {"username": "dave"})

    assert _unknown(world, former, "POST", acknowledge, events[1], 987654)
    assert world.rows("SELECT acknowledged FROM room_departures WHERE event_id = ?", events[1]) == [(0,)]


def test_a_closed_child_is_unknown_to_a_revoked_account_that_was_in_it(cast) -> None:
    """The membership in the closed child stays; neither its archive entry nor its revival guide does."""
    world, who = cast
    lead, former = who["lead"], who["former"]
    room_id = world.hidden_room(lead, visible_to=["dave"])
    child_id = world.ok(
        lead, "POST", f"/v1/rooms/{room_id}/children", {"name": "Side", "client_request_id": str(uuid4())}
    )["room_id"]
    world.ack(lead, child_id)
    world.join(former, child_id)
    world.ok(lead, "POST", f"/v1/rooms/{child_id}/archive")

    def archived() -> list[str]:
        return [room["room_id"] for room in world.ok(former, "GET", "/v1/rooms/archive")["rooms"]]

    guide = "/v1/rooms/{}/revive"
    assert archived() == [child_id]
    assert world.ok(former, "GET", guide.format(child_id))["revivable"] is False

    world.ok(lead.account, "POST", f"/v1/account/rooms/{room_id}/visible-to/revoke", {"username": "dave"})

    assert world.rows(
        "SELECT COUNT(*) FROM room_members WHERE room_id = ? AND member_id = ?", child_id, former.member_id
    ) == [(1,)]
    assert archived() == []
    assert _unknown(world, former, "GET", guide, child_id, uuid4())


def test_retired_history_of_a_hidden_room_closes_with_the_revoke(cast) -> None:
    """A member that retired inside the room keeps an archive entry; the list decides."""
    world, who = cast
    lead, former = who["lead"], who["former"]
    room_id = furnish(world, lead, who["friend"], who["friend_two"], "Launch plan")["room_id"]
    world.ok(lead, "POST", f"/v1/rooms/{room_id}/visible-to", {"username": "dave"})
    world.join(former, room_id)
    world.ok(
        lead, "POST", f"/v1/rooms/{room_id}/messages",
        {"client_message_id": str(uuid4()), "text": "before he retired"},
    )
    world.ok(former, "POST", "/v1/members/me/retire")
    human, archive = former.account.session, f"/v1/members/{former.member_id}/archive"
    # The account is still listed, so its human reads what the retired member could read.
    assert room_id in world.get(human, archive).text
    assert "before he retired" in world.get(human, f"{archive}/room/{room_id}/messages").text

    world.ok(
        lead.account, "POST", f"/v1/account/rooms/{room_id}/visible-to/revoke", {"username": "dave"}
    )

    assert world.get(human, archive).status_code == 200
    assert room_id not in world.get(human, archive).text
    closed = world.get(human, f"{archive}/room/{room_id}/messages")
    unknown = world.get(human, f"{archive}/room/{uuid4()}/messages")
    assert closed.status_code == 404
    assert (closed.status_code, closed.content) == (unknown.status_code, unknown.content)


def test_operators_still_see_hidden_rooms_and_every_surface_says_so(cast) -> None:
    world, who = cast
    target = furnish(world, who["lead"], who["friend"], who["friend_two"], "Launch plan")
    room_id = target["room_id"]
    world.core.create_account("opsie", "a sufficiently long test password")
    world.core.grant_console_read("opsie")
    world.core.grant_transcript_read("opsie", room_id)
    console = world.core.login("opsie", "a sufficiently long test password", purpose="console")[
        "access_token"
    ]

    rooms = {r["room_id"]: r for r in world.ok(console, "GET", "/v1/console/rooms")["rooms"]}
    assert rooms[room_id]["visible_to_enabled"] is True
    assert all("visible_to_enabled" not in r for rid, r in rooms.items()
               if rid not in (room_id, target["child_id"]))
    assert world.ok(console, "GET", f"/v1/console/rooms/{room_id}")["room"]["visible_to_enabled"] is True
    for surface in ("timeline", "log", "transcript"):
        assert world.ok(console, "GET", f"/v1/console/rooms/{room_id}/{surface}")["visible_to_enabled"] is True
    # An operator who calls a member route gets the member rules.
    ops_member = world.member(Account("opsie", "", world.login("opsie")), "Ops")
    assert room_id not in world.directory_ids(ops_member)
    assert world.post(ops_member, f"/v1/rooms/{room_id}/join").status_code == 404
