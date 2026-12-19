"""Actor-scoped native replay and provider-authenticated projection receipts."""

import pytest

from tests.scenarios._room_sync import COMMANDS, command_for, membership_id, sync_page
from tests.scenarios._stack import tool

from .replay_release_helpers import exercise, exercise_external, post, texts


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


async def pinned(peers, lead, peer):
    wire = peers.wire
    wire.lose_ack = True
    wire.hide_posts = True
    first = await post(peers, "first")
    assert await post(peers, "first") == first
    status = await peers.project()
    assert status["state"] == "uncertain" and status["pending"] == first["message_id"]
    assert len(wire.posts) == 1
    marker = wire.posts[0]
    wire.lose_ack = False
    await post(peers, "second")
    # Even an exact copy of the marker is insufficient from an untrusted author.
    original = await tool(peers.b, "notifications")
    wire.inject(marker, author="human")
    wire.inject('[TeamUp agent -> peer]\n{"kind":"member_joined"}', author="human")
    assert (await peers.project())["pending"] == first["message_id"]
    assert len(wire.posts) == 1
    assert await texts(peers) == ["first", "second"]
    assert await tool(peers.b, "notifications") == original
    wire.inject(marker)
    wire.inject(marker)
    assert (await peers.project())["state"] == "ready"
    assert len(wire.posts) == 2 and wire.posts[1].endswith("\nsecond")
    await peers.restart()
    for agent, member in ((peers.a, lead), (peers.b, peer)):
        assert (await tool(agent, "binding_status"))["bound_member"][
            "member_id"
        ] == member
    assert await post(peers, "first") == first
    assert await texts(peers) == ["first", "second"]
    await peers.project()
    assert len(wire.posts) == 2


async def fence(peers, lead, peer):
    await tool(
        peers.b,
        "send_message",
        error="invalid_request",
        room_id=peers.room_id,
        client_message_id="bad",
        text="bad",
        sender_member_id=lead,
    )
    await post(peers, "initial")
    assert (await peers.project())["state"] == "ready"
    marker = peers.wire.posts[0].split(" ")
    marker[2] = str(int(marker[2]) + 1)
    peers.wire.inject(" ".join(marker))
    await post(peers, "blocked")
    assert (await peers.project())["state"] == "fenced"
    await peers.restart()
    assert (await peers.project())["state"] == "fenced"
    assert len(peers.wire.posts) == 1


@pytest.mark.parametrize("case", ["identity_and_replay"])
@pytest.mark.parametrize("provider", ["native", "slack", "feishu"])
def test_v1(provider, case):
    if provider != "native":
        return exercise_external(provider, pinned)
    exercise(provider, replay)


@pytest.mark.parametrize("case", ["identity_and_replay"])
@pytest.mark.parametrize("provider", ["native", "slack", "feishu"])
def test_negative(provider, case):
    if provider != "native":
        return exercise_external(provider, fence)
    exercise(provider, spoof)
