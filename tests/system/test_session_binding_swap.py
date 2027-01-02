"""An owner moves a live room member between two independent Clients."""

import asyncio
import sys
from contextlib import closing
from uuid import uuid4

from tests._same_account import answered_no
from tests.scenarios._binding_handoff import Installation
from tests.scenarios._scenario_browser import account_cli
from tests.scenarios._stack import Api, Server, allow, new_secret
from tests.scenarios._wake import assert_wake_session, wake_harnesses


def test_voluntary_session_handoff_and_owner_override(ws):
    server = Server(ws, {})
    password = new_secret()
    account_cli(server, "create", "handoff", password=password)
    server.start()
    with closing(Api(server.url, trust_env=False)) as api:
        login = {"username": "handoff", "password": password}
        codex, successor = [
            Installation(
                ws,
                name,
                server,
                api.call("POST", "/v1/auth/login", json=login)["access_token"],
                codex_mode="fallback" if name == "codex-one" else None,
            )
            for name in (
                "codex-one",
                "dsh-two" if sys.platform == "win32" else "claude-two",
            )
        ]
    thread = str(uuid4())

    async def run():
        async with wake_harnesses(successor) as (harness,):
            codex.start()
            successor.start()
            await asyncio.wait_for(exercise(harness), allow(60))

    async def exercise(harness):
        async with (
            codex.session(thread=thread) as first,
            successor.session(claude=harness) as second,
        ):
            lead = await first(
                "register", name="Release lead", description="Coordinates releases."
            )
            mid = lead["member_id"]
            room = (await first("create_room", name="Release handoff"))["room_id"]
            await first("get_board", room_id=room)
            await first("ack_board", room_id=room, version=1)
            initial = await second("binding_status")
            assert_wake_session(initial, harness)
            assert initial["bound_member"] is None
            assert mid in {member["member_id"] for member in initial["account_members"]}

            await second("connect_binding", member_id=mid, error="binding_in_use")
            assert (await first("release_wake"))["wake_connected"] is False
            assert (await first("connect_wake"))["wake_connected"] is True
            message = await first(
                "send_message",
                room_id=room,
                client_message_id="before-handoff",
                text="Retain this release check.",
            )
            release = await first("release_binding")
            assert release["released"] and release["member_id"] == mid
            await codex.hook(thread, "UserPromptSubmit")
            assert (await first("binding_status"))["bound_member"] is None
            await first("list_rooms", error="binding_unbound")

            bound = await second("connect_binding", member_id=mid, connect_wake=False)
            assert (
                bound["member_id"] == mid
                and bound["binding_epoch"] > release["binding_epoch"]
            )
            assert (
                bound["cooldown_remaining_seconds"] == 0 and not bound["wake_connected"]
            )
            assert (await second("read_messages", room_id=room))["messages"] == answered_no(
                message
            )
            assert (await second("connect_wake"))["wake_connected"] is True

            forced = await first("connect_binding", member_id=mid, force=True)
            assert (
                forced["displaced"] and 0 < forced["cooldown_remaining_seconds"] <= 60
            )
            await first("release_binding", error="binding_cooldown")
            await second("list_rooms", error="binding_displaced")
            await codex.owner(
                "sessions", "release", codex.name, thread, "--force-cooldown"
            )
            await successor.owner(
                "sessions", "bind", successor.name, harness.session_id, mid, "--no-wake"
            )
            state = await second("binding_status")
            assert (
                state["bound_member"]["member_id"] == mid
                and not state["wake_connected"]
            )
            new = await first(
                "register", name="New role", description="Takes separate work."
            )
            assert (
                new["member_id"] != mid and (await first("list_rooms"))["rooms"] == []
            )

    asyncio.run(run())
