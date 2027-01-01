"""A failed read of the Server's abilities is no answer (issue #1102, F4 and F8).

docs/modules/mcp-client-v1.md, "Settlement and heartbeat fields (#1026)", as of
c9f2fa63fb545e59ad771f18b0c8d3ea484cc2a1: "Only a clear answer settles support for that
connection. A valid response enables only the extensions explicitly advertised as true. An older
Server that does not know the endpoint (`not_found`) supports neither. In either case the Client
waits until reconnect to ask again. If the read fails, both extensions stay off and the Client
retries on the same connection at most once per heartbeat interval (15 seconds) for both
extensions together, while ordinary delivery and heartbeats continue. A delivery worker without a
stream may retry a failed read on subsequent work, also at most once per heartbeat interval. The
Client ignores answers from a previous connection or binding. When a retry confirms held
reporting, the Client promptly sends the current report without waiting for the next periodic
heartbeat."

The cases run on the rig of test_ended_turn_slots: a real coordinator and delivery manager
against a fake Server whose capability reads are scripted.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace

from teamup_client import _coordinator
from teamup_client.ipc import ClientError
from test_ended_turn_slots import (
    BINDING,
    CAPABILITIES_PATH,
    FakeQueue,
    PresenceServer,
    console,
    held_slot,
)

HELD = {"reachability": {"state": "held", "rooms": None}}
NO_DRIVER = {"reachability": {"state": "no_driver", "rooms": None}}
INTERVAL = 0.05  # the heartbeat interval the cases run with


class ScriptedCapabilities(PresenceServer):
    """A Server whose capability reads are scripted.

    ``failures`` reads raise before any answer. ``answers`` are returned by the reads in their
    order, whatever they are; a read past the end answers with the Server's capabilities. With
    ``hold`` every read waits for ``release``, and its answer is the one the Server would give
    when the read started.
    """

    def __init__(self, *, held_capability=True, failures=0, answers=(), hold=False):
        super().__init__(held_capability=held_capability)
        self.failures = failures
        self.answers = list(answers)
        self.answered_at = None  # when a read last gave an answer
        self.heartbeat_times = []  # when each heartbeat was recorded
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        if not hold:
            self.release.set()

    async def request(self, method, path, token, *, query=None, body=None, **kwargs):
        if path == CAPABILITIES_PATH:
            answer = self.answers.pop(0) if self.answers else dict(self.capabilities)
            self.capability_reads += 1
            self.entered.set()
            await self.release.wait()
            if self.failures:
                self.failures -= 1
                raise ClientError("unavailable", "Connection lost")
            self.answered_at = asyncio.get_running_loop().time()
            return answer
        if path == "/presence/heartbeat":
            self.heartbeat_times.append(asyncio.get_running_loop().time())
        return await super().request(method, path, token, query=query, body=body, **kwargs)


class OpenStream(ScriptedCapabilities):
    """The same Server with a change stream that stays open, as a bound session has it."""

    async def request(self, method, path, token, *, query=None, body=None, **kwargs):
        # The stream's drain reads the ordinary inbox first; the rig only serves the
        # unprocessed page, and an open stream needs no events.
        if path == "/inbox" and (query or {}).get("unprocessed") != "true":
            return {"events": []}
        return await super().request(method, path, token, query=query, body=body, **kwargs)

    @asynccontextmanager
    async def events(self, token):
        async def lines():
            await asyncio.Future()  # the stream sends nothing and stays open
            yield ""  # never reached; keeps this an async iterator

        yield lines()


async def confirmed_report(server, *, limit=20, timeout=2.0):
    """The first heartbeat that carries ``held``; its time is returned with it."""
    count = len(server.heartbeats)
    while count < limit:
        count += 1
        if await server.next(count, timeout=timeout) == HELD:
            return count, server.heartbeat_times[count - 1]
    raise AssertionError(f"no heartbeat carried held: {server.heartbeats[:5]}")


def test_a_read_that_fails_for_a_moment_is_asked_again_and_reports_held_at_once(tmp_path, monkeypatch):
    """"If the read fails, both extensions stay off and the Client retries on the same connection"
    and "When a retry confirms held reporting, the Client promptly sends the current report
    without waiting for the next periodic heartbeat."

    The case runs the path of a real chat: the stream is open, the negotiation asks again in the
    background, and its answer has to wake the heartbeat loop. In the product the retry interval
    is the heartbeat interval; the case shortens only the retry interval, so a `held` report
    inside twenty seconds can only be the prompt one. The case of the rate holds that both are
    the same number.
    """
    monkeypatch.setattr(_coordinator, "PRESENCE_INTERVAL", 60)

    async def run():
        server = OpenStream(failures=1)
        driver = FakeQueue()
        async with console(tmp_path / "notices", server, driver) as (built, session):
            await held_slot(built, session, driver)
            session.presence_ready.set()
            built.delivery.capability_retry_interval = INTERVAL
            watcher = asyncio.create_task(built._watch(BINDING, session))
            presence = asyncio.create_task(built._publish_presence(BINDING, session))
            try:
                assert await server.next(1) == NO_DRIVER, "an unconfirmed read already turned the report on"
                await confirmed_report(server, timeout=20)
                assert server.capability_reads >= 2, "the failed read was never asked again"
            finally:
                presence.cancel()
                watcher.cancel()
                await asyncio.gather(presence, watcher, return_exceptions=True)

    asyncio.run(run())


def test_an_unreadable_first_answer_is_asked_again_and_reports_held_at_once(tmp_path, monkeypatch):
    """The same case with an answer that is not an error and not a capabilities object: "Only a
    clear answer settles support for that connection", so the Client asks again on the same
    connection and then sends the confirmed report at once. The stream is open, as in the case
    before."""
    monkeypatch.setattr(_coordinator, "PRESENCE_INTERVAL", 60)

    async def run():
        server = OpenStream(answers=[["reachability_held"]])
        driver = FakeQueue()
        async with console(tmp_path / "notices", server, driver) as (built, session):
            await held_slot(built, session, driver)
            session.presence_ready.set()
            built.delivery.capability_retry_interval = INTERVAL
            watcher = asyncio.create_task(built._watch(BINDING, session))
            presence = asyncio.create_task(built._publish_presence(BINDING, session))
            try:
                assert await server.next(1) == NO_DRIVER, "an unreadable answer already turned the report on"
                await confirmed_report(server, timeout=20)
                assert server.capability_reads >= 2, "the unreadable answer was never asked again"
            finally:
                presence.cancel()
                watcher.cancel()
                await asyncio.gather(presence, watcher, return_exceptions=True)

    asyncio.run(run())


def test_a_clear_no_is_not_asked_again_in_the_same_connection(tmp_path, monkeypatch):
    """"Only a clear answer settles support for that connection" and "In either case the Client
    waits until reconnect to ask again": a Server that clearly says no is asked once, and its
    held report stays `no_driver`."""
    monkeypatch.setattr(_coordinator, "PRESENCE_INTERVAL", 0.05)

    async def run():
        server = ScriptedCapabilities(held_capability=False)
        driver = FakeQueue()
        async with console(tmp_path / "notices", server, driver) as (built, session):
            await held_slot(built, session, driver)
            session.presence_ready.set()
            worker = asyncio.create_task(built._publish_presence(BINDING, session))
            try:
                for count in range(1, 9):
                    assert await server.next(count) == NO_DRIVER
                assert server.capability_reads == 1, "a clear no was asked again"
            finally:
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)

    asyncio.run(run())


def test_a_read_that_keeps_failing_is_retried_at_a_bounded_rate_and_recovers(tmp_path, monkeypatch):
    """"If the read fails, both extensions stay off and the Client retries on the same connection
    at most once per heartbeat interval (15 seconds) for both extensions together, while ordinary
    delivery and heartbeats continue."

    The heartbeat interval is a hundredth of a second here, so the questions must stay at or
    below the heartbeats. After many failures the Server answers yes: the same connection then
    reports `held`, which a Client that gives up after some tries would not do.
    """
    monkeypatch.setattr(_coordinator, "PRESENCE_INTERVAL", 0.01)

    async def run():
        server = ScriptedCapabilities(failures=20)
        driver = FakeQueue()
        async with console(tmp_path / "notices", server, driver) as (built, session):
            await held_slot(built, session, driver)
            session.presence_ready.set()
            worker = asyncio.create_task(built._publish_presence(BINDING, session))
            try:
                count = 0
                while server.failures and count < 1000:
                    count += 1
                    assert await server.next(count) == NO_DRIVER
                assert not server.failures, "the Client did not ask again until the Server answered"
                while server.heartbeats[-1] != HELD and count < 1200:
                    count += 1
                    await server.next(count)
                assert server.heartbeats[-1] == HELD, "the same connection did not report held after the clear answer"
                assert server.capability_reads > 1, "the failed read was never asked again"
                assert server.capability_reads <= len(server.heartbeats), (
                    f"{server.capability_reads} questions for {len(server.heartbeats)} heartbeats"
                )
            finally:
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)

    asyncio.run(run())


def test_an_answer_that_arrives_after_the_binding_changed_has_no_effect(tmp_path, monkeypatch):
    """"The Client ignores answers from a previous connection or binding."

    The binding changes while the first read is on its way: a new revision of the same member
    token. The answer of the previous binding advertises held reporting; any later read of the
    new binding says no, so a `held` report could only come from the late answer.
    """
    monkeypatch.setattr(_coordinator, "PRESENCE_INTERVAL", 60)

    async def run():
        server = ScriptedCapabilities(hold=True)
        driver = FakeQueue()
        async with console(tmp_path / "notices", server, driver) as (built, session):
            await held_slot(built, session, driver)
            session.presence_ready.set()
            worker = asyncio.create_task(built._publish_presence(BINDING, session))
            try:
                await asyncio.wait_for(server.entered.wait(), 2)
                session.revision += 1
                session.binding = replace(session.binding, binding_key="next-binding")
                server.held_capability = False
                server.release.set()
                assert await server.next(1) == NO_DRIVER, "an answer of the previous binding turned the report on"
            finally:
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)

    asyncio.run(run())


def test_a_failed_read_is_not_kept_as_no_by_the_delivery_worker(tmp_path):
    """"A delivery worker without a stream may retry a failed read on subsequent work, also at
    most once per heartbeat interval." Until a clear answer it adds no `wake_settlement` to the
    inbox read; two calls inside one interval share the question.

    The interval is the product's own; the clock of the delivery manager is moved forward
    instead of sleeping.
    """

    async def run():
        server = ScriptedCapabilities(failures=1)
        driver = FakeQueue()
        async with console(tmp_path / "notices", server, driver) as (built, session):
            now = [1000.0]
            built.delivery._monotonic = lambda: now[0]
            interval = built.delivery.capability_retry_interval
            assert interval >= 1, "the case needs the interval of the product"
            target = built.delivery._target(session)
            profile = {"wake_settlement": True, "binding_epoch": target.binding_epoch}
            await built.delivery._ensure_settlement(session, target, profile)
            assert built.delivery.inbox_options(session) == {}, "a failed read was kept as no"
            await built.delivery._ensure_settlement(session, target, profile)
            assert built.delivery.inbox_options(session) == {}, "two calls inside one interval asked twice"
            assert server.capability_reads == 1
            now[0] += interval
            await built.delivery._ensure_settlement(session, target, profile)
            assert built.delivery.inbox_options(session) == {"wake_settlement": "true"}
            assert server.capability_reads == 2

    asyncio.run(run())
