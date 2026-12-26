"""Plain refusals, the `rooms` command and forgetting rooms (room-visibility.md#callers)."""

import asyncio
import json
import os
import secrets
import sqlite3
import subprocess
import sys
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import teamup_client.main as client_main
from teamup_client import _hidden_rooms
from teamup_client._config import Binding, read_config
from teamup_client._console_cache import forget_saved_room, open_console_cache
from teamup_client._local import LocalError, private_directory
from teamup_client._notices import open_store
from teamup_client._upstream import _status_error
from teamup_client.ipc import HIDDEN_ROOM_REFUSAL_REASONS, ClientError
from teamup_client.main import build_coordinator, main

from tests._env import isolated_client_config, minimal_env

ROOM = "a1b2c3d4-5e6f-4a7b-8c9d-0e1f2a3b4c5d"  # has letters: it is also compared in upper case
OTHER = "00000000-0000-4000-8000-000000000004"
MEMBER = "00000000-0000-4000-8000-000000000009"
PAGES = ("/api/room", "/api/tasks", "/api/task-events")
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


@pytest.mark.parametrize(("method", "code"), [
    ("create_room", "conflict"), ("create_room", "forbidden"), ("create_room", "invalid_request"),
    ("create_linked_room", "conflict"), ("create_linked_room", "forbidden"),
])
def test_every_refusal_of_a_hidden_creation_says_nothing_was_created(method, code):
    message = _hidden_rooms.explained(method, {"visible_to": []}, refusal(code)).message
    assert "created" in message
    error = refusal(code)
    assert _hidden_rooms.explained(method, {}, error) is error  # an ordinary room


def test_a_refusal_names_the_causes_that_the_request_can_have():
    def words(method, code, **params):
        return _hidden_rooms.explained(method, {"visible_to": [], **params}, refusal(code)).message

    # A root room: the only plain conflict is the Server's private-room setting.
    assert "does not allow private rooms" in words("create_room", "conflict")
    assert "child" not in words("create_room", "conflict")
    # A child: the request ID may be in use, and its account may have been removed.
    assert "client_request_id was already used" in words("create_linked_room", "conflict")
    assert "was removed from the hidden room" in words("create_linked_room", "forbidden")
    # An indefinite archive is refused with the same codes for reasons of its own.
    for extra in ({"retention_choice": "indefinite_archive"}, {"retention_approval_id": "a1"}):
        for method in ("create_room", "create_linked_room"):
            for code in ("conflict", "forbidden", "invalid_request"):
                error = refusal(code)
                assert _hidden_rooms.explained(method, {"visible_to": [], **extra}, error) is error
    assert words("create_room", "conflict", retention_choice="ordinary_backups") != "x"


def test_an_account_that_is_not_visible_is_explained_for_a_root_room_too():
    message = _hidden_rooms.explained("invite_to_room", {}, refusal("conflict", "account_not_visible")).message
    assert message.startswith("The account cannot see this hidden room")
    assert "For a child room" in message and "This child room" not in message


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


def configuration(socket, account_token=ACCOUNT_TOKEN, more=()):
    return SimpleNamespace(
        server_url="http://127.0.0.1", account_token=account_token, enrollment_key=None,
        socket_path=socket, secure_private=True, installs=(),
        bindings=(Binding("key-a", "token-a", *IDENTITY), *more),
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
    ("create-hidden", *IDENTITY, "Plan", *["--visible-to", "bobby"] * 51), ("grant", ROOM, "x" * 65),
])
def test_bad_arguments_are_refused_before_anything_is_sent(cli, arguments):
    assert cli.run(*arguments) == 1
    assert cli.upstream.calls == []


@pytest.mark.parametrize(("arguments", "problem"), [
    (("create-hidden", *IDENTITY, " "), "Room name"),
    (("create-hidden", *IDENTITY, "x" * 201), "Room name"),
    (("create-hidden", " ", IDENTITY[1], "Plan"), "Harness instance ID must be 1 to 128 characters and not only spaces"),
    (("create-hidden", IDENTITY[0], "x" * 129, "Plan"), "Session ID"),
    (("visible-to", "x" * 129, IDENTITY[1], ROOM), "Harness instance ID"),
    (("visible-to", IDENTITY[0], " ", ROOM), "Session ID must be 1 to 128 characters and not only spaces"),
])
def test_a_bad_name_or_session_is_not_taken_for_an_older_client(cli, monkeypatch, capsys, arguments, problem):
    async def called(*_arguments):
        raise AssertionError("The running Client was called")

    monkeypatch.setattr(client_main, "call", called)
    assert cli.run(*arguments) == 1
    message = capsys.readouterr().err
    assert problem in message and "older" not in message and "unsupported_capability" not in message


def test_the_longest_name_is_accepted(cli):
    cli.upstream.results[("POST", "/rooms")] = {"room_id": ROOM, "name": "x" * 200, "visible_to_enabled": True}
    assert cli.run("create-hidden", *IDENTITY, "x" * 200) == 0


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
                               "room_names", "room_kinds", "member_wake_permissions"}
        assert forget(notices)
        # The mark stays until the caller has done the rest, so a crash is repaired.
        assert naming(notices, ROOM) == ["room_departure_notices", "room_kinds"]
        assert notices.hidden_rooms("scope") == {ROOM, OTHER}
        notices.forget_room_kind("scope", ROOM)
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


class Pause(asyncio.Event):
    """The event a check waits on afterwards; ``reached`` says that it got there."""

    def __init__(self):
        super().__init__()
        self.reached = asyncio.Event()

    async def wait(self):
        self.reached.set()
        return await super().wait()


async def one_check(client, session, upstream):
    """Run the watch until its first check is over, whichever way it ended."""
    pause = Pause()
    watch = asyncio.create_task(client._watch_hidden_rooms(session, upstream.request, pause))
    reached = asyncio.create_task(pause.reached.wait())
    async with asyncio.timeout(20):
        await asyncio.wait({watch, reached}, return_when=asyncio.FIRST_COMPLETED)
    for task in (watch, reached):
        task.cancel()
    await asyncio.gather(watch, reached, return_exceptions=True)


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
            await one_check(client, session, upstream)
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

        assert await _hidden_rooms.look_up(get, ROOM) == {"room_id": ROOM.upper()}
        assert asked == [("/room-directory", {"after": ROOM[:-1] + "c", "limit": 1})]

    asyncio.run(scenario())


def test_only_sessions_of_the_saved_account_are_the_consoles_own(tmp_path):
    """A headless Client: the account comes from its saved token, and from the current one."""
    async def scenario():
        owners = {ACCOUNT_TOKEN: "owner-a", "second-token": "owner-b", "older-server": None}

        class Accounts(Upstream):
            async def request(self, verb, path, token=None, **request):
                if path == "/auth/capabilities":
                    owner = owners[token]
                    return {} if owner is None else {"owner_id": owner}
                return await super().request(verb, path, token, **request)

        async with running(tmp_path) as app:
            app.client._upstream.request = app.client.bindings._upstream.request = Accounts().request
            own = app.client._console_id(IDENTITY)
            app.session.owner_id = "owner-a"
            assert await app.client.console_account_sessions() == {own}
            app.session.owner_id = "owner-b"
            assert await app.client.console_account_sessions() == frozenset()
            app.client.bindings.account_token = "second-token"  # another person signed this Client in
            assert await app.client.console_account_sessions() == {own}
            # An account the Server does not name is nobody's, not everybody's.
            app.client.bindings.account_token = "older-server"
            for unknown in ("owner-b", None):
                app.session.owner_id = unknown
                assert await app.client.console_account_sessions() == frozenset()

    asyncio.run(scenario())


def test_a_refused_read_of_a_remembered_room_asks_for_a_check(tmp_path):
    async def scenario():
        upstream = Upstream({("GET", f"/rooms/{room}/members"): ClientError("not_found", "x") for room in (ROOM, OTHER)})
        with open_store(tmp_path / "c.sock") as notices:
            client = build_coordinator(configuration(tmp_path / "c.sock"), upstream, notices, None, None, {})
            session = client._sessions[IDENTITY]
            await client._verify_member(session)
            assert session.member_id == MEMBER
            notices.remember_hidden_rooms(session.scope, {ROOM})
            check = client._hidden_checks[IDENTITY] = asyncio.Event()
            for room, asked in ((OTHER, False), (ROOM, True)):
                with pytest.raises(ClientError):
                    await client.execute("key-a", "list_room_members", {"room_id": room})
                assert check.is_set() is asked

    asyncio.run(scenario())


# What the Client remembers, and when it looks ----------------------------------------


@asynccontextmanager
async def running(tmp_path, results=None, **settings):
    """A coordinator with a real store, one approved session and a recorded Server."""
    upstream = Upstream(results)
    with open_store(tmp_path / "c.sock") as notices:
        client = build_coordinator(
            configuration(tmp_path / "c.sock", **settings), upstream, notices, None, None, {}
        )
        yield SimpleNamespace(
            client=client, upstream=upstream, notices=notices, session=client._sessions[IDENTITY],
            scope=client._sessions[IDENTITY].scope,
        )


HIDDEN = {"room_id": ROOM, "name": "Launch plan", "visible_to_enabled": True}
ORDINARY = {"room_id": OTHER, "name": "Lunch"}


@pytest.mark.parametrize(("method", "path"), [("list_rooms", "/rooms"), ("list_joinable_rooms", "/room-directory")])
def test_a_listed_hidden_room_is_remembered(tmp_path, method, path):
    async def scenario():
        async with running(tmp_path, {("GET", path): {"rooms": [HIDDEN, ORDINARY], "next_after": None}}) as app:
            await app.client.execute("key-a", method, {})
            assert app.notices.hidden_rooms(app.scope) == {ROOM}

    asyncio.run(scenario())


@pytest.mark.parametrize("way", ["agent joins", "Console joins", "mention names it"])
def test_a_room_is_marked_as_hidden_with_the_answer_that_gives_its_name(tmp_path, way):
    async def scenario():
        async with running(tmp_path, {("POST", f"/rooms/{ROOM}/join"): HIDDEN, ("GET", f"/rooms/{ROOM}"): HIDDEN}) as app:
            if way == "agent joins":
                await app.client.execute("key-a", "join_room", {"room_id": ROOM})
            elif way == "Console joins":
                class Commands:
                    supports = staticmethod(lambda method: True)

                    async def execute(self, binding, method, params):
                        assert (method, params) == ("join_room", {"room_id": ROOM})
                        return HIDDEN

                app.client.set_room_commands(Commands())
                session_id = app.client._console_id(IDENTITY)
                assert await app.client.room_command(session_id, "join_room", {"room_id": ROOM}) == HIDDEN
            else:
                await app.client._verify_member(app.session)
                app.session.identity_ready.set()
                name = await app.client.delivery._lookup_room_name("token-a", app.session, ROOM)
                assert name == "Launch plan"
            assert app.notices.hidden_rooms(app.session.scope) == {ROOM}
            assert app.notices.room_name(app.session.scope, ROOM) == "Launch plan"

    asyncio.run(scenario())


def test_the_check_remembers_the_hidden_rooms_the_member_is_in(tmp_path):
    async def scenario():
        async with running(tmp_path, {("GET", "/rooms"): {"rooms": [HIDDEN, ORDINARY]}}) as app:
            app.notices.remember_room(app.scope, OTHER, "Lunch")
            await one_check(app.client, app.session, app.upstream)
            assert app.notices.hidden_rooms(app.scope) == {ROOM}
            assert app.notices.unplaced_rooms(app.scope) == set()

    asyncio.run(scenario())


def test_rooms_an_older_client_stored_are_looked_up_once(tmp_path):
    """It kept names and message previews, and not which of the rooms were hidden."""
    third = "00000000-0000-4000-8000-000000000005"

    class Directory(Upstream):
        async def request(self, verb, path, token=None, *, query=None, **options):
            result = await super().request(verb, path, token, query=query, **options)
            if path == "/room-directory":  # OTHER and the third room are still listed
                listed = {"00000000-0000-4000-8000-000000000003": ORDINARY,
                          "00000000-0000-4000-8000-000000000004": {**HIDDEN, "room_id": third}}
                return {"rooms": [listed[query["after"]]] if query["after"] in listed else [], "next_after": None}
            return result

    async def scenario():
        upstream = Directory(GONE)
        with open_store(tmp_path / "c.sock") as notices:
            client = build_coordinator(configuration(tmp_path / "c.sock"), upstream, notices, None, None, {})
            session = client._sessions[IDENTITY]
            fill(notices, session.scope, "server")
            notices.remember_room(session.scope, third, "Third")
            with notices._db:
                notices._db.execute("DELETE FROM room_kinds")  # as after the upgrade
            assert notices.unplaced_rooms(session.scope) == {ROOM, OTHER, third}
            before = [*naming(notices, ROOM), "room_kinds"]
            before.sort()
            await one_check(client, session, upstream)
            # It is gone, and nothing ever said that it was hidden: its notices are still owed.
            assert naming(notices, ROOM) == before
            assert notices.room_name(session.scope, OTHER) == f"name of {OTHER}"
            assert notices.hidden_rooms(session.scope) == {third}
            # Only the hidden one is asked about again.
            upstream.calls.clear()
            await one_check(client, session, upstream)
            asked = [query["after"] for _, path, _, query, _ in upstream.calls if path == "/room-directory"]
            assert asked == ["00000000-0000-4000-8000-000000000004"]

    asyncio.run(scenario())


def test_forgetting_a_room_also_ends_its_queued_commands(tmp_path):
    async def scenario():
        async with running(tmp_path, GONE) as app:
            ended = []
            app.client.set_room_commands(SimpleNamespace(
                invalidate_room=lambda *scope, membership_id=None: ended.append(scope[-1])
            ))
            await app.client._verify_member(app.session)
            app.notices.remember_hidden_rooms(app.session.scope, {ROOM})
            await one_check(app.client, app.session, app.upstream)
            assert ended == [ROOM]
            assert app.notices.hidden_rooms(app.session.scope) == set()

    asyncio.run(scenario())


def test_a_failure_while_forgetting_is_repaired_by_the_next_check(tmp_path):
    async def scenario():
        async with running(tmp_path, GONE) as app:
            ended = []

            def invalidate(*scope, membership_id=None):
                ended.append(scope[-1])
                if len(ended) == 1:
                    raise sqlite3.OperationalError("disk is full")

            app.client.set_room_commands(SimpleNamespace(invalidate_room=invalidate))
            await app.client._verify_member(app.session)
            app.notices.remember_room(app.session.scope, ROOM, "Launch plan")
            app.notices.remember_hidden_rooms(app.session.scope, {ROOM})
            await one_check(app.client, app.session, app.upstream)
            assert app.notices.hidden_rooms(app.session.scope) == {ROOM}
            await one_check(app.client, app.session, app.upstream)
            assert ended == [ROOM, ROOM]
            assert app.notices.hidden_rooms(app.session.scope) == set()

    asyncio.run(scenario())


def test_forgetting_reaches_the_wake_grant_of_this_server_and_member(tmp_path):
    async def scenario():
        async with running(tmp_path, GONE) as app:
            await app.client._verify_member(app.session)
            server_url = app.client.bindings.state_profile
            fill(app.notices, app.session.scope, server_url)
            app.upstream.results[("GET", "/rooms")] = {"rooms": [ORDINARY]}
            await one_check(app.client, app.session, app.upstream)
            assert app.notices.wake(*IDENTITY, server_url=server_url, member_id=MEMBER)["rooms"] == [OTHER]

    asyncio.run(scenario())


def test_the_check_runs_with_the_open_stream_and_again_after_the_interval(tmp_path, monkeypatch):
    monkeypatch.setattr(_hidden_rooms, "CHECK_INTERVAL", 0)

    async def scenario():
        async with running(tmp_path, {("GET", "/rooms"): {"rooms": []}}) as app:
            twice = asyncio.Event()

            async def drain(*_arguments, **_options):
                async with asyncio.timeout(20):
                    await twice.wait()

            async def request(verb, path, token=None, **options):
                if [call[1] for call in app.upstream.calls].count("/rooms") >= 2:
                    twice.set()
                return await app.upstream.request(verb, path, token, **options)

            monkeypatch.setattr(app.client.inbox, "drain_with_hints", drain)
            monkeypatch.setattr(app.client, "_inbox_reader", lambda *_arguments: None)
            await app.client._drain_with_hints(app.session.binding, app.session, None, request)
            assert twice.is_set()
            assert IDENTITY not in app.client._hidden_checks  # and it stops with the stream

    asyncio.run(scenario())


def test_a_stream_that_ends_late_leaves_the_newer_streams_event(tmp_path, monkeypatch):
    async def scenario():
        async with running(tmp_path, {("GET", "/rooms"): {"rooms": []}}) as app:
            ends = [asyncio.Event(), asyncio.Event()]
            opened = asyncio.Queue()

            async def drain(*arguments, **_options):
                opened.put_nowait(None)
                await arguments[2].wait()  # the stream's signals

            monkeypatch.setattr(app.client.inbox, "drain_with_hints", drain)
            monkeypatch.setattr(app.client, "_inbox_reader", lambda *_arguments: None)
            streams = []
            for end in ends:
                streams.append(asyncio.create_task(app.client._drain_with_hints(
                    app.session.binding, app.session, end, app.upstream.request
                )))
                await opened.get()
            newer = app.client._hidden_checks[IDENTITY]
            ends[0].set()
            await streams[0]
            assert app.client._hidden_checks[IDENTITY] is newer
            ends[1].set()
            await streams[1]
            assert IDENTITY not in app.client._hidden_checks

    asyncio.run(scenario())


def test_an_agent_is_told_a_refusal_in_plain_words(tmp_path):
    async def scenario():
        path = ("POST", f"/rooms/{ROOM}/visible-to")
        async with running(tmp_path, {path: refusal("forbidden", status=403)}) as app:
            with pytest.raises(ClientError) as refused:
                await app.client.execute("key-a", "grant_room_visibility", {"room_id": ROOM, "username": "bobby"})
            assert refused.value.code == "forbidden"
            assert "Only the room's leader or deputy" in refused.value.message

    asyncio.run(scenario())


@pytest.mark.parametrize("state", ["retired", "retirement_pending"])
@pytest.mark.parametrize(("method", "extra"), [
    ("create_hidden_room", {"name": "Plan", "visible_to": []}), ("session_room_visible_to", {"room_id": ROOM}),
])
def test_the_owner_does_not_act_through_a_retired_session(tmp_path, state, method, extra):
    async def scenario():
        async with running(tmp_path) as app:
            if state == "retired":
                app.client.bindings.pending_retirements[IDENTITY] = (app.session, {})
            else:
                app.session.retirement_generation = "g1"
            with pytest.raises(ClientError) as refused:
                await app.client._owner(
                    method, {"harness_instance_id": IDENTITY[0], "session_key": IDENTITY[1], **extra}
                )
            assert refused.value.code == {"retired": "member_retired"}.get(state, state)
            assert not [path for _, path, *_ in app.upstream.calls if path.startswith(("/rooms", "/sync"))]

    asyncio.run(scenario())


def test_the_owner_does_not_act_through_a_session_that_ended_meanwhile(tmp_path, monkeypatch):
    async def scenario():
        async with running(tmp_path) as app:
            async def verified(session):
                app.client._sessions.pop(IDENTITY)  # ended while its member was being checked

            monkeypatch.setattr(app.client, "_verify_member", verified)
            with pytest.raises(ClientError) as refused:
                await app.client._owner("create_hidden_room", {
                    "harness_instance_id": IDENTITY[0], "session_key": IDENTITY[1], "name": "Plan", "visible_to": [],
                })
            assert refused.value.code == "not_found"
            assert app.upstream.calls == []

    asyncio.run(scenario())


def test_what_is_known_about_rooms_moves_with_a_members_scope(tmp_path):
    with open_store(tmp_path / "c.sock") as notices:
        notices.remember_hidden_rooms("before", {ROOM})
        notices.remember_looked_up_rooms("before", {OTHER})
        notices.migrate_scope_rows("before", "after")
        assert notices.hidden_rooms("after") == {ROOM} and notices.hidden_rooms("before") == set()
        # A room that was once said to be hidden stays so, whatever is remembered later.
        notices.remember_looked_up_rooms("after", {ROOM})
        assert notices.hidden_rooms("after") == {ROOM}
        notices.remember_hidden_rooms("after", {OTHER})
        assert notices.hidden_rooms("after") == {ROOM, OTHER}
        # Also when the member's own scope looked the room up before it was hidden.
        notices.remember_hidden_rooms("fresh", {CHILD})
        notices.remember_looked_up_rooms("after", {CHILD})
        notices.migrate_scope_rows("fresh", "after")
        assert notices.hidden_rooms("after") == {ROOM, OTHER, CHILD}


# Pages that the macOS Console saved for offline use ----------------------------------


def save_pages(socket, scope="server"):
    """A saved Workspace and saved room pages about ROOM, and the same about OTHER."""
    with open_console_cache(socket) as cache:
        cache.issue(scope, "alice")
        cache.save("/api/workspace", "", {"rooms": [
            {"id": ROOM.upper(), "name": "Launch plan"}, {"id": OTHER, "name": "Lunch"},
        ], "sessions": []})
        for room, name in ((ROOM, "Launch plan"), (OTHER, "Lunch")):
            for path in ("/api/room", "/api/tasks", "/api/task-events"):
                cache.save(path, f"room={room}&session=s1", {"state": "ready", "text": name})


def saved(socket):
    """Every saved view as text."""
    with open_console_cache(socket) as cache:
        return [" ".join(map(str, row)).lower() for row in cache._db.execute("SELECT * FROM views")]


def test_a_forgotten_room_leaves_the_saved_offline_workspace(tmp_path):
    socket = tmp_path / "c.sock"
    forget_saved_room(socket, ROOM)  # nothing was ever saved for this profile
    assert not list(tmp_path.iterdir())
    save_pages(socket)
    forget_saved_room(socket, ROOM)
    views = saved(socket)
    assert len(views) == 4  # the Workspace, and the three pages of the other room
    assert not any(ROOM in view or "launch plan" in view for view in views)
    with open_console_cache(socket) as cache:
        # A view that still names the room in a way the Client does not know goes whole.
        cache.save("/api/workspace", "", {"rooms": [], "elsewhere": {ROOM: "launch plan"}})
    forget_saved_room(socket, ROOM)
    assert len(saved(socket)) == 3


CHILD = "00000000-0000-4000-8000-000000000005"


def save_workspace(socket, rooms, **more):
    with open_console_cache(socket) as cache:
        cache.issue("server", "alice")
        cache.save("/api/workspace", "", {"rooms": rooms, "sessions": [], **more})


def saved_workspace(socket):
    with open_console_cache(socket) as cache:
        [content] = cache._db.execute("SELECT content FROM views WHERE path = '/api/workspace'").fetchone()
    return json.loads(content)


def test_a_forgotten_parent_room_leaves_its_child_rooms_without_a_trace_of_it(tmp_path):
    socket = tmp_path / "c.sock"
    lunch = {"id": OTHER, "name": "Lunch"}
    save_workspace(socket, [
        {"id": CHILD, "name": "Side room", "parent_room_id": ROOM.upper()}, {"id": ROOM, "name": "Launch plan"}, lunch,
    ])
    with open_console_cache(socket) as cache:
        for room in (ROOM, CHILD, OTHER):  # Nothing in a child's pages names the parent.
            for path in PAGES:
                cache.save(path, f"room={room}&session=s1", {"state": "ready"})

    def pages():
        with open_console_cache(socket) as cache:
            rows = cache._db.execute("SELECT path, query FROM views WHERE path != '/api/workspace'").fetchall()
        return {(path, query.split("&")[0].removeprefix("room=")) for path, query in rows}

    # One call forgets one room. The child goes through its own mark and its own call.
    forget_saved_room(socket, ROOM)
    assert saved_workspace(socket)["rooms"] == [{"id": CHILD, "name": "Side room"}, lunch]
    assert pages() == {(path, room) for path in PAGES for room in (CHILD, OTHER)}
    forget_saved_room(socket, CHILD)
    assert saved_workspace(socket)["rooms"] == [lunch]
    assert pages() == {(path, OTHER) for path in PAGES}


def test_a_text_that_names_the_forgotten_room_does_not_cost_the_saved_workspace(tmp_path):
    socket = tmp_path / "c.sock"
    save_workspace(
        socket, [{"id": ROOM, "name": "Launch plan"}, {"id": OTHER, "name": f"After {ROOM.upper()}"}, {"id": CHILD, "name": ROOM}],
        retired_sessions=[{"id": "s1", "role_description": f"Leads {ROOM} and {ROOM}"}],
    )
    forget_saved_room(socket, ROOM)
    assert saved_workspace(socket) == {
        "rooms": [{"id": OTHER, "name": "After …"}, {"id": CHILD, "name": "…"}], "sessions": [],
        "retired_sessions": [{"id": "s1", "role_description": "Leads … and …"}],
    }
    with open_console_cache(socket) as cache:  # nothing in the file either, not even in a freed page
        path = cache._db.execute("PRAGMA database_list").fetchone()[2]
    assert ROOM.encode() not in Path(path).read_bytes().lower()


def test_a_saved_chat_of_another_room_that_names_the_forgotten_one_goes_whole(tmp_path):
    socket = tmp_path / "c.sock"
    save_workspace(socket, [{"id": OTHER, "name": "Lunch"}])
    with open_console_cache(socket) as cache:
        cache.save("/api/room", f"room={OTHER}&session=s1", {"state": "ready", "messages": [
            {"event_id": 7, "text": f"The launch plan moved to {ROOM.upper()}"}]})
        cache.save("/api/room", f"room={CHILD}&session=s1", {"state": "ready", "messages": []})
    forget_saved_room(socket, ROOM)
    with open_console_cache(socket) as cache:
        left = cache._db.execute("SELECT path, query FROM views ORDER BY path").fetchall()
    assert left == [("/api/room", f"room={CHILD}&session=s1"), ("/api/workspace", "")]


def test_a_saved_page_goes_by_the_room_it_was_asked_for(tmp_path):
    socket = tmp_path / "c.sock"
    with open_console_cache(socket) as cache:
        cache.issue("server", "alice")
        # Nothing in this page names the room; only the request for it did.
        cache.save("/api/tasks", f"room={ROOM.upper()}&session=s1", {"state": "ready", "tasks": []})
    forget_saved_room(socket, ROOM)
    assert saved(socket) == []


def test_the_child_room_of_another_account_stays_saved_when_the_parent_is_erased(tmp_path):
    """alice saw the parent and the child, bobby only the child, and alice's last session ends."""
    async def scenario():
        async with two_sessions(tmp_path, ("alice", "bobby")) as app:
            app.notices.remember_hidden_rooms(app.scope, {CHILD})
            app.notices.remember_hidden_rooms(app.second.scope, {CHILD})
            save_workspace(tmp_path / "c.sock", [
                {"id": ROOM, "name": "Launch plan"}, {"id": CHILD, "name": "Side room", "parent_room_id": ROOM}])
            end(app, app.session, "retired")
            assert saved_workspace(tmp_path / "c.sock")["rooms"] == [{"id": CHILD, "name": "Side room"}]
            end(app, app.second, "retired")
            assert saved_workspace(tmp_path / "c.sock")["rooms"] == []

    asyncio.run(scenario())


def test_the_check_erases_saved_pages_with_no_console_open_and_repairs_a_failure(tmp_path):
    async def scenario():
        async with running(tmp_path, GONE) as app:
            socket = tmp_path / "c.sock"
            save_pages(socket)
            attempts = []

            def erase(room):
                attempts.append(room)
                if len(attempts) == 1:
                    raise sqlite3.OperationalError("database is locked")
                forget_saved_room(socket, room)

            app.client.set_saved_room_eraser(erase)
            app.notices.remember_hidden_rooms(app.scope, {ROOM})
            await one_check(app.client, app.session, app.upstream)
            assert app.notices.hidden_rooms(app.scope) == {ROOM}  # still to be done
            await one_check(app.client, app.session, app.upstream)
            assert attempts == [ROOM, ROOM] and app.notices.hidden_rooms(app.scope) == set()
            assert not any("launch plan" in view for view in saved(socket))

    asyncio.run(scenario())


def test_the_check_erases_the_saved_pages_of_a_child_room_with_those_of_its_parent(tmp_path):
    async def scenario():
        gone = {**GONE, ("GET", f"/rooms/{CHILD}"): ClientError("not_found", "x")}
        async with running(tmp_path, gone) as app:
            socket = tmp_path / "c.sock"
            save_workspace(socket, [{"id": ROOM}, {"id": CHILD, "parent_room_id": ROOM}, {"id": OTHER}])
            with open_console_cache(socket) as cache:
                for room in (ROOM, CHILD, OTHER):
                    for path in ("/api/room", "/api/tasks", "/api/task-events"):
                        cache.save(path, f"room={room}&session=s1", {"state": "ready"})
            app.client.set_saved_room_eraser(lambda room: forget_saved_room(socket, room))
            # The Server marks a child of a hidden room as hidden in every list, so the Client remembers both.
            app.client._remember_rooms(app.session, "list_rooms", {"rooms": [
                {"room_id": room, "name": "Plan", "visible_to_enabled": True} for room in (ROOM, CHILD)]})
            await one_check(app.client, app.session, app.upstream)
            assert saved_workspace(socket)["rooms"] == [{"id": OTHER}]
            views = saved(socket)
            assert len(views) == 4 and not any(room in view for view in views for room in (ROOM, CHILD))

    asyncio.run(scenario())


def test_a_room_the_console_only_listed_is_forgotten_with_its_saved_entry(tmp_path):
    async def scenario():
        async with running(tmp_path, GONE) as app:
            socket = tmp_path / "c.sock"
            with open_console_cache(socket) as cache:
                cache.issue("scope", "alice")
                cache.save("/api/workspace", "", {"rooms": [{"id": ROOM, "name": "launch plan"}, {"id": OTHER}]})
            app.client.set_saved_room_eraser(lambda room: forget_saved_room(socket, room))
            app.client.console_saw_hidden_rooms(app.client._console_id(IDENTITY), {ROOM})
            assert app.notices.hidden_rooms(app.scope) == {ROOM}
            await one_check(app.client, app.session, app.upstream)
            (view,) = saved(socket)
            assert OTHER in view and "launch plan" not in view
            with pytest.raises(ClientError):
                app.client.console_saw_hidden_rooms("f" * 64, {ROOM})

    asyncio.run(scenario())


SECOND, SECOND_MEMBER = ("harness", "session-b"), "00000000-0000-4000-8000-00000000000a"


@asynccontextmanager
async def two_sessions(tmp_path, owners=("alice", "alice"), results=None):
    """Two confirmed sessions; the first read the directory that lists the hidden ROOM, which is saved."""
    socket = tmp_path / "c.sock"
    async with running(tmp_path, results, more=(Binding("key-b", "token-b", *SECOND),)) as app:
        second = app.client._sessions[SECOND]
        for session, member, owner in zip((app.session, second), (MEMBER, SECOND_MEMBER), owners, strict=True):
            session.member_id, session.owner_id, _ = app.notices.confirm_binding_member(session.scope, member, owner)
        save_pages(socket)
        app.client.set_saved_room_eraser(lambda room: forget_saved_room(socket, room))
        app.client.console_saw_hidden_rooms(app.client._console_id(IDENTITY), {ROOM})
        app.second, app.shown = second, lambda: any("launch plan" in view for view in saved(socket))
        yield app


def end(app, session, way):
    if way == "retired":
        receipt = {"member_id": session.member_id, "role_description": "Agent", "retired": True,
                   "retired_at": "2026-01-01T10:00:00Z"}
        app.client.bindings.archive_session(session, receipt)
    else:
        displaced = {"member_id": session.member_id, "message": "moved"} if way == "displaced" else None
        app.client.bindings._detach(session, session.member_id, 2, displaced)


ENDINGS = pytest.mark.parametrize("way", ["retired", "released", "displaced"])


@ENDINGS
def test_another_session_of_the_account_looks_after_the_rooms_of_an_ended_one(tmp_path, way):
    async def scenario():
        async with two_sessions(tmp_path) as app:
            app.notices.remember_room(app.scope, ROOM, "Launch plan")
            end(app, app.session, way)
            assert app.shown()  # the account still has a session that can ask the Server
            app.upstream.results |= {("GET", f"/rooms/{ROOM}"): HIDDEN, ("GET", "/rooms"): {"rooms": []},
                                     ("GET", "/room-directory"): {"rooms": [], "next_after": None}}
            await one_check(app.client, app.second, app.upstream)
            assert app.shown() and app.notices.hidden_rooms(app.second.scope) == {ROOM}
            app.upstream.results |= GONE
            await one_check(app.client, app.second, app.upstream)
            assert not app.shown() and any("lunch" in view for view in saved(tmp_path / "c.sock"))
            # Nothing of it stays for the ended session's member either.
            assert naming(app.notices, ROOM) == []

    asyncio.run(scenario())


@pytest.mark.parametrize("owners", [("alice", "bobby"), ("alice", None), (None, None)],
                         ids=["another-account", "unknown-account", "both-unknown"])
def test_a_session_of_another_account_says_nothing_about_an_ended_ones_rooms(tmp_path, owners):
    async def scenario():
        async with two_sessions(tmp_path, owners, GONE) as app:
            app.client.set_saved_room_eraser(None)  # the end of the last session is the next test
            end(app, app.session, "retired")
            await one_check(app.client, app.second, app.upstream)
            assert app.notices.hidden_rooms(app.scope) == {ROOM}
            assert not any(ROOM in path for _, path, *_ in app.upstream.calls)

    asyncio.run(scenario())


@ENDINGS
def test_the_end_of_an_accounts_last_session_erases_its_hidden_rooms_from_the_saved_workspace(tmp_path, way):
    """Nobody is left who could ask the Server whether the account still sees them."""
    async def scenario():
        async with two_sessions(tmp_path, ("alice", "bobby")) as app:
            app.notices.remember_hidden_rooms(app.second.scope, {OTHER})
            end(app, app.session, way)
            assert not app.shown() and app.upstream.calls == []
            assert any("lunch" in view for view in saved(tmp_path / "c.sock"))  # bobby still has a session

    asyncio.run(scenario())


def test_a_room_that_another_accounts_session_remembers_stays_saved(tmp_path):
    async def scenario():
        async with two_sessions(tmp_path, ("alice", "bobby")) as app:
            app.notices.remember_hidden_rooms(app.second.scope, {ROOM})
            end(app, app.session, "retired")
            assert app.shown()
            async with app.client.watching_inboxes():  # the next start of the Client
                assert app.shown()
            end(app, app.second, "retired")
            assert not app.shown()

    asyncio.run(scenario())


@pytest.mark.parametrize("kept", ["nothing", "a name", "a catch-up"])
def test_a_mark_goes_with_the_saved_entry_unless_something_stored_still_needs_it(tmp_path, kept):
    async def scenario():
        async with two_sessions(tmp_path) as app:
            if kept == "a name":
                app.notices.remember_room(app.scope, ROOM, "Launch plan")
            elif kept == "a catch-up":
                app.notices.record_local_notice(app.scope, {
                    "event_id": 9, "kind": "catch_up", "rooms": [{"room_id": ROOM.upper(), "name": "Launch plan"}]})
            for session in (app.session, app.second):
                end(app, session, "released")
            assert not app.shown()
            assert app.notices.hidden_rooms(app.scope) == (set() if kept == "nothing" else {ROOM})
            # An entry that came back meanwhile is erased again only for a mark that is left.
            save_pages(tmp_path / "c.sock")
            async with app.client.watching_inboxes():
                assert app.shown() is (kept == "nothing")

    asyncio.run(scenario())


@pytest.mark.parametrize("failure", [
    sqlite3.OperationalError("database is locked"), LocalError("File must be private"),
], ids=["locked", "not-private"])
def test_an_erasure_that_failed_at_the_end_is_done_when_the_client_starts(tmp_path, caplog, failure):
    async def scenario():
        async with two_sessions(tmp_path) as app:
            erase = app.client._forget_saved_room

            def fail(_room):
                raise failure

            app.client.set_saved_room_eraser(fail)
            for session in (app.session, app.second):
                end(app, session, "retired")
            assert app.shown() and "could not be cleaned" in caplog.text and ROOM not in caplog.text
            async with app.client.watching_inboxes():  # A start that fails to erase is still a start.
                assert app.shown()
            app.client.set_saved_room_eraser(erase)
            async with app.client.watching_inboxes():
                assert not app.shown()

    asyncio.run(scenario())


def share(path, shared=True):
    """Let other users of this computer read the path, or no longer. The Client refuses such a path."""
    if sys.platform == "win32":
        change = ["/grant", "*S-1-5-32-545:(R)"] if shared else ["/remove", "*S-1-5-32-545"]
        done = subprocess.run(["icacls", str(path), *change], capture_output=True, text=True, check=False, env=minimal_env())
        assert done.returncode == 0, done.stdout
    else:
        path.chmod((0o755 if shared else 0o700) if path.is_dir() else (0o644 if shared else 0o600))


def test_a_refused_folder_does_not_break_off_the_end_of_a_session(tmp_path, caplog):
    async def scenario():
        async with two_sessions(tmp_path) as app:
            folder = tmp_path / "saved"
            private_directory(folder, create=True)
            save_pages(folder / "c.sock")
            app.client.set_saved_room_eraser(lambda room: forget_saved_room(folder / "c.sock", room))
            share(folder)
            for session in (app.session, app.second):
                end(app, session, "retired")
            assert app.notices.hidden_rooms(app.scope) == {ROOM} and "could not be cleaned" in caplog.text
            share(folder, False)
            async with app.client.watching_inboxes():
                assert not any("launch plan" in view for view in saved(folder / "c.sock"))
                assert app.notices.hidden_rooms(app.scope) == set()

    asyncio.run(scenario())


@pytest.mark.parametrize("ended", [True, False], ids=["nobody-is-left", "the-check"])
def test_a_room_that_cannot_be_erased_keeps_its_mark_and_does_not_hold_up_the_others(tmp_path, ended):
    async def scenario():
        gone = GONE | {("GET", f"/rooms/{room}"): GONE["GET", f"/rooms/{ROOM}"] for room in (OTHER, CHILD)}
        async with two_sessions(tmp_path, results=gone) as app:
            app.notices.remember_hidden_rooms(app.scope, {ROOM, OTHER, CHILD})
            erase = app.client._forget_saved_room
            first = min(ROOM, OTHER, CHILD)

            def refuse_one(room):
                if room == first:
                    raise ValueError("a saved page that cannot be read")
                erase(room)

            app.client.set_saved_room_eraser(refuse_one)
            if ended:
                for session in (app.session, app.second):
                    end(app, session, "retired")
            else:
                await one_check(app.client, app.session, app.upstream)
            assert app.notices.hidden_rooms(app.scope) == {first} and not app.shown()

    asyncio.run(scenario())


@pytest.mark.parametrize("ended", [True, False], ids=["nobody-is-left", "the-check"])
def test_a_locked_saved_file_is_waited_for_once(tmp_path, caplog, ended):
    """SQLite waits some seconds for a locked file, and meanwhile the Client answers nobody."""
    async def scenario():
        rooms = {ROOM, OTHER, CHILD}
        gone = GONE | {("GET", f"/rooms/{room}"): GONE["GET", f"/rooms/{ROOM}"] for room in rooms}
        async with two_sessions(tmp_path, ("alice", "bobby"), gone) as app:
            app.notices.remember_hidden_rooms(app.scope, rooms)
            waits = []

            def locked(room):
                waits.append(room)
                raise sqlite3.OperationalError("database is locked")

            app.client.set_saved_room_eraser(locked)
            if ended:
                end(app, app.session, "retired")
                assert caplog.text.count("could not be cleaned") == 1
            else:
                await one_check(app.client, app.session, app.upstream)
            assert len(waits) == 1 and app.notices.hidden_rooms(app.scope) == rooms

    asyncio.run(scenario())


def test_saved_pages_that_cannot_be_looked_at_are_not_taken_for_erased(tmp_path, monkeypatch):
    save_pages(tmp_path / "c.sock")

    def refused(*_args, **_options):
        raise PermissionError("not readable")

    with monkeypatch.context() as patch:
        patch.setattr(os, "stat", refused)
        patch.setattr(os, "lstat", refused)
        patch.setattr(Path, "exists", lambda *_args, **_options: False)  # What Python 3.14 answers then.
        with pytest.raises((OSError, LocalError)):
            forget_saved_room(tmp_path / "c.sock", ROOM)


def test_the_client_starts_although_the_saved_pages_are_refused_and_erases_them_later(
    tmp_path, monkeypatch, socket_dir, caplog,
):
    """A real start: the profile, the stores and the saved file are the Client's own."""
    profile, socket = client_profile(tmp_path, monkeypatch, socket_dir)
    save_pages(socket)
    with open_store(socket) as notices:
        notices.remember_hidden_rooms("ended", {ROOM, OTHER})
    pages = socket.with_name(f"{socket.name}.console.sqlite3")

    async def start():
        async with AsyncExitStack() as runtime:
            await client_main._activate_client(runtime, read_config(profile), None)

    share(pages)
    asyncio.run(start())
    assert "could not be cleaned" in caplog.text
    share(pages, False)
    assert any("launch plan" in view for view in saved(socket))
    with open_store(socket) as notices:
        assert notices.hidden_rooms("ended") == {ROOM, OTHER}
    asyncio.run(start())
    assert not any(name in view for view in saved(socket) for name in ("launch plan", "lunch"))
    with open_store(socket) as notices:
        assert notices.hidden_rooms("ended") == set()


def client_profile(tmp_path, monkeypatch, socket_dir):
    profile = tmp_path / "client.json"
    socket = socket_dir / "c.sock"
    profile.touch(mode=0o600)
    profile.write_text(json.dumps(isolated_client_config({
        "server_url": "http://127.0.0.1:9", "socket_path": str(socket), "bindings": [],
        "account_token": secrets.token_urlsafe(32),
    })))

    @asynccontextmanager
    async def connect(_config, **_options):
        yield Upstream()

    monkeypatch.setattr(client_main, "connect", connect)
    return profile, socket


def test_the_client_in_service_erases_the_pages_of_its_own_profile(tmp_path, monkeypatch, socket_dir):
    """The composition root connects the check to the saved pages."""
    profile, socket = client_profile(tmp_path, monkeypatch, socket_dir)

    async def scenario():
        async with AsyncExitStack() as runtime:
            reader = await client_main._activate_client(runtime, read_config(profile), None)
            save_pages(socket)
            reader._lifecycle._forget_saved_room(ROOM)
            assert not any("launch plan" in view for view in saved(socket))

    asyncio.run(scenario())
