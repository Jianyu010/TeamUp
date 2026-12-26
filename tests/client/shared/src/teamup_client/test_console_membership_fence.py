"""A Console room read must not outlive the membership it was issued under (#667)."""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from teamup_client._console_data import ConsoleReader, ConsoleSession
from teamup_client.ipc import ClientError

ROOM = "40000000-0000-4000-8000-000000000001"
OTHER = "40000000-0000-4000-8000-000000000002"
TASK = "50000000-0000-4000-8000-000000000001"
ALPHA, BETA = (
    ConsoleSession(name, "codex", name, f"token-{name}", member_id=member)
    for name, member in (
        ("alpha", "10000000-0000-4000-8000-000000000001"),
        ("beta", "10000000-0000-4000-8000-000000000002"),
    )
)
MEMBERS = {session.token: session.member_id for session in (ALPHA, BETA)}
# Each Console read and the last Server reply it waits for.
READS = {
    "room": (lambda reader: reader.room("alpha", ROOM), "/members"),
    "members": (lambda reader: reader.room_members("alpha", ROOM), f"/rooms/{ROOM}/members"),
    "board": (lambda reader: reader.room_board("alpha", ROOM), f"/rooms/{ROOM}/board/view"),
    "tasks": (lambda reader: reader.tasks(ROOM, "open"), f"/rooms/{ROOM}/tasks"),
    "task-count": (
        lambda reader: reader.task_count(ROOM, "open"), f"/rooms/{ROOM}/addressed-task-numbers",
    ),
    "task-events": (
        lambda reader: reader.task_events("alpha", ROOM, TASK, 0),
        f"/rooms/{ROOM}/tasks/{TASK}/events",
    ),
    "shares": (
        lambda reader: reader.room_shares("alpha", ALPHA.member_id, ROOM),
        f"/rooms/{ROOM}/share-tokens",
    ),
    # One reader method serves children, invitations, candidates and the trusted pool.
    "focused": (
        lambda reader: reader.focused_room_read("alpha", ROOM, "children", None),
        f"/rooms/{ROOM}/children",
    ),
}
# These answer for every local session in the room, so they name no single denial.
AGGREGATES = {"tasks", "task-count"}
# The member can still read these by ID after the room was closed and left the list.
CLOSED_ROOM_READS = ("members", "board", "task-events", "focused")


class Server:
    """Answer Client reads from mutable memberships, holding chosen replies."""

    def __init__(self, *sessions):
        self.memberships = {
            session.token: {ROOM: "first", OTHER: "other"} for session in sessions
        }
        self.board = 1
        self.closed = set()
        self.failing = set()
        self.holds = {}

    @asynccontextmanager
    async def hold(self, path, token=ALPHA.token):
        """Withhold one reply that the Server has already produced."""
        reached, release = asyncio.Event(), asyncio.Event()
        self.holds[token, path] = reached, release
        try:
            yield reached, release
        finally:
            release.set()

    async def __call__(self, method, path, token, *, query=None):
        reply = self.reply(path, token)
        if hold := self.holds.pop((token, path), None):
            hold[0].set()
            await hold[1].wait()
        return reply

    def reply(self, path, token):
        member = {"member_id": MEMBERS[token], "role_description": token}
        joined = self.memberships[token]
        if path == "/members/me":
            return member
        if path == "/rooms":
            if token in self.failing:
                raise ClientError("unavailable", "Server is unreachable")
            return {"rooms": [
                {
                    "room_id": room, "name": room, "latest_message_id": 1,
                    "acked_board_version": self.board, "current_board_version": self.board,
                    "membership_id": membership,
                }
                for room, membership in joined.items()
            ]}
        if path == "/members":
            return {"members": [member]}
        if path == "/presence":
            return {"as_of": "2026-12-23T00:00:00Z", "members": []}
        if not path.startswith(f"/rooms/{ROOM}") or ROOM not in {*joined, *self.closed}:
            raise ClientError("not_found", "Not found")
        return {
            "": {"current_board_version": self.board, "history_policy": "retained"},
            "/members": {"members": [{**member, "acked_board_version": self.board}]},
            "/board/view": {"version": self.board},
            "/messages": {"messages": [{
                "message_id": 1, "sender_member_id": member["member_id"],
                "text": "Hello", "mention_member_id": None,
            }]},
            "/tasks": {
                "tasks": [{
                    "task_id": f"task-{token}", "task_number": len(token), "version": 1,
                    "title": token, "participant_member_ids": [],
                }],
                "next_after": None, "total_count": 1, "unaddressed_count": 0,
            },
            "/addressed-task-numbers": {
                "task_numbers": [len(token)], "next_after": None, "unaddressed_count": 0,
            },
            f"/tasks/{TASK}/events": {"events": [{"event_id": 1}], "next_after": None},
            "/share-tokens": {"shares": [{"share_id": "share"}]},
            "/children": {"rooms": [{"room_id": OTHER}], "next_after": None},
        }[path.removeprefix(f"/rooms/{ROOM}")]


async def own_sessions():
    return frozenset()


def console(*sessions):
    server = Server(*sessions)
    lifecycle = SimpleNamespace(
        secure_private=True, console_retired_sessions=list, console_inactive_read_errors=set,
        console_account_sessions=own_sessions,
    )
    return server, ConsoleReader(
        lambda: sessions, server, lifecycle, secure_private=lambda identity: True,
    )


def shows_nothing(result):
    return not any(value for name, value in result.items() if name != "state")


async def late(server, reader, read, change, *, loaded=True):
    """Answer ``read`` only after ``change`` and the Workspace that shows it."""
    operation, path = READS[read]
    if loaded:
        await reader.workspace()
    async with server.hold(path) as (reached, release):
        pending = asyncio.create_task(operation(reader))
        await reached.wait()
        change()
        await reader.workspace()
        release.set()
        return await pending


@pytest.mark.parametrize("loaded", [True, False], ids=["loaded", "first-read"])
@pytest.mark.parametrize("read", READS)
def test_a_read_does_not_outlive_a_departure(read, loaded):
    server, reader = console(ALPHA)
    result = asyncio.run(late(
        server, reader, read, lambda: server.memberships[ALPHA.token].pop(ROOM), loaded=loaded,
    ))
    assert result["state"] == "not_found"
    assert shows_nothing(result)


@pytest.mark.parametrize("read", READS)
def test_a_read_does_not_carry_over_to_a_new_membership(read):
    async def scenario():
        server, reader = console(ALPHA)
        result = await late(
            server, reader, read,
            lambda: server.memberships[ALPHA.token].update({ROOM: "second"}),
        )
        assert result["state"] == ("not_found" if read in AGGREGATES else "membership_changed")
        assert shows_nothing(result)
        assert (await READS[read][0](reader))["state"] == "ready"

    asyncio.run(scenario())


@pytest.mark.parametrize("read", READS)
def test_a_departure_and_return_is_seen_without_membership_ids(read):
    """An older Server reports no membership ID, so only the gap shows the change."""

    async def scenario():
        server, reader = console(ALPHA)
        joined = server.memberships[ALPHA.token]
        joined[ROOM] = None
        await reader.workspace()
        operation, path = READS[read]
        async with server.hold(path) as (reached, release):
            pending = asyncio.create_task(operation(reader))
            await reached.wait()
            del joined[ROOM]
            await reader.workspace()
            joined[ROOM] = None
            await reader.workspace()
            release.set()
            assert (await pending)["state"] in {"not_found", "membership_changed"}

    asyncio.run(scenario())


def nothing(server):
    pass


def leave_another_room(server):
    del server.memberships[ALPHA.token][OTHER]


def publish_board(server):
    server.board += 1


def lose_connection(server):
    server.failing.add(ALPHA.token)


def report_no_membership_id(server):
    server.memberships[ALPHA.token][ROOM] = None


@pytest.mark.parametrize("read", READS)
@pytest.mark.parametrize(("change", "loaded"), [
    (nothing, True), (nothing, False), (leave_another_room, True), (publish_board, True),
    (lose_connection, True), (report_no_membership_id, True),
])
def test_other_workspace_changes_keep_a_late_answer(read, change, loaded):
    server, reader = console(ALPHA)
    result = asyncio.run(late(server, reader, read, lambda: change(server), loaded=loaded))
    assert result["state"] == "ready"


@pytest.mark.parametrize("loaded", [True, False], ids=["loaded", "first-read"])
@pytest.mark.parametrize("read", READS)
def test_an_older_inventory_cannot_deny_a_joined_room(read, loaded):
    """A Workspace listed before the member joined may finish after a read has begun."""

    async def scenario():
        server, reader = console(ALPHA)
        joined = server.memberships[ALPHA.token]
        del joined[ROOM]
        async with server.hold("/rooms") as (listed, finish):
            older = asyncio.create_task(reader.workspace())
            await listed.wait()
            joined[ROOM] = "first"
            if loaded:
                await reader.workspace()
            operation, path = READS[read]
            async with server.hold(path) as (reached, release):
                pending = asyncio.create_task(operation(reader))
                await reached.wait()
                finish.set()
                await older
                release.set()
                assert (await pending)["state"] == "ready"

    asyncio.run(scenario())


@pytest.mark.parametrize("read", CLOSED_ROOM_READS)
def test_a_closed_room_missing_from_every_inventory_stays_readable(read):
    server, reader = console(ALPHA)
    del server.memberships[ALPHA.token][ROOM]
    server.closed.add(ROOM)
    result = asyncio.run(late(server, reader, read, lambda: None))
    assert result["state"] == "ready"


@pytest.mark.parametrize(("read", "listed"), [
    # A loaded Console asks for tasks only in the rooms its last Workspace listed.
    *((read, True) for read in READS if read not in AGGREGATES),
    *((read, False) for read in READS),
])
@pytest.mark.parametrize("membership", [None, "second"], ids=["left", "rejoined"])
def test_a_read_does_not_outlive_a_membership_first_listed_after_it(read, membership, listed):
    """The member joins and leaves while one read is in flight."""

    async def scenario():
        server, reader = console(ALPHA)
        joined = server.memberships[ALPHA.token]
        if listed:
            del joined[ROOM]
            await reader.workspace()
            joined[ROOM] = "first"
        operation, path = READS[read]
        async with server.hold(path) as (reached, release):
            pending = asyncio.create_task(operation(reader))
            await reached.wait()
            await reader.workspace()
            if membership is None:
                del joined[ROOM]
            else:
                joined[ROOM] = membership
            await reader.workspace()
            release.set()
            result = await pending
        assert result["state"] == (
            "not_found" if membership is None or read in AGGREGATES else "membership_changed"
        )
        assert shows_nothing(result)

    asyncio.run(scenario())


@pytest.mark.parametrize("last", ["older-listing-last", "newer-listing-last"])
def test_overlapping_inventories_follow_their_listing_order(last):
    """A Workspace that started first can list the rooms last, after the member left."""

    async def scenario():
        server, reader = console(ALPHA)
        await reader.workspace()
        operation, path = READS["board"]
        async with (
            server.hold(path) as (reading, answer),
            server.hold("/members/me") as (started, proceed),
            server.hold("/rooms") as (listed, finish),
        ):
            pending = asyncio.create_task(operation(reader))
            await reading.wait()
            newer = asyncio.create_task(reader.workspace())
            await started.wait()
            older = asyncio.create_task(reader.workspace())
            await listed.wait()
            del server.memberships[ALPHA.token][ROOM]
            for release, workspace in (
                ((proceed, newer), (finish, older)) if last == "older-listing-last"
                else ((finish, older), (proceed, newer))
            ):
                release.set()
                await workspace
            answer.set()
            assert (await pending)["state"] == "not_found"
        # The departure stays recorded for a read that is issued afterwards, too.
        assert ROOM not in reader._joined_rooms[ALPHA.id].rooms

    asyncio.run(scenario())


def test_a_room_closed_during_a_read_drops_only_that_answer():
    """The list omits closed rooms, so the Client cannot tell a closure from a departure."""

    async def scenario():
        server, reader = console(ALPHA)

        def close():
            del server.memberships[ALPHA.token][ROOM]
            server.closed.add(ROOM)

        for read in CLOSED_ROOM_READS:
            server.closed.clear()
            server.memberships[ALPHA.token][ROOM] = "first"
            assert (await late(server, reader, read, close))["state"] == "not_found"
            assert (await READS[read][0](reader))["state"] == "ready"

    asyncio.run(scenario())


@pytest.mark.parametrize("held", [ALPHA, BETA], ids=["leaver-late", "leaver-early"])
@pytest.mark.parametrize("membership", [None, "second"], ids=["left", "rejoined"])
def test_a_task_page_drops_only_the_session_that_left(held, membership):
    """The leaver's own reply may land before or after the leave; the page waits for both."""

    async def scenario():
        server, reader = console(ALPHA, BETA)
        await reader.workspace()
        async with server.hold(f"/rooms/{ROOM}/tasks", held.token) as (reached, release):
            pending = asyncio.create_task(reader.tasks(ROOM, "open"))
            await reached.wait()
            if membership is None:
                del server.memberships[ALPHA.token][ROOM]
            else:
                server.memberships[ALPHA.token][ROOM] = membership
            await reader.workspace()
            release.set()
            page = await pending
        assert page["state"] == "ready"
        assert [(task["title"], task["visible_to"]) for task in page["tasks"]] == [
            (BETA.token, [BETA.id])
        ]
        assert (page["total_count"], page["total_count_exact"]) == (1, True)

    asyncio.run(scenario())


@pytest.mark.parametrize("held", [ALPHA, BETA], ids=["leaver-late", "leaver-early"])
def test_a_task_count_drops_only_the_session_that_left(held):
    async def scenario():
        server, reader = console(ALPHA, BETA)
        await reader.workspace()
        path = f"/rooms/{ROOM}/addressed-task-numbers"
        async with server.hold(path, held.token) as (reached, release):
            pending = asyncio.create_task(reader.task_count(ROOM, "open"))
            await reached.wait()
            del server.memberships[ALPHA.token][ROOM]
            await reader.workspace()
            release.set()
            count = await pending
        # A dropped session leaves a lower bound; the next read is exact again.
        assert count == {"state": "ready", "total_count": 1, "total_count_exact": False}
        assert (await reader.task_count(ROOM, "open"))["total_count_exact"] is True

    asyncio.run(scenario())
