"""A failed read of the capabilities that ends first does not cancel a good one (#1100).

The rule, from the Lab lead's decision of 16:25 UTC and the contract of #1110
(docs/modules/mcp-client-v1.md, "Settlement and heartbeat fields"): "Only a clear answer settles
support for that connection... If the read fails, both extensions stay off and the Client retries
on the same connection at most once per heartbeat interval (15 seconds)... The Client ignores
answers from a previous connection or binding."

Two reads of one connection can be in flight together: the background probe that starts when the
watcher of the session opens, and the capability read of a room command of that session. Both
capture the version of the mark support when they start. The failed read ends first; the good
answer that ends after it still counts, so the chat keeps its mark.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

import pytest
from teamup_client._room_commands import RoomCommands
from teamup_client._room_store import open_room_store
from teamup_client.ipc import ClientError

MEMBER = "00000000-0000-4000-8000-000000000002"


@dataclass(frozen=True)
class Binding:
    server_profile: str = "profile"
    account_id: str = "account"
    member_id: str = MEMBER
    token: str = "token"
    session_id: str = "session"
    binding_epoch: int = 1
    incarnation: str = "incarnation"


def test_a_failed_read_that_ends_first_does_not_cancel_a_good_one(tmp_path):
    """Both reads of one connection are in flight together. The first fails and ends completely
    before the second is answered; the chat still has its mark."""
    async def scenario():
        entered = [asyncio.Event(), asyncio.Event()]
        release = [asyncio.Event(), asyncio.Event()]
        calls = []

        async def request(method, path, token, *, query=None, body=None):
            assert (method, path, token) == ("GET", "/sync/capabilities", "token")
            index = len(calls)
            calls.append(path)
            entered[index].set()
            await release[index].wait()
            if index == 0:
                raise ClientError("unavailable", "Connection lost")
            return {
                "version": 1,
                "server_generation": "generation-1",
                "commands": [],
                "message_chat_marks": True,
            }

        with open_room_store(tmp_path / "client.sock") as store:
            commands = RoomCommands(store, request, lambda _binding: True, may_mark=lambda _binding: True)
            binding = Binding()
            async with commands.watch_marks(binding):
                first = asyncio.create_task(commands._capabilities(binding))
                second = asyncio.create_task(commands._capabilities(binding))
                await asyncio.wait_for(asyncio.gather(entered[0].wait(), entered[1].wait()), 5)
                release[0].set()
                with pytest.raises(ClientError) as failed:
                    await first  # the failed read ends first, completely
                assert failed.value.code == "unavailable"
                release[1].set()
                await second
                assert commands._chat_mark(binding) is not None, (
                    "the good answer after a failed read did not count"
                )

    asyncio.run(scenario())
