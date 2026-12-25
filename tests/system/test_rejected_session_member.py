"""Rejecting a session also releases its member binding on the Server (#657).

Everything runs through published entry points: the Server and Client processes,
the owner CLI and the MCP tools. The Server's own answers decide each assertion.
"""

import asyncio
import json
from contextlib import closing
from uuid import uuid4

from tests.scenarios._binding_handoff import Installation
from tests.scenarios._scenario_browser import account_cli
from tests.scenarios._stack import Api, Server, allow, new_secret, wait_for


def stack(ws, name):
    return account_stack(ws, name)[:2]


def account_stack(ws, name):
    server = Server(ws, {})
    password = new_secret()
    account_cli(server, "create", name, password=password)
    server.start()
    with closing(Api(server.url, trust_env=False)) as api:
        token = api.call(
            "POST", "/v1/auth/login", json={"username": name, "password": password}
        )["access_token"]
    return server, Installation(ws, "codex-one", server, token, codex_mode="fallback"), token


async def server_view(witness, member_id):
    """What the Server says about the member's binding, read by another session."""
    members = (await witness("binding_status"))["account_members"]
    return next(member for member in members if member["member_id"] == member_id)


async def session_row(client, thread):
    rows = json.loads(await client.owner("sessions"))["sessions"]
    return next(row for row in rows if row["session_key"] == thread)


async def released(client, thread):
    """Wait until the Client no longer owes the Server this session's release."""
    async with asyncio.timeout(allow(30)):
        while "server_release" in await session_row(client, thread):
            await asyncio.sleep(0.05)


async def enter_room(call, room, *, join):
    if join:
        await call("join_room", room_id=room)
    board = await call("get_board", room_id=room)
    await call("ack_board", room_id=room, version=board["version"])


def test_rejecting_a_session_releases_its_member_and_survives_restarts(ws):
    server, client = stack(ws, "owner657")
    target, witness_thread, successor = str(uuid4()), str(uuid4()), str(uuid4())
    seen = {}

    async def reject_and_inspect():
        async with (
            client.session(thread=target) as rejected,
            client.session(thread=witness_thread) as witness,
            client.session(thread=successor) as next_session,
        ):
            member_id = (
                await rejected("register", name="Rejected role", description="Is rejected.")
            )["member_id"]
            await witness("register", name="Witness", description="Asks the Server.")
            room = (await witness("create_room", name="Room 657"))["room_id"]
            await enter_room(witness, room, join=False)
            await enter_room(rejected, room, join=True)
            await rejected(
                "send_message", room_id=room, client_message_id="before", text="before"
            )
            before = await server_view(witness, member_id)
            assert before["bound"] and before["wake_connected"]
            assert before["bound_session_key"] == target

            decision = json.loads(
                await client.owner("sessions", "reject", client.name, target)
            )

            # The Client refuses the rejected session, as it always did.
            for operation, params in (
                ("list_rooms", {}),
                ("read_messages", {"room_id": room}),
                ("send_message", {"room_id": room, "client_message_id": "after", "text": "after"}),
                ("binding_status", {}),
                ("register", {"name": "Again", "description": "Tries again."}),
            ):
                await rejected(operation, error="unauthorized", **params)

            # The worker makes the release; the Server then no longer counts the
            # session as the member's holder.
            await released(client, target)
            after = await server_view(witness, member_id)
            assert not after["bound"] and not after["wake_connected"]
            assert after["bound_session_key"] is None
            assert after["binding_epoch"] == before["binding_epoch"] + 1
            # The owner's answer came before the Server was asked.
            assert decision == {"state": "rejected", "server_release": "pending"}
            # The member itself stays in its rooms, as the release contract says.
            roster = (await witness("list_room_members", room_id=room))["members"]
            assert member_id in {member["member_id"] for member in roster}
            texts = [m["text"] for m in (await witness("read_messages", room_id=room))["messages"]]
            assert texts == ["before"]
            # Only an unbound member accepts a new session without force.
            await next_session("connect_binding", member_id=member_id)
            taken = await server_view(witness, member_id)
            assert taken["bound"] and taken["bound_session_key"] == successor
            await next_session("release_binding")
            seen.update(member_id=member_id, room=room, epoch=taken["binding_epoch"] + 1)

    async def after_restart():
        async with (
            client.session(thread=target) as rejected,
            client.session(thread=witness_thread) as witness,
        ):
            await rejected("list_rooms", error="unauthorized")
            view = await server_view(witness, seen["member_id"])
            assert not view["bound"] and not view["wake_connected"]
            assert view["binding_epoch"] == seen["epoch"]
            row = await session_row(client, target)
            assert row["state"] == "rejected" and "server_release" not in row

            # Approving again restores the local approval only: the member was released.
            assert json.loads(
                await client.owner("sessions", "approve", client.name, target)
            ) == {"state": "approved"}
            assert (await session_row(client, target))["state"] == "unbound"
            await rejected("list_rooms", error="binding_unbound")
            assert (await rejected("binding_status"))["bound_member"] is None
            view = await server_view(witness, seen["member_id"])
            assert not view["bound"] and view["binding_epoch"] == seen["epoch"]

    client.start()
    asyncio.run(asyncio.wait_for(reject_and_inspect(), allow(90)))
    client.power_off()
    server.restart()
    client.start()
    asyncio.run(asyncio.wait_for(after_restart(), allow(90)))


def test_a_release_the_server_could_not_take_is_owed_until_it_is_made(ws):
    server, client = stack(ws, "owed657")
    target, witness_thread = str(uuid4()), str(uuid4())
    seen = {}

    async def enroll():
        async with client.session(thread=target) as rejected:
            seen["member_id"] = (
                await rejected("register", name="Rejected role", description="Is rejected.")
            )["member_id"]

    async def reject_offline():
        seen["decision"] = json.loads(
            await client.owner("sessions", "reject", client.name, target)
        )
        seen["row"] = await session_row(client, target)
        async with client.session(thread=target) as rejected:
            # The local rejection does not wait for the Server.
            await rejected("list_rooms", error="unauthorized")

    async def owed():
        return (await session_row(client, target)).get("server_release")

    async def inspect():
        async with client.session(thread=witness_thread) as witness:
            await witness("register", name="Witness", description="Asks the Server.")
            view = await server_view(witness, seen["member_id"])
            assert not view["bound"] and not view["wake_connected"]

    client.start()
    asyncio.run(asyncio.wait_for(enroll(), allow(60)))
    server.stop()
    asyncio.run(asyncio.wait_for(reject_offline(), allow(60)))
    # The owed release is durable: a new Client process makes it once the Server answers.
    client.power_off()
    client.start()
    still_owed = asyncio.run(owed())
    server.start()
    wait_for(lambda: asyncio.run(owed()) is None, timeout=40, what="the owed release")
    asyncio.run(asyncio.wait_for(inspect(), allow(60)))
    # While the Server could not be asked, the Client said the release was owed.
    assert seen["decision"] == {"state": "rejected", "server_release": "pending"}
    assert seen["row"]["server_release"] == still_owed == "pending"


def test_rejecting_while_the_session_is_sending_leaves_no_bound_member(ws):
    _, client = stack(ws, "race657")
    witness_thread = str(uuid4())
    threads = [str(uuid4()) for _ in range(4)]

    async def exercise():
        async with client.session(thread=witness_thread) as witness:
            await witness("register", name="Witness", description="Asks the Server.")
            room = (await witness("create_room", name="Race 657"))["room_id"]
            await enter_room(witness, room, join=False)
            for index, thread in enumerate(threads):
                async with client.session(thread=thread) as rejected:
                    member_id = (
                        await rejected(
                            "register", name=f"Racer {index}", description="Is rejected."
                        )
                    )["member_id"]
                    await enter_room(rejected, room, join=True)

                    async def attempt(number, call=rejected, tag=index):
                        try:
                            await call(
                                "send_message",
                                room_id=room,
                                client_message_id=f"race-{tag}-{number}",
                                text=f"race-{tag}-{number}",
                            )
                        except AssertionError as refused:
                            return str(refused)
                        return None

                    sends = [asyncio.create_task(attempt(number)) for number in range(6)]
                    # Let a different number of sends start before each rejection.
                    await asyncio.sleep(0.004 * index)
                    decision = json.loads(
                        await client.owner("sessions", "reject", client.name, thread)
                    )
                    outcomes = await asyncio.gather(*sends)
                    await released(client, thread)
                    view = await server_view(witness, member_id)
                    assert not view["bound"] and not view["wake_connected"]
                    assert decision == {"state": "rejected", "server_release": "pending"}
                    posted = {
                        message["text"]
                        for message in (
                            await witness("read_messages", room_id=room, limit=100)
                        )["messages"]
                    }
                    for number, refusal in enumerate(outcomes):
                        text = f"race-{index}-{number}"
                        if refusal is None or "command_result_unavailable: " in refusal:
                            # A send the Server took before the rejection stands, whether
                            # the session saw its result or the Client hid it.
                            assert text in posted
                        else:
                            assert any(
                                code in refusal
                                for code in (
                                    "unauthorized: The owner declined this session",
                                    "not_found: Local session is unavailable",
                                    "binding_unbound: ",
                                )
                            ), refusal
                    # Nothing is accepted for the member once the rejection has answered.
                    await rejected(
                        "send_message", room_id=room, client_message_id=f"late-{index}",
                        text=f"late-{index}", error="unauthorized",
                    )
                    later = {
                        message["text"]
                        for message in (
                            await witness("read_messages", room_id=room, limit=100)
                        )["messages"]
                    }
                    assert later == posted

    client.start()
    asyncio.run(asyncio.wait_for(exercise(), allow(120)))


def test_a_release_that_lands_after_an_approval_is_learned_from_the_server(ws):
    server, client, account = account_stack(ws, "late657")
    target, witness_thread = str(uuid4()), str(uuid4())
    seen = {}

    def release(epoch, **expect):
        """The worker's own request: the owner route, at the epoch it read, no override."""
        with closing(Api(server.url, trust_env=False)) as api:
            return api.call(
                "POST", f"/v1/account/members/{seen['member_id']}/release", account,
                json={"binding_epoch": epoch, "owner_override": False}, **expect,
            )

    async def enroll():
        async with (
            client.session(thread=target) as session,
            client.session(thread=witness_thread) as witness,
        ):
            seen["member_id"] = (
                await session("register", name="Approved again", description="Is restored.")
            )["member_id"]
            await witness("register", name="Witness", description="Asks the Server.")
            seen["epoch"] = (await server_view(witness, seen["member_id"]))["binding_epoch"]

    async def reject_then_approve():
        seen["rejected"] = json.loads(
            await client.owner("sessions", "reject", client.name, target)
        )
        seen["approved"] = json.loads(
            await client.owner("sessions", "approve", client.name, target)
        )
        seen["row"] = await session_row(client, target)

    async def inspect():
        async with (
            client.session(thread=target) as session,
            client.session(thread=witness_thread) as witness,
        ):
            view = await server_view(witness, seen["member_id"])
            assert not view["bound"] and view["binding_epoch"] == seen["epoch"] + 1
            # The approved session's next call learns of the release from the Server.
            await session("list_rooms", error="binding_unbound")
            row = await session_row(client, target)
            assert row["state"] == "unbound" and "server_release" not in row
            assert (await session("binding_status"))["bound_member"] is None
            # It reconnects, and the same late request can no longer touch its binding.
            await session("connect_binding", member_id=seen["member_id"])
            assert release(seen["epoch"], error="binding_changed") == 409
            view = await server_view(witness, seen["member_id"])
            assert view["bound"] and view["bound_session_key"] == target
            assert view["binding_epoch"] == seen["epoch"] + 2
            await session("list_rooms")
            assert (await session_row(client, target))["state"] == "approved"

    client.start()
    asyncio.run(asyncio.wait_for(enroll(), allow(60)))
    server.stop()
    # Both decisions are answered from local state while the Server answers nothing.
    asyncio.run(asyncio.wait_for(reject_then_approve(), allow(60)))
    assert seen["rejected"] == {"state": "rejected", "server_release": "pending"}
    assert seen["approved"] == {"state": "approved"}
    assert seen["row"]["state"] == "approved" and "server_release" not in seen["row"]
    server.start()
    # A release request sent before the approval reaches the Server only now.
    assert release(seen["epoch"])["released"] is True
    asyncio.run(asyncio.wait_for(inspect(), allow(90)))
