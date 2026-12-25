"""Every POST route the Client Console serves is driven with its documented request (#768).

`POST /api/room-invitations/accept` refused its own documented body for its whole
life (#751) because no test sent that body to the Python handler. This file is the
guard for that class of defect:

* The routes are **discovered from the Console itself**. The handler has no route
  registry, so the candidates are every `/api/...` string held by the Console
  module's code and tables at run time, and a candidate counts as a route only
  when a running Console answers an authenticated POST to it with anything but
  404. Routes that carry an identifier in the path are found the same way, by
  probing `/api/<word>/<id>` and `/api/<word>/<id>/<word>`.
* `ROUTES` has one row per route: the documented request and the call it must
  make. A served route without a row fails, and so does a row nothing serves.
* Every row is driven once with a valid request and must make exactly its call;
  it is refused without the launch credential, without the exact Origin, and
  while the account session can't be confirmed.

What discovery cannot see: a route added to another module, or one that a Console
option this file doesn't turn on keeps answering 404. Windows serves no private
listener, so the private-only rows are only checked there for their 404.
"""

import asyncio
import re
import sys
import types
from dataclasses import dataclass, field

import httpx
import pytest
from teamup_client import _console
from teamup_client._console import serve_console
from teamup_client._console_cache import open_console_cache
from teamup_client.ipc import ClientError

HAS_PRIVATE_LISTENER = sys.platform != "win32"
SESSION = "9" * 64
MEMBERSHIP = "a" * 32
ROOM = "247629c4-8e54-4d0e-8b25-7a8c43bf85b2"
MEMBER = "93e57f02-b2d7-4145-a968-9f0b60319c71"
OTHER = "a4a4610b-42b2-45d3-9002-c4ee89fe3427"
TASK = "2f47cb81-36dc-42eb-8736-8f51a303455a"
GRANT = "g" * 43
SCOPE = "a" * 64
FOCUSED = {"session": SESSION, "room": ROOM}
SHARE = {**FOCUSED, "expected_member": MEMBER}
POOL = {"policy_revision": 2, "add_owner_ids": [OTHER], "remove_owner_ids": []}
ID = "/*"

# The contract's own exception (client-console.md, "Revoked sessions on browser and
# Windows Consoles"): the sign-in route answers from the Client's state, unchecked.
SIGN_IN_ROUTE = "POST /api/login is the sign-in itself: it cannot wait for a session"

# Known exception, stated rather than skipped: the private Unix socket of a Console
# that has its own sign-in but no offline cache is not session-checked at all (#759,
# open; closing it is a contract change). The session-check pass therefore runs on
# the loopback TCP listener, which is checked on every platform, and the private-only
# rows are held only to the launch credential and the Origin.
NOT_SESSION_CHECKED = "the private socket of a signed-in Console without an offline cache: #759"


def call(name, *args, **kwargs):
    return (name, args, kwargs)


@dataclass(frozen=True)
class Route:
    """One POST route: the documented request and the single call it must make."""

    path: str
    reaches: tuple
    query: dict = field(default_factory=dict)
    body: dict | None = None
    headers: dict = field(default_factory=dict)
    answer: dict | None = None
    private_only: bool = False
    signs_in: bool = False
    unchecked: str | None = None

    @property
    def expected_answer(self):
        return self.answer or {"state": "ready", "reached": self.reaches[0][0]}


def focused(path, operation, body):
    return Route(path, (call("reader.focused_room_write", SESSION, ROOM, operation, body),), FOCUSED, body)


def room(path, method, body, *arguments):
    return Route(path, (call(method, ROOM, *(arguments or (body,))),), {"room": ROOM}, body)


def task(action, body=None):
    return Route(
        f"/api/tasks/{TASK}/{action}",
        (call("reader.task_action", "primary", ROOM, TASK, action, body),),
        {"session": "primary", "room": ROOM}, body,
    )


# Bodies are the ones docs/modules/client-console.md documents for each route.
# Rows run in this order; the last three end or stop the Console they run on.
ROUTES = (
    Route(
        "/api/login", (call("sign_in", "alice", "fixture", None),),
        body={"username": "alice", "password": "fixture"}, answer={"state": "ready"},
        signs_in=True, unchecked=SIGN_IN_ROUTE,
    ),
    Route("/api/wake-settings", (call("reader.wake_settings", True),), body={"enabled": True}),
    Route(
        "/api/sessions/leave", (call("reader.session_action", SESSION, ROOM, MEMBERSHIP),),
        {**FOCUSED, "membership_id": MEMBERSHIP},
    ),
    Route("/api/sessions/retire", (call("reader.session_action", SESSION, None, None),), {"session": SESSION}),
    Route("/api/room-archive", (call("reader.archive_room", SESSION, ROOM),), FOCUSED),
    Route(
        "/api/room-members/remove", (call("reader.remove_room_member", SESSION, ROOM, MEMBER, MEMBERSHIP),),
        {**FOCUSED, "member": MEMBER}, {"membership_id": MEMBERSHIP},
    ),
    Route(
        "/api/room-board",
        (call("reader.room_board", SESSION, ROOM, {"version": 3, "rules": "Rules", "protocol": "Protocol"}),),
        FOCUSED, {"version": 3, "rules": "Rules", "protocol": "Protocol"},
    ),
    Route(
        "/api/room-share-tokens",
        (call("reader.room_shares", SESSION, MEMBER, ROOM, {"client_request_id": OTHER, "username": "bob"}),),
        SHARE, {"client_request_id": OTHER, "username": "bob"},
    ),
    Route(
        "/api/room-share-tokens/revoke", (call("reader.room_shares", SESSION, MEMBER, ROOM, {"share_id": OTHER}),),
        SHARE, {"share_id": OTHER},
    ),
    Route(
        "/api/room-share-tokens/redeem",
        (call("reader.room_shares", SESSION, MEMBER, ROOM, {"share_token": f"tu1.{ROOM}.{'t' * 43}"}),),
        SHARE, {"share_token": f"tu1.{ROOM}.{'t' * 43}"},
    ),
    focused("/api/child-rooms", "children", {"name": "Investigate", "client_request_id": "new-child"}),
    focused("/api/room-invitations", "invite_to_room", {"member_id": MEMBER, "client_request_id": "invite"}),
    focused("/api/room-lease", "lease/extend", {"seconds": 3600, "expected_expires_at": "2026-11-29T00:00:00Z"}),
    focused("/api/room-leadership", "handoff_room_leadership", {
        "leadership_epoch": 7, "mode": "choose", "leave": True, "member_id": MEMBER, "membership_id": MEMBERSHIP,
    }),
    focused("/api/room-deputy", "leadership/deputy", {
        "leadership_epoch": 7, "member_id": MEMBER, "membership_id": MEMBERSHIP,
    }),
    focused("/api/room-trusted-pool/proposals", "trusted-pool/proposals", POOL),
    Route(
        "/api/room-invitations/revoke", (call("reader.revoke_room_invitation", SESSION, ROOM, OTHER),),
        FOCUSED, {"invitation_id": OTHER},
    ),
    Route(
        "/api/room-invitations/accept",
        (call("reader.accept_room_invitation", SESSION, ROOM, {"invitation_id": OTHER}),),
        FOCUSED, {"invitation_id": OTHER},
    ),
    room("/api/room-trusted-pool/confirm", "reader.confirm_trusted_pool", {"proposal_id": OTHER, **POOL}, OTHER, POOL),
    room("/api/room-trusted-pool/reject", "reader.reject_trusted_pool_proposal", {"proposal_id": OTHER}, OTHER),
    room("/api/room-trusted-pool/update", "reader.update_trusted_pool", POOL),
    room("/api/room-visibility", "reader.update_room_visibility", {
        "policy_revision": 2, "visibility": "private", "history_policy": "retained",
        "retention_choice": "indefinite_archive", "retention_approval_id": OTHER,
    }),
    room("/api/room-recover-leadership", "reader.recover_room_leadership", {"member_id": MEMBER, "leadership_epoch": 7}),
    room("/api/room-revive", "reader.revive_private_room", {"member_id": MEMBER, "client_request_id": "revive"}),
    Route(
        "/api/private-retention-approvals",
        (call("reader.approve_private_retention", {"member_id": MEMBER, "policy_digest": "d" * 64}),),
        body={"member_id": MEMBER, "policy_digest": "d" * 64},
    ),
    task("join"),
    task("progress", {"client_progress_id": "progress-1", "note": "Half done"}),
    task("finish", {"outcome": "stale", "outcome_reason": "Owner left", "expected_version": 4}),
    Route("/api/admin/session", (call("reader.admin_session"),), private_only=True),
    Route(
        "/api/connection", (call("connection.set_intent", "disconnected"),),
        body={"intent": "disconnected"}, private_only=True,
    ),
    Route(
        "/api/offline-forget", (call("cache.forget", GRANT),), headers={"X-TeamUp-Offline-Grant": GRANT},
        answer={"state": "ready"}, private_only=True,
    ),
    Route(
        "/api/password",
        (call("reader.change_password", {"current_password": "c" * 12, "new_password": "n" * 12}),),
        body={"current_password": "c" * 12, "new_password": "n" * 12}, private_only=True,
    ),
    Route(
        "/api/connection/stop-for-update", (call("connection.shutdown"), call("finish_update")),
        answer={"state": "stopping"}, private_only=True,
    ),
)
READER_CALLS = {name.partition(".")[2] for row in ROUTES for name, _, _ in row.reaches if name.startswith("reader.")}


class Reader:
    """Records the reader calls the handler really awaits, and answers the session check."""

    def __init__(self, calls):
        self._calls = calls
        self.answer = None
        self.checks = 0
        self.unknown = []

    def private_operations_disabled(self, *, explicit=False):
        return False

    async def verify_console_account(self, *, include_session_status=False):
        self.checks += 1
        if self.answer is not None:
            raise self.answer

    def __getattr__(self, name):
        if name not in READER_CALLS:
            # The Console looks up optional reader hooks; only a ROUTES call is served.
            self.unknown.append(name)
            raise AttributeError(name)

        async def operation(*args, **kwargs):
            self._calls.append((f"reader.{name}", args, kwargs))
            return {"state": "ready", "reached": f"reader.{name}"}

        return operation


class Connection:
    def __init__(self, calls):
        self._calls = calls

    async def set_intent(self, intent):
        self._calls.append(call("connection.set_intent", intent))
        return {"state": "ready", "reached": "connection.set_intent"}

    async def shutdown(self):
        self._calls.append(call("connection.shutdown"))


class WatchedCache:
    """The real offline cache; only `forget` is recorded."""

    def __init__(self, cache, calls):
        self._cache = cache
        self._calls = calls

    def forget(self, grant=None):
        self._calls.append(call("cache.forget", grant))
        return self._cache.forget(grant)

    def __getattr__(self, name):
        return getattr(self._cache, name)


def console_constants():
    """Every string, and every all-string collection, the Console module's code holds."""
    texts, groups, seen = set(), set(), set()

    def walk(value):
        if isinstance(value, str):
            texts.add(value)
        elif isinstance(value, types.CodeType):
            walk(value.co_consts)
        elif isinstance(value, dict):
            walk(tuple(value))
            walk(tuple(value.values()))
        elif isinstance(value, (tuple, list, set, frozenset)):
            if value and all(isinstance(item, str) for item in value):
                groups.add(frozenset(value))
            for item in value:
                walk(item)
        elif isinstance(value, (staticmethod, classmethod)):
            walk(value.__func__)
        elif isinstance(value, property):
            walk(value.fget)
        elif isinstance(value, (types.FunctionType, type)):
            if value.__module__ != _console.__name__ or id(value) in seen:
                return
            seen.add(id(value))
            if isinstance(value, type):
                walk(tuple(vars(value).values()))
            else:
                walk(value.__code__)
                walk(getattr(value, "__wrapped__", None))

    walk(tuple(value for name, value in vars(_console).items() if not name.startswith("__")))
    return texts, groups


@dataclass
class Observed:
    served: dict = field(default_factory=dict)       # route -> listeners that serve it
    groups: set = field(default_factory=set)         # the handler's own string sets
    problems: dict = field(default_factory=dict)     # check -> what went wrong, by route
    driven: dict = field(default_factory=dict)       # check -> how many requests were sent

    def expect(self, check, condition, message):
        self.driven[check] = self.driven.get(check, 0) + 1
        if not condition:
            self.problems.setdefault(check, []).append(message)


async def post(client, row, *, headers=None, path=None):
    """Send the row's documented request; a handler that raises answers nothing."""
    request = {"params": row.query, "headers": {**row.headers, **(headers or {})}}
    if row.body is not None:
        request["json"] = row.body
    try:
        response = await client.post(path or row.path, **request)
        return response.status_code, response.json()
    except (httpx.HTTPError, ValueError) as error:
        return None, f"no answer ({type(error).__name__})"


async def discover(listeners, observed):
    """Ask the running Console which candidate paths it serves for POST."""
    texts, observed.groups = console_constants()
    words = sorted(text for text in texts if re.fullmatch(r"[a-z][a-z0-9-]*", text))
    candidates = {text: text for text in texts if text.startswith("/api/")}
    for word in words:
        candidates[f"/api/{word}/{TASK}"] = f"/api/{word}{ID}"
        candidates[f"/api/{word}/{TASK}/probe"] = f"/api/{word}{ID}{ID}"
    limit = asyncio.Semaphore(16)

    async def probe(name, client, path):
        # A JSON array is no route's body, so a served route answers 400 before it
        # reaches anything, and only an unknown path answers 404.
        async with limit:
            try:
                status = (await client.post(path, json=[])).status_code
            except httpx.HTTPError:
                status = None  # the handler raised: the path is routed, so it needs a row
        if status != 404:
            observed.served.setdefault(candidates[path], set()).add(name)

    await asyncio.gather(*(
        probe(name, client, path) for name, client in listeners.items() for path in candidates
    ))


def route_of(row, served):
    """The served route a row belongs to: its path, or its path with the identifier masked."""
    if row.path in served:
        return row.path
    parts = row.path.split("/")
    for route in (f"/api/{parts[2]}{ID}", f"/api/{parts[2]}{ID}{ID}"):
        if route in served and len(parts) == route.count("/") + 1:
            return route
    return None


def names(calls):
    return [name for name, _, _ in calls]


async def drive_full_console(directory, observed):
    """Discovery, the credential refusals and every row but the sign-in."""
    calls = []
    reader = Reader(calls)
    updated = asyncio.Event()

    def finish_update():
        calls.append(call("finish_update"))
        updated.set()

    with open_console_cache(directory / "client.sock") as cache:
        async with serve_console(
            reader, desktop=HAS_PRIVATE_LISTENER, remember_scope=SCOPE,
            offline_cache=WatchedCache(cache, calls), managed_connection=Connection(calls),
            finish_update=finish_update,
        ) as endpoint:
            url, _, socket = endpoint.partition("\n")
            base, secret = url.split("/#")
            credentials = {"Authorization": "Bearer " + secret, "Origin": base}
            listeners = {"loopback": httpx.AsyncClient(base_url=base, trust_env=False, timeout=10)}
            if socket:
                listeners["private"] = httpx.AsyncClient(
                    base_url=base, transport=httpx.AsyncHTTPTransport(uds=socket), timeout=10,
                )
            try:
                for client in listeners.values():
                    client.headers.update(credentials)
                await discover(listeners, observed)
                observed.expect(
                    "discovery", all(name == "cache.forget" for name in names(calls)),
                    f"a discovery probe made {names(calls)}: a probe must be refused before any reader call",
                )
                calls.clear()

                for name, client in listeners.items():
                    for row in ROUTES:
                        for missing, refusal, headers in (
                            ("the launch credential", (401, {"state": "unauthorized"}), {"Authorization": ""}),
                            ("its Origin", (403, {"state": "forbidden"}), {"Origin": ""}),
                            ("the Console's Origin", (403, {"state": "forbidden"}), {"Origin": "https://example.com"}),
                        ):
                            answer = await post(client, row, headers=headers)
                            observed.expect(
                                "credentials", answer == refusal and not calls,
                                f"POST {row.path} on the {name} listener without {missing} answered {answer} "
                                f"and made {names(calls)}; expected {refusal} and no call",
                            )
                            calls.clear()

                for row in ROUTES:
                    if row.private_only:
                        answer = await post(listeners["loopback"], row)
                        observed.expect(
                            "private-only", answer == (404, {"state": "not_found"}) and not calls,
                            f"POST {row.path} is private-only but the loopback listener answered {answer} "
                            f"and made {names(calls)}; expected 404 not_found",
                        )
                        calls.clear()
                    if row.signs_in or (row.private_only and "private" not in listeners):
                        continue
                    name = "private" if row.private_only else "loopback"
                    answer = await post(listeners[name], row)
                    if answer[0] == 200 and "finish_update" in names(row.reaches):
                        await asyncio.wait_for(updated.wait(), 5)
                    observed.expect(
                        "handler", answer == (200, row.expected_answer) and calls == list(row.reaches),
                        f"POST {row.path} with its documented request {row.query or ''} {row.body or ''} on the "
                        f"{name} listener answered {answer} and made {calls}"
                        + (f" (reader lookups outside ROUTES: {reader.unknown})" if reader.unknown else "")
                        + f"; expected (200, {row.expected_answer}) and exactly {list(row.reaches)}",
                    )
                    calls.clear()
                    reader.unknown.clear()
            finally:
                for client in listeners.values():
                    await client.aclose()


async def drive_signed_in_console(observed):
    """The sign-in row, then every other row while the session can't be confirmed."""
    calls = []
    reader = Reader(calls)
    signed_out = {"state": "sign_in_required", "reason": "session_revoked"}

    async def sign_in(username, password, scope):
        calls.append(call("sign_in", username, password, scope))
        return reader, None

    async with serve_console(None, sign_in=sign_in) as url:
        base, secret = url.split("/#")
        credentials = {"Authorization": "Bearer " + secret, "Origin": base}
        async with httpx.AsyncClient(base_url=base, trust_env=False, timeout=10, headers=credentials) as client:
            login = next(row for row in ROUTES if row.signs_in)
            answer = await post(client, login)
            observed.expect(
                "handler", answer == (200, login.expected_answer) and calls == list(login.reaches),
                f"POST {login.path} with its documented request {login.body} answered {answer} and made "
                f"{calls}; expected (200, {login.expected_answer}) and exactly {list(login.reaches)}",
            )
            calls.clear()
            checked = [row for row in ROUTES if not row.private_only]

            reader.answer = OSError("the Server is unreachable")
            for row in checked:
                before = reader.checks
                answer = await post(client, row)
                asked = reader.checks - before
                if row.unchecked:
                    observed.expect(
                        "session", answer == (200, {"state": "ready"}) and not asked and not calls,
                        f"POST {row.path} is documented as unchecked ({row.unchecked}) but answered {answer}, "
                        f"asked the Server {asked} time(s) and made {names(calls)}",
                    )
                else:
                    observed.expect(
                        "session", answer == (503, {"state": "unavailable"}) and asked == 1 and not calls,
                        f"POST {row.path} while the Server cannot confirm the account session answered {answer}, "
                        f"asked the Server {asked} time(s) and made {names(calls)}; expected 503 unavailable, "
                        "one check of its own and no call",
                    )
                calls.clear()

            reader.answer = ClientError("session_revoked", "revoked")
            for row in checked:
                if row.unchecked:
                    continue
                answer = await post(client, row)
                observed.expect(
                    "session", answer == (409, signed_out) and not calls,
                    f"POST {row.path} with a revoked account session answered {answer} and made "
                    f"{names(calls)}; expected 409 {signed_out} and no call",
                )
                calls.clear()


@pytest.fixture(scope="module")
def observed(tmp_path_factory):
    result = Observed()

    async def scenario():
        await drive_full_console(tmp_path_factory.mktemp("console"), result)
        await drive_signed_in_console(result)

    asyncio.run(scenario())
    return result


def report(observed, check):
    assert observed.driven.get(check), f"the {check} check drove nothing"
    assert not observed.problems.get(check), "\n".join(observed.problems[check])


def test_every_post_route_the_console_serves_has_a_row(observed):
    report(observed, "discovery")
    rows = {}
    problems = []
    for row in ROUTES:
        route = route_of(row, observed.served)
        if route is not None:
            rows.setdefault(route, []).append(row)
        elif HAS_PRIVATE_LISTENER or not row.private_only:
            problems.append(
                f"ROUTES has a row for POST {row.path}, but no listener of the running Console serves it: "
                "remove the row, or fix it to the route that replaced it."
            )
    for route in sorted(set(observed.served) - set(rows)):
        problems.append(
            f"POST {route} is served by the Console ({', '.join(sorted(observed.served[route]))} listener) "
            f"but has no row in ROUTES. Add Route({route!r}, <the call it must make>, <query>, <body>) to "
            f"{__name__} with the request docs/modules/client-console.md documents for it."
        )
    for route, members in sorted(rows.items()):
        private_only = observed.served[route] == {"private"}
        for row in members:
            if HAS_PRIVATE_LISTENER and row.private_only != private_only:
                problems.append(
                    f"POST {row.path} is served on the {', '.join(sorted(observed.served[route]))} listener(s), "
                    f"but its row says private_only={row.private_only}."
                )
        if route.endswith(ID + ID):
            # The last segment is an action the handler checks against its own set.
            actions = frozenset(row.path.rsplit("/", 1)[1] for row in members)
            if actions not in observed.groups:
                known = sorted(sorted(group) for group in observed.groups if group & actions)
                problems.append(
                    f"POST {route} has rows for the actions {sorted(actions)}, but the handler holds no such "
                    f"set of actions; its sets that name one of them are {known}. Add a row for every action "
                    "the handler accepts and remove the rows for those it dropped."
                )
        elif len(members) > 1:
            problems.append(f"ROUTES has {len(members)} rows for POST {route}; keep one.")
    assert not problems, "\n".join(problems)


def test_every_row_reaches_its_handler_with_the_documented_request(observed):
    report(observed, "handler")
    served_here = [row for row in ROUTES if HAS_PRIVATE_LISTENER or not row.private_only]
    assert observed.driven["handler"] == len(served_here)


def test_private_only_routes_answer_404_on_the_loopback_listener(observed):
    report(observed, "private-only")


def test_every_route_refuses_a_request_without_the_launch_credential_or_the_origin(observed):
    report(observed, "credentials")
    assert observed.driven["credentials"] == 3 * len(ROUTES) * (2 if HAS_PRIVATE_LISTENER else 1)


def test_every_loopback_write_waits_for_its_own_account_session_check(observed):
    """client-console.md: on a checked listener every write gets its own check.

    Scope: the loopback listener. See NOT_SESSION_CHECKED for the private socket.
    """
    report(observed, "session")
    unchecked = [row.path for row in ROUTES if row.unchecked]
    assert unchecked == ["/api/login"], f"only the sign-in route is exempt ({SIGN_IN_ROUTE}), not {unchecked}"
