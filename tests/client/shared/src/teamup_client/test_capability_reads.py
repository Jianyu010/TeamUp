"""A failed read of the Server's abilities is no answer (issue #1102, F4 and F8).

docs/modules/mcp-client-v1.md, "Settlement and heartbeat fields (#1026)", as of
1042dbdda458763ba946ecbf311c58429ef4eec8: "Only a clear answer settles support for that
connection. A valid response enables only the extensions explicitly advertised as true. An older
Server that does not know the endpoint (`not_found`) supports neither. In either case the Client
waits until reconnect to ask again. If the read fails, both extensions stay off and the Client
retries on the same connection at a bounded rate, without holding up ordinary delivery or
heartbeats. A delivery worker without a stream may retry a failed read on subsequent work at the
same bounded rate. The Client ignores answers from a previous connection or binding. When a retry
confirms held reporting, the Client promptly sends the current report without waiting for the next
periodic heartbeat."

The cases run on the rig of test_ended_turn_slots: a real coordinator and delivery manager
against a fake Server whose capability reads are scripted.
"""

from __future__ import annotations

import asyncio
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


class ScriptedCapabilities(PresenceServer):
    """A Server whose capability reads are scripted.

    ``failures`` reads raise before any answer. With ``hold`` every read waits for ``release``,
    and the answer is the one the Server would give when the read started.
    """

    def __init__(self, *, held_capability=True, failures=0, hold=False):
        super().__init__(held_capability=held_capability)
        self.failures = failures
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        if not hold:
            self.release.set()

    async def request(self, method, path, token, *, query=None, body=None, **kwargs):
        if path == CAPABILITIES_PATH:
            answer = dict(self.capabilities)
            self.capability_reads += 1
            self.entered.set()
            await self.release.wait()
            if self.failures:
                self.failures -= 1
                raise ClientError("unavailable", "Connection lost")
            return answer
        return await super().request(method, path, token, query=query, body=body, **kwargs)


def test_a_read_that_fails_for_a_moment_is_asked_again_and_reports_held_at_once(tmp_path, monkeypatch):
    """"If the read fails, both extensions stay off and the Client retries on the same connection"
    and "When a retry confirms held reporting, the Client promptly sends the current report
    without waiting for the next periodic heartbeat."

    The periodic heartbeat is a minute away here, so a second heartbeat inside twenty seconds
    is the prompt report and not the next renewal.
    """
    monkeypatch.setattr(_coordinator, "PRESENCE_INTERVAL", 60)

    async def run():
        server = ScriptedCapabilities(failures=1)
        driver = FakeQueue()
        async with console(tmp_path / "notices", server, driver) as (built, session):
            await held_slot(built, session, driver)
            session.presence_ready.set()
            worker = asyncio.create_task(built._publish_presence(BINDING, session))
            try:
                assert await server.next(1) == NO_DRIVER, "an unconfirmed read already turned the report on"
                second = await server.next(2, timeout=20)
                assert second == HELD, "the confirmed report waited for the next periodic heartbeat"
                assert server.capability_reads >= 2, "the failed read was never asked again"
            finally:
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)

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


def test_a_read_that_keeps_failing_is_retried_at_a_bounded_rate(tmp_path, monkeypatch):
    """"If the read fails, both extensions stay off and the Client retries on the same connection
    at a bounded rate, without holding up ordinary delivery or heartbeats."

    The contract names no number for the rate. This holds the questions to no more than one per
    heartbeat, which separates a retry from a loop that asks as fast as it can, and checks that
    the heartbeats of the connection go on.
    """
    monkeypatch.setattr(_coordinator, "PRESENCE_INTERVAL", 0.01)

    async def run():
        server = ScriptedCapabilities(failures=10**6)
        driver = FakeQueue()
        async with console(tmp_path / "notices", server, driver) as (built, session):
            await held_slot(built, session, driver)
            session.presence_ready.set()
            worker = asyncio.create_task(built._publish_presence(BINDING, session))
            try:
                for count in range(1, 401):
                    assert await server.next(count) == NO_DRIVER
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
    """"A delivery worker without a stream may retry a failed read on subsequent work at the same
    bounded rate." Until a clear answer it adds no `wake_settlement` to the inbox read."""
    async def run():
        server = ScriptedCapabilities(failures=1)
        driver = FakeQueue()
        async with console(tmp_path / "notices", server, driver) as (built, session):
            target = built.delivery._target(session)
            profile = {"wake_settlement": True, "binding_epoch": target.binding_epoch}
            await built.delivery._ensure_settlement(session, target, profile)
            assert built.delivery.inbox_options(session) == {}, "a failed read was kept as no"
            await built.delivery._ensure_settlement(session, target, profile)
            assert built.delivery.inbox_options(session) == {"wake_settlement": "true"}
            assert server.capability_reads == 2

    asyncio.run(run())
