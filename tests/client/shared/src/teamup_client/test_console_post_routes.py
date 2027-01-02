"""Every POST route the Client Console serves is driven with its documented request (#768).

`POST /api/room-invitations/accept` refused its own documented body for its whole
life (#751) because no test sent that body to the Python handler. This file is the
guard for that class of defect:

* The routes are **discovered from the Console itself**. The handler has no route
  registry, so the candidates are every `/api/...` string held by the Console
  module's code and tables at run time, plus `/api/<word>`, `/api/<word>/<id>` and
  `/api/<word>/<id>/<action>` for every word that module holds. A candidate counts
  as a route only when a running Console answers an authenticated POST to it with
  anything but 404. Three Consoles are asked: one with every option on (offline
  cache, managed connection, update hook, private socket), a signed-in one, and
  one attached to a headless Client, whose private socket is session-checked.
* `ROUTES` has one row per route: the documented request and the call it must
  make. A served route without a row fails, and so does a row nothing serves.
* Every row is driven once with a valid request and must make exactly its call;
  it is refused without the launch credential, without the exact Origin, and
  while the account session can't be confirmed. The rows with an `unchecked`
  reason are the contract's exceptions to that last check.

What discovery does not find, so a route added in one of these ways needs its row
added by hand:

* a path composed at run time from a module constant or an f-string, matched with
  `removeprefix`, or matched by a regular expression that carries an identifier;
* two or more fixed words compared by split parts (`parts[1:] == ["api", "a", "b"]`),
  so that no `/api/a/b` string exists;
* a path more than two segments deeper than its first word (`/api/<word>/a/b/c`);
* an identifier route that answers 404 to the probe's identifier (a UUID) because
  it wants another format;
* a route that is only matched when the request carries a query;
* a route that answers 404 to the probe's body, a JSON array;
* a route served only while the Console is signed out: all are asked signed in;
* a route decided in a helper module rather than in `teamup_client._console`, or
  whose path is composed at run time and kept only in an object's attribute;
* a new `/api/<word>/<id>/<action>` family that answers 404 to an unknown action
  and does not test the action against a set of words in the function that names
  the family (`action == "close"`, a tuple, a set in another function, a table
  nested deeper than `{word: actions}`). Probed
  there are the unknown action `probe` and one member of each such set; trying
  every word is about 12,000 requests a listener, against a budget of seconds;
* a route that stays 404 unless a Console option no Console here turns on.

Windows serves no private listener, so the private-only rows are only checked
there for their 404, and a new private-only route is caught by the other jobs.
"""

import asyncio
import re
import sys
import types
from dataclasses import dataclass, field

import httpx
import pytest
from teamup_client import _console
from teamup_client._console import desktop_console, serve_console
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

# The other exception ("Answer order for a checked write", #806).
CONNECTION_CONTROL = "a local connection control works while the Server cannot be asked or has revoked the session"

# Known exception, stated rather than skipped: the private Unix socket of a Console
# that has its own sign-in but no offline cache is not session-checked at all (#759,
# open; closing it is a contract change). The session-check pass therefore runs on
# the loopback TCP listener, which is checked on every platform, and on the private
# socket of a Console attached to a headless Client, which is checked too (#675).
# The rows that need an offline cache are served on neither, so they are held only
# to the launch credential and the Origin.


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
    needs_cache: bool = False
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


# Each body is one the route accepts: the shape docs/modules/client-console.md gives
# where it gives one, otherwise the fields the handler validates (the share token
# and the retention policy digest have no example value in that document).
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
    # New chats (joining.md, "Seeing who joined, and removing a chat").
    Route("/api/sessions/remove", (call("reader.session_remove", SESSION),), {"session": SESSION}),
    Route("/api/sessions/seen", (call("reader.sessions_seen", [SESSION]),), body={"sessions": [SESSION]}),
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
    # Hidden rooms (client-console.md, "Hidden rooms").
    Route(
        "/api/hidden-rooms", (call("reader.create_hidden_room", SESSION, {
            "name": "Quiet work", "visible_to": ["bob"], "rules": "Rules", "protocol": "Protocol",
            "history_policy": "retained",
        }),), {"session": SESSION}, {
            "name": "Quiet work", "visible_to": ["bob"], "rules": "Rules", "protocol": "Protocol",
            "history_policy": "retained",
        },
    ),
    room("/api/room-visible-to/grant", "reader.grant_room_visibility", {"username": "bob"}, "bob"),
    room("/api/room-visible-to/revoke", "reader.revoke_room_visibility", {"username": "bob"}, "bob"),
    room("/api/room-visible-to/enable", "reader.hide_room", {"policy_revision": 4}, 4),
    room("/api/room-visible-to/disable", "reader.unhide_room", {"policy_revision": 4}, 4),
    Route(
        "/api/private-retention-approvals",
        (call("reader.approve_private_retention", {"member_id": MEMBER, "policy_digest": "d" * 64}),),
        body={"member_id": MEMBER, "policy_digest": "d" * 64},
    ),
    task("join"),
    task("progress", {"client_progress_id": "progress-1", "note": "Half done"}),
    task("finish", {"outcome": "stale", "outcome_reason": "Owner left", "expected_version": 4}),
    Route("/api/admin/session", (call("reader.admin_session"),), private_only=True),
    # Owner release of interrupted Codex mentions (#951, contract in pull request 964). The
    # confirmation token has the contract's format, 64 lowercase hexadecimal characters.
    # handler checks the launch credential, the Origin and the signed-in account; the ConsoleReader
    # method is ``codex_release(session, expected_member, confirmation)``, with the confirmation
    # dict for the chat only; see client-console.md.
    Route(
        "/api/codex-owner-release",
        (call("reader.codex_owner_release", True),),
        body={"enabled": True},
    ),
    Route(
        "/api/sessions/release-review",
        (call("reader.codex_release", SESSION, MEMBER),),
        {"session": SESSION, "expected_member": MEMBER}, {},
    ),
    Route(
        "/api/sessions/release-chat",
        (call("reader.codex_release", SESSION, MEMBER,
              {"token": "e" * 64, "no_turn_running": True, "responsibility": True}),),
        {"session": SESSION, "expected_member": MEMBER},
        {"token": "e" * 64, "no_turn_running": True, "responsibility": True},
    ),
    Route(
        "/api/connection", (call("connection.set_intent", "disconnected"),),
        body={"intent": "disconnected"}, private_only=True, unchecked=CONNECTION_CONTROL,
    ),
    Route(
        "/api/offline-forget", (call("cache.forget", GRANT),), headers={"X-TeamUp-Offline-Grant": GRANT},
        answer={"state": "ready"}, private_only=True, needs_cache=True,
    ),
    Route(
        "/api/password",
        (call("reader.change_password", {"current_password": "c" * 12, "new_password": "n" * 12}),),
        body={"current_password": "c" * 12, "new_password": "n" * 12}, private_only=True, needs_cache=True,
    ),
    Route(
        "/api/connection/stop-for-update", (call("connection.shutdown"), call("finish_update")),
        answer={"state": "stopping"}, private_only=True, unchecked=CONNECTION_CONTROL,
    ),
)
# Any route served on every listener and Console will do; see `near_misses`.
NEAR_MISS_ROW = next(row for row in ROUTES if not (row.private_only or row.signs_in))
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


class UpdateHook:
    """The `finish_update` hook, which the Console runs only after its answer."""

    def __init__(self, calls):
        self._calls = calls
        self._ran = asyncio.Event()

    def __call__(self):
        self._calls.append(call("finish_update"))
        self._ran.set()

    async def settle(self, row, answer):
        """Wait for the hook if the row reaches it. One that never runs is a missing call."""
        if answer[0] == 200 and "finish_update" in names(row.reaches):
            try:
                await asyncio.wait_for(self._ran.wait(), 5)
            except TimeoutError:
                pass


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


def is_word(text):
    return isinstance(text, str) and re.fullmatch(r"[a-z][a-z0-9-]*", text) is not None


def action_families(code):
    """Each word a function holds, with one member of each set of words that function tests.

    A dispatcher for `/api/<word>/<id>/<action>` names the word and the set, either
    written in place or in a module-level constant: a word, a collection of words, or
    a table from one to the other (`{"tasks": {"join", "finish"}}`).
    """
    held, sets = set(), []
    for value in code.co_consts:
        if isinstance(value, (tuple, frozenset)):
            held.update(value)
        else:
            held.add(value)
        if isinstance(value, frozenset):
            sets.append(value)
    for name in code.co_names:
        value = getattr(_console, name, None)
        for part in (value, *value.values()) if isinstance(value, dict) else (value,):
            if isinstance(part, (tuple, list, set, frozenset, dict)):
                held.update(filter(is_word, part))
                sets.append(part)
            elif is_word(part):
                held.add(part)
    actions = {min(group) for group in sets if group and all(map(is_word, group))}
    return {(word, action) for word in filter(is_word, held) for action in actions}


def console_constants():
    """Every string, every all-string collection and every action family the Console module holds.

    Walked: the module's compiled code (nested code included), its module-level
    values, and the defaults and closure cells of its functions.
    """
    texts, groups, families, seen = set(), set(), set(), set()

    def walk(value):
        if isinstance(value, str):
            texts.add(value)
        elif isinstance(value, types.CodeType):
            families.update(action_families(value))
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
                walk(value.__defaults__)
                walk(value.__kwdefaults__)
                for cell in value.__closure__ or ():
                    try:
                        walk(cell.cell_contents)
                    except ValueError:  # a cell that was never filled
                        pass

    walk(_console.__spec__.loader.get_code(_console.__name__))
    walk(tuple(value for name, value in vars(_console).items() if not name.startswith("__")))
    return texts, groups, families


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


def connect(endpoint, prefix=""):
    """The base URL, the launch secret and one client per listener of a started Console."""
    url, _, socket = endpoint.partition("\n")
    base, secret = url.split("/#")
    listeners = {f"{prefix}loopback": httpx.AsyncClient(base_url=base, trust_env=False, timeout=10)}
    if socket:
        listeners[f"{prefix}private"] = httpx.AsyncClient(
            base_url=base, transport=httpx.AsyncHTTPTransport(uds=socket), timeout=10,
        )
    return base, secret, listeners


async def post(client, row, credentials):
    """Send the row's documented request with exactly these credential headers.

    The clients carry no default headers, so a header left out of `credentials`
    is absent on the wire. A handler that raises answers nothing.
    """
    request = {"params": row.query, "headers": {**row.headers, **credentials}}
    if row.body is not None:
        request["json"] = row.body
    try:
        response = await client.post(row.path, **request)
        return response.status_code, response.json()
    except (httpx.HTTPError, ValueError) as error:
        return None, f"no answer ({type(error).__name__})"


async def discover(listeners, credentials, calls, observed, *, expected=()):
    """Ask a running Console which candidate paths it serves for POST.

    The probes may make exactly the `expected` calls and no other.
    """
    texts, observed.groups, families = console_constants()
    candidates = {}
    for word in sorted(filter(is_word, texts)):
        candidates[f"/api/{word}"] = f"/api/{word}"
        candidates[f"/api/{word}/{TASK}"] = f"/api/{word}{ID}"
        candidates[f"/api/{word}/{TASK}/probe"] = f"/api/{word}{ID}{ID}"
    for word, action in sorted(families):
        candidates[f"/api/{word}/{TASK}/{action}"] = f"/api/{word}{ID}{ID}"
    # Text with a control character (a docstring, a message) is no request path, and
    # httpx refuses to send it.
    candidates.update({text: text for text in texts if text.startswith("/api/") and text.isprintable()})
    limit = asyncio.Semaphore(16)
    routed = []

    async def probe(name, client, path):
        # A JSON array is no route's body, so a served route answers 400 before it
        # reaches anything, and only an unknown path answers 404.
        async with limit:
            try:
                status = (await client.post(path, json=[], headers=credentials)).status_code
            except (httpx.RemoteProtocolError, httpx.ReadError):
                status = None  # the handler raised: the path is routed, so it needs a row
            except httpx.HTTPError as error:
                # No connection or no answer in time says nothing about the route.
                observed.expect(
                    "discovery", False,
                    f"the discovery probe POST {path} on the {name} listener failed ({type(error).__name__}), "
                    "so it is not known whether the Console serves it",
                )
                return
        if status != 404:
            observed.served.setdefault(candidates[path], set()).add(name)
            routed.append((name, client, path))

    await asyncio.gather(*(
        probe(name, client, path) for name, client in listeners.items() for path in candidates
    ))
    made = sorted(calls, key=repr)
    calls.clear()
    culprits = []
    if made != sorted(expected, key=repr):
        # Ask again one at a time, so the failure names the paths that made a call.
        for name, client, path in sorted(routed, key=lambda item: (item[0], item[2])):
            try:
                await client.post(path, json=[], headers=credentials)
            except httpx.HTTPError:
                pass
            if calls:
                culprits.append(f"POST {path} on the {name} listener made {calls[:]}")
            calls.clear()
    observed.expect(
        "discovery", made == sorted(expected, key=repr),
        f"the discovery probes made {made}; expected exactly {list(expected)}, because a probe is refused "
        "before any call. " + "; ".join(culprits),
    )


def refusals(base, secret):
    """Every way a request can lack the launch credential or the exact Origin.

    Each is sent for every row on every listener of every Console: the handler
    checks both in one place today, but only driving every route shows that no
    route is let past it.
    """
    port = int(base.rsplit(":", 1)[1])
    bearer, origin = {"Authorization": "Bearer " + secret}, {"Origin": base}
    unauthorized, forbidden = (401, {"state": "unauthorized"}), (403, {"state": "forbidden"})
    return (
        ("no Authorization header", unauthorized, origin),
        ("another bearer value", unauthorized, {"Authorization": "Bearer " + "x" * len(secret), **origin}),
        ("no Origin header", forbidden, bearer),
        ("a foreign Origin", forbidden, {**bearer, "Origin": "https://example.com"}),
        ("another loopback port as Origin", forbidden, {**bearer, "Origin": f"http://127.0.0.1:{port ^ 1}"}),
    )


def near_misses(base, secret):
    """Credentials that only a looser comparison than equality would accept.

    One route per listener and Console is enough for these. The comparison is one
    function for each header (`_origin_allowed`, `_authorized`) that does not see
    the route, and a route let past those functions fails `refusals` for its row.
    """
    bearer, origin = {"Authorization": "Bearer " + secret}, {"Origin": base}
    unauthorized, forbidden = (401, {"state": "unauthorized"}), (403, {"state": "forbidden"})
    return (
        ("the right Origin plus a domain", forbidden, {**bearer, "Origin": base + ".evil.example"}),
        ("the right Origin plus a digit", forbidden, {**bearer, "Origin": base + "0"}),
        ("localhost as Origin", forbidden, {**bearer, "Origin": base.replace("127.0.0.1", "localhost")}),
        ("the right bearer plus a character", unauthorized, {"Authorization": f"Bearer {secret}x", **origin}),
    )


async def refuse(name, client, base, secret, calls, observed):
    """Hold every row to the launch credential and the Origin on one listener."""
    sent = [(row, *refusal) for row in ROUTES for refusal in refusals(base, secret)]
    sent += [(NEAR_MISS_ROW, *refusal) for refusal in near_misses(base, secret)]
    for row, lacking, refusal, headers in sent:
        answer = await post(client, row, headers)
        observed.expect(
            "credentials", answer == refusal and not calls,
            f"POST {row.path} on the {name} listener with {lacking} answered {answer} "
            f"and made {names(calls)}; expected {refusal} and no call",
        )
        calls.clear()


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
    finish_update = UpdateHook(calls)

    with open_console_cache(directory / "client.sock") as cache:
        async with serve_console(
            reader, desktop=HAS_PRIVATE_LISTENER, remember_scope=SCOPE,
            offline_cache=WatchedCache(cache, calls), managed_connection=Connection(calls),
            finish_update=finish_update,
        ) as endpoint:
            base, secret, listeners = connect(endpoint)
            credentials = {"Authorization": "Bearer " + secret, "Origin": base}
            try:
                observed.expect("discovery", not calls, f"starting the Console made {calls[:]}; expected no call")
                calls.clear()
                # One probe is not refused: forgetting the offline grant reads no
                # body, so the private listener's probe of it forgets once, with
                # no grant. Nothing else may be called.
                forgets = [call("cache.forget", None)] if "private" in listeners else []
                await discover(listeners, credentials, calls, observed, expected=forgets)

                for name, client in listeners.items():
                    await refuse(name, client, base, secret, calls, observed)

                for row in ROUTES:
                    if row.private_only:
                        answer = await post(listeners["loopback"], row, credentials)
                        observed.expect(
                            "private-only", answer == (404, {"state": "not_found"}) and not calls,
                            f"POST {row.path} is private-only but the loopback listener answered {answer} "
                            f"and made {names(calls)}; expected 404 not_found",
                        )
                        calls.clear()
                    if row.signs_in or (row.private_only and "private" not in listeners):
                        continue
                    name = "private" if row.private_only else "loopback"
                    answer = await post(listeners[name], row, credentials)
                    await finish_update.settle(row, answer)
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
    """The sign-in row, discovery, the credential refusals, then every other row
    while the session can't be confirmed."""
    calls = []
    reader = Reader(calls)
    signed_out = {"state": "sign_in_required", "reason": "session_revoked"}

    async def sign_in(username, password, scope):
        calls.append(call("sign_in", username, password, scope))
        return reader, None

    async with serve_console(None, sign_in=sign_in) as url:
        base, secret = url.split("/#")
        credentials = {"Authorization": "Bearer " + secret, "Origin": base}
        async with httpx.AsyncClient(base_url=base, trust_env=False, timeout=10) as client:
            login = next(row for row in ROUTES if row.signs_in)
            answer = await post(client, login, credentials)
            observed.expect(
                "handler", answer == (200, login.expected_answer) and calls == list(login.reaches),
                f"POST {login.path} with its documented request {login.body} answered {answer} and made "
                f"{calls}; expected (200, {login.expected_answer}) and exactly {list(login.reaches)}",
            )
            calls.clear()
            # A route that only an account-based Console serves is found here.
            await discover({"signed-in loopback": client}, credentials, calls, observed)
            await refuse("signed-in loopback", client, base, secret, calls, observed)
            checked = [row for row in ROUTES if not row.private_only]

            reader.answer = OSError("the Server is unreachable")
            for row in checked:
                before = reader.checks
                answer = await post(client, row, credentials)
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
                answer = await post(client, row, credentials)
                observed.expect(
                    "session", answer == (409, signed_out) and not calls,
                    f"POST {row.path} with a revoked account session answered {answer} and made "
                    f"{names(calls)}; expected 409 {signed_out} and no call",
                )
                calls.clear()


async def drive_attached_console(observed):
    """Every write on the checked private socket while the session can't be confirmed.

    The Console is opened as a running headless Client opens it (`desktop_console`,
    a saved account, no sign-in), plus the two connection controls, which no
    production start gives it today. Windows has only its loopback listener, which
    is checked by the same rules and serves no connection control.
    """
    revoked = {"state": "sign_in_required", "reason": "session_revoked", "restore": "client_login"}
    states = (
        ("the Server unreachable", OSError("the Server is unreachable"), (503, {"state": "unavailable"})),
        ("a revoked account session", ClientError("session_revoked", "revoked"), (409, revoked)),
    )
    controls = [row for row in ROUTES if row.unchecked == CONNECTION_CONTROL]
    for state, failure, refusal in states:
        calls = []
        reader = Reader(calls)
        finish_update = UpdateHook(calls)
        async with desktop_console("profile") as open_console:
            base, secret, listeners = connect(await open_console(
                "profile", reader, account_checked=True, managed_connection=Connection(calls),
                finish_update=finish_update,
            ), "attached ")
            credentials = {"Authorization": "Bearer " + secret, "Origin": base}
            browser = listeners["attached loopback"]
            name, client = list(listeners.items())[-1]  # the private socket where there is one
            try:
                if not any(name in served for served in observed.served.values()):
                    await discover(listeners, credentials, calls, observed)
                served = {route for route, where in observed.served.items() if name in where}
                checked = [
                    row for row in ROUTES if not (row.unchecked or row.needs_cache) and route_of(row, served)
                ]

                reader.answer = failure
                # The first checked write learns of a revocation, so the refusals and the
                # controls are driven before and after it. The last control stops the Console.
                for rows in ((*controls[:1], *checked), controls):
                    before = reader.checks
                    await refuse(name, client, base, secret, calls, observed)
                    observed.expect(
                        "session", reader.checks == before,
                        f"requests on the {name} listener without the launch credential or the Origin asked the "
                        f"Server {reader.checks - before} time(s) with {state}; expected none",
                    )
                    for row in controls:
                        answer = await post(browser, row, credentials)
                        observed.expect(
                            "controls", answer == (404, {"state": "not_found"}) and not calls,
                            f"POST {row.path} on the attached loopback listener with {state} answered {answer} and "
                            f"made {names(calls)}; expected 404 not_found and no call",
                        )
                        calls.clear()

                    for row in rows:
                        if row.unchecked and client is browser:
                            continue
                        before = reader.checks
                        answer = await post(client, row, credentials)
                        asked = reader.checks - before
                        if row.unchecked:
                            await finish_update.settle(row, answer)
                            observed.expect(
                                "controls",
                                answer == (200, row.expected_answer) and not asked and calls == list(row.reaches),
                                f"POST {row.path} on the {name} listener with {state} answered {answer}, asked the "
                                f"Server {asked} time(s) and made {names(calls)}; expected (200, "
                                f"{row.expected_answer}), no check and {names(row.reaches)}, because {row.unchecked}",
                            )
                        else:
                            # A confirmed revocation ends the session, so only the first write asks.
                            due = 0 if refusal[0] == 409 and row is not checked[0] else 1
                            observed.expect(
                                "session", answer == refusal and asked == due and not calls,
                                f"POST {row.path} on the {name} listener with {state} answered {answer}, asked the "
                                f"Server {asked} time(s) and made {names(calls)}; expected {refusal}, {due} check(s) "
                                "and no call",
                            )
                        calls.clear()
            finally:
                for listener in listeners.values():
                    await listener.aclose()


@pytest.fixture(scope="module")
def observed(tmp_path_factory):
    result = Observed()

    async def scenario():
        await drive_full_console(tmp_path_factory.mktemp("console"), result)
        await drive_signed_in_console(result)
        await drive_attached_console(result)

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
    private = {"private", "attached private"} if HAS_PRIVATE_LISTENER else set()
    everywhere = {"loopback", "signed-in loopback", "attached loopback"} | private
    for route, members in sorted(rows.items()):
        for row in members:
            listeners = {"private"} if row.needs_cache else private if row.private_only else everywhere
            if observed.served[route] != listeners:
                problems.append(
                    f"POST {row.path} is served on the listeners {sorted(observed.served[route])}, but its row "
                    f"(private_only={row.private_only}, needs_cache={row.needs_cache}) says {sorted(listeners)}."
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
    # The attached Console adds one listener, in two states, before and after its checked writes.
    listeners = 3 + 4 if HAS_PRIVATE_LISTENER else 2 + 4
    assert observed.driven["credentials"] == listeners * (5 * len(ROUTES) + 4)


def test_every_checked_write_waits_for_its_own_account_session_check(observed):
    """client-console.md: on a checked listener every write gets its own check.

    Scope: the loopback listener, and the private socket of a Console attached to a
    headless Client. Other private sockets are #759; see the note near the top of this file.
    """
    report(observed, "session")
    unchecked = {row.path: row.unchecked for row in ROUTES if row.unchecked}
    assert unchecked == {
        "/api/login": SIGN_IN_ROUTE,
        "/api/connection": CONNECTION_CONTROL,
        "/api/connection/stop-for-update": CONNECTION_CONTROL,
    }, "only the contract's exceptions may answer without a check"


def test_the_connection_controls_work_without_a_session_check_and_only_on_the_private_socket(observed):
    """client-console.md, "Answer order for a checked write" (#806).

    `test_every_route_refuses_...` holds both to the launch credential and the Origin
    on the same Console: with the Server unreachable, and with a revoked session both
    before the Console learns of it and after.
    """
    report(observed, "controls")
    assert observed.driven["controls"] == 2 * (2 * 2 + (3 if HAS_PRIVATE_LISTENER else 0))
