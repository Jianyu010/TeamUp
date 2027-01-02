"""NS-35 transfers five unhandled mentions while the incumbent Client is offline."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest

from tests.scenarios._binding_handoff import Installation
from tests.scenarios._focused_rooms import FocusedApi, FocusedServer, RoomClock
from tests.scenarios._scenario_browser import account_cli
from tests.scenarios._shared_files import write_text
from tests.scenarios._stack import allow, new_secret, wait_for, wake_prompts
from tests.scenarios._wake import (
    assert_check_first,
    check_first_notices,
    receiving_harness,
)


def mention_prompts(harness):
    return wake_prompts(harness, "TeamUp mention")


@pytest.mark.parametrize(
    "mode",
    [
        pytest.param(
            "tracked",
            marks=pytest.mark.scenario(
                "NS-35",
                "Cross-machine Codex queue handoff after quota exhaustion",
            ),
        ),
        pytest.param(
            "fallback",
            marks=pytest.mark.scenario(
                "NS-35B",
                "Cross-machine handoff when Codex queue inspection is unavailable",
            ),
        ),
    ],
)
def test_five_pings_follow_the_member_after_remote_takeover(ws, mode):
    clock = RoomClock(datetime.now(UTC))
    server = FocusedServer(ws, {}, clock)
    address = SimpleNamespace(
        url=str(server.client.base_url), db=server.db, bin_dir=None, tls=None
    )
    password = new_secret()
    account_cli(address, "create", "releaseowner", password=password)

    async def run():
        async with server:
            api = FocusedApi(server.client)
            owner_tokens = []
            for _ in range(2):
                r = await server.client.post(
                    "/v1/auth/login",
                    json={"username": "releaseowner", "password": password},
                )
                r.raise_for_status()
                owner_tokens.append(r.json()["access_token"])
            old = Installation(
                ws, "old-codex", address, owner_tokens[0], codex_mode=mode
            )
            new = Installation(ws, "new-claude", address, owner_tokens[1])
            # The receiving harness runs before the Clients start: on Windows the
            # Client builds its DSH driver from the receiver's state file.
            async with receiving_harness(new, "new-claude") as harness:
                thread = str(uuid4())
                sender = await api.enroll(owner_tokens[0], "Requester")
                room = (
                    await api.call(
                        "POST", "/v1/rooms", sender.token, json={"name": "Release"}
                    )
                )["room_id"]
                await api.acknowledge(f"/v1/rooms/{room}", sender.token)
                try:
                    await asyncio.to_thread(old.start)
                    await asyncio.to_thread(new.start)
                    async with (
                        old.session(thread=thread) as codex,
                        new.session(claude=harness) as claude,
                    ):
                        await handoff(
                            mode,
                            clock,
                            old,
                            new,
                            thread,
                            harness,
                            codex,
                            claude,
                            api,
                            owner_tokens[1],
                            sender,
                            room,
                        )
                finally:
                    # SSE watchers must disconnect before shutting down the HTTP server.
                    await asyncio.to_thread(old.stop)
                    await asyncio.to_thread(new.stop)

    asyncio.run(asyncio.wait_for(run(), allow(100)))


async def handoff(
    mode, clock, old, new, thread, harness, codex, claude, api, owner, sender, room
):
    member = await codex(
        "register", name="Release lead", description="Handles release pings."
    )
    mid = member["member_id"]
    await codex("join_room", room_id=room)
    await codex("get_board", room_id=room)
    await codex("ack_board", room_id=room, version=1)
    await claude("binding_status")
    await old.owner("wake", old.name, thread, "--room", room)

    async def ping(number):
        return await api.call(
            "POST",
            f"/v1/rooms/{room}/messages",
            sender.token,
            json={
                "client_message_id": f"ping-{number}",
                "text": f"Release check {number}",
                "mention_member_id": mid,
            },
        )

    def wakes():
        return [row for row in old.codex_log() if row["operation"] == "wake"]

    def set_turn_state(wake, status):
        write_text(old.directory / f"turn-{wake['submission_id']}", status)

    first = await ping(1)
    await asyncio.to_thread(wait_for, wakes, old.proc, 15, "first Codex submission")
    if mode == "tracked":
        # The detached observer can report interrupted while the owner is still running.
        set_turn_state(wakes()[0], "interrupted")
    pings = [first, await ping(2), await ping(3), await ping(4)]
    await asyncio.to_thread(old.wait_for_notice, pings[-1]["message_id"])

    async def read_mentions():
        notices = (await codex("notifications"))["notifications"]
        return [n for n in notices if n.get("kind", "mention") == "mention"]

    assert [n["message_id"] for n in await read_mentions()] == [
        p["message_id"] for p in pings
    ]
    await old.hook(thread, "Stop")
    if mode == "tracked":
        await asyncio.to_thread(
            wait_for,
            lambda: any(row.get("state") == "interrupted" for row in old.codex_log()),
            old.proc,
            15,
            "observer's ambiguous report with full turn evidence",
        )
        set_turn_state(wakes()[0], "failed")
    pings.append(await ping(5))
    await asyncio.to_thread(old.wait_for_notice, pings[-1]["message_id"])
    seen = await read_mentions()
    assert [n["message_id"] for n in seen] == [p["message_id"] for p in pings]
    event_ids = [n["event_id"] for n in seen]
    if mode == "tracked":
        await asyncio.to_thread(
            wait_for,
            lambda: any(row.get("state") == "failed" for row in old.codex_log()),
            old.proc,
            15,
            "quota-exhausted turn observation",
        )
    [initial_wake] = wakes()
    assert initial_wake["thread"] == thread
    prompt = initial_wake["text"]
    if mode == "tracked":
        assert 'client_message_id "wake-<event_id>"' in prompt
        assert f"Event: {event_ids[0]}, message msg-{first['message_id']}\n" in prompt
        assert f"Message:\n{first['text']}\n" in prompt
    else:
        assert f'client_message_id "wake-{event_ids[0]}"' in prompt

    # Machine B has no access to A's notice database, Codex queue, or disconnection hook.
    await asyncio.to_thread(old.power_off)
    await claude("connect_binding", member_id=mid, error="binding_in_use")
    receipt = await claude(
        "connect_binding", member_id=mid, force=True, connect_wake=False
    )
    assert receipt["displaced"] and receipt["cooldown_remaining_seconds"] == 60
    assert (await claude("binding_status"))["wake_connected"] is False
    history = (await claude("read_messages", room_id=room))["messages"]
    ping_ids = {p["message_id"] for p in pings}
    assert [
        (m["message_id"], m["text"], m["sender_member_id"], m["room_id"])
        for m in history
        if m.get("message_id") in ping_ids
    ] == [(p["message_id"], p["text"], sender.member_id, room) for p in pings]
    assert mention_prompts(harness) == []
    await new.owner("wake", new.name, harness.session_id, "--room", room)
    await claude("connect_wake")
    await asyncio.to_thread(
        wait_for,
        lambda: check_first_notices(harness) and len(mention_prompts(harness)) >= 4,
        new.proc,
        20,
        "all five Codex pings at the successor's Claude socket",
    )
    # Codex was given only the first ping, and nobody can prove that it did nothing with it.
    # The Server knows that the other four were never dispatched, so they are ordinary (#1076).
    [check_first] = check_first_notices(harness)
    assert_check_first(
        check_first,
        [{**first, "event_id": event_ids[0]}],
        ending="It is unknown whether a turn took this mention.",
        takeover=True,
    )
    prompts = mention_prompts(harness)
    for event, sent, prompt in zip(event_ids[1:], pings[1:], prompts, strict=True):
        assert f"Event: {event}," in prompt and sent["text"] in prompt
        assert "Re-delivered after binding switch" not in prompt
        assert f'client_message_id "wake-{event}"' in prompt

    # A reply, a retry of the same reply, and an explicit no-reply completion.
    for event_id in event_ids[:-1]:
        args = {
            "room_id": room,
            "client_message_id": f"wake-{event_id}",
            "text": f"Checked {event_id}.",
        }
        committed = await claude("send_message", **args)
        assert (
            committed["sender_member_id"] == mid
            and await claude("send_message", **args) == committed
        )
    await claude("notifications", complete_event_ids=[event_ids[-1]])
    await claude("notifications", complete_event_ids=[event_ids[-1]])
    history = (await claude("read_messages", room_id=room))["messages"]
    assert [
        r["client_message_id"] for r in history if r["sender_member_id"] == mid
    ] == [f"wake-{event_id}" for event_id in event_ids[:-1]]

    await asyncio.to_thread(old.start)
    refused = await codex(
        "send_message",
        room_id=room,
        client_message_id="stale",
        text="Stale session must not post.",
        error="binding_displaced",
    )
    assert "reconnect" in refused.lower() or "reclaim" in refused.lower()
    await old.hook(thread, "UserPromptSubmit")
    assert (await codex("binding_status"))["bound_member"] is None

    def displacement_notices():
        return [row for row in old.codex_log() if row["operation"] == "notice"]

    await asyncio.to_thread(
        wait_for, displacement_notices, old.proc, 15, "no-fight-back notice"
    )
    [notice] = displacement_notices()
    assert notice["thread"] == thread and notice["resume"] is False
    assert harness.session_id in notice["text"] and mid in notice["text"]
    assert "DO NOT RECONNECT" in notice["text"] and "human" in notice["text"]
    # A later restart must retain the displacement without sending a second alert.
    await asyncio.to_thread(old.power_off)
    await asyncio.to_thread(old.start)
    await codex("list_rooms", error="binding_displaced")
    assert (await codex("binding_status"))["bound_member"] is None
    clock.now += timedelta(seconds=59)
    await codex("connect_binding", member_id=mid, force=True, error="binding_cooldown")
    await claude("release_binding", error="binding_cooldown")
    assert (await claude("binding_status"))["bound_member"]["member_id"] == mid
    clock.now += timedelta(seconds=1)
    assert (await claude("release_binding"))["released"]
    # The human explicitly asks to return to the original thread. Its persisted
    # slot must recognize the event Claude handled on a different machine.
    rebound = await codex("connect_binding", member_id=mid)
    assert rebound["cooldown_remaining_seconds"] == 0 and not rebound["displaced"]
    sixth = await ping(6)
    await asyncio.to_thread(
        wait_for,
        lambda: len(wakes()) >= 2,
        old.proc,
        15,
        "fresh ping on the returning Codex thread",
    )
    [fresh] = [
        n for n in await read_mentions() if n["message_id"] == sixth["message_id"]
    ]
    returned_wake = wakes()[1]
    assert sixth["text"] in returned_wake["text"]
    assert "Re-delivered after binding switch" not in returned_wake["text"]
    if mode == "tracked":
        # The old failed turn and the returning thread's new queued input coexist.
        new_id = returned_wake["submission_id"]
        await asyncio.to_thread(
            wait_for,
            lambda: any(
                new_id in row.get("submission_ids", []) for row in old.codex_log()
            ),
            old.proc,
            15,
            "Codex listing the returning thread's fresh submission",
        )
        set_turn_state(returned_wake, "completed")
    reply = await codex(
        "send_message",
        room_id=room,
        client_message_id=f"wake-{fresh['event_id']}",
        text="Back on Codex.",
    )
    assert reply["sender_member_id"] == mid
    assert (await codex("release_binding"))["released"]

    # A known, newly bound member token can audit the Server's unprocessed view.
    audit = new_secret()
    final = await api.call(
        "POST",
        f"/v1/members/{mid}/bind",
        owner,
        json={
            "harness_instance_id": "audit",
            "session_key": "audit",
            "member_token": audit,
            "connect_wake": False,
        },
    )
    assert final["cooldown_remaining_seconds"] == 0 and not final["displaced"]
    assert (await api.call("GET", "/v1/inbox", audit, params={"unprocessed": "true"}))[
        "events"
    ] == []
    assert len(wakes()) == 2 and len(displacement_notices()) == 1
    assert check_first_notices(harness) == [check_first]
    assert mention_prompts(harness) == prompts
