"""A hidden room answers a non-listed account exactly as a room that does not exist.

Two guarantees (docs/modules/room-visibility.md#two-guarantees):

* an account that was never listed gets byte-identical answers for the hidden room's ID
  and for an unused ID, on every route that names a room, and nothing is written;
* an account that was revoked gets the same from the commit of the revoke on.

The sweep walks the Server's own route table, so a route added later is covered or the
test fails until it is given a request here.
"""

from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path
from uuid import uuid4

import pytest
from visibility_world import Account, Member, World

_MEMBERSHIP = "00000000000000000000000000000000"
_TIME = "2026-12-13T12:00:00Z"
_GHOST = "00000000-0000-4000-8000-00000000dead"

# Operator routes are the stated exception and are checked in their own test below.
_OPERATOR_PREFIXES = ("/v1/console/",)


def _requests(ids: dict[str, str]) -> dict[str, list[tuple[str, dict | None]]]:
    """For every route that names a room: the (query, body) variants to send."""
    m, uid = ids["member_id"], lambda: str(uuid4())
    return {
        "GET /v1/rooms/{room_id}": [("", None)],
        "GET /v1/rooms/{room_id}/addressed-task-numbers": [("?status=open", None)],
        "GET /v1/rooms/{room_id}/board": [("", None)],
        "GET /v1/rooms/{room_id}/board/view": [("", None)],
        "GET /v1/rooms/{room_id}/children": [("", None), ("?limit=1", None)],
        "GET /v1/rooms/{room_id}/invitations": [("", None)],
        "GET /v1/rooms/{room_id}/leadership/candidates": [("", None)],
        "GET /v1/rooms/{room_id}/members": [("", None)],
        "GET /v1/rooms/{room_id}/membership-state": [(f"?expected_member_id={ids['self']}", None)],
        "GET /v1/rooms/{room_id}/messages": [("", None), ("?after=0&limit=1", None)],
        "GET /v1/rooms/{room_id}/revive": [("", None)],
        "GET /v1/rooms/{room_id}/search": [("?q=launch", None), ("?q=secret&limit=1", None)],
        "GET /v1/rooms/{room_id}/share-tokens": [("", None)],
        "GET /v1/rooms/{room_id}/sync": [
            (f"?expected_member_id={ids['self']}&membership_id={_MEMBERSHIP}", None),
        ],
        "GET /v1/rooms/{room_id}/tasks": [("", None)],
        "GET /v1/rooms/{room_id}/tasks/{task_id}": [("", None)],
        "GET /v1/rooms/{room_id}/tasks/{task_id}/events": [("", None)],
        "GET /v1/rooms/{room_id}/trusted-pool": [("", None)],
        "GET /v1/rooms/{room_id}/visible-to": [("", None)],
        "PATCH /v1/rooms/{room_id}/members/{member_id}/responsibility": [
            ("", {"membership_id": _MEMBERSHIP, "description": "Writes things."}),
        ],
        "POST /v1/account/rooms/{room_id}/recover-leadership": [("", {"member_id": ids["self"]})],
        "POST /v1/account/rooms/{room_id}/revive": [("", {"member_id": ids["self"]})],
        "POST /v1/account/rooms/{room_id}/trusted-pool": [
            ("", {"policy_revision": 1, "add_owner_ids": [ids["self_owner"]]}),
            ("", {"policy_revision": 99, "add_owner_ids": [ids["self_owner"]]}),
        ],
        "POST /v1/account/rooms/{room_id}/trusted-pool/proposals/{proposal_id}/confirm": [
            ("", {"policy_revision": 1, "add_owner_ids": [ids["self_owner"]]}),
        ],
        "POST /v1/account/rooms/{room_id}/trusted-pool/proposals/{proposal_id}/reject": [("", None)],
        "POST /v1/account/rooms/{room_id}/visibility": [
            ("", {"policy_revision": 1, "visibility": "public"}),
            ("", {"policy_revision": 99, "visibility": "private"}),
        ],
        "POST /v1/account/rooms/{room_id}/visible-to": [("", {"username": ids["self_username"]})],
        "POST /v1/account/rooms/{room_id}/visible-to/revoke": [("", {"username": "alice"})],
        "POST /v1/rooms/{room_id}/archive": [("", None)],
        "POST /v1/rooms/{room_id}/board": [("", {"version": 1, "rules": "r", "protocol": "p"})],
        "POST /v1/rooms/{room_id}/board/ack": [("", {"version": 1})],
        "POST /v1/rooms/{room_id}/check-in": [("", {"status": "here"})],
        "POST /v1/rooms/{room_id}/children": [
            ("", {"name": "Side", "client_request_id": uid()}),
            ("", {"name": "Side", "client_request_id": uid(), "visible_to": []}),
        ],
        "POST /v1/rooms/{room_id}/invitations": [
            ("", {"member_id": ids["self"], "client_request_id": uid()}),
        ],
        "POST /v1/rooms/{room_id}/invitations/{invitation_id}/revoke": [("", None)],
        "POST /v1/rooms/{room_id}/join": [
            ("", None), ("", {}), ("", {"invitation_id": ids["invitation_id"]}),
        ],
        "POST /v1/rooms/{room_id}/leadership/confirm": [("", {"leadership_epoch": 1})],
        "POST /v1/rooms/{room_id}/leadership/deputy": [
            ("", {"leadership_epoch": 1, "member_id": ids["self"], "membership_id": _MEMBERSHIP}),
        ],
        "POST /v1/rooms/{room_id}/leadership/handoff": [("", {"leadership_epoch": 1, "mode": "auto"})],
        "POST /v1/rooms/{room_id}/lease/extend": [("", {"seconds": 60, "expected_expires_at": _TIME})],
        "POST /v1/rooms/{room_id}/leave": [("", None)],
        "POST /v1/rooms/{room_id}/members/{member_id}/remove": [("", {"membership_id": _MEMBERSHIP})],
        "POST /v1/rooms/{room_id}/messages": [
            ("", {"client_message_id": uid(), "text": "hi"}),
            ("", {"client_message_id": uid(), "text": "hi", "mention_member_id": m}),
        ],
        "POST /v1/rooms/{room_id}/share-tokens": [("", {"client_request_id": uid()})],
        "POST /v1/rooms/{room_id}/share-tokens/redeem": [("", {"share_token": "x" * 43})],
        "POST /v1/rooms/{room_id}/share-tokens/{share_id}/revoke": [("", {})],
        "POST /v1/rooms/{room_id}/tasks": [("", {"client_task_id": uid(), "title": "T"})],
        "POST /v1/rooms/{room_id}/tasks/{task_id}/finish": [("", None), ("", {})],
        "POST /v1/rooms/{room_id}/tasks/{task_id}/join": [("", None)],
        "POST /v1/rooms/{room_id}/tasks/{task_id}/progress": [
            ("", {"client_progress_id": uid(), "note": "n"}),
        ],
        "POST /v1/rooms/{room_id}/trusted-pool/proposals": [
            ("", {"policy_revision": 1, "add_owner_ids": [ids["self_owner"]]}),
        ],
        "POST /v1/rooms/{room_id}/visible-to": [("", {"username": ids["self_username"]})],
    }


def _room_routes(world: World) -> list[str]:
    found = set()
    for route in world.client.app.routes:
        path = getattr(route, "path", "")
        if "{room_id}" not in path or path.startswith(_OPERATOR_PREFIXES):
            continue
        for method in sorted(getattr(route, "methods", ()) - {"HEAD", "OPTIONS"}):
            found.add(f"{method} {path}")
    return sorted(found)


def _digest(world: World) -> dict[str, str]:
    """A content hash of every table, to see exactly what a request wrote."""
    digests = {}
    with sqlite3.connect(world.db_path) as connection:
        tables = [
            row[0] for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
            )
        ]
        for table in tables:
            rows = connection.execute(f'SELECT * FROM "{table}"').fetchall()
            digests[table] = hashlib.sha256(repr(sorted(map(repr, rows))).encode()).hexdigest()
    return digests


def _answer(world: World, token: str, method: str, path: str, body, room_id: str):
    """Everything a caller can observe, with the room ID it sent itself made comparable."""
    before = _digest(world)
    response = world.client.request(
        method, path, headers={"Authorization": f"Bearer {token}"}, json=body
    )
    after = _digest(world)
    headers = {
        name: value.replace(room_id, "<room>")
        for name, value in response.headers.items() if name.lower() != "date"
    }
    wrote = sorted(table for table in after if after[table] != before.get(table))
    return response.status_code, headers, response.content.replace(room_id.encode(), b"<room>"), wrote


def _sweep(world: World, caller: Member, hidden_room_id: str, ids: dict[str, str]) -> int:
    """Send every room request for the hidden room and for an unused ID; demand equality."""
    ids = {
        **ids, "self": caller.member_id, "self_owner": caller.account.owner_id,
        "self_username": caller.account.username,
    }
    table = _requests(ids)
    routes = _room_routes(world)
    assert set(routes) == set(table), (
        "Every route that names a room needs a request in the leak sweep. "
        f"Missing: {sorted(set(routes) - set(table))}; stale: {sorted(set(table) - set(routes))}"
    )
    compared = 0
    malformed: list[tuple] = []
    for route in routes:
        method, template = route.split(" ", 1)
        token = caller.account.session if template.startswith("/v1/account/") else caller.token
        for query, body in table[route]:
            unused = str(uuid4())
            answers = []
            for room_id in (unused, hidden_room_id):
                path = template.format(
                    room_id=room_id, task_id=ids["task_id"], member_id=ids["member_id"],
                    invitation_id=ids["invitation_id"], proposal_id=ids["proposal_id"],
                    share_id=_GHOST,
                ) + query
                answers.append(_answer(world, token, method, path, body, room_id))
            assert answers[0] == answers[1], (route, query, body, answers)
            status, _, content, _ = answers[1]
            # The request itself is well formed: the answer is about the room, not the body.
            if status == 422:
                malformed.append((route, query, body))
            assert status != 200 or route.endswith("/leave"), (route, content)
            assert hidden_room_id.encode() not in content
            compared += 1
    assert not malformed, f"These probes were rejected for their shape, not for the room: {malformed}"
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

    hidden_state = _room_state(world, [live, closed])
    compared = 0
    for target in (live, closed):
        for room_id in (target["room_id"], target["child_id"]):
            compared += _sweep(world, outsider, room_id, target)
    assert compared > 200
    # The whole sweep wrote nothing about the rooms, and the lists are still unchanged.
    assert _room_state(world, [live, closed]) == hidden_state
    assert _lists(world, outsider) == lists_before
    # No hint reached the outsider either.
    for ids in (live, closed):
        for value in (ids["room_id"], ids["child_id"]):
            for answer in _lists(world, outsider).values():
                assert value.encode() not in answer[1]


def _room_state(world: World, targets: list[dict]) -> dict:
    """Every stored row that belongs to the given rooms."""
    room_ids = [t[key] for t in targets for key in ("room_id", "child_id")]
    marks = ",".join("?" for _ in room_ids)
    state = {}
    with sqlite3.connect(world.db_path) as connection:
        tables = [
            row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        ]
        for table in tables:
            columns = [row[1] for row in connection.execute(f'PRAGMA table_info("{table}")')]
            if "room_id" in columns:
                state[table] = sorted(
                    map(repr, connection.execute(
                        f'SELECT * FROM "{table}" WHERE room_id IN ({marks})', room_ids
                    ))
                )
    return state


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
    archive = world.get(successor, f"/v1/members/{former.member_id}/archive")
    assert room_id.encode() not in archive.content
    history = world.get(
        successor, f"/v1/members/{former.member_id}/archive/room/{room_id}/messages"
    )
    unknown = world.get(
        successor, f"/v1/members/{former.member_id}/archive/room/{uuid4()}/messages"
    )
    assert (history.status_code, history.content) == (unknown.status_code, unknown.content)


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
