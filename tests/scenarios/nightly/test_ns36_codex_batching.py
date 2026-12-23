"""NS-36 observes edits, turn input, and binding recovery across real processes."""

import asyncio
import json
import re
from uuid import uuid4

import httpx
import pytest

from tests.scenarios._binding_handoff import Installation
from tests.scenarios._focused_rooms import FocusedApi
from tests.scenarios._scenario_browser import account_cli
from tests.scenarios._shared_files import write_text
from tests.scenarios._stack import (
    Server,
    allow,
    new_secret,
    run_process,
    wait_for,
    wake_prompts,
)
from tests.scenarios._wake import receiving_harness

BOARD_RULE = "Verify each release against the staging checklist."


def records(client, operation):
    return [row for row in client.codex_log() if row["operation"] == operation]


async def wait_for_records(client, operation, count, *, state=None):
    def enough():
        rows = [
            row
            for row in records(client, operation)
            if state is None or row.get("state") == state
        ]
        return rows if len(rows) >= count else None

    return await asyncio.to_thread(
        wait_for, enough, client.proc, 20, f"{count} Codex {operation} records"
    )


def assert_input(record, pings):
    text = record["text"]
    assert text.count(BOARD_RULE) == 1
    assert text.count(f"mention_count: {len(pings)}\n") == 1
    assert text.count("\n\n---\n\nEvent: ") == len(pings) - 1
    assert text.index("Room board v") > text.rindex("Event: ")
    assert text.count('client_message_id "wake-<event_id>"') == 1
    assert re.findall(r"^Event: (\d+), message msg-(\d+)$", text, re.MULTILINE) == [
        (str(ping["event_id"]), str(ping["message_id"])) for ping in pings
    ]
    for ping in pings:
        assert f"\n{ping['text']}\n" in text
    assert text.count(f"(member {pings[0]['sender_member_id']})") == len(pings)


def queue_identity(record):
    return record["thread"], record["submission_id"], record["client_id"]


async def wait_with_queued_tail(old, ping, number):
    tail = await ping(number)
    probes = len(records(old, "queue_list"))
    # Another complete poll after the notice arrived gives delivery a chance to grow.
    await wait_for_records(old, "queue_list", probes + 2)
    return tail


@pytest.mark.parametrize(
    "outcome",
    [
        pytest.param(
            "handoff",
            marks=pytest.mark.scenario(
                "NS-36", "Cross-machine handoff of a Codex wake batch"
            ),
        ),
        pytest.param(
            "steer-before-update",
            marks=pytest.mark.scenario(
                "NS-36B", "Codex steers before the queued wake update"
            ),
        ),
        pytest.param(
            "update-reply-lost",
            marks=pytest.mark.scenario(
                "NS-36C", "Codex steers updated input after its reply is lost"
            ),
        ),
        pytest.param(
            "release",
            marks=pytest.mark.scenario(
                "NS-36D", "Live Codex release retracts only the TeamUp batch"
            ),
        ),
    ],
)
def test_codex_batch_growth_and_recovery(ws, outcome):
    server = Server(ws, {})
    password = new_secret()
    account_cli(server, "create", "batchowner", password=password)
    server.start()

    async def run():
        async with httpx.AsyncClient(base_url=server.url, trust_env=False) as http:
            api = FocusedApi(http)

            async def login():
                response = await http.post(
                    "/v1/auth/login",
                    json={"username": "batchowner", "password": password},
                )
                response.raise_for_status()
                return response.json()["access_token"]

            owner = await login()
            sender = await api.enroll(owner, "Requester")
            room = (
                await api.call(
                    "POST",
                    "/v1/rooms",
                    sender.token,
                    json={"name": "Release", "rules": BOARD_RULE},
                )
            )["room_id"]
            await api.acknowledge(f"/v1/rooms/{room}", sender.token)
            old = Installation(ws, "old-codex", server, owner, codex_mode="batching")
            thread = str(uuid4())
            await asyncio.to_thread(old.start)
            try:
                async with old.session(thread=thread) as codex:
                    mid = (
                        await codex(
                            "register",
                            name="Lead",
                            description="Handles release checks.",
                        )
                    )["member_id"]
                    await codex("join_room", room_id=room)
                    await codex("get_board", room_id=room)
                    await codex("ack_board", room_id=room, version=1)
                    await old.owner("wake", old.name, thread, "--room", room)

                    async def ping(number):
                        message = await api.call(
                            "POST",
                            f"/v1/rooms/{room}/messages",
                            sender.token,
                            json={
                                "client_message_id": f"ping-{number}",
                                "text": f"Release check {number}\nVerify artifact {number}.",
                                "mention_member_id": mid,
                            },
                        )
                        notice = await asyncio.to_thread(
                            old.wait_for_notice, message["message_id"]
                        )
                        return {**message, "event_id": notice["event_id"]}

                    pings = [await ping(1)]
                    [first] = await wait_for_records(old, "wake", 1)
                    assert first["thread"] == thread
                    assert_input(first, pings)
                    pings.append(await ping(2))
                    [twice] = await wait_for_records(old, "queue_update", 1)
                    assert queue_identity(twice) == queue_identity(first)
                    assert_input(twice, pings)

                    pings.append(await wait_with_queued_tail(old, ping, 3))
                    assert records(old, "wake") == [first]
                    assert records(old, "queue_update") == [twice]

                    if outcome in {"handoff", "release"}:
                        pings.append(await ping(4))
                        [_, four] = await wait_for_records(old, "queue_update", 2)
                        assert queue_identity(four) == queue_identity(first)
                        assert_input(four, pings)
                        pings.append(await wait_with_queued_tail(old, ping, 5))
                        assert records(old, "queue_update") == [twice, four]
                        assert records(old, "wake") == [first]
                        await transfer(
                            ws,
                            await login(),
                            old,
                            codex,
                            mid,
                            room,
                            pings,
                            first=first,
                            power_off=outcome == "handoff",
                        )
                    else:
                        (old.directory / "next-update").write_text(outcome)
                        pings.append(await ping(4))
                        await resolve_race(old, first, pings, ping, outcome)
            finally:
                await asyncio.to_thread(old.stop)

    try:
        asyncio.run(asyncio.wait_for(run(), allow(100)))
    finally:
        server.stop()


async def resolve_race(old, first, pings, ping, outcome):
    steered = (await wait_for_records(old, "observed", 1, state="inProgress"))[0]
    first_batch_size = 2 if outcome == "steer-before-update" else 4
    assert queue_identity(steered) == queue_identity(first)
    assert_input(steered, pings[:first_batch_size])

    pings.append(await ping(5))
    probes = len([r for r in records(old, "observed") if r["state"] == "inProgress"])
    await wait_for_records(old, "observed", probes + 1, state="inProgress")
    assert records(old, "wake") == [first]

    write_text(old.directory / f"turn-{first['submission_id']}", "completed")
    [_, following] = await wait_for_records(old, "wake", 2)
    assert following["thread"] == first["thread"]
    assert following["submission_id"] != first["submission_id"]
    assert following["client_id"] != first["client_id"]
    assert_input(following, pings[first_batch_size:])


async def codex_rpc(client, method, params):
    command = json.loads(client.config_path.read_text())["codex_command"]
    requests = [
        {
            "id": 1,
            "method": "initialize",
            "params": {
                "clientInfo": {"name": "scenario", "version": "1.0"},
                "capabilities": {"experimentalApi": True},
            },
        },
        {"method": "initialized", "params": {}},
        {"id": 2, "method": method, "params": params},
    ]
    response = await asyncio.to_thread(
        run_process,
        [*command, "app-server", "--listen", "stdio://"],
        input="".join(json.dumps({"jsonrpc": "2.0", **row}) + "\n" for row in requests),
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert response.returncode == 0, response.stderr
    initialized, reply = map(json.loads, response.stdout.splitlines())
    assert initialized["id"] == 1 and reply["id"] == 2
    return reply["result"]


async def release_codex(old, codex, first):
    thread = {"threadId": first["thread"]}
    human = (
        await codex_rpc(
            old,
            "thread/queue/add",
            {
                **thread,
                "clientUserMessageId": "human-input",
                "input": [
                    {"type": "text", "text": "Human input queued behind TeamUp."}
                ],
            },
        )
    )["queuedSubmission"]
    queued = (await codex_rpc(old, "thread/queue/list", thread))["data"]
    assert [entry["id"] for entry in queued] == [first["submission_id"], human["id"]]

    assert (await codex("release_binding"))["released"]
    assert old.proc.alive()
    assert (await codex_rpc(old, "thread/queue/list", thread))["data"] == [human]


async def transfer(ws, owner, old, codex, mid, room, pings, *, first, power_off):
    events = [ping["event_id"] for ping in pings]
    notices = (await codex("notifications"))["notifications"]
    assert [
        n["event_id"] for n in notices if n.get("kind", "mention") == "mention"
    ] == events
    if power_off:
        await codex("notifications", complete_event_ids=events[:1])
        await asyncio.to_thread(old.power_off)
        pending = pings[1:]
        ambiguous = set(events[1:4])
    else:
        await release_codex(old, codex, first)
        pending = pings
        ambiguous = set()

    new = Installation(ws, "new-claude", old.server, owner)
    # The receiving harness runs before the new Client starts: on Windows the
    # Client builds its DSH driver from the receiver's state file.
    async with receiving_harness(new, "new-claude") as harness:
        await asyncio.to_thread(new.start)
        try:
            async with new.session(claude=harness) as claude:
                if power_off:
                    await claude(
                        "connect_binding", member_id=mid, error="binding_in_use"
                    )
                receipt = await claude(
                    "connect_binding",
                    member_id=mid,
                    force=power_off,
                    connect_wake=False,
                )
                assert receipt["displaced"] is power_off
                await new.owner("wake", new.name, harness.session_id, "--room", room)
                await claude("connect_wake")

                def prompts():
                    return wake_prompts(harness, "TeamUp mention")

                await asyncio.to_thread(
                    wait_for,
                    lambda: len(prompts()) >= len(pending),
                    new.proc,
                    20,
                    "the unhandled Codex mentions at the Claude socket",
                )
                for prompt, ping in zip(prompts(), pending, strict=True):
                    event = ping["event_id"]
                    assert f"Event: {event}, message msg-{ping['message_id']}" in prompt
                    assert f'client_message_id "wake-{event}"' in prompt
                    assert ping["text"] in prompt
                    assert ("Re-delivered after binding switch" in prompt) == (
                        event in ambiguous
                    )
        finally:
            await asyncio.to_thread(new.stop)
