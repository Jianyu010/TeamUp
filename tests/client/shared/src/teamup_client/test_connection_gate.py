"""The gate in front of the first handout belongs to one connection (#1102, F20 of #1114).

docs/modules/mcp-client-v1.md, "Settlement and heartbeat fields (#1026)": the Client asks for the
Server's abilities on each connection, and "ignores answers from a previous connection or binding".
Until the first question of the current connection is answered, no inbox page may be handed out:
a page read without ``wake_settlement=true`` marks its mentions as unknown for good.

Two watchers of one session at the same time are a precaution: no way to reach that is known. The
cases start them by hand on the rig of test_ended_turn_slots, a real coordinator and delivery manager
against a fake Server. They look only at what the Client asks the Server, not at the gate itself.
"""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from teamup_client import _delivery
from teamup_client._binding_types import Lease
from teamup_client._notices import open_store
from teamup_client.ipc import ClientError
from teamup_client.main import build_coordinator
from test_ended_turn_slots import (
    BINDING,
    CAPABILITIES_PATH,
    CONSOLE_IDENTITY,
    MEMBER,
    PROFILE,
    THREAD,
    WAKE_SETTLEMENT,
    FakeQueue,
    PresenceServer,
    console_config,
)

EPOCH = 2  # A first binding has no page of open mentions to read.


@pytest.fixture(autouse=True)
def patient(monkeypatch):
    """Only the test answers a question. On a slow computer it must not time out before that."""
    monkeypatch.setattr(_delivery, "CAPABILITY_TIMEOUT", 60)


@asynccontextmanager
async def client(path, server):
    """The rig's console, with a notifier: without one its stream breaks off at once."""
    with open_store(path) as notices:
        built = build_coordinator(
            console_config(), server, notices, SimpleNamespace(emit=lambda notice: None),
            SimpleNamespace(show=lambda *notice: None), {"codex": FakeQueue()}, signed_in_console=True,
        )
        assert await built.confirmed_binding(built._console_id(CONSOLE_IDENTITY)) is not None
        built._set_lease(CONSOLE_IDENTITY, Lease("codex", THREAD))
        yield built, built._sessions[CONSOLE_IDENTITY]


class Connections(PresenceServer):
    """Every question about the abilities waits until the test answers it."""

    def __init__(self):
        super().__init__(held_capability=True)
        self.member_epoch = EPOCH
        self.questions: list[asyncio.Event] = []
        self.pages: list[dict] = []  # The queries of the handouts.
        self.refuse_streams = False
        self.refused = 0

    async def request(self, method, path, token, *, query=None, body=None, **kwargs):
        if path == CAPABILITIES_PATH and query is not None:
            return dict(self.capabilities)  # The check for hidden rooms, not the gate.
        if path == CAPABILITIES_PATH:
            self.questions.append(answer := asyncio.Event())
            await answer.wait()
            return dict(self.capabilities)
        if path in ("/members/me", "/members/me/wake"):
            return {**PROFILE, "member_id": MEMBER, "binding_epoch": EPOCH, "wake_connected": True,
                    WAKE_SETTLEMENT: True}
        if path == "/inbox":
            if (query or {}).get("unprocessed") != "true":
                return {"events": []}
            self.pages.append(dict(query))
            return {"events": []}
        if path in ("/task-reminders", "/room-notices"):
            raise ClientError("not_found", "An older Server")  # The Client then stops asking.
        return await super().request(method, path, token, query=query, body=body, **kwargs)

    @asynccontextmanager
    async def events(self, token):
        if self.refuse_streams:
            self.refused += 1
            raise OSError("The stream cannot be opened")

        async def lines():
            await asyncio.Future()  # The stream stays open and says nothing.
            yield ""

        yield lines()

    async def asked(self, count):
        await until(lambda: len(self.questions) >= count, f"question {count} about the abilities")
        assert len(self.questions) == count


async def until(condition, what):
    try:
        async with asyncio.timeout(5):
            while not condition():
                await asyncio.sleep(0.005)
    except TimeoutError:
        raise AssertionError(f"never happened: {what}") from None


async def quiet():
    """Time for everything that is ready to run."""
    for _ in range(50):
        await asyncio.sleep(0.001)


async def end(*tasks):
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.parametrize("first_is_answered", [True, False], ids=["old_known", "old_unknown"])
def test_the_late_end_of_an_old_connection_does_not_touch_the_new_one(tmp_path, first_is_answered):
    """Whoever waits passes when the new connection has its answer: not earlier, and not never."""
    async def run():
        server = Connections()
        async with client(tmp_path / "notices", server) as (built, session):
            old = asyncio.create_task(built._watch(BINDING, session))
            await server.asked(1)
            waiting = []
            if first_is_answered:
                server.questions[0].set()
                # The old connection may hand out its page. Later ones belong to the new one.
                await until(lambda: server.pages, "the old connection's handout")
                await quiet()
            else:
                waiting.append(asyncio.create_task(built.delivery.sync_notifications(session)))
            before = list(server.pages)
            new = asyncio.create_task(built._watch(BINDING, session))
            try:
                await server.asked(2)
                waiting.append(asyncio.create_task(built.delivery.sync_notifications(session)))
                await quiet()
                assert server.pages == before, "a handout before the new connection knew the abilities"
                assert not any(task.done() for task in waiting), "the new connection's gate was open"
                await end(old)
                await quiet()
                assert server.pages == before, "the old connection's end let a handout through"
                assert not any(task.done() for task in waiting), "the old connection's end opened the gate"
                server.questions[1].set()
                await asyncio.wait_for(asyncio.gather(*waiting), 5)
                assert [page.get(WAKE_SETTLEMENT) for page in server.pages] == ["true"]
                assert built.delivery.inbox_options(session) == {WAKE_SETTLEMENT: "true"}
                assert len(server.questions) == 2, "the new connection's answer was lost"
            finally:
                await end(old, new, *waiting)

    asyncio.run(run())


def test_an_old_answer_does_not_open_the_gate_of_the_new_connection(tmp_path):
    async def run():
        server = Connections()
        async with client(tmp_path / "notices", server) as (built, session):
            old = asyncio.create_task(built._watch(BINDING, session))
            await server.asked(1)
            new = asyncio.create_task(built._watch(BINDING, session))
            await server.asked(2)
            waiting = asyncio.create_task(built.delivery.sync_notifications(session))
            try:
                server.questions[0].set()
                await quiet()
                assert server.pages == [] and not waiting.done()
                server.questions[1].set()
                await asyncio.wait_for(waiting, 5)
                assert [page.get(WAKE_SETTLEMENT) for page in server.pages] == ["true"]
            finally:
                await end(old, new, waiting)

    asyncio.run(run())


def test_one_start_has_one_gate_from_the_beginning(tmp_path):
    """The delivery worker starts together with the watcher, before there is a connection."""
    async def run():
        server = Connections()
        async with client(tmp_path / "notices", server) as (built, session):
            built.start_session(session)
            workers = list(session.workers)
            waiting = asyncio.create_task(built.delivery.sync_notifications(session))
            try:
                await server.asked(1)
                await quiet()
                assert server.pages == [] and not waiting.done()
                server.questions[0].set()
                await asyncio.wait_for(waiting, 5)
                await until(lambda: server.pages, "the first handout")
                assert {page.get(WAKE_SETTLEMENT) for page in server.pages} == {"true"}
                assert len(server.questions) == 1
            finally:
                built.stop_session(session)
                await end(waiting, *workers)

    asyncio.run(run())


@pytest.mark.parametrize("ending", ["no_stream", "stopped"])
def test_nobody_waits_forever_when_there_is_no_connection(tmp_path, ending):
    async def run():
        server = Connections()
        server.refuse_streams = ending == "no_stream"
        async with client(tmp_path / "notices", server) as (built, session):
            built.start_session(session)
            workers = list(session.workers)
            waiting = asyncio.create_task(built.delivery.sync_notifications(session))
            try:
                if ending == "no_stream":
                    await until(lambda: server.refused, "an attempt to open the stream")
                else:
                    await server.asked(1)
                    built.stop_session(session)
                # Without a connection the waiting call asks for the abilities itself.
                count = 1 if ending == "no_stream" else 2
                await until(lambda: len(server.questions) >= count, "the waiting call went on")
                for answer in server.questions:
                    answer.set()
                await asyncio.wait_for(waiting, 5)
                assert server.pages
            finally:
                built.stop_session(session)
                await end(waiting, *workers)

    asyncio.run(run())


def test_a_second_start_right_after_a_stop_has_a_gate_of_its_own(tmp_path):
    """The stopped watcher ends only after the next start."""
    async def run():
        server = Connections()
        async with client(tmp_path / "notices", server) as (built, session):
            built.start_session(session)
            workers = list(session.workers)
            await server.asked(1)
            built.stop_session(session)
            built.start_session(session)
            workers += session.workers
            waiting = asyncio.create_task(built.delivery.sync_notifications(session))
            try:
                await server.asked(2)
                await quiet()
                assert server.pages == [] and not waiting.done()
                server.questions[1].set()
                await asyncio.wait_for(waiting, 5)
                assert {page.get(WAKE_SETTLEMENT) for page in server.pages} == {"true"}
            finally:
                built.stop_session(session)
                await end(waiting, *workers)

    asyncio.run(run())
