"""A failed read of the Server's abilities is no answer (issue #1102, F4 and F8).

docs/modules/mcp-client-v1.md, "reads support once per Server connection": only a clear answer
from the Server settles whether `reachability_held` and `wake_settlement` are advertised. After a
failed read the Client asks again during the same connection, with a limit on how often; until
then both extensions stay off. An older Server that clearly says no, or that does not know the
address, is a clear answer and is not asked again in that connection.

The cases run on the rig of test_ended_turn_slots: a real coordinator and delivery manager
against a fake Server whose capability reads are scripted.
"""

from __future__ import annotations

import asyncio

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
    """A Server whose capability reads fail ``failures`` times before they answer clearly."""

    def __init__(self, *, held_capability=True, failures=0):
        super().__init__(held_capability=held_capability)
        self.failures = failures

    async def request(self, method, path, token, *, query=None, body=None, **kwargs):
        if path == CAPABILITIES_PATH and self.failures:
            self.failures -= 1
            self.capability_reads += 1
            raise ClientError("unavailable", "Connection lost")
        return await super().request(method, path, token, query=query, body=body, **kwargs)


def test_a_read_that_fails_for_a_moment_is_asked_again_in_the_same_connection(tmp_path, monkeypatch):
    """F4: the first read fails, the connection stays open, and the next clear answer of the
    same connection turns the held report on. Until then the report is `no_driver`, as today."""
    monkeypatch.setattr(_coordinator, "PRESENCE_INTERVAL", 0.05)

    async def run():
        server = ScriptedCapabilities(failures=1)
        driver = FakeQueue()
        async with console(tmp_path / "notices", server, driver) as (built, session):
            await held_slot(built, session, driver)
            session.presence_ready.set()
            worker = asyncio.create_task(built._publish_presence(BINDING, session))
            try:
                assert await server.next(1) == NO_DRIVER, "an unconfirmed read already turned the report on"
                seen = 1
                while seen < 200 and server.heartbeats[-1] != HELD:
                    seen += 1
                    await server.next(seen)
                assert server.heartbeats[-1] == HELD, f"no heartbeat of this connection carried held: {server.heartbeats[:5]}"
                assert server.capability_reads >= 2, "the failed read was never asked again"
            finally:
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)

    asyncio.run(run())


def test_a_clear_no_is_not_asked_again_in_the_same_connection(tmp_path, monkeypatch):
    """F4: a Server that clearly says no is asked once per connection, and its held report stays
    `no_driver`."""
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


def test_a_read_that_keeps_failing_is_asked_a_limited_number_of_times(tmp_path, monkeypatch):
    """F4: a read that keeps failing is asked again, a limited number of times; the heartbeats
    go on with `no_driver`."""
    monkeypatch.setattr(_coordinator, "PRESENCE_INTERVAL", 0.01)

    async def run():
        server = ScriptedCapabilities(failures=10**6)
        driver = FakeQueue()
        async with console(tmp_path / "notices", server, driver) as (built, session):
            await held_slot(built, session, driver)
            session.presence_ready.set()
            worker = asyncio.create_task(built._publish_presence(BINDING, session))
            try:
                for count in range(1, 21):
                    assert await server.next(count) == NO_DRIVER
                asked = server.capability_reads
                assert asked > 1, "the failed read was never asked again"
                for count in range(21, 421):
                    await server.next(count)
                assert server.capability_reads == asked, "the Client kept asking without a limit"
            finally:
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)

    asyncio.run(run())


def test_a_failed_read_is_not_kept_as_no_by_the_delivery_worker(tmp_path):
    """F8: the delivery worker without a stream asks again after a failed read; until a clear
    answer it adds no `wake_settlement` to the inbox read."""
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
