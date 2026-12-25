"""Plain refusals, the `rooms` command and forgetting rooms (room-visibility.md#callers)."""

import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx
import pytest
import teamup_client.main as client_main
from teamup_client import _hidden_rooms
from teamup_client._config import Binding
from teamup_client._notices import open_store
from teamup_client._upstream import _status_error
from teamup_client.ipc import HIDDEN_ROOM_REFUSAL_REASONS, ClientError
from teamup_client.main import build_coordinator, main

ROOM = "00000000-0000-4000-8000-000000000003"
OTHER = "00000000-0000-4000-8000-000000000004"
MEMBER = "00000000-0000-4000-8000-000000000009"
IDENTITY = ("harness", "session-a")
CAPABILITIES = ("GET", "/sync/capabilities")
OFFERED = {"version": 1, "commands": [], "task_paging": True, "room_visibility": True}
ACCOUNT_TOKEN = "account-token"


def refusal(code, reason=None, status=409):
    error = {"code": code, "message": "x"} | ({"reason": reason} if reason else {})
    return _status_error(httpx.Response(status, json={"error": error}), member_auth=True)


# Plain refusals ---------------------------------------------------------------


@pytest.mark.parametrize("reason", sorted(HIDDEN_ROOM_REFUSAL_REASONS))
def test_every_reason_of_the_contract_survives_the_client_and_is_explained(reason):
    error = refusal("conflict", reason)
    assert (error.code, error.reason) == ("conflict", reason)
    # A forced removal or a revival names no visible_to and can still meet it.
    for method, params in (("grant_room_visibility", {}), ("revoke_room_visibility", {}),
                           ("remove_room_member", {}), ("create_linked_room", {})):
        explained = _hidden_rooms.explained(method, params, error)
        assert (explained.code, explained.reason) == ("conflict", reason)
        assert explained.message != error.message and explained.message.endswith(".")


def test_the_missing_ledger_is_named_with_who_can_fix_it():
    message = _hidden_rooms.explained(
        "remove_room_member", {}, refusal("conflict", "reconciliation_ledger_required")
    ).message
    for phrase in ("reconciliation ledger", "nothing was changed", "Ask the person who runs the Server"):
        assert phrase in message


@pytest.mark.parametrize("method", ["grant_room_visibility", "revoke_room_visibility"])
@pytest.mark.parametrize("code", ["conflict", "forbidden", "invalid_request", "not_found", "room_archived"])
def test_every_refusal_of_a_grant_or_revoke_is_explained(method, code):
    error = refusal(code)
    explained = _hidden_rooms.explained(method, {}, error)
    assert explained.code == code and explained.message != error.message


@pytest.mark.parametrize("code", ["conflict", "forbidden", "invalid_request"])
def test_every_refusal_of_a_hidden_creation_says_nothing_was_created(code):
    message = _hidden_rooms.explained("create_room", {"visible_to": []}, refusal(code)).message
    assert "created" in message
    error = refusal(code)
    assert _hidden_rooms.explained("create_room", {}, error) is error  # an ordinary room


def test_other_refusals_are_left_alone_and_not_found_never_hints_at_a_hidden_room():
    handoff = refusal("conflict", "stale_epoch")
    assert _hidden_rooms.explained("grant_room_visibility", {}, handoff) is handoff
    unknown = refusal("conflict", "something_new")
    assert unknown.reason is None
    plain = refusal("not_found", status=404)
    assert _hidden_rooms.explained("read_messages", {"room_id": ROOM}, plain) is plain
    for method in ("grant_room_visibility", "revoke_room_visibility", "room_visible_to"):
        assert "hidden" not in _hidden_rooms.explained(method, {}, plain).message


# The rooms command --------------------------------------------------------------


class Upstream:
    def __init__(self, results=None):
        self.calls = []
        self.results = {
            CAPABILITIES: OFFERED,
            ("GET", "/members/me"): {"member_id": MEMBER, "role_description": "Agent"},
            **(results or {}),
        }

    async def request(self, verb, path, token=None, *, query=None, body=None, member_auth=True):
        self.calls.append((verb, path, token, query, body))
        result = self.results.get((verb, path), {"ok": True})
        if isinstance(result, Exception):
            raise result
        return result


def configuration(socket, account_token=ACCOUNT_TOKEN):
    return SimpleNamespace(
        server_url="http://127.0.0.1", account_token=account_token, enrollment_key=None,
        socket_path=socket, secure_private=True, installs=(),
        bindings=(Binding("key-a", "token-a", *IDENTITY),),
    )


@pytest.fixture
def cli(tmp_path, monkeypatch):
    """`teamup-client rooms` against a real coordinator and a recorded Server."""
    settings = configuration(tmp_path / "teamup.sock")
    upstream = Upstream({("GET", "/auth/capabilities"): {"room_visibility": True}})

    @asynccontextmanager
    async def connect(_config):
        yield upstream

    monkeypatch.setattr(client_main, "read_config", lambda path: settings)
    monkeypatch.setattr(client_main, "connect", connect)
    with open_store(settings.socket_path) as notices:
        client = build_coordinator(settings, upstream, notices, None, None, {})

        async def call(path, key, method, params):
            assert path == settings.socket_path
            return await client.execute(key, method, params)

        monkeypatch.setattr(client_main, "call", call)
        yield SimpleNamespace(
            run=lambda *arguments: main(["rooms", "--config", str(tmp_path / "c.json"), *arguments]),
            upstream=upstream, notices=notices, client=client, settings=settings,
            sent=lambda: [call for call in upstream.calls if call[0] == "POST"],
        )


def test_create_hidden_always_asks_for_a_hidden_room(cli, capsys):
    created = {"room_id": ROOM, "name": "Plan", "visible_to_enabled": True, "visible_to": ["alice"]}
    cli.upstream.results[("POST", "/rooms")] = created
    assert cli.run("create-hidden", *IDENTITY, "Plan") == 0
    assert json.loads(capsys.readouterr().out) == created
    assert cli.sent()[-1] == ("POST", "/rooms", "token-a", None, {"name": "Plan", "visible_to": []})
    scope = cli.client._sessions[IDENTITY].scope
    assert cli.notices.hidden_rooms(scope) == {ROOM}
    assert cli.notices.room_name(scope, ROOM) == "Plan"
    assert cli.run("create-hidden", *IDENTITY, "Plan", "--visible-to", "bobby", "--visible-to", "carol") == 0
    assert cli.sent()[-1][4] == {"name": "Plan", "visible_to": ["bobby", "carol"]}


def test_visible_to_reads_the_list_as_the_sessions_member(cli, capsys):
    listing = {"room_id": ROOM, "visible_to": ["alice"]}
    cli.upstream.results[("GET", f"/rooms/{ROOM}/visible-to")] = listing
    assert cli.run("visible-to", *IDENTITY, ROOM) == 0
    assert json.loads(capsys.readouterr().out) == listing
    assert cli.upstream.calls[-1][2] == "token-a" and cli.sent() == []


@pytest.mark.parametrize(("action", "suffix"), [("grant", ""), ("revoke", "/revoke")])
def test_grant_and_revoke_use_the_signed_in_account(cli, action, suffix):
    assert cli.run(action, ROOM, "bobby") == 0
    assert cli.upstream.calls == [
        ("GET", "/auth/capabilities", ACCOUNT_TOKEN, None, None),
        ("POST", f"/account/rooms/{ROOM}/visible-to{suffix}", ACCOUNT_TOKEN, None, {"username": "bobby"}),
    ]


@pytest.mark.parametrize("arguments", [
    ("create-hidden", *IDENTITY, "Plan"), ("visible-to", *IDENTITY, ROOM),
    ("grant", ROOM, "bobby"), ("revoke", ROOM, "bobby"),
])
@pytest.mark.parametrize("answer", [{}, {"room_visibility": False}, ClientError("not_found", "x")])
def test_nothing_is_sent_to_a_server_without_hidden_rooms(cli, capsys, arguments, answer):
    cli.upstream.results[CAPABILITIES] = cli.upstream.results[("GET", "/auth/capabilities")] = answer
    assert cli.run(*arguments) == 1
    error = json.loads(capsys.readouterr().err)["error"]
    assert error["code"] == "unsupported_capability" and "does not offer hidden rooms" in error["message"]
    assert cli.sent() == []


def test_a_refused_revoke_is_explained(cli, capsys):
    cli.upstream.results[("POST", f"/account/rooms/{ROOM}/visible-to/revoke")] = refusal("conflict", "has_members")
    assert cli.run("revoke", ROOM, "bobby") == 1
    assert "still has a member in the room" in json.loads(capsys.readouterr().err)["error"]["message"]


@pytest.mark.parametrize("arguments", [
    ("grant", "not-a-room", "bobby"), ("grant", ROOM, " "), ("revoke", ROOM, " bobby"),
    ("visible-to", *IDENTITY, "not-a-room"), ("create-hidden", *IDENTITY, "Plan", "--visible-to", ""),
])
def test_bad_arguments_are_refused_before_anything_is_sent(cli, arguments):
    assert cli.run(*arguments) == 1
    assert cli.upstream.calls == []


def test_changing_the_list_needs_a_sign_in_and_a_private_connection(cli, capsys):
    cli.settings.secure_private = False
    assert cli.run("grant", ROOM, "bobby") == 1
    assert "private_transport_unavailable" in capsys.readouterr().err
    cli.settings.account_token = None
    assert cli.run("revoke", ROOM, "bobby") == 1
    assert "teamup-client login" in capsys.readouterr().err
    assert cli.upstream.calls == []


def test_an_older_running_client_is_named(cli, monkeypatch, capsys):
    async def older(*_arguments):
        raise ClientError("invalid_request", "Invalid owner method or parameters")

    monkeypatch.setattr(client_main, "call", older)
    assert cli.run("create-hidden", *IDENTITY, "Plan") == 1
    error = json.loads(capsys.readouterr().err)["error"]
    assert error["code"] == "unsupported_capability"
    assert "nothing was created" in error["message"] and "update and restart it" in error["message"]


def test_an_agent_cannot_use_the_owner_operations(cli):
    for method, extra in (("create_hidden_room", {"name": "Plan", "visible_to": []}),
                          ("session_room_visible_to", {"room_id": ROOM})):
        params = {"harness_instance_id": IDENTITY[0], "session_key": IDENTITY[1], **extra}
        with pytest.raises(ClientError) as refused:
            asyncio.run(cli.client.execute("key-a", method, params))
        assert refused.value.code == "invalid_request"
    assert cli.upstream.calls == []


# Forgetting a room ----------------------------------------------------------------


def fill(notices, scope, server_url):
    """Everything the Client keeps about ROOM, and the same about OTHER."""
    for offset, room in ((0, ROOM), (100, OTHER)):
        notices.record(scope, {"kind": "mention", "event_id": 1 + offset, "room_id": room,
                               "message_id": 5, "sender_member_id": MEMBER}, "secret preview")
        notices.record_room_notice(scope, {"event_id": 2 + offset, "room_id": room,
                                           "kind": "room_leader", "text": f"secret {room}"})
        notices.record_arrival(scope, MEMBER, {"event_id": 3 + offset, "room_id": room})
        notices.record_departure(scope, 4 + offset, room)
        notices.remember_room(scope, room, f"name of {room}")
    notices.remember_hidden_rooms(scope, {ROOM, OTHER})
    notices.set_wake(*IDENTITY, [ROOM, OTHER], [], server_url=server_url, member_id=MEMBER)
    listed = [{"room_id": room, "name": f"name of {room}", "after": 1, "new": 2} for room in (ROOM, OTHER)]
    both = {"event_id": 90, "kind": "catch_up", "offline_from": "2026-01-01T10:00:00Z",
            "offline_until": "2026-01-01T11:00:00Z", "rooms": listed, "text": f"{ROOM} {OTHER}"}
    notices.record_local_notice(scope, both)
    notices.record_local_notice(scope, {**both, "event_id": 91, "rooms": listed[:1], "text": ROOM})


def naming(notices, room, *, besides=()):
    """The tables that still hold a value naming ``room``."""
    tables = [row[0] for row in notices._db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
    return sorted(
        table for table in tables if table not in besides
        and any(room in str(value) for row in notices._db.execute(f"SELECT * FROM {table}") for value in row)
    )


def forget(notices, room=ROOM):
    return notices.forget_room("scope", room, server_url="server", member_id=MEMBER, identity=IDENTITY)


def test_forgetting_a_room_deletes_every_trace_but_the_departure_and_keeps_other_rooms(tmp_path):
    with open_store(tmp_path / "c.sock") as notices:
        fill(notices, "scope", "server")
        before = naming(notices, OTHER)
        assert set(before) >= {"notices", "room_control_notices", "room_arrival_notices", "local_notices",
                               "room_names", "hidden_rooms", "member_wake_permissions"}
        assert forget(notices)
        assert naming(notices, ROOM) == ["room_departure_notices"]
        assert naming(notices, OTHER) == before
        assert notices.wake(*IDENTITY, server_url="server", member_id=MEMBER)["rooms"] == [OTHER]
        [(text,)] = notices._db.execute("SELECT payload FROM local_notices")
        assert f"name of {OTHER}" in json.loads(text)["text"]


def test_a_wake_grant_that_loses_its_last_room_allows_none(tmp_path):
    with open_store(tmp_path / "c.sock") as notices:
        fill(notices, "scope", "server")
        assert forget(notices) and forget(notices, OTHER)
        # Not None: without a record the default could allow every room.
        assert notices.wake(*IDENTITY, server_url="server", member_id=MEMBER) == {"rooms": [], "senders": []}


def test_nothing_is_deleted_while_a_wake_is_in_progress(tmp_path):
    with open_store(tmp_path / "c.sock") as notices:
        fill(notices, "scope", "server")
        before = naming(notices, ROOM)
        with notices._db:
            notices._db.execute(
                "INSERT INTO codex_dispatch_slots (thread_id, binding_scope, binding_epoch, kind, event_id,"
                " phase, server_tracked) VALUES ('t', 'scope', 1, 'mention', 1, 'reserving', 0)"
            )
        assert forget(notices) is False
        assert naming(notices, ROOM) == before


GONE = {
    ("GET", "/rooms"): {"rooms": []},
    ("GET", "/room-directory"): {"rooms": [], "next_after": None},
    ("GET", f"/rooms/{ROOM}"): ClientError("not_found", "x"),
}


@pytest.mark.parametrize(("change", "gone"), [
    ({}, True),
    ({("GET", "/rooms"): {"rooms": [{"room_id": ROOM}]}}, False),
    ({("GET", "/room-directory"): {"rooms": [{"room_id": ROOM}], "next_after": None}}, False),
    ({("GET", "/room-directory"): {"rooms": [{"room_id": OTHER}], "next_after": None}}, True),
    ({("GET", f"/rooms/{ROOM}"): {"room_id": ROOM, "archived_at": "x"}}, False),
    ({("GET", f"/rooms/{ROOM}"): ClientError("unavailable", "x")}, False),
    ({("GET", "/room-directory"): ClientError("not_found", "x")}, False),
    ({("GET", "/rooms"): ClientError("unavailable", "x")}, False),
    ({CAPABILITIES: {"version": 1}}, False),
    ({CAPABILITIES: ClientError("not_found", "x")}, False),
], ids=["gone", "still-a-member", "still-listed", "another-room-listed", "closed-but-readable", "detail-unavailable",
        "directory-refused", "rooms-unavailable", "server-without-hidden-rooms", "no-capability-route"])
def test_a_room_is_forgotten_only_when_every_read_says_it_is_gone(tmp_path, change, gone):
    async def scenario():
        upstream = Upstream({**GONE, **change})
        with open_store(tmp_path / "c.sock") as notices:
            client = build_coordinator(configuration(tmp_path / "c.sock"), upstream, notices, None, None, {})
            session = client._sessions[IDENTITY]
            notices.remember_hidden_rooms(session.scope, {ROOM})
            notices.remember_room(session.scope, ROOM, "Launch plan")
            hints = []
            client.watch_console_room_hints(lambda _session, room, invalidated: hints.append((room, invalidated)))
            watch = asyncio.create_task(client._watch_hidden_rooms(session, upstream.request, asyncio.Event()))
            await asyncio.sleep(0.05)
            watch.cancel()
            await asyncio.gather(watch, return_exceptions=True)
            assert notices.room_name(session.scope, ROOM) == (None if gone else "Launch plan")
            assert (ROOM in notices.hidden_rooms(session.scope)) is not gone
            assert hints == ([(ROOM, True)] if gone else [])

    asyncio.run(scenario())


def test_the_directory_is_asked_from_just_before_the_room(tmp_path):
    async def scenario():
        asked = []

        async def get(path, query):
            asked.append((path, query))
            return {"rooms": [{"room_id": ROOM.upper()}]}

        assert await _hidden_rooms.is_gone(get, ROOM) is False
        assert asked == [("/room-directory", {"after": "00000000-0000-4000-8000-000000000002", "limit": 1})]

    asyncio.run(scenario())


def test_a_refused_read_of_a_remembered_room_asks_for_a_check(tmp_path):
    async def scenario():
        upstream = Upstream({("GET", f"/rooms/{room}/members"): ClientError("not_found", "x") for room in (ROOM, OTHER)})
        with open_store(tmp_path / "c.sock") as notices:
            client = build_coordinator(configuration(tmp_path / "c.sock"), upstream, notices, None, None, {})
            session = client._sessions[IDENTITY]
            notices.remember_hidden_rooms(session.scope, {ROOM})
            check = client._hidden_checks[IDENTITY] = asyncio.Event()
            for room, asked in ((OTHER, False), (ROOM, True)):
                with pytest.raises(ClientError):
                    await client.execute("key-a", "list_room_members", {"room_id": room})
                assert check.is_set() is asked

    asyncio.run(scenario())
