"""Actor-scoped native replay with authenticated receipts."""

import pytest

from tests.scenarios._room_sync import COMMANDS, command_for, membership_id, sync_page
from tests.scenarios._stack import tool

from .replay_release_helpers import exercise


async def replay(app):
    async with app.client.agent() as agent:
        await app.prepare(agent)
        lead, room = app.lead, app.room
        request = {"room_id": room, "client_message_id": "stable", "text": "original"}
        sent = await tool(agent, "send_message", **request)
        # Lose the live stream. The real relay withholds SSE, so the next
        # authorized sync must recover the entire gap after a client restart.
        for text in ("one", "two", "three"):
            app.api.send(app.peer, room, text, cid=text)
    app.restart_client()
    async with app.client.agent() as resumed:
        assert (await tool(resumed, "binding_status"))["bound_member"][
            "member_id"
        ] == lead.member_id
        assert await tool(resumed, "send_message", **request) == sent
        history = await tool(resumed, "read_messages", room_id=room)
        assert [m["text"] for m in history["messages"]] == [
            "original",
            "one",
            "two",
            "three",
        ]
        assert app.api.history(lead, room) == history["messages"]
        assert app.relay.calls(COMMANDS, "POST")


async def spoof(app):
    async with app.client.agent() as agent:
        await app.prepare(agent)
        api, lead, room = app.api, app.lead, app.room
        membership = membership_id(api, lead, room)
        cmd = command_for(
            api,
            lead,
            room,
            "send_message",
            membership_id=membership,
            expected_board_version=1,
            client_message_id="a",
            text="real",
        )
        assert (
            api.call(
                "POST",
                COMMANDS,
                app.peer.token,
                error="member_identity_changed",
                json=cmd,
            )
            == 409
        )
        receipt = api.call("POST", COMMANDS, lead.token, json=cmd)
        assert api.call("POST", COMMANDS, lead.token, json=cmd) == receipt
        cmd["parameters"]["text"] = "forged"
        assert api.call("POST", COMMANDS, lead.token, error="conflict", json=cmd) == 409
        old = sync_page(api, lead, room, membership)
        api.send(app.peer, room, "second")
        delta = sync_page(api, lead, room, membership, old["next_cursor"])
        assert delta["changes"]
        assert sync_page(api, lead, room, membership, old["next_cursor"]) == delta
        assert [m["text"] for m in api.history(lead, room)] == ["real", "second"]
        await tool(
            agent,
            "send_message",
            error="invalid_request",
            room_id=room,
            client_message_id="forged",
            text="x",
            sender_member_id=app.peer.member_id,
        )

    commands = app.relay.calls(COMMANDS, "POST")
    with app.relay.report_member_as(lead.member_id, app.peer.member_id):
        app.restart_client(accept=("member_identity_changed",))
        async with app.client.agent() as resumed:
            await tool(
                resumed,
                "send_message",
                error="member_identity_changed",
                room_id=room,
                client_message_id="wrong",
                text="must not dispatch",
            )
    assert any(
        x.overridden_member_id == app.peer.member_id
        for x in app.relay.calls("/v1/members/me")
    )
    assert app.relay.calls(COMMANDS, "POST") == commands
    assert len(api.history(lead, room)) == 2


@pytest.mark.parametrize("case", ["identity_and_replay"])
@pytest.mark.parametrize("provider", ["native"])
def test_v1(provider, case):
    exercise(replay)


@pytest.mark.parametrize("case", ["identity_and_replay"])
@pytest.mark.parametrize("provider", ["native"])
def test_negative(provider, case):
    exercise(spoof)
