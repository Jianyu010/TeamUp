"""Hidden rooms in the Console reader (docs/modules/client-console.md#hidden-rooms-795)."""

import asyncio
import sqlite3
from types import SimpleNamespace

import pytest
from teamup_client._console_data import ConsoleReader, ConsoleSession
from teamup_client.ipc import ClientError

OWN, OTHER = "a" * 64, "b" * 64
ROOM = "247629c4-8e54-4d0e-8b25-7a8c43bf85b2"
OPEN = "93e57f02-b2d7-4145-a968-9f0b60319c71"
CAPABILITIES = "/sync/capabilities"


class Server:
    """Two members of two accounts; each sees its own account's hidden room."""

    def __init__(self, offered=True, joined=(), directory=None):
        self.offered = offered
        self.directory = directory
        self.joined = joined
        self.calls = []

    async def __call__(self, method, path, token, *, query=None, body=None):
        self.calls.append((path, token))
        if path == "/members/me":
            return {"member_id": f"member-{token}", "role_description": token}
        if path == "/rooms":
            return {"rooms": [{
                "room_id": ROOM, "name": f"Joined by {token}", "archived_at": None, "visibility": "private",
                "history_policy": "since_joining", "visible_to_enabled": True, "membership_id": "joined",
                "latest_message_id": None, "acked_board_version": None, "current_board_version": None,
            }] if token in self.joined else []}
        if path == "/room-directory":
            if self.directory is not None:
                raise self.directory
            return {"rooms": [
                {"room_id": ROOM, "name": f"Hidden from others by {token}", "visibility": "private",
                 "history_policy": "since_joining", "visible_to_enabled": True},
                {"room_id": OPEN, "name": "Open", "history_policy": "since_joining"},
            ], "next_after": None}
        if path == f"/rooms/{ROOM}/tasks":
            return {"tasks": [], "next_after": None}
        if path == CAPABILITIES:
            if isinstance(self.offered, Exception):
                raise self.offered
            return {"room_visibility": True} if self.offered else {}
        raise AssertionError(path)

    def asked(self, path):
        return [token for called, token in self.calls if called == path]


def console(
    server, *, own=(), sessions=(OTHER, OWN), secure=True, owner=None, saw=lambda *_: None, remembers=lambda _: True,
):
    async def account_sessions():
        if isinstance(own, Exception):
            raise own
        return frozenset(own)

    async def account_owner():
        if isinstance(owner, Exception):
            raise owner
        return owner

    listed = tuple(
        ConsoleSession(name, "fixture", name[0], f"token-{name[0]}", 1, f"member-token-{name[0]}")
        for name in sessions
    )
    lifecycle = SimpleNamespace(
        secure_private=secure, console_retired_sessions=list, console_inactive_read_errors=set,
        console_bindings_pending=lambda: False,
        console_account_sessions=account_sessions, console_account_owner=account_owner, console_saw_hidden_rooms=saw,
        console_remembers_hidden_room=remembers,
    )
    return ConsoleReader(lambda: listed, server, lifecycle, secure_private=lambda _: secure)


def rooms(workspace):
    return {room["id"]: room for room in workspace["rooms"]}


def test_a_hidden_room_comes_only_from_a_session_of_the_consoles_own_account():
    server = Server()
    shown = rooms(asyncio.run(console(server, own={OWN}).workspace()))
    # The other account's session is listed first, but its answer is not even asked for.
    assert server.asked("/room-directory") == ["token-a"]
    assert shown[ROOM]["name"] == "Hidden from others by token-a"
    assert shown[ROOM]["visible_to_enabled"] is True
    assert "visible_to_enabled" not in shown[OPEN]


@pytest.mark.parametrize("own", [
    pytest.param((), id="no-session-of-this-account"),
    pytest.param(ClientError("unavailable", "No answer"), id="account-unknown"),
])
def test_without_a_session_of_the_account_only_other_rooms_are_shown(own):
    workspace = asyncio.run(console(Server(), own=own).workspace())
    assert set(rooms(workspace)) == {OPEN}
    assert workspace["directory_available"] is True


def test_a_hidden_room_that_another_accounts_session_joined_stays_visible():
    """The person at this computer runs that session and already sees its work."""
    shown = rooms(asyncio.run(console(Server(joined={"token-b"}), own={OWN}, sessions=(OTHER,)).workspace()))
    assert shown[ROOM]["name"] == "Joined by token-b"
    assert shown[ROOM]["visibility"] == "private"  # although its directory entry is not shown
    assert [item["session"] for item in shown[ROOM]["memberships"]] == [OTHER]


def test_a_listed_hidden_room_is_remembered_for_the_session_that_read_it_before_it_is_shown():
    seen = []
    shown = rooms(asyncio.run(console(Server(), own={OWN}, saw=lambda *told: seen.append(told)).workspace()))
    assert seen == [(OWN, {ROOM})] and ROOM in shown
    seen.clear()
    asyncio.run(console(Server(), saw=lambda *told: seen.append(told)).workspace())
    assert seen == []  # Another account's hidden room is not shown, so nothing is kept about it.


@pytest.mark.parametrize("failure", [sqlite3.OperationalError("locked"), ClientError("not_found", "Session ended")])
def test_a_hidden_room_that_cannot_be_remembered_is_not_shown(failure):
    def fail(*_):
        raise failure

    workspace = asyncio.run(console(Server(), own={OWN}, saw=fail).workspace())
    assert set(rooms(workspace)) == {OPEN} and workspace["directory_available"] is True


def test_a_hidden_room_that_a_session_joined_is_remembered_without_the_directory():
    seen = []
    server = Server(joined={"token-a"}, directory=ClientError("unavailable", "No answer"))
    workspace = asyncio.run(
        console(server, own={OWN}, sessions=(OWN,), saw=lambda *told: seen.append(told)).workspace()
    )
    assert server.asked("/room-directory") and workspace["directory_available"] is False
    assert seen == [(OWN, {ROOM})] and set(rooms(workspace)) == {ROOM}


def refused(*_):
    raise sqlite3.OperationalError("locked")


@pytest.mark.parametrize("remembers", [lambda _: False, refused], ids=["forgotten", "unreadable"])
def test_nothing_of_a_hidden_room_without_a_mark_is_saved(remembers):
    """Also for an answer that was on its way while the Client forgot the room."""
    page = {"state": "ready", "messages": []}
    marks = SimpleNamespace(answer=lambda _: True)
    reader = console(Server(joined={"token-a"}), sessions=(OWN,), own={OWN}, remembers=lambda room: marks.answer(room))
    assert reader.for_offline_use(ROOM, page) is None  # No list named it, so it can be a hidden one.
    workspace = asyncio.run(reader.workspace())
    assert set(rooms(workspace)) == {ROOM, OPEN}
    assert reader.for_offline_use(None, workspace) == workspace
    assert reader.for_offline_use(ROOM.upper(), page) == page == reader.for_offline_use(OPEN, page)
    marks.answer = remembers
    assert set(rooms(workspace)) == {ROOM, OPEN}  # still shown
    assert set(rooms(reader.for_offline_use(None, workspace))) == {OPEN}
    assert reader.for_offline_use(ROOM, page) is None and reader.for_offline_use(OPEN, page) == page


@pytest.mark.parametrize("own", [
    pytest.param(set(), id="no-session-of-this-account"),
    pytest.param(ClientError("unavailable", "No answer"), id="account-unknown"),
])
def test_an_ordinary_listed_room_stays_saved_without_a_session_of_the_account(own):
    reader = console(Server(), own=own, remembers=lambda _: False)
    workspace = asyncio.run(reader.workspace())
    assert set(rooms(reader.for_offline_use(None, workspace))) == {OPEN}
    page = {"state": "ready"}
    assert reader.for_offline_use(OPEN, page) == page and reader.for_offline_use(ROOM, page) is None


@pytest.mark.parametrize(("owner", "own"), [
    ("owner-a", [True, None]), ("owner-c", [None, None]), (None, [None, None]),
    (ClientError("unavailable", "No answer"), [None, None]),
])
def test_the_list_marks_the_account_that_this_console_acts_as(owner, own):
    class Listed(Server):
        async def __call__(self, method, path, token, **request):
            if path == f"/rooms/{ROOM}/visible-to":
                return {"accounts": [{"owner_id": "owner-a", "username": "alex"},
                                     {"owner_id": "owner-b", "username": "dana"}]}
            return await super().__call__(method, path, token, **request)

    answer = asyncio.run(console(Listed(), owner=owner).focused_room_read(OWN, ROOM, "visible-to", None))
    assert answer["state"] == "ready"
    assert [account.get("own") for account in answer["accounts"]] == own


def flags(workspace):
    return [session.get("hidden_rooms") for session in workspace["sessions"]]


def test_one_capability_answer_serves_every_session_until_the_connection_changes():
    server = Server()
    reader = console(server, own={OWN})

    async def scenario():
        for _ in range(2):
            assert flags(await reader.workspace()) == [True, True]
        assert len(server.asked(CAPABILITIES)) == 1
        reader._connection_epoch += 1  # A new connection may reach a Server without its ledger.
        server.offered = False
        assert flags(await reader.workspace()) == [None, None]
        assert len(server.asked(CAPABILITIES)) == 2

    asyncio.run(scenario())


@pytest.mark.parametrize(("answer", "asked"), [
    (False, 1),
    (ClientError("not_found", "Unknown route"), 1),  # an older Server is an answer
    (ClientError("rate_limited", "Later"), 2),  # a failure is not: ask again
])
def test_no_confirmed_capability_offers_nothing(answer, asked):
    server = Server(answer)
    reader = console(server, own={OWN})

    async def scenario():
        for _ in range(2):
            assert flags(await reader.workspace()) == [None, None]

    asyncio.run(scenario())
    assert len(server.asked(CAPABILITIES)) == asked


@pytest.mark.parametrize(("before", "after", "marked"), [
    (False, False, False), (True, True, True),
    (True, False, True),  # it came back during the read, too late for this answer
    (False, True, True),
])
def test_an_answer_says_when_a_session_may_be_missing_only_for_now(before, after, marked):
    server = Server()
    reader = console(server, sessions=(OWN,))
    reader._lifecycle.console_bindings_pending = lambda: after if server.calls else before
    assert asyncio.run(reader.live_workspace()).get("bindings_pending") is (True if marked else None)


def test_a_session_that_was_confirmed_during_the_read_is_not_taken_for_an_ended_one():
    server = Server()
    reader = console(server, sessions=(OTHER, OWN))
    both = reader._sessions()
    reader._sessions = lambda: both if server.calls else both[:1]
    workspace = asyncio.run(reader.live_workspace())
    assert len(workspace["sessions"]) == 1 and workspace["bindings_pending"] is True


def test_an_unconfirmed_private_path_is_not_asked_and_offers_nothing():
    server = Server()
    assert flags(asyncio.run(console(server, own={OWN}, secure=False).workspace())) == [None, None]
    assert server.asked(CAPABILITIES) == []
