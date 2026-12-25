"""Removing an installation from the Client configuration releases its members (#778).

Everything runs through published entry points: the Server and Client processes,
the owner CLI, the MCP tools and the Client's configuration file. The Server's
own answers decide each assertion.
"""

import asyncio
import json
from contextlib import contextmanager
from uuid import uuid4

from tests.scenarios._stack import allow, new_secret, wait_for
from tests.system.test_rejected_session_member import account_stack, server_view

REMOVED = "codex-removed"


def configure(client, installs):
    """Write the installations of the stopped Client's configuration."""
    config = json.loads(client.config_path.read_text())
    config["installs"] = installs
    client.config_path.write_text(json.dumps(config))


@contextmanager
def launched_as(client, key):
    """Sessions opened inside use this installation secret."""
    kept, client.install_key = client.install_key, key
    try:
        yield
    finally:
        client.install_key = kept


async def rows(client):
    return json.loads(await client.owner("sessions"))["sessions"]


def test_removing_an_installation_releases_its_sessions_members_across_restarts(ws):
    server, client, _ = account_stack(ws, "owner778")
    target, witness_thread = str(uuid4()), str(uuid4())
    kept = json.loads(client.config_path.read_text())["installs"]
    removed = {"harness_instance_id": REMOVED, "binding_key": new_secret(), "auto_approve": True}
    seen = {}

    async def enroll():
        async with client.session(thread=witness_thread) as witness:
            await witness("register", name="Witness", description="Asks the Server.")
            with launched_as(client, removed["binding_key"]):
                async with client.session(thread=target) as session:
                    seen["member_id"] = (
                        await session("register", name="Removed role", description="Is removed.")
                    )["member_id"]
            view = await server_view(witness, seen["member_id"])
            assert view["bound"] and view["wake_connected"]
            assert view["bound_session_key"] == target
            seen["epoch"] = view["binding_epoch"]
        assert {(row["harness_instance_id"], row["state"]) for row in await rows(client)} == {
            (client.name, "approved"), (REMOVED, "approved"),
        }

    async def bound_on_the_server():
        async with client.session(thread=witness_thread) as witness:
            return (await server_view(witness, seen["member_id"]))["bound"]

    async def removed_installation():
        # Its secret is no longer accepted and its session is not listed.
        with launched_as(client, removed["binding_key"]):
            async with client.session(thread=target) as session:
                await session("list_rooms", error="unauthorized")
        assert {row["harness_instance_id"] for row in await rows(client)} == {client.name}

    async def inspect():
        async with client.session(thread=witness_thread) as witness:
            view = await server_view(witness, seen["member_id"])
            assert not view["bound"] and not view["wake_connected"]
            assert view["bound_session_key"] is None
            assert view["binding_epoch"] == seen["epoch"] + 1

    async def configured_again():
        row = next(row for row in await rows(client) if row["harness_instance_id"] == REMOVED)
        assert row["session_key"] == target and row["state"] == "rejected"
        assert "server_release" not in row
        with launched_as(client, removed["binding_key"]):
            async with client.session(thread=target) as session:
                await session("list_rooms", error="unauthorized")
                assert json.loads(
                    await client.owner("sessions", "approve", REMOVED, target)
                ) == {"state": "approved"}
                # The member was released: the session reconnects to it without force.
                await session("list_rooms", error="binding_unbound")
                await session("connect_binding", member_id=seen["member_id"])
                await session("list_rooms")
        async with client.session(thread=witness_thread) as witness:
            view = await server_view(witness, seen["member_id"])
            assert view["bound"] and view["bound_session_key"] == target
            assert view["binding_epoch"] == seen["epoch"] + 2

    configure(client, [*kept, removed])
    client.start()
    asyncio.run(asyncio.wait_for(enroll(), allow(90)))
    client.power_off()

    # The installation is removed while the Server cannot be asked: the release
    # is owed, and a later Client process makes it once the Server answers.
    configure(client, kept)
    server.stop()
    client.start()
    asyncio.run(asyncio.wait_for(removed_installation(), allow(60)))
    # The Client says so on its standard error, once and without the session.
    assert f"Installation '{REMOVED}' is not in the Client configuration, so 1 approved" in (
        client.proc.text()
    )
    assert target not in client.proc.text()
    client.power_off()
    server.start()
    client.start()
    assert "lost approval" not in client.proc.text()
    wait_for(
        lambda: not asyncio.run(bound_on_the_server()),
        timeout=40,
        what="the removed installation's release",
    )
    asyncio.run(asyncio.wait_for(inspect(), allow(60)))
    client.power_off()

    configure(client, [*kept, removed])
    client.start()
    asyncio.run(asyncio.wait_for(configured_again(), allow(90)))
