"""A Console room read must not outlive the membership it was issued under (#667)."""

import asyncio
from contextlib import asynccontextmanager

import pytest
from teamup_client._console_data import ConsoleReader, ConsoleSession
from teamup_client.ipc import ClientError

ROOM = "40000000-0000-4000-8000-000000000001"
OTHER = "40000000-0000-4000-8000-000000000002"
ALPHA = ConsoleSession("alpha", "codex", "Alpha", "token-alpha")
BETA = ConsoleSession("beta", "codex", "Beta", "token-beta")
MEMBERS = {
    ALPHA.token: "10000000-0000-4000-8000-000000000001",
    BETA.token: "10000000-0000-4000-8000-000000000002",
}
# Each Console read and the last Server reply it waits for.
READS = {
    "room": (lambda reader: reader.room("alpha", ROOM), "/members"),
    "members": (lambda reader: reader.room_members("alpha", ROOM), f"/rooms/{ROOM}/members"),
    "board": (lambda reader: reader.room_board("alpha", ROOM), f"/rooms/{ROOM}/board/view"),
    "tasks": (lambda reader: reader.tasks(ROOM, "open"), f"/rooms/{ROOM}/tasks"),
}


class Server:
    """Answer Client reads from mutable memberships, holding chosen replies."""

    def __init__(self, *sessions):
        self.memberships = {
            session.token: {ROOM: "first", OTHER: "other"} for session in sessions
        }
        self.board = 1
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
        if not path.startswith(f"/rooms/{ROOM}") or ROOM not in joined:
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
        }[path.removeprefix(f"/rooms/{ROOM}")]


def console(*sessions):
    server = Server(*sessions)
    return server, ConsoleReader(lambda: sessions, server)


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
    assert not any(result.get(content) for content in ("messages", "members", "board", "tasks"))


@pytest.mark.parametrize("read", READS)
def test_a_read_does_not_carry_over_to_a_new_membership(read):
    async def scenario():
        server, reader = console(ALPHA)
        result = await late(
            server, reader, read,
            lambda: server.memberships[ALPHA.token].update({ROOM: "second"}),
        )
        # The Task pane reports a room without any eligible reader as not found.
        assert result["state"] == ("not_found" if read == "tasks" else "membership_changed")
        assert not any(result.get(content) for content in ("messages", "members", "board", "tasks"))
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
