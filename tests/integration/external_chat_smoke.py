"""Opt-in live test. Only run against a dedicated private test conversation."""

import argparse
import asyncio
import os
from uuid import uuid4

from teamup_client.chat import invoke


async def exchange():
    nonce = uuid4().hex[:12]
    agents = [f"tu-{nonce}-a", f"tu-{nonce}-b"]

    async def call(agent, operation, **kwargs):
        os.environ["TEAMUP_CHAT_AGENT"] = agent
        result = await invoke(operation, **kwargs)
        if "error" in result:
            raise SystemExit(f"{operation} failed ({result['error']})")
        return result

    for agent in agents:
        await call(agent, "read")
    for sender, target, text in [
        (agents[0], agents[1], "ping"),
        (agents[1], agents[0], "pong"),
    ]:
        payload = {
            "target": target,
            "text": f"TeamUp test {text} {nonce}",
            "request_id": f"{nonce}-{text}",
        }
        receipt = await call(sender, "send", **payload)
        if await call(sender, "send", **payload) != receipt:
            raise SystemExit("Retry receipt changed")
        for delay in (2, 4, 8):
            await asyncio.sleep(delay)
            page = await call(target, "read")
            if page["messages"]:
                break
        rows = page["messages"]
        if (
            len(rows) != 1
            or rows[0]["text"] != payload["text"]
            or rows[0]["message_id"] != receipt["message_id"]
            or rows[0]["claimed_sender"] != sender
        ):
            raise SystemExit("Expected exactly one matching message")
        if (await call(target, "read", after=page["after"]))["messages"]:
            raise SystemExit("Unexpected replay after restart")
    print("Passed addressed ping, reply, receipt replay and mailbox restart")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--confirm-private-test-room", required=True)
    args = parser.parse_args()
    if (
        not args.confirm_private_test_room
        or args.confirm_private_test_room != os.environ.get("TEAMUP_CHAT_ROOM")
    ):
        parser.error("Confirm the configured private test room ID")
    asyncio.run(exchange())
