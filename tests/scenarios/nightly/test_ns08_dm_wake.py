"""NS-08B/C deliver a private DM through a real Client and the Claude adapter."""

import asyncio
from contextlib import AsyncExitStack

import pytest
from _stack import (
    Developer,
    Server,
    allow,
    clean_env,
    command,
    new_secret,
    run_process,
    run_with_tty,
    tool,
    wait_for,
    wake_prompts,
)

from tests.scenarios._scenario_browser import account_cli
from tests.scenarios._wake import wake_harnesses


def login(developer, username, password):
    argv, env = command("client", developer.bin_dir)
    status, _ = run_with_tty(
        [
            *argv,
            "login",
            "--config",
            str(developer.config_path),
            "--username",
            username,
        ],
        [password],
        env,
    )
    assert status == 0, f"Could not sign in the {developer.name} test Client"


def allow_dm_sender(developer, binding_index, sender_id):
    binding = developer.bindings[binding_index]
    argv, env = command("client", developer.bin_dir)
    result = run_process(
        [
            *argv,
            "dm-wake",
            "--config",
            str(developer.config_path),
            binding["harness_instance_id"],
            binding["session_key"],
            "--sender",
            sender_id,
        ],
        env=clean_env() | env,
        capture_output=True,
        text=True,
        timeout=allow(30),
    )
    assert result.returncode == 0, result.stderr


async def send_dm(agent, member_id, client_message_id, text):
    dm = await tool(agent, "open_dm", member_id=member_id)
    request = {
        "dm_id": dm["dm_id"],
        "client_message_id": client_message_id,
        "text": text,
    }
    return request, await tool(agent, "send_dm", **request)


async def verify_dm_delivery(
    sender_dev, recipient_dev, recipient_index, sender_harness, recipient_harness
):
    async with (
        sender_dev.agent() as sender,
        sender_dev.agent(1) as unlisted,
        recipient_dev.agent(recipient_index) as recipient,
    ):
        sender_member = await tool(
            sender,
            "register",
            name="Reviewer",
            description="Requests private feedback.",
        )
        await tool(
            unlisted,
            "register",
            name="Observer",
            description="Tests sender permissions.",
        )
        recipient_member = await tool(
            recipient,
            "register",
            name="Analyst",
            description="Receives private feedback.",
        )

        recipient_id = recipient_member["member_id"]
        # Account login alone should leave DM wake off.
        before = "Private message before the grant."
        _, initial = await send_dm(sender, recipient_id, "before", before)
        await asyncio.to_thread(recipient_dev.wait_for_notice, initial["message_id"])
        async def unexpected_delivery():
            while not (recipient_dev.desktop_notices() or wake_prompts(recipient_harness)):
                await asyncio.sleep(0.02)

        # Receipt is persisted before the desktop subprocess or harness write.
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(unexpected_delivery(), timeout=0.5)

        await asyncio.to_thread(
            allow_dm_sender, recipient_dev, recipient_index, sender_member["member_id"]
        )

        blocked_text = "Private message from an unlisted sender."
        _, blocked = await send_dm(unlisted, recipient_id, "unlisted", blocked_text)

        allowed_text = "Please review the private draft.\nThe date is tentative."
        request, allowed = await send_dm(sender, recipient_id, "allowed", allowed_text)
        assert await tool(sender, "send_dm", **request) == allowed

        [prompt] = await asyncio.to_thread(
            wait_for,
            lambda: wake_prompts(recipient_harness),
            recipient_dev.proc,
            15,
            "private prompt at the recipient's Claude session socket",
        )
        assert prompt.startswith("[TeamUp DM")
        assert allowed["dm_id"] in prompt
        assert sender_member["member_id"] in prompt
        assert f"msg-{allowed['message_id']}" in prompt
        assert allowed_text not in prompt and "teamup_read_dm" in prompt

        # A later allowed message exercises the same delivery path after the
        # unlisted DM and the exact resend have passed through the inbox.
        after = "Private follow-up after the resend."
        _, follow_up = await send_dm(sender, recipient_id, "follow-up", after)
        await asyncio.to_thread(
            wait_for,
            lambda: any(f"msg-{follow_up['message_id']}" in text for text in wake_prompts(recipient_harness)),
            recipient_dev.proc,
            15,
            "follow-up prompt after the idempotent resend",
        )
        await asyncio.to_thread(
            wait_for,
            lambda: len(recipient_dev.desktop_notices()) >= 2,
            recipient_dev.proc,
            15,
            "redacted DM desktop alerts",
        )
        prompts = wake_prompts(recipient_harness)
        assert len(prompts) == 2
        assert prompts.count(prompt) == 1
        assert all(
            body not in text for text in prompts for body in (before, blocked_text, allowed_text, after)
        )
        assert wake_prompts(sender_harness) == []
        if sender_dev is not recipient_dev:
            assert sender_dev.desktop_notices() == []
        desktop_alerts = [args for _, *args in recipient_dev.desktop_notices()]
        assert len(desktop_alerts) == 2
        for title, _, body in desktop_alerts:
            assert title == "Reviewer sent you a direct message"
            assert body == "New direct message"
        logs = recipient_dev.log.read_text()
        for body in (before, blocked_text, allowed_text, after):
            assert body.splitlines()[0] not in logs
            assert all(
                body.splitlines()[0] not in arg
                for args in desktop_alerts
                for arg in args
            )

        notices = (await tool(recipient, "notifications"))["notifications"]
        assert [notice["message_id"] for notice in notices] == [
            receipt["message_id"] for receipt in (initial, blocked, allowed, follow_up)
        ]
        assert all(
            set(notice)
            == {"event_id", "kind", "dm_id", "message_id", "sender_member_id"}
            and notice["kind"] == "dm"
            for notice in notices
        )


@pytest.mark.parametrize(
    "same_account",
    [
        pytest.param(
            True,
            id="same-account",
            marks=pytest.mark.scenario(
                "NS-08B", "DM alert and wake within one signed-in account"
            ),
        ),
        pytest.param(
            False,
            id="cross-account",
            marks=pytest.mark.scenario(
                "NS-08C", "DM alert and wake across signed-in accounts"
            ),
        ),
    ],
)
def test_dm_alert_and_wake(ws, same_account):
    server = Server(ws, {})
    sender_password = new_secret()
    account_cli(server, "create", "alice", password=sender_password)
    if not same_account:
        recipient_password = new_secret()
        account_cli(server, "create", "bob", password=recipient_password)
    server.start()

    alice = Developer(
        ws, "alice", server, credentials=False, bindings=3 if same_account else 2
    )
    login(alice, "alice", sender_password)
    if same_account:
        recipient, recipient_index = alice, 2
    else:
        recipient, recipient_index = Developer(ws, "bob", server, credentials=False), 0
        login(recipient, "bob", recipient_password)

    async def run():
        # The harnesses run before the Clients start: on Windows the Client builds
        # its DSH driver from the receiver's state file when it starts.
        async with AsyncExitStack() as stack:
            if same_account:
                sender_harness, recipient_harness = await stack.enter_async_context(
                    wake_harnesses(alice, 0, recipient_index)
                )
            else:
                [sender_harness] = await stack.enter_async_context(
                    wake_harnesses(alice, 0)
                )
                [recipient_harness] = await stack.enter_async_context(
                    wake_harnesses(recipient, recipient_index)
                )
            await asyncio.to_thread(alice.start)
            if recipient is not alice:
                await asyncio.to_thread(recipient.start)
            await verify_dm_delivery(
                alice, recipient, recipient_index, sender_harness, recipient_harness
            )

    asyncio.run(asyncio.wait_for(run(), allow(90)))
