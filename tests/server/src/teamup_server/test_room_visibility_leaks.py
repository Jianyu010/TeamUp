"""A hidden room answers a non-listed account exactly as a room that does not exist.

Two guarantees (docs/modules/room-visibility.md#two-guarantees):

* an account that was never listed gets byte-identical answers for the hidden room's ID
  and for an unused ID, on every route that names a room, and nothing is written;
* an account that was revoked gets the same from the commit of the revoke on.

The sweep walks the Server's own route table, so a route added later is covered or the
test fails until it is given a request here.
"""

from __future__ import annotations

from pathlib import Path
from uuid import uuid4

import pytest

from tests.server.src.teamup_server.visibility_world import (
    GHOST,
    OPERATOR_PREFIXES,
    Account,
    Member,
    World,
    room_requests,
    room_rows,
    table_digests,
)


def _room_routes(world: World) -> list[str]:
    found = set()
    for route in world.app.routes:
        path = getattr(route, "path", "")
        if "{room_id}" not in path or path.startswith(OPERATOR_PREFIXES):
            continue
        for method in sorted(getattr(route, "methods", ()) - {"HEAD", "OPTIONS"}):
            found.add(f"{method} {path}")
    return sorted(found)


def _answer(world: World, token: str, method: str, path: str, body, room_id: str):
    """Everything a caller can observe, with the room ID it sent itself made comparable."""
    before = table_digests(world.db_path)
    response = world.send(
        method, path, headers={"Authorization": f"Bearer {token}"}, json=body
    )
    after = table_digests(world.db_path)
    headers = {
        name: value.replace(room_id, "<room>")
        for name, value in response.headers.items() if name.lower() != "date"
    }
    wrote = sorted(table for table in after if after[table] != before.get(table))
    return response.status_code, headers, response.content.replace(room_id.encode(), b"<room>"), wrote


# Member-scoped routes that a signed-in human calls with the account session.
ACCOUNT_SESSION_ROUTES = frozenset({"PATCH /v1/rooms/{room_id}/members/{member_id}/responsibility"})


def _sweep(world: World, caller: Member, hidden_room_id: str, ids: dict[str, str]) -> int:
    """Send every room request for the hidden room and for an unused ID; demand equality."""
    ids = {
        **ids, "self": caller.member_id, "self_owner": caller.account.owner_id,
        "self_username": caller.account.username,
    }
    table = room_requests(ids)
    routes = _room_routes(world)
    assert set(routes) == set(table), (
        "Every route that names a room needs a request in the leak sweep. "
        f"Missing: {sorted(set(routes) - set(table))}; stale: {sorted(set(table) - set(routes))}"
    )
    compared = 0
    malformed: list[tuple] = []
    unauthenticated: list[tuple] = []
    for route in routes:
        method, template = route.split(" ", 1)
        # Routes a signed-in human calls take the account session, and act on the
        # caller's own member. A probe with the wrong kind of token is answered 401
        # for both IDs and compares nothing.
        human = template.startswith("/v1/account/") or route in ACCOUNT_SESSION_ROUTES
        token = caller.account.session if human else caller.token
        member_id = caller.member_id if route in ACCOUNT_SESSION_ROUTES else ids["member_id"]
        for query, body in table[route]:
            unused = str(uuid4())
            answers = []
            for room_id in (unused, hidden_room_id):
                path = template.format(
                    room_id=room_id, task_id=ids["task_id"], member_id=member_id,
                    invitation_id=ids["invitation_id"], proposal_id=ids["proposal_id"],
                    share_id=GHOST,
                ) + query
                answers.append(_answer(world, token, method, path, body, room_id))
            assert answers[0] == answers[1], (route, query, body, answers)
            status, _, content, _ = answers[1]
            # The request itself is well formed: the answer is about the room, not the body.
            if status == 422:
                malformed.append((route, query, body))
            if status == 401:
                unauthenticated.append((route, query, body))
            assert status != 200 or route.endswith("/leave"), (route, content)
            assert hidden_room_id.encode() not in content
            compared += 1
    assert not malformed, f"These probes were rejected for their shape, not for the room: {malformed}"
    assert not unauthenticated, (
        f"These probes were rejected for their token, not for the room: {unauthenticated}"
    )
    return compared


def _lists(world: World, member: Member) -> dict[str, tuple[int, bytes]]:
    """Every answer that lists rooms or room data without naming a room."""
    paths = [
        "/v1/room-directory", "/v1/room-directory?limit=1", "/v1/room-directory?limit=2",
        "/v1/rooms", "/v1/rooms?include_membership=true", "/v1/rooms/archive",
        "/v1/invitations", "/v1/inbox", "/v1/inbox?kinds=room_left", "/v1/room-notices",
        "/v1/task-reminders", "/v1/presence", "/v1/members",
        f"/v1/members/{member.member_id}/archive", "/v1/sync/capabilities",
    ]
    answers = {}
    for path in paths:
        response = world.get(member, path)
        content = response.content
        if path == "/v1/presence":  # stamped with the wall clock, which says nothing of rooms
            content = repr({k: v for k, v in response.json().items() if k != "as_of"}).encode()
        answers[path] = (response.status_code, content)
    # Walk the whole directory one room at a time: page fill and cursors must not shift.
    after, page = None, 0
    while True:
        response = world.get(member, "/v1/room-directory?limit=1" + (f"&after={after}" if after else ""))
        answers[f"directory-page-{page}"] = (response.status_code, response.content)
        after, page = response.json()["next_after"], page + 1
        if after is None:
            return answers


def _furnish(world: World, lead: Member, friend: Member, friend_two: Member, name: str) -> dict:
    """A hidden room with everything a probe could hope to find in it."""
    room_id = world.hidden_room(lead, name=name, visible_to=[friend.account.username])
    world.join(friend, room_id)
    message = world.ok(
        lead, "POST", f"/v1/rooms/{room_id}/messages",
        {"client_message_id": str(uuid4()), "text": "the launch date is secret",
         "mention_member_id": friend.member_id},
    )
    task = world.ok(
        lead, "POST", f"/v1/rooms/{room_id}/tasks",
        {"client_task_id": str(uuid4()), "title": "Launch", "addressed_member_ids": [friend.member_id]},
    )
    invitation = world.ok(
        lead, "POST", f"/v1/rooms/{room_id}/invitations",
        {"member_id": friend_two.member_id, "client_request_id": str(uuid4())},
    )
    child = world.ok(
        lead, "POST", f"/v1/rooms/{room_id}/children",
        {"name": f"{name} side room", "client_request_id": str(uuid4())},
    )
    world.ack(lead, child["room_id"])
    pool = world.ok(lead, "GET", f"/v1/rooms/{room_id}/trusted-pool")
    proposal = world.ok(
        lead, "POST", f"/v1/rooms/{room_id}/trusted-pool/proposals",
        {"policy_revision": pool["policy_revision"], "add_owner_ids": [friend.account.owner_id]},
    )
    return {
        "room_id": room_id, "child_id": child["room_id"], "task_id": task["task_id"],
        "member_id": friend.member_id, "invitation_id": invitation["invitation_id"],
        "proposal_id": proposal["proposal_id"], "message_id": str(message["message_id"]),
    }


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


def test_never_listed_account_cannot_tell_a_hidden_room_from_a_missing_one(cast) -> None:
    world, who = cast
    outsider = who["outsider"]
    lists_before = _lists(world, outsider)

    live = _furnish(world, who["lead"], who["friend"], who["friend_two"], "Launch plan")
    closed = _furnish(world, who["lead"], who["friend"], who["friend_two"], "Old plan")
    world.ok(who["lead"], "POST", f"/v1/rooms/{closed['child_id']}/archive")
    world.ok(who["lead"], "POST", f"/v1/rooms/{closed['room_id']}/archive")

    # Nothing that lists rooms changed for the outsider, byte for byte.
    assert _lists(world, outsider) == lists_before

    hidden_state = room_rows(world.db_path, _ids(live, closed))
    compared = 0
    for target in (live, closed):
        for room_id in (target["room_id"], target["child_id"]):
            compared += _sweep(world, outsider, room_id, target)
    assert compared > 200
    # The whole sweep wrote nothing about the rooms, and the lists are still unchanged.
    assert room_rows(world.db_path, _ids(live, closed)) == hidden_state
    assert _lists(world, outsider) == lists_before
    # No hint reached the outsider either.
    for ids in (live, closed):
        for value in (ids["room_id"], ids["child_id"]):
            for answer in _lists(world, outsider).values():
                assert value.encode() not in answer[1]


def test_revoked_account_gets_no_further_access_and_no_new_data(cast) -> None:
    world, who = cast
    lead, former = who["lead"], who["former"]
    target = _furnish(world, lead, who["friend"], who["friend_two"], "Launch plan")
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
        _sweep(world, former, hidden_id, target)
    # Nothing it can list names the room or its child any more.
    for path, (status, content) in _lists(world, former).items():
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


def test_retired_history_of_a_hidden_room_closes_with_the_revoke(cast) -> None:
    """A member that retired inside the room keeps an archive entry; the list decides."""
    world, who = cast
    lead, former = who["lead"], who["former"]
    room_id = _furnish(world, lead, who["friend"], who["friend_two"], "Launch plan")["room_id"]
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
    target = _furnish(world, who["lead"], who["friend"], who["friend_two"], "Launch plan")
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
