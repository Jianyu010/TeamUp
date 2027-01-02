"""Closing a notice that may no longer be sent never takes back what the Server already has (#1133).

Contract: docs/modules/managed-workers.md, "How long a mention waits". Only the exact open message is closed: the
same request at the same attempt. The queue and its store are real, and the Server is the fake one of
test_room_commands. The Client as a whole is in tests/integration/test_worker_open_notice.py.
"""

import asyncio

import pytest
from teamup_client._room_store import open_room_store
from teamup_client.ipc import ClientError
from test_room_command_outcomes import SCOPE
from test_room_commands import PARAMS, ROOM, Binding, Server


class SlowServer(Server):
    """Keeps the answer to a message back until the test lets it go."""

    def __init__(self):
        super().__init__()
        self.reached, self.answer = asyncio.Event(), asyncio.Event()
        self.answer.set()

    async def request(self, method, path, token, *, query=None, body=None):
        result = await super().request(method, path, token, query=query, body=body)
        if method == "POST":
            self.reached.set()
            await self.answer.wait()
        return result


async def send(client, **params):
    return await client.execute(Binding(), "send_message", {**PARAMS, **params})


async def refused(action):
    with pytest.raises(ClientError) as error:
        await action
    return error.value


def with_an_open_message(check, tmp_path):
    """A message never got to the Server, and the Client has read it as the one to close."""
    async def run():
        server = SlowServer()
        with open_room_store(tmp_path / "client.sock") as store:
            client = server.client(store)
            server.fail_before_commit = True
            assert (await refused(send(client))).code == "command_outcome_unknown"
            await check(server, store, client, client.pending_message(Binding(), ROOM))

    asyncio.run(run())


def test_an_open_message_is_closed_for_good_and_frees_the_queue(tmp_path):
    async def check(server, store, client, pending):
        assert pending.fields == {"client_message_id": PARAMS["client_message_id"], "text": PARAMS["text"]}
        await pending.close()
        assert client.pending_message(Binding(), ROOM) is None
        again = await refused(send(client))
        assert again.code == "command_outcome_unknown", "nobody knows that it was not sent"
        assert not again.disposition["can_retry"] and len(server.attempts) == 1
        assert (await send(client, client_message_id="next"))["client_message_id"] == "next"

    with_an_open_message(check, tmp_path)


def test_a_receipt_that_came_just_before_the_close_stays_confirmed(tmp_path):
    async def check(server, store, client, pending):
        sent = await send(client)
        await pending.close()
        assert await send(client) == sent
        assert len(server.messages) == 1

    with_an_open_message(check, tmp_path)


def test_a_send_on_its_way_is_not_cut_off_by_the_close(tmp_path):
    async def check(server, store, client, pending):
        server.reached.clear()
        server.answer.clear()
        sending = asyncio.create_task(send(client))
        await asyncio.wait_for(server.reached.wait(), 5)
        # Read while it is on its way, so that it names this very attempt.
        closing = asyncio.create_task(client.pending_message(Binding(), ROOM).close())
        await asyncio.sleep(0.05)
        assert not closing.done() and not sending.done()
        server.answer.set()
        sent, _ = await asyncio.wait_for(asyncio.gather(sending, closing), 5)
        assert await send(client) == sent and len(server.messages) == 1

    with_an_open_message(check, tmp_path)


def test_a_later_attempt_or_another_message_is_left_alone(tmp_path):
    async def check(server, store, client, pending):
        server.fail_before_commit = True
        await refused(send(client))  # The same message, tried once more.
        await pending.close()
        assert store.pending_command(SCOPE).attempts == 2
        await send(client)
        server.fail_before_commit = True
        await refused(send(client, client_message_id="other"))
        await pending.close()
        assert client.pending_message(Binding(), ROOM).fields["client_message_id"] == "other"

    with_an_open_message(check, tmp_path)
