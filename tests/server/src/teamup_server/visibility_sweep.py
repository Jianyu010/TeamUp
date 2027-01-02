"""The leak sweep: compare a hidden room's answers with those for an unused room ID.

Shared by the pull-request sweep (``test_room_visibility_leaks.py``) and the nightly
matrix (NS-44). Contract: docs/modules/room-visibility.md#two-guarantees.
"""

from __future__ import annotations

import json
import re
from collections.abc import Set as AbstractSet
from pathlib import Path
from uuid import UUID, uuid4

from tests.server.src.teamup_server.visibility_world import (
    ACCOUNT_SESSION_ROUTES,
    GHOST,
    MEMBERSHIP,
    OPERATOR_PREFIXES,
    Member,
    World,
    room_requests,
)

ROUTES = Path(__file__).resolve().parents[4] / "tests/contract/golden/http_routes.json"

#: Every published route whose path does not say ``{room_id}``, and what it has to do
#: with rooms. A new route must be entered here, which is the moment to give the sweep a
#: request for it. The ``by_id`` and ``names_room`` routes are probed by the nightly
#: matrix; the ``lists`` routes are what ``lists`` below reads.
OTHER_ROUTES = {
    # The room is in the body, or in the path under another name.
    "names_room": {
        "GET /v1/members/{member_id}/archive/{kind}/{conversation_id}/messages",
        "POST /v1/presence/heartbeat", "POST /v1/room-commands",
    },
    # An ID the Server made for something that may belong to a room.
    "by_id": {
        "GET /v1/inbox/{event_id}/completion", "POST /v1/inbox/ack", "POST /v1/inbox/wake-batch",
        "POST /v1/inbox/{event_id}/ack", "POST /v1/inbox/{event_id}/complete",
        "POST /v1/inbox/{event_id}/wake-attempt", "POST /v1/room-notices/{notice_id}/ack",
        "POST /v1/task-reminders/{reminder_id}/claim",
    },
    # Lists rooms, or something that belongs to rooms, for the caller.
    "lists": {
        "GET /v1/account/members", "GET /v1/auth/capabilities", "GET /v1/dms", "GET /v1/events",
        "GET /v1/inbox", "GET /v1/invitations", "GET /v1/members", "GET /v1/members/me",
        "GET /v1/members/{member_id}/archive", "GET /v1/presence", "GET /v1/room-directory",
        "GET /v1/room-notices", "GET /v1/rooms", "GET /v1/rooms/archive",
        "GET /v1/sync/capabilities", "GET /v1/task-reminders",
    },
    # Creates a room; it names none that exists.
    "creates": {"POST /v1/rooms"},
    # Neither accepts nor returns anything that belongs to a room.
    "no_room": {
        "GET /dashboard/", "GET /v1/dms/{dm_id}/messages", "GET /v1/health",
        "GET /v1/maintenance-notice",
        "GET /v1/members/me/displacement", "GET /v1/members/me/retirement",
        "GET /v1/rooms/private-retention-policy", "GET /v1/version", "PATCH /v1/members/{member_id}",
        "POST /v1/account/members", "POST /v1/account/members/origin",
        "POST /v1/account/members/{member_id}/bind", "POST /v1/account/members/{member_id}/origin",
        "POST /v1/account/members/{member_id}/release",
        "POST /v1/account/private-retention-approvals", "POST /v1/auth/console-session",
        "POST /v1/auth/login", "POST /v1/auth/password", "POST /v1/auth/session/renew",
        "GET /v1/server-identity", "POST /v1/auth/transport-ticket",
        "POST /v1/auth/transport-ticket/redeem",
        "POST /v1/dms", "POST /v1/dms/{dm_id}/messages", "POST /v1/members",
        "POST /v1/members/me/release", "POST /v1/members/me/retire", "POST /v1/members/me/wake",
        "POST /v1/members/{member_id}/bind", "POST /v1/members/{member_id}/retire",
    },
}


def published_routes() -> list[str]:
    return sorted(json.loads(ROUTES.read_text(encoding="utf-8")))


def operator_routes() -> list[str]:
    """The operator exception, and the Console's own static pages."""
    return [
        route for route in published_routes()
        if route.split(" ", 1)[1].startswith((*OPERATOR_PREFIXES, "/console/"))
    ]


def room_routes(world: World) -> list[str]:
    found = set()
    for route in world.app.routes:
        path = getattr(route, "path", "")
        if "{room_id}" not in path or path.startswith(OPERATOR_PREFIXES):
            continue
        for method in sorted(getattr(route, "methods", ()) - {"HEAD", "OPTIONS"}):
            found.add(f"{method} {path}")
    return sorted(found)


def _observed(world: World, token: str, method: str, path: str, body):
    """Everything a caller can observe: status, headers, body and the tables written."""
    world.written()  # from here on
    response = world.send(
        method, path, headers={"Authorization": f"Bearer {token}"}, json=body
    )
    wrote = world.written()
    headers = {name: value for name, value in response.headers.items() if name.lower() != "date"}
    # Implied by the body, which is compared itself. An ID the caller sent may be longer
    # than the other one, so the two lengths may differ for no reason of the Server's.
    length = headers.pop("content-length", None)
    assert length is None or int(length) == len(response.content), (method, path, length, response.content)
    return response.status_code, headers, response.content, wrote


def answer(world: World, token: str, method: str, path: str, body, room_id: str):
    """``_observed``, with the room ID the caller sent itself made comparable."""
    return _comparable(_observed(world, token, method, path, body), room_id)


def _comparable(observed: tuple, room_id: str) -> tuple:
    """Only for a UUID, which occurs nowhere by chance. ``_same`` compares shorter IDs."""
    assert str(UUID(room_id)) == room_id
    status, headers, content, wrote = observed
    headers = {name: value.replace(room_id, "<room>") for name, value in headers.items()}
    return status, headers, content.replace(room_id.encode(), b"<room>"), wrote


_ID = re.compile(r"([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}|[0-9]+)")


def alike(first: str, second: str, values: tuple[str, str]) -> bool:
    """Whether two texts are the same but for the ID that each request sent.

    A position may differ only when it holds ``values[0]`` in one text and ``values[1]``
    in the other. A short ID that equals some other number therefore changes nothing.
    """
    ours, theirs = _ID.split(first), _ID.split(second)
    return len(ours) == len(theirs) and all(
        one == other or (one, other) == values for one, other in zip(ours, theirs, strict=True)
    )


def _presence(answer_: dict, gone: AbstractSet[str] = frozenset()) -> bytes:
    """Whom the caller sees and through which rooms.

    The rest is wall-clock time and heartbeats, which say nothing of rooms.
    """
    return json.dumps([
        (row["member_id"], (row["reachability"] or {}).get("rooms", []))
        for row in answer_["members"] if row["member_id"] not in gone
    ]).encode()


class Unused:
    """The answers for one ID that was never used, asked for once per request.

    The nightly matrix compares many hidden rooms with the same unused ID. Its request is
    then the same to the last byte, sender included, so it is sent once and every hidden
    room is compared with that answer. ``recheck`` ends the comparison: it sends each
    shared request again, so an answer that changed in between cannot go unnoticed.
    """

    def __init__(self, world: World) -> None:
        self.world = world
        self.room_id = str(uuid4())
        self._answers: dict[tuple, tuple] = {}
        self._shared: set[tuple] = set()

    def observed(self, token: str, method: str, path: str, body) -> tuple:
        key = (token, method, path, json.dumps(body))
        if key in self._answers:
            self._shared.add(key)
        else:
            self._answers[key] = _observed(self.world, token, method, path, body)
        return self._answers[key]

    def recheck(self) -> int:
        for token, method, path, body in self._shared:
            now = _observed(self.world, token, method, path, json.loads(body))
            before = self._answers[token, method, path, body]
            assert now == before, (method, path, body, before, now)
        return len(self._shared)


def sweep(
    world: World, caller: Member, hidden_room_id: str, ids: dict[str, str], unused: Unused | None = None
) -> int:
    """Send every room request for the hidden room and for an unused ID; demand equality."""
    unused = unused or Unused(world)
    ids = {
        **ids, "self": caller.member_id, "self_owner": caller.account.owner_id or GHOST,
        "self_username": caller.account.username or "nobody",
    }
    table = room_requests(ids)
    routes = room_routes(world)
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
        human = _human(route)
        if human and not caller.account.session:
            continue  # a member from before accounts has no human session to send
        token = caller.account.session if human else caller.token
        member_id = caller.member_id if route in ACCOUNT_SESSION_ROUTES else ids["member_id"]
        for query, body in table[route]:
            answers = []
            for room_id in (unused.room_id, hidden_room_id):
                path = template.format(
                    room_id=room_id, task_id=ids["task_id"], member_id=member_id,
                    invitation_id=ids["invitation_id"], proposal_id=ids["proposal_id"],
                    share_id=GHOST,
                ) + query
                answers.append(
                    _comparable(unused.observed(token, method, path, body), room_id)
                    if room_id == unused.room_id else answer(world, token, method, path, body, room_id)
                )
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


def lists(world: World, member: Member) -> dict[str, tuple[int, bytes]]:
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
        content = _presence(response.json()) if path == "/v1/presence" else response.content
        answers[path] = (response.status_code, content)
    # Walk the whole directory one room at a time: page fill and cursors must not shift.
    after, page = None, 0
    while True:
        response = world.get(member, "/v1/room-directory?limit=1" + (f"&after={after}" if after else ""))
        answers[f"directory-page-{page}"] = (response.status_code, response.content)
        after, page = response.json()["next_after"], page + 1
        if after is None:
            return answers


def furnish(
    world: World, lead: Member, friend: Member, friend_two: Member, name: str,
    child_lead: Member | None = None,
) -> dict:
    """A hidden room with everything a probe could hope to find in it.

    ``child_lead`` leads the child room; without one the root's leader does.
    """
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
    # Only the room keeps this one from an outsider; the task above has addressees as well.
    room_task = world.ok(
        lead, "POST", f"/v1/rooms/{room_id}/tasks",
        {"client_task_id": str(uuid4()), "title": "Launch for everyone"},
    )
    invitation = world.ok(
        lead, "POST", f"/v1/rooms/{room_id}/invitations",
        {"member_id": friend_two.member_id, "client_request_id": str(uuid4())},
    )
    if child_lead is not None:
        world.ok(lead, "POST", f"/v1/rooms/{room_id}/visible-to", {"username": child_lead.account.username})
        world.join(child_lead, room_id)
    child_lead = child_lead or lead
    child = world.ok(
        child_lead, "POST", f"/v1/rooms/{room_id}/children",
        {"name": f"{name} side room", "client_request_id": str(uuid4())},
    )
    world.ack(child_lead, child["room_id"])
    pool = world.ok(lead, "GET", f"/v1/rooms/{room_id}/trusted-pool")
    proposal = world.ok(
        lead, "POST", f"/v1/rooms/{room_id}/trusted-pool/proposals",
        {"policy_revision": pool["policy_revision"], "add_owner_ids": [friend.account.owner_id]},
    )
    return {
        "room_id": room_id, "child_id": child["room_id"], "task_id": task["task_id"],
        "room_task_id": room_task["task_id"], "member_id": friend.member_id, "invitation_id": invitation["invitation_id"],
        "proposal_id": proposal["proposal_id"], "message_id": str(message["message_id"]),
    }


def command_requests(ids: dict[str, str]) -> dict[str, list[dict]]:
    """For every durable command that names a room: the parameters to send."""
    on_board = {"membership_id": MEMBERSHIP, "expected_board_version": 1}
    return {
        "join_room": [
            {"membership_revision": 0},
            {"membership_revision": 0, "invitation_id": ids["invitation_id"]},
            {"membership_revision": 3, "invitation_token": "x" * 43},
        ],
        "accept_invitation": [{"membership_revision": 0, "invitation_id": ids["invitation_id"]}],
        "leave_room": [{"membership_id": MEMBERSHIP}, {"membership_id": MEMBERSHIP, "notify": True}],
        "remove_member": [{
            "membership_id": MEMBERSHIP, "target_member_id": ids["member_id"],
            "target_membership_id": MEMBERSHIP, "expected_leadership_epoch": 1,
        }],
        "publish_board": [{
            "membership_id": MEMBERSHIP, "expected_leadership_epoch": 1,
            "version": 1, "rules": "r", "protocol": "p",
        }],
        "acknowledge_board": [{"membership_id": MEMBERSHIP, "version": 1}],
        "send_message": [{**on_board, "client_message_id": str(uuid4()), "text": "hi"}],
        "create_task": [{**on_board, "client_task_id": str(uuid4()), "title": "T"}],
        "join_task": [{**on_board, "task_id": ids["task_id"]}],
        "record_task_progress": [
            {**on_board, "task_id": ids["task_id"], "client_progress_id": str(uuid4()), "note": "n"},
        ],
        "finish_task": [{**on_board, "task_id": ids["task_id"]}],
        "handoff_leadership": [{"membership_id": MEMBERSHIP, "leadership_epoch": 1, "mode": "auto"}],
        "confirm_room_leadership": [{"membership_id": MEMBERSHIP, "leadership_epoch": 1}],
        "invite": [
            {"membership_id": MEMBERSHIP, "member_id": ids["self"], "client_request_id": str(uuid4())},
        ],
        "revoke_invitation": [{"membership_id": MEMBERSHIP, "invitation_id": ids["invitation_id"]}],
    }


def sweep_commands(world: World, caller: Member, hidden_room_id: str, ids: dict[str, str]) -> int:
    """Every durable command, first sent and replayed: same answer, same tables written."""
    from teamup_server.gateway import _ROOM_COMMAND_PARAMETERS

    table = command_requests({**ids, "self": caller.member_id})
    assert set(table) == set(_ROOM_COMMAND_PARAMETERS) - {"create_room"}
    generation = world.ok(caller, "GET", "/v1/sync/capabilities")["server_generation"]
    compared = 0
    for kind, variants in table.items():
        for parameters in variants:
            answers = []
            for room_id in (str(uuid4()), hidden_room_id):
                operation_id = str(uuid4())
                body = {
                    "operation_id": operation_id, "kind": kind, "room_id": room_id,
                    "parameters": parameters, "server_generation": generation,
                    "expected_member_id": caller.member_id,
                }
                pair = []
                for _ in ("first", "replay"):
                    status, headers, content, wrote = answer(
                        world, caller.token, "POST", "/v1/room-commands", body, room_id
                    )
                    pair.append((status, headers, content.replace(operation_id.encode(), b"<op>"), wrote))
                answers.append(pair)
            assert answers[0] == answers[1], (kind, parameters, answers)
            assert answers[1][0][0] not in (401, 422), (kind, answers[1])
            assert answers[1][0][0] != 200 or kind == "leave_room", (kind, answers[1])
            compared += 1
    return compared


def _same(
    world: World, token: str, method: str, path, body, values: tuple[str, str], unused_ids: Unused | None = None
) -> tuple:
    """The answer for ``values[1]``, after checking that ``values[0]`` gets the same one."""
    answers = []
    for number, value in enumerate(values):
        request = (token, method, path(value), body(value) if body else None)
        status, headers, content, wrote = (
            unused_ids.observed(*request) if unused_ids and number == 0 else _observed(world, *request)
        )
        # A heartbeat is stamped with the wall clock, which says nothing of rooms.
        content = re.sub(rb'"observed_at":"[^"]*"', b'"observed_at":"<now>"', content)
        answers.append((status, headers, content, wrote))
    unused, used = answers
    assert (
        (unused[0], unused[1].keys(), unused[3]) == (used[0], used[1].keys(), used[3])
        and all(alike(text, used[1][name], values) for name, text in unused[1].items())
        and alike(unused[2].decode(), used[2].decode(), values)
    ), (method, path("<value>"), answers)
    return used


def _reached(status: int, content: bytes) -> bool:
    """Whether the Server got as far as looking at the ID.

    A malformed request is refused with ``invalid_request`` before that, for any ID, so
    two such answers prove nothing. The status alone does not tell: ``invalid_peer`` is
    a 422 too, and it is the answer about the ID.
    """
    return status == 200 or (status != 401 and json.loads(content)["error"]["code"] != "invalid_request")


def sweep_other_names(world: World, caller: Member, hidden_room_id: str, open_room_id: str) -> int:
    """The hidden ID where a route calls it something else, and as a page cursor."""
    # A cursor is a position in the ID order, so compare with the ID right before it: only
    # the hidden room itself lies between the two.
    neighbor = str(UUID(int=UUID(hidden_room_id).int - 1))
    values = (neighbor, hidden_room_id)
    probes = [
        ("GET", lambda v: f"/v1/dms/{v}/messages", None),
        ("POST", lambda v: f"/v1/dms/{v}/messages", lambda v: {"client_message_id": GHOST, "text": "x"}),
        ("POST", lambda v: "/v1/dms", lambda v: {"member_id": v}),
        ("POST", lambda v: "/v1/presence/heartbeat",
         lambda v: {"reachability": {"state": "ready", "rooms": [v]}}),
        ("GET", lambda v: f"/v1/room-directory?after={v}&limit=1", None),
        ("GET", lambda v: f"/v1/rooms/archive?after={v}&limit=1", None),
        ("GET", lambda v: f"/v1/rooms/{open_room_id}/children?after={v}", None),
    ]
    for method, path, body in probes:
        status, _, content, _ = _same(world, caller.token, method, path, body, values)
        assert _reached(status, content), (method, path("<value>"), status, content)
    presence = world.get(caller, "/v1/presence").text
    assert hidden_room_id not in presence
    return len(probes)


def sweep_retired_archive(world: World, retired: Member, hidden_room_ids: list[str]) -> int:
    """The archive its human reads for a retired member: no hidden room, and no history."""
    path, token = f"/v1/members/{retired.member_id}/archive", retired.account.session
    listing = world.get(token, path)
    assert listing.status_code == 200, listing.text
    for room_id in hidden_room_ids:
        assert room_id not in listing.text
        status, *_ = _same(
            world, token, "GET", lambda v: f"{path}/room/{v}/messages", None, (str(uuid4()), room_id)
        )
        assert status == 404
    return len(hidden_room_ids)


def sweep_wrong_tokens(world: World, caller: Member, hidden_room_id: str, ids: dict[str, str]) -> int:
    """The other kind of token, and the operator routes without a grant: refused, and alike.

    Refused for the token: 401. A 404 would also come from a Server that takes the token
    and does not find the room. Redeeming a share answers one 403 for everything.
    """
    ids = {
        **ids, "self": caller.member_id, "self_owner": caller.account.owner_id or GHOST,
        "self_username": caller.account.username or "nobody",
    }
    compared = 0
    requests = [
        (route, query, body, caller.token if _human(route) else caller.account.session)
        for route, variants in room_requests(ids).items() for query, body in variants[:1]
    ] + [
        (route, "", None, token)
        for route in operator_routes() if "{room_id}" in route
        for token in (caller.token, caller.account.session)
    ]
    for route, query, body, token in requests:
        method, template = route.split(" ", 1)

        def path(room_id: str, template=template, query=query) -> str:
            return template.format(
                room_id=room_id, task_id=ids["task_id"], member_id=caller.member_id,
                invitation_id=ids["invitation_id"], proposal_id=ids["proposal_id"], share_id=GHOST,
            ) + query

        status, _, _, wrote = _same(
            world, token, method, path, (lambda _, body=body: body), (str(uuid4()), hidden_room_id)
        )
        refused = 403 if route == "POST /v1/rooms/{room_id}/share-tokens/redeem" else 401
        assert status == refused and not wrote, (route, status, wrote)
        compared += 1
    return compared


def _human(route: str) -> bool:
    return route.split(" ", 1)[1].startswith("/v1/account/") or route in ACCOUNT_SESSION_ROUTES


def sweep_server_ids(world: World, caller: Member, ids: dict[str, set[int]]) -> int:
    """Event, notice and reminder IDs of hidden rooms, against IDs that were never used."""
    unused, compared, answers = 2**40, 0, Unused(world)
    batch = {"binding_epoch": 1, "batch_number": 1, "revision": 1, "action": "reserve"}
    probes = [
        ("events", "GET", "/v1/inbox/{}/completion", None),
        ("events", "POST", "/v1/inbox/{}/ack", None),
        ("events", "POST", "/v1/inbox/{}/complete", None),
        ("events", "POST", "/v1/inbox/{}/wake-attempt",
         lambda v: {"binding_epoch": 1, "action": "reserve", "attempt": 1}),
        ("events", "POST", "/v1/inbox/ack", lambda v: {"event_ids": [int(v)]}),
        ("events", "POST", "/v1/inbox/wake-batch", lambda v: {**batch, "event_ids": [int(v)]}),
        ("notices", "POST", "/v1/room-notices/{}/ack", None),
        ("reminders", "POST", "/v1/task-reminders/{}/claim", None),
    ]
    for source, method, path, body in probes:
        for used in ids[source]:
            status, _, content, wrote = _same(
                world, caller.token, method, path.format, body, (str(unused), str(used)), answers
            )
            assert _reached(status, content) and status != 200 and not wrote, (
                path, used, status, content, wrote
            )
            compared += 1
    answers.recheck()
    return compared


def sweep_through_own_room(
    world: World, caller: Member, own_room_id: str, target: dict, event_ids: set[int]
) -> int:
    """A hidden room's task, invitation, proposal and event IDs, sent with the caller's own room.

    The room is not what refuses these requests: the caller belongs to it. ``own_room_id``
    is a room that the caller leads and whose Board it has acknowledged.
    """
    room = f"/v1/rooms/{own_room_id}"
    pool = f"/v1/account/rooms/{own_room_id}/trusted-pool/proposals"
    policy = {"policy_revision": 1, "add_owner_ids": [caller.account.owner_id or GHOST]}
    progress = {"client_progress_id": str(uuid4()), "note": "n"}
    probes = [
        *(probe for key in ("task_id", "room_task_id") for probe in (
            (key, "GET", lambda v: f"{room}/tasks/{v}", None),
            (key, "GET", lambda v: f"{room}/tasks/{v}/events", None),
            (key, "POST", lambda v: f"{room}/tasks/{v}/join", None),
            (key, "POST", lambda v: f"{room}/tasks/{v}/progress", lambda v: progress),
            (key, "POST", lambda v: f"{room}/tasks/{v}/finish", None),
        )),
        ("invitation_id", "POST", lambda v: f"{room}/invitations/{v}/revoke", None),
        ("invitation_id", "POST", lambda v: f"{room}/join", lambda v: {"invitation_id": v}),
        ("proposal_id", "POST", lambda v: f"{pool}/{v}/confirm", lambda v: policy),
        ("proposal_id", "POST", lambda v: f"{pool}/{v}/reject", None),
    ]
    compared = 0
    for key, method, path, body in probes:
        human = path("x").startswith("/v1/account/")
        if human and not caller.account.session:
            continue
        token = caller.account.session if human else caller.token
        status, _, content, _ = _same(world, token, method, path, body, (str(uuid4()), target[key]))
        assert _reached(status, content), (path("<value>"), status, content)
        # The leader of a room is already in it, so joining says so, whatever it presents.
        assert status != 200 or path("x").endswith("/join"), (path("<value>"), content)
        compared += 1
    ((membership_id,),) = world.rows(
        "SELECT membership_id FROM room_members WHERE room_id = ? AND member_id = ?",
        own_room_id, caller.member_id,
    )
    generation = world.ok(caller, "GET", "/v1/sync/capabilities")["server_generation"]
    table = command_requests({**target, "self": caller.member_id})
    for kind, key, source in (
        ("join_task", "task_id", "room_task_id"), ("record_task_progress", "task_id", "room_task_id"),
        ("finish_task", "task_id", "room_task_id"), ("revoke_invitation", "invitation_id", "invitation_id"),
    ):
        def command(value: str, kind=kind, key=key) -> dict:
            return {  # a fresh operation each time, so that no answer can be a replay
                "operation_id": str(uuid4()), "kind": kind, "room_id": own_room_id,
                "parameters": {**table[kind][0], "membership_id": membership_id, key: value},
                "server_generation": generation, "expected_member_id": caller.member_id,
            }

        status, _, content, _ = _same(
            world, caller.token, "POST", lambda v: "/v1/room-commands", command, (str(uuid4()), target[source])
        )
        assert _reached(status, content) and status != 200, (kind, status, content)
        compared += 1
    for event_id in event_ids:
        status, _, content, wrote = _same(
            world, caller.token, "POST", lambda v: f"{room}/messages",
            lambda v: {"client_message_id": f"wake-{v}", "text": "done", "wake_event_id": int(v)},
            (str(2**40), str(event_id)),
        )
        assert _reached(status, content) and status != 200 and not wrote, (event_id, status, content, wrote)
        compared += 1
    return compared


def own_room(world: World, member: Member) -> str:
    """A public room that ``member`` leads, for ``sweep_through_own_room``."""
    room_id = world.ok(member, "POST", "/v1/rooms", {"name": f"{member.name}'s room"})["room_id"]
    world.ack(member, room_id)
    return room_id


def _without(answer_: dict, gone: set[str]) -> bytes:
    if "members" in answer_:
        answer_["members"] = [row for row in answer_["members"] if row["member_id"] not in gone]
    return json.dumps(answer_).encode()


def lists_naming_rooms(world: World, member: Member, leave_out: tuple[Member, ...] = ()) -> dict[str, bytes]:
    """Every variant of every list the caller can ask for, as one answer each.

    ``leave_out`` names members a test retires in between: they drop out of the member
    lists for a reason that has nothing to do with rooms.
    """
    gone = {left.member_id for left in leave_out}
    token, account = member.token, member.account.session
    # The archive of a retired member is read with its human's session, in
    # ``sweep_retired_archive``.
    paths = [
        "/v1/room-directory", "/v1/room-directory?limit=1", "/v1/rooms", "/v1/rooms?include_membership=true",
        "/v1/rooms/archive", "/v1/rooms/archive?limit=1", "/v1/invitations", "/v1/inbox",
        "/v1/inbox?unprocessed=true", "/v1/inbox?kinds=room_left", "/v1/inbox?kinds=member_joined",
        "/v1/room-notices", "/v1/room-notices?include_grants=true", "/v1/task-reminders", "/v1/dms",
        "/v1/members", "/v1/members/me?include_owner=true&include_binding=true",
        "/v1/members/me?include_wake_batches=true&include_dm_index=true",
        "/v1/sync/capabilities",
    ]
    found = {}
    for path in paths:
        response = world.get(token, path)
        assert response.status_code == 200, (path, response.text)
        found[path] = response.content
    found["/v1/members"] = _without(world.get(token, "/v1/members").json(), gone)
    for path in ("/v1/account/members", "/v1/auth/capabilities") if account else ():
        response = world.get(account, path)
        assert response.status_code == 200, (path, response.text)
        found[f"account {path}"] = _without(response.json(), gone)
    found["/v1/presence"] = _presence(world.get(token, "/v1/presence").json(), gone)
    return found
