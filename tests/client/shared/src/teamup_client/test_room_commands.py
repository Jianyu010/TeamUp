import asyncio
import sqlite3
from contextlib import closing
from dataclasses import dataclass, replace
from pathlib import Path
from uuid import uuid4

import pytest
from teamup_client._room_store import open_room_store
from teamup_client.ipc import ClientError

ROOM = "00000000-0000-4000-8000-000000000001"
MEMBER = "00000000-0000-4000-8000-000000000002"
TASK = "00000000-0000-4000-8000-000000000003"
PARAMS = {"room_id": ROOM, "client_message_id": "send-1", "text": "Private draft"}


@dataclass(frozen=True)
class Binding:
    server_profile: str = "profile"
    account_id: str = "account"
    member_id: str = MEMBER
    token: str = "token"


class Server:
    def __init__(self):
        self.valid_binding = True
        self.generation = "generation-1"
        self.membership = "1" * 32
        self.version = 5
        self.membership_revision = 1
        self.commands = ["send_message", "create_task", "acknowledge_board"]
        self.task_outcomes = False
        self.attempts = []
        self.receipts = {}
        self.messages = []
        self.hydrations = []
        self.fail_after_commit = False
        self.fail_before_commit = False
        self.deny = False
        self.denial_code = "forbidden"
        self.denial_reason = None
        self.revoke_after_commit = False
        self.restore_on_hydration = False
        self.task = {"room_id": ROOM, "task_id": TASK, "title": "Private task"}

    async def request(self, method, path, token, *, query=None, body=None):
        assert token == "token"
        if (method, path) == ("GET", "/sync/capabilities"):
            if self.commands is None:
                raise ClientError("not_found", "old Server")
            return {
                "version": 1,
                "server_generation": self.generation,
                "commands": self.commands,
                **({"task_outcomes": True} if self.task_outcomes else {}),
            }
        if (method, path) == ("GET", f"/rooms/{ROOM}/membership-state"):
            assert query == {"expected_member_id": MEMBER}
            return {
                "server_generation": self.generation,
                "member_id": MEMBER,
                "room_id": ROOM,
                "membership_id": self.membership,
                "membership_revision": self.membership_revision,
            }
        if (method, path) == ("GET", "/rooms"):
            assert query == {"include_membership": "true"}
            return {
                "rooms": [
                    {
                        "room_id": ROOM,
                        "membership_id": self.membership,
                        "current_board_version": self.version,
                        "acked_board_version": self.version,
                    }
                ]
            }
        if method == "GET":
            self.hydrations.append((path, query))
            if path == f"/rooms/{ROOM}":
                return {"room_id": ROOM, "name": "Recovery"}
            if path == f"/rooms/{ROOM}/messages":
                if self.restore_on_hydration:
                    self.generation = "restored"
                return {
                    "messages": [
                        row
                        for row in self.messages
                        if row["message_id"] > query["after"]
                    ][: query["limit"]]
                }
            assert path == f"/rooms/{ROOM}/tasks/{TASK}"
            return self.task
        assert (method, path) == ("POST", "/room-commands")
        self.attempts.append(body)
        if self.fail_before_commit:
            self.fail_before_commit = False
            raise ClientError("unavailable", "request dropped")
        if self.deny:
            raise ClientError(self.denial_code, "server denial", reason=self.denial_reason)
        operation = body["operation_id"]
        if operation not in self.receipts:
            kind = body["kind"]
            receipt = {"kind": kind, "room_id": ROOM}
            if kind == "send_message":
                fields = body["parameters"]
                message_id = len(self.messages) + 1
                self.messages.append(
                    {
                        "room_id": ROOM,
                        "message_id": message_id,
                        "sender_member_id": MEMBER,
                        "client_message_id": fields["client_message_id"],
                        "text": fields["text"],
                        "mention_member_id": None,
                        "created_at": None,
                    }
                )
                receipt["message_id"] = message_id
                receipt["membership_id"] = self.membership
                receipt["member_id"] = MEMBER
                receipt["version"] = self.version
            elif kind in {"create_task", "record_task_progress", "finish_task"}:
                receipt["task_id"] = TASK
            elif kind == "join_room":
                assert (
                    body["parameters"]["membership_revision"]
                    == self.membership_revision
                )
                if self.membership is None:
                    self.membership = "3" * 32
                    self.membership_revision += 1
                receipt["membership_id"] = self.membership
            elif kind == "leave_room":
                assert body["parameters"]["membership_id"] == self.membership
                self.membership = None
                self.membership_revision += 1
                receipt["departure_event_id"] = 71
            elif kind == "handoff_leadership":
                receipt.update(
                    leader_member_id=MEMBER,
                    leadership_epoch=2,
                    pending=False,
                    left=False,
                )
            else:
                receipt["version"] = body["parameters"]["version"]
            self.receipts[operation] = {
                "operation_id": operation,
                "server_generation": self.generation,
                "receipt": receipt,
            }
        if self.fail_after_commit:
            self.fail_after_commit = False
            raise ClientError("unavailable", "response lost")
        if self.revoke_after_commit:
            self.valid_binding = False
        return self.receipts[operation]

    def client(self, store):
        from teamup_client._room_commands import RoomCommands

        return RoomCommands(store, self.request, lambda _binding: self.valid_binding)


async def send(client, **overrides):
    return await client.execute(Binding(), "send_message", {**PARAMS, **overrides})


def send_identity():
    """The retry key and the intent a real send of ``PARAMS`` computes."""
    from teamup_client._room_commands import _fingerprint, _intent_parameters

    return (
        _fingerprint(PARAMS["client_message_id"]),
        _fingerprint([ROOM, _intent_parameters("send_message", PARAMS)]),
    )


def stage_send(store, server, scope):
    """A stored send of ``scope``, never dispatched, with the key and intent a real one has."""
    from teamup_client._room_commands import _intent_parameters

    retry_key, intent = send_identity()
    return store.stage_command(
        scope,
        server.generation,
        server.membership,
        retry_key,
        intent,
        {
            "operation_id": str(uuid4()),
            "expected_member_id": scope.member_id,
            "server_generation": server.generation,
            "kind": "send_message",
            "room_id": ROOM,
            "parameters": _intent_parameters("send_message", PARAMS),
        },
    )


def test_lost_response_replays_immutable_send_after_restart(tmp_path):
    async def scenario():
        socket_path = tmp_path / "client.sock"
        server = Server()
        server.fail_after_commit = True
        with open_room_store(socket_path) as store:
            with pytest.raises(ClientError) as lost:
                await send(server.client(store))
            assert lost.value.code == "command_outcome_unknown"
        assert not server.hydrations
        with open_room_store(socket_path) as store:
            client = server.client(store)
            result = await send(client)
            assert result == server.messages[0]
            assert await send(client) == result
        assert server.attempts == [server.attempts[0]] * 2
        assert server.attempts[0]["parameters"] == {
            "membership_id": "1" * 32,
            "expected_board_version": 5,
            "client_message_id": "send-1",
            "text": "Private draft",
        }
        assert len(server.messages) == 1
        assert server.hydrations[0] == (
            f"/rooms/{ROOM}/messages",
            {"after": 0, "limit": 1, "membership_id": "1" * 32},
        )

    asyncio.run(scenario())


@pytest.mark.parametrize("changed", ["generation", "membership", "commands", "deny"])
def test_ambiguous_retry_keeps_unknown_when_replay_is_blocked(tmp_path, changed):
    async def scenario():
        socket_path = tmp_path / "client.sock"
        server = Server()
        server.fail_after_commit = True
        with (
            open_room_store(socket_path) as store,
            pytest.raises(ClientError, match="outcome"),
        ):
            await send(server.client(store))
        setattr(
            server,
            changed,
            {
                "generation": "generation-2",
                "membership": "2" * 32,
                "commands": None,
                "deny": True,
            }[changed],
        )
        with open_room_store(socket_path) as store:
            client = server.client(store)
            with pytest.raises(ClientError) as blocked:
                await send(client)
            assert blocked.value.code == "command_outcome_unknown"
            with pytest.raises(ClientError) as still_blocked:
                await send(client)
            assert still_blocked.value.code == "command_outcome_unknown"
        assert len(server.attempts) == (2 if changed == "deny" else 1)
        assert not server.hydrations

    asyncio.run(scenario())


def test_uncertain_attempt_then_handoff_refusal_has_no_reason(tmp_path):
    async def scenario():
        server = Server()
        server.commands.append("handoff_leadership")
        server.fail_after_commit = True
        handoff = {"room_id": ROOM, "leadership_epoch": 1, "mode": "auto"}
        with open_room_store(tmp_path / "client.sock") as store:
            client = server.client(store)
            with pytest.raises(ClientError) as lost:
                await client.execute(Binding(), "handoff_room_leadership", handoff)
            assert lost.value.code == "command_outcome_unknown"
            server.deny = True
            server.denial_code = "conflict"
            server.denial_reason = "stale_epoch"
            with pytest.raises(ClientError) as blocked:
                await client.execute(Binding(), "handoff_room_leadership", handoff)
            assert blocked.value.code == "command_outcome_unknown"
            assert blocked.value.reason is None

    asyncio.run(scenario())


def test_a_definitive_first_denial_keeps_its_key_used_up_and_lets_a_new_key_through(tmp_path):
    """#1001: after a definitive first denial the same key returns the original reason and
    sends nothing, before and after a restart. A new key is a new message and goes out."""
    socket_path = tmp_path / "client.sock"

    async def scenario():
        server = Server()
        server.deny = True
        with open_room_store(socket_path) as store:
            client = server.client(store)
            with pytest.raises(ClientError) as rejected:
                await send(client)
            assert rejected.value.code == "forbidden"
            server.deny = False
            with pytest.raises(ClientError) as again:
                await send(client)
            assert again.value.code == "forbidden", "the used key was sent again or told something else"
        assert len(server.attempts) == 1, "the same key went out a second time"
        with open_room_store(socket_path) as store:  # the restart changes nothing about the key
            client = server.client(store)
            with pytest.raises(ClientError) as after_restart:
                await send(client)
            assert after_restart.value.code == "forbidden"
            assert len(server.attempts) == 1, "the restart made the used key go out"
            fresh = await send(client, client_message_id="fresh-message")
            assert fresh["text"] == "Private draft" and len(server.attempts) == 2
            assert server.attempts[0]["operation_id"] != server.attempts[1]["operation_id"]

    asyncio.run(scenario())


def test_a_command_without_a_key_can_be_asked_again_after_a_settled_refusal(tmp_path):
    """#1001, the limit of the rule above: an ordinary acknowledgement has no key of the
    caller, so after a settled refusal it can be asked again, with a new operation."""
    async def scenario():
        server = Server()
        server.deny = True
        with open_room_store(tmp_path / "client.sock") as store:
            client = server.client(store)
            ack = {"room_id": ROOM, "version": 1}
            with pytest.raises(ClientError) as refused:
                await client.execute(Binding(), "ack_board", ack)
            assert refused.value.code == "forbidden"
            server.deny = False
            assert await client.execute(Binding(), "ack_board", ack) == {"version": 1}
        assert len(server.attempts) == 2 and [a["kind"] for a in server.attempts] == ["acknowledge_board"] * 2
        assert server.attempts[0]["operation_id"] != server.attempts[1]["operation_id"]

    asyncio.run(scenario())


def test_pending_send_orders_actor_room_and_conflicts_on_changed_payload(tmp_path):
    async def scenario():
        server = Server()
        server.fail_after_commit = True
        with open_room_store(tmp_path / "client.sock") as store:
            client = server.client(store)
            with pytest.raises(ClientError, match="outcome"):
                await send(client)
            with pytest.raises(ClientError) as waiting:
                await send(client, client_message_id="send-2")
            assert waiting.value.code == "command_pending"
            with pytest.raises(ClientError) as conflict:
                await send(client, text="Different draft")
            assert conflict.value.code == "conflict"
            assert len(server.attempts) == 1
            await send(client)
            await send(client, client_message_id="send-2")
        assert [row["client_message_id"] for row in server.messages] == [
            "send-1",
            "send-2",
        ]

    asyncio.run(scenario())


def test_capability_falls_back_only_for_an_unaccepted_intent(tmp_path):
    async def scenario():
        server = Server()
        server.commands = None
        with open_room_store(tmp_path / "client.sock") as store:
            client = server.client(store)
            assert await send(client) is None
            assert not server.attempts
            assert not server.hydrations

    asyncio.run(scenario())


def test_task_hydrates_the_current_authorized_result(tmp_path):
    async def scenario():
        server = Server()
        with open_room_store(tmp_path / "client.sock") as store:
            client = server.client(store)
            result = await client.execute(
                Binding(),
                "create_task",
                {"room_id": ROOM, "client_task_id": "task-1", "title": "Private task"},
            )
            assert result == server.task
        assert server.attempts[0]["kind"] == "create_task"
        assert server.hydrations == [(f"/rooms/{ROOM}/tasks/{TASK}", None)]

    asyncio.run(scenario())


CLOSE = {"outcome": "stale", "outcome_reason": "Owner left", "expected_version": 4}


def test_finish_with_an_outcome_is_never_sent_to_a_server_without_outcomes(tmp_path):
    async def scenario():
        server = Server()
        server.commands.append("finish_task")
        target = {"room_id": ROOM, "task_id": TASK}
        with open_room_store(tmp_path / "client.sock") as store:
            client = server.client(store)
            for fields in (CLOSE, {"outcome": "completed"}, {"expected_version": 4}):
                with pytest.raises(ClientError) as raised:
                    await client.execute(Binding(), "finish_task", {**target, **fields})
                assert raised.value.code == "unsupported_capability"
            # Nothing was sent or queued: the close did not become a plain finish.
            assert not server.attempts
            # A Server too old for the durable command gets the same answer, with no
            # fallback to the direct route.
            server.commands = None
            with pytest.raises(ClientError) as raised:
                await client.execute(Binding(), "finish_task", {**target, **CLOSE})
            assert raised.value.code == "unsupported_capability"
            assert await client.execute(Binding(), "finish_task", target) is None
            assert not server.attempts
            # The plain finish still goes out exactly as it did before outcomes existed.
            server.commands = ["finish_task"]
            assert await client.execute(Binding(), "finish_task", target) == server.task
        assert server.attempts[0]["parameters"] == {
            "membership_id": "1" * 32,
            "expected_board_version": 5,
            "task_id": TASK,
        }

    asyncio.run(scenario())


def test_finish_with_an_outcome_carries_its_fields_and_replays_one_operation(tmp_path):
    async def scenario():
        server = Server()
        server.commands.append("finish_task")
        server.task_outcomes = True
        server.fail_after_commit = True
        target = {"room_id": ROOM, "task_id": TASK}
        with open_room_store(tmp_path / "client.sock") as store:
            client = server.client(store)
            with pytest.raises(ClientError):
                await client.execute(Binding(), "finish_task", {**target, **CLOSE})
            # While that close is unresolved, a close with another version is a different
            # command and waits; the same request settles it with the same operation.
            with pytest.raises(ClientError) as raised:
                await client.execute(
                    Binding(), "finish_task", {**target, **CLOSE, "expected_version": 5}
                )
            assert raised.value.code == "command_pending"
            assert await client.execute(Binding(), "finish_task", {**target, **CLOSE}) == server.task
        assert [attempt["parameters"] for attempt in server.attempts] == [
            {"membership_id": "1" * 32, "expected_board_version": 5, "task_id": TASK, **CLOSE}
        ] * 2
        assert len({attempt["operation_id"] for attempt in server.attempts}) == 1
        # Unset fields are omitted, never sent as null.
        from teamup_client._room_commands import _intent_parameters

        assert _intent_parameters(
            "finish_task", {**target, "outcome": None, "outcome_reason": None}
        ) == {"task_id": TASK}

    asyncio.run(scenario())


class Unreachable(Server):
    """A Server the Client cannot connect to while ``offline`` is set."""

    offline = False

    async def request(self, method, path, token, *, query=None, body=None):
        if self.offline and (method, path) == ("POST", "/room-commands"):
            raise ClientError("not_sent", "no connection")
        return await super().request(method, path, token, query=query, body=body)


def queue_unsent_close(server):
    server.commands.append("finish_task")
    server.task_outcomes = True
    server.offline = True


def test_a_queued_close_ends_refused_when_the_server_stops_recording_outcomes(tmp_path):
    """Queued, never delivered, Client restarted, Server rolled back: refused, never sent."""

    async def scenario():
        server = Unreachable()
        queue_unsent_close(server)
        target = {"room_id": ROOM, "task_id": TASK}
        socket_path = tmp_path / "client.sock"
        with open_room_store(socket_path) as store:
            with pytest.raises(ClientError) as dropped:
                await server.client(store).execute(Binding(), "finish_task", {**target, **CLOSE})
            assert dropped.value.code == "command_not_sent"
        # The Server is rolled back to one without outcomes while the Client is down.
        server.offline = False
        server.task_outcomes = False
        with open_room_store(socket_path) as store:
            client = server.client(store)
            await client.retry_pending(Binding())
            await client.retry_pending(Binding())
            for _ in range(2):
                with pytest.raises(ClientError) as refused:
                    await client.execute(Binding(), "finish_task", {**target, **CLOSE})
                assert refused.value.code == "unsupported_capability"
            # Nothing was sent: the close did not reach the Server in any form.
            assert not server.attempts
            # The refused close no longer holds the room's queue.
            assert await client.execute(Binding(), "finish_task", target) == server.task
            assert "outcome" not in server.attempts[0]["parameters"]
        # After another restart and a Server that records outcomes, the same request
        # is a new command and goes out with its fields.
        server.task_outcomes = True
        with open_room_store(socket_path) as store:
            client = server.client(store)
            assert await client.execute(Binding(), "finish_task", {**target, **CLOSE}) == server.task
        assert len(server.attempts) == 2
        assert server.attempts[1]["parameters"]["outcome"] == CLOSE["outcome"]

    asyncio.run(scenario())


@pytest.mark.parametrize("taken", ["before the claim", "after the claim"])
def test_a_close_another_process_claimed_is_not_reported_as_refused(tmp_path, taken):
    """Two Client processes share the store; the one that loses the claim claims nothing."""

    async def scenario():
        server = Unreachable()
        queue_unsent_close(server)
        target = {"room_id": ROOM, "task_id": TASK}
        socket_path = tmp_path / "client.sock"
        with open_room_store(socket_path) as store, pytest.raises(ClientError):
            await server.client(store).execute(Binding(), "finish_task", {**target, **CLOSE})
        server.offline = False
        server.task_outcomes = False
        with open_room_store(socket_path) as store:
            claim = store.mark_command_dispatch
            claims = []

            def lose_the_claim(command, **options):
                # The other process claims the command between this one's read and its claim.
                # Or it takes the command over between the claim and the recorded refusal.
                claims.append(claim(command, **options))
                if taken == "before the claim":
                    return False
                assert claim(replace(command, attempts=1))
                return True

            store.mark_command_dispatch = lose_the_claim
            client = server.client(store)
            with pytest.raises(ClientError) as lost:
                await client.execute(Binding(), "finish_task", {**target, **CLOSE})
            # It may be on its way from the other process: unknown, not refused.
            assert (lost.value.code, claims) == ("command_outcome_unknown", [True])
            store.mark_command_dispatch = claim
            # The command is still the other process's: not ended, and never sent from here.
            with pytest.raises(ClientError) as held:
                await client.execute(Binding(), "finish_task", {**target, **CLOSE})
            assert held.value.code == "command_outcome_unknown"
            assert not server.attempts

    asyncio.run(scenario())


def test_the_callers_own_retry_alone_ends_a_queued_close(socket_dir):
    """No reconnect retry runs: the caller's repeat of the request ends the stored close."""

    async def scenario():
        server = Unreachable()
        queue_unsent_close(server)
        target = {"room_id": ROOM, "task_id": TASK}
        socket_path = socket_dir / "client.sock"
        with open_room_store(socket_path) as store, pytest.raises(ClientError):
            await server.client(store).execute(Binding(), "finish_task", {**target, **CLOSE})
        server.offline = False
        server.task_outcomes = False
        with open_room_store(socket_path) as store:
            with pytest.raises(ClientError) as refused:
                await server.client(store).execute(Binding(), "finish_task", {**target, **CLOSE})
            assert refused.value.code == "unsupported_capability"
            assert not server.attempts
        # After a restart the close no longer holds the room's queue, and it is not
        # waiting to be replayed: another command goes straight out.
        with open_room_store(socket_path) as store:
            client = server.client(store)
            assert await client.execute(Binding(), "finish_task", target) == server.task
            assert len(server.attempts) == 1 and "outcome" not in server.attempts[0]["parameters"]
            with pytest.raises(ClientError) as again:
                await client.execute(Binding(), "finish_task", {**target, **CLOSE})
            assert again.value.code == "unsupported_capability"
        # Once the Server records outcomes the same request is a new command.
        server.task_outcomes = True
        with open_room_store(socket_path) as store:
            await server.client(store).retry_pending(Binding())
            assert len(server.attempts) == 1
            assert await server.client(store).execute(
                Binding(), "finish_task", {**target, **CLOSE}
            ) == server.task
        assert server.attempts[1]["parameters"]["outcome"] == CLOSE["outcome"]

    asyncio.run(scenario())


def test_the_reconnect_retry_alone_ends_a_queued_close(tmp_path):
    async def scenario():
        server = Unreachable()
        queue_unsent_close(server)
        target = {"room_id": ROOM, "task_id": TASK}
        socket_path = tmp_path / "client.sock"
        with open_room_store(socket_path) as store, pytest.raises(ClientError):
            await server.client(store).execute(Binding(), "finish_task", {**target, **CLOSE})
        server.offline = False
        server.task_outcomes = False
        with open_room_store(socket_path) as store:
            await server.client(store).retry_pending(Binding())
        # Even if the Server records outcomes again, the ended close is not replayed.
        server.task_outcomes = True
        with open_room_store(socket_path) as store:
            await server.client(store).retry_pending(Binding())
        assert not server.attempts

    asyncio.run(scenario())


def test_a_sent_close_of_unknown_outcome_is_blocked_not_resent(tmp_path):
    """Dispatched, answer lost, Client restarted, Server rolled back: unknown, never resent."""

    async def scenario():
        server = Server()
        server.commands.append("finish_task")
        server.task_outcomes = True
        server.fail_after_commit = True
        target = {"room_id": ROOM, "task_id": TASK}
        socket_path = tmp_path / "client.sock"
        with open_room_store(socket_path) as store, pytest.raises(ClientError):
            await server.client(store).execute(Binding(), "finish_task", {**target, **CLOSE})
        server.task_outcomes = False
        with open_room_store(socket_path) as store:
            client = server.client(store)
            await client.retry_pending(Binding())
            with pytest.raises(ClientError) as unknown:
                await client.execute(Binding(), "finish_task", {**target, **CLOSE})
            assert unknown.value.code == "command_outcome_unknown"
            # It no longer holds the room's queue.
            assert await client.execute(Binding(), "finish_task", target) == server.task
        # The refusal is final, also once the Server records outcomes again.
        server.task_outcomes = True
        with open_room_store(socket_path) as store:
            with pytest.raises(ClientError) as unknown:
                await server.client(store).execute(Binding(), "finish_task", {**target, **CLOSE})
            assert unknown.value.code == "command_outcome_unknown"
        assert [("outcome" in attempt["parameters"]) for attempt in server.attempts] == [True, False]

    asyncio.run(scenario())


def test_after_an_unknown_outcome_the_same_close_is_retried_before_anything_else(socket_dir):
    """room-tasks.md: retry the same close first; a blocked one needs a changed request."""

    async def scenario():
        server = Server()
        server.commands += ["finish_task", "ack_board"]
        server.task_outcomes = True
        server.fail_after_commit = True
        target = {"room_id": ROOM, "task_id": TASK}
        socket_path = socket_dir / "client.sock"
        with open_room_store(socket_path) as store:
            client = server.client(store)
            with pytest.raises(ClientError) as lost:
                await client.execute(Binding(), "finish_task", {**target, **CLOSE})
            assert lost.value.code == "command_outcome_unknown"
            # The unsettled close holds the room's queue: anything else is refused first.
            for other in (
                ("ack_board", {"room_id": ROOM, "version": 3}),
                ("finish_task", {**target, **CLOSE, "outcome_reason": "Reworded"}),
            ):
                with pytest.raises(ClientError) as held:
                    await client.execute(Binding(), *other)
                assert held.value.code == "command_pending"
            assert len(server.attempts) == 1
            # The same close again settles it, and then the queue moves.
            assert await client.execute(Binding(), "finish_task", {**target, **CLOSE}) == server.task
            assert await client.execute(
                Binding(), "ack_board", {"room_id": ROOM, "version": 3}
            ) == {"version": 3}

        # A close that ends blocked answers unknown for that exact request for good.
        blocked = Server()
        blocked.commands.append("finish_task")
        blocked.task_outcomes = True
        blocked.fail_after_commit = True
        socket_path = socket_dir / "blocked.sock"
        with open_room_store(socket_path) as store, pytest.raises(ClientError):
            await blocked.client(store).execute(Binding(), "finish_task", {**target, **CLOSE})
        blocked.task_outcomes = False
        with open_room_store(socket_path) as store, pytest.raises(ClientError):
            await blocked.client(store).execute(Binding(), "finish_task", {**target, **CLOSE})
        blocked.task_outcomes = True
        with open_room_store(socket_path) as store:
            client = blocked.client(store)
            for _ in range(2):
                with pytest.raises(ClientError) as unknown:
                    await client.execute(Binding(), "finish_task", {**target, **CLOSE})
                assert unknown.value.code == "command_outcome_unknown"
            assert len(blocked.attempts) == 1
            # A changed request is a new command and goes out.
            changed = {**target, **CLOSE, "outcome_reason": "Still nobody on this"}
            assert await client.execute(Binding(), "finish_task", changed) == blocked.task
            assert blocked.attempts[1]["parameters"]["outcome_reason"] == "Still nobody on this"

    asyncio.run(scenario())


def test_acknowledgment_keeps_the_board_version_the_member_read(tmp_path):
    async def scenario():
        server = Server()
        with open_room_store(tmp_path / "client.sock") as store:
            client = server.client(store)
            result = await client.execute(
                Binding(), "ack_board", {"room_id": ROOM, "version": 3}
            )
            assert result == {"version": 3}
        assert server.attempts[0]["parameters"] == {
            "membership_id": "1" * 32,
            "version": 3,
        }

    asyncio.run(scenario())


def test_console_uses_durable_task_command_without_legacy_write(tmp_path):
    from teamup_client._console_data import ConsoleReader, ConsoleSession

    async def scenario():
        server = Server()
        with open_room_store(tmp_path / "client.sock") as store:
            client = server.client(store)
            server.commands.append("record_task_progress")

            class Lifecycle:
                async def room_command(self, identity, method, params):
                    assert identity == "session"
                    assert method == "report_progress"
                    return await client.execute(Binding(), method, params)

            console = ConsoleReader(
                lambda: (ConsoleSession("session", "codex", "Agents", "token"),),
                server.request,
                Lifecycle(),
            )
            result = await console.task_action(
                "session",
                ROOM,
                TASK,
                "progress",
                {"client_progress_id": "progress-1", "note": "Checked"},
            )
            assert result == {"state": "ready", "task": server.task}

    asyncio.run(scenario())


def test_late_receipt_cannot_release_row_after_local_revocation(tmp_path):
    async def scenario():
        server = Server()
        server.revoke_after_commit = True
        socket_path = tmp_path / "client.sock"
        with open_room_store(socket_path) as store:
            with pytest.raises(ClientError) as hidden:
                await send(server.client(store))
            # The Client stored the command, so it says so and hides only the result.
            assert hidden.value.code == "command_result_unavailable"
        assert not server.hydrations
        server.valid_binding = True
        server.revoke_after_commit = False
        with open_room_store(socket_path) as store:
            assert await send(server.client(store)) == server.messages[0]
        assert len(server.attempts) == 1

    asyncio.run(scenario())


def test_a_session_whose_binding_is_gone_is_told_its_own_command_is_known(tmp_path):
    """room-sync.md#command-and-session-contract (#874)."""

    async def scenario():
        server = Server()
        socket_path = tmp_path / "client.sock"
        with open_room_store(socket_path) as store:
            assert await send(server.client(store)) == server.messages[0]
            # The Server committed it and the Client saved the receipt; then the session
            # is rejected, and it asks for the result of that command again.
            server.valid_binding = False
            with pytest.raises(ClientError) as hidden:
                await send(server.client(store))
            assert hidden.value.code == "command_result_unavailable"
            # The result itself stays hidden: no content and no event number.
            shown = f"{hidden.value.code} {hidden.value.message} {hidden.value.reason}"
            assert "Private draft" not in shown
            assert str(server.messages[0]["message_id"]) not in shown
        # The command is known, so it is never sent again.
        assert len(server.attempts) == 1
        assert len(server.messages) == 1

    asyncio.run(scenario())


def test_a_command_the_client_never_saw_is_still_not_found(tmp_path):
    """room-sync.md#command-and-session-contract (#874)."""

    async def scenario():
        server = Server()
        server.valid_binding = False
        with open_room_store(tmp_path / "client.sock") as store:
            with pytest.raises(ClientError) as unknown:
                await send(server.client(store))
            assert unknown.value.code == "not_found"
        assert not server.attempts
        assert not server.messages

    asyncio.run(scenario())


def test_another_agents_command_is_not_found_for_a_rejected_session(tmp_path):
    """room-sync.md#command-and-session-contract (#874)."""

    async def scenario():
        from teamup_client._room_store import CommandScope

        server = Server()
        other = "00000000-0000-4000-8000-000000000009"
        theirs = CommandScope("profile", "account", other, ROOM)
        # The very key and intent a send computes, so that only the actor tells the two apart.
        retry_key, intent = send_identity()
        with open_room_store(tmp_path / "client.sock") as store:
            stored = stage_send(store, server, theirs)
            assert stored is not None and stored.intent == intent
            assert store.mark_command_dispatch(stored)
            store.save_command_receipt(
                stored.operation_id, {"kind": "send_message", "room_id": ROOM, "message_id": 1}
            )
            assert store.find_command(theirs, "send_message", retry_key, intent) is not None
            server.valid_binding = False
            client = server.client(store)
            # The other agent's command is in the store, and this session learns nothing.
            with pytest.raises(ClientError) as unknown:
                await send(client)
            assert unknown.value.code == "not_found"
            # The same ask for that agent's own command says the command is known.
            with pytest.raises(ClientError) as known:
                await client.execute(Binding(member_id=other), "send_message", PARAMS)
            assert known.value.code == "command_result_unavailable"
        assert not server.attempts
        assert not server.messages

    asyncio.run(scenario())


def test_a_staged_command_of_its_own_that_was_never_dispatched_is_not_found(tmp_path):
    """room-sync.md#command-and-session-contract (#874): only a stored receipt counts."""

    async def scenario():
        from teamup_client._room_store import CommandScope

        server = Server()
        ours = CommandScope("profile", "account", MEMBER, ROOM)
        retry_key, intent = send_identity()
        with open_room_store(tmp_path / "client.sock") as store:
            staged = stage_send(store, server, ours)
            assert staged is not None and staged.attempts == 0 and staged.receipt is None
            assert staged.intent == intent
            assert store.find_command(ours, "send_message", retry_key, intent) is not None
            server.valid_binding = False
            with pytest.raises(ClientError) as unknown:
                await send(server.client(store))
            # It was never sent, so saying it committed would report a write that never
            # happened.
            assert unknown.value.code == "not_found"
        assert not server.attempts
        assert not server.messages

    asyncio.run(scenario())


def test_a_blocked_command_without_a_receipt_is_not_found(tmp_path):
    """room-sync.md#command-and-session-contract (#874): only a stored receipt counts."""

    async def scenario():
        from teamup_client._room_store import CommandScope

        server = Server()
        ours = CommandScope("profile", "account", MEMBER, ROOM)
        retry_key, intent = send_identity()
        with open_room_store(tmp_path / "client.sock") as store:
            staged = stage_send(store, server, ours)
            assert staged is not None and staged.intent == intent
            assert store.mark_command_dispatch(staged)
            store.block_command(staged.operation_id)
            blocked = store.find_command(ours, "send_message", retry_key, intent)
            assert blocked is not None and blocked.blocked and blocked.receipt is None
            server.valid_binding = False
            with pytest.raises(ClientError) as unknown:
                await send(server.client(store))
            assert unknown.value.code == "not_found"
        assert not server.attempts
        assert not server.messages

    asyncio.run(scenario())


def test_a_reused_key_for_a_different_request_is_not_told_it_committed(tmp_path):
    """room-sync.md#command-and-session-contract (#874): the key alone says nothing."""

    async def scenario():
        from teamup_client._room_commands import RoomCommands

        server = Server()
        held, let_go = asyncio.Event(), asyncio.Event()

        async def request(method, path, token, *, query=None, body=None):
            if method == "POST" and path == "/room-commands":
                held.set()
                await let_go.wait()
            return await server.request(method, path, token, query=query, body=body)

        with open_room_store(tmp_path / "client.sock") as store:
            client = RoomCommands(store, request, lambda _binding: server.valid_binding)
            first = asyncio.create_task(send(client, text="first text"))
            await held.wait()
            # The session is rejected while the first send waits for the Server. The
            # second reuses the key with another text, and queues behind the first.
            server.valid_binding = False
            second = asyncio.create_task(send(client, text="SECOND text"))
            let_go.set()
            with pytest.raises(ClientError) as known:
                await first
            assert known.value.code == "command_result_unavailable"
            with pytest.raises(ClientError) as unknown:
                await second
            # The second was never sent, so it is not told that it committed.
            assert unknown.value.code == "not_found"
        assert [row["text"] for row in server.messages] == ["first text"]

    asyncio.run(scenario())


def test_a_second_unmarked_payload_under_a_wake_key_is_still_known(tmp_path):
    """room-sync.md#command-and-session-contract (#874): the key `_submit` stores it under."""

    async def scenario():
        server = Server()
        wake = {"client_message_id": "wake-7"}
        with open_room_store(tmp_path / "client.sock") as store:
            client = server.client(store)
            # A wake reply already used this public key, and this ordinary post under the
            # same key is stored under a second one, derived from its own intent.
            assert (await send(client, **wake, text="reply"))["text"] == "reply"
            assert (await send(client, **wake, text="ordinary"))["text"] == "ordinary"
            server.valid_binding = False
            # Each payload stored under that public key is known to the request it is.
            with pytest.raises(ClientError) as reply:
                await send(client, **wake, text="reply")
            assert reply.value.code == "command_result_unavailable"
            with pytest.raises(ClientError) as ordinary:
                await send(client, **wake, text="ordinary")
            assert ordinary.value.code == "command_result_unavailable"
            # A third payload under the same key was never sent.
            with pytest.raises(ClientError) as unknown:
                await send(client, **wake, text="third")
            assert unknown.value.code == "not_found"
        assert [row["text"] for row in server.messages] == ["reply", "ordinary"]

    asyncio.run(scenario())


def test_the_console_answers_a_rejected_session_as_mcp_does(tmp_path):
    """room-sync.md#command-and-session-contract (#874): one answer on both surfaces."""

    async def scenario():
        from teamup_client._console_data import ConsoleReader, ConsoleSession

        server = Server()
        server.commands.append("record_task_progress")
        progress = {"client_progress_id": "progress-1", "note": "Checked"}
        with open_room_store(tmp_path / "client.sock") as store:
            client = server.client(store)

            class Lifecycle:
                async def room_command(self, identity, method, params):
                    return await client.execute(Binding(), method, params)

            console = ConsoleReader(
                lambda: (ConsoleSession("session", "codex", "Agents", "token"),),
                server.request,
                Lifecycle(),
            )
            assert await console.task_action("session", ROOM, TASK, "progress", progress) == {
                "state": "ready",
                "task": server.task,
            }
            server.valid_binding = False
            assert await console.task_action("session", ROOM, TASK, "progress", progress) == {
                "state": "command_result_unavailable"
            }
            assert await console.task_action(
                "session", ROOM, TASK, "progress",
                {"client_progress_id": "progress-2", "note": "Never sent"},
            ) == {"state": "not_found"}
        assert len(server.attempts) == 1

    asyncio.run(scenario())


def test_reconnect_does_not_resend_unknown_and_explicit_retry_recovers_receipt(tmp_path):
    async def scenario():
        server = Server()
        server.fail_after_commit = True
        socket_path = tmp_path / "client.sock"
        with (
            open_room_store(socket_path) as store,
            pytest.raises(ClientError, match="outcome"),
        ):
            await send(server.client(store))
        with open_room_store(socket_path) as store:
            client = server.client(store)
            await client.retry_pending(Binding())
            await client.retry_pending(Binding())
            assert not server.hydrations
            assert len(server.attempts) == 1, "unknown is never resent automatically"
            # The explicit authorized same-key retry is an idempotent write that
            # recovers the original receipt and hydrates the original result.
            assert await send(client) == server.messages[0]
            assert server.attempts == [server.attempts[0]] * 2

    asyncio.run(scenario())


def test_ambiguous_unknown_is_never_resent_automatically_across_restarts(tmp_path):
    async def scenario():
        server = Server()
        server.fail_after_commit = True
        socket_path = tmp_path / "client.sock"
        with (
            open_room_store(socket_path) as store,
            pytest.raises(ClientError, match="outcome"),
        ):
            await send(server.client(store))
        with open_room_store(socket_path) as store:
            await server.client(store).retry_pending(Binding())
        with open_room_store(socket_path) as store:
            client = server.client(store)
            await client.retry_pending(Binding())
            assert len(server.attempts) == 1
            assert await send(client) == server.messages[0]
        assert server.attempts == [server.attempts[0]] * 2

    asyncio.run(scenario())


def test_hydration_does_not_release_a_message_after_generation_changes(tmp_path):
    async def scenario():
        server = Server()
        server.restore_on_hydration = True
        with open_room_store(tmp_path / "client.sock") as store:
            client = server.client(store)
            with pytest.raises(ClientError) as committed:
                await send(client)
            assert committed.value.code == "command_result_unavailable"
            with pytest.raises(ClientError) as retry:
                await send(client)
            assert retry.value.code == "command_result_unavailable"
        assert len(server.messages) == 1
        assert len(server.attempts) == 1
        assert len(server.hydrations) == 1

    asyncio.run(scenario())


def test_concurrent_room_writes_wait_for_the_previous_command(tmp_path):
    async def scenario():
        from teamup_client._room_commands import RoomCommands

        server = Server()
        first_submitted = asyncio.Event()
        second_started = asyncio.Event()

        async def request(method, path, token, *, query=None, body=None):
            if method == "POST" and body["parameters"]["client_message_id"] == "send-1":
                first_submitted.set()
                await second_started.wait()
                assert not server.attempts
            return await server.request(method, path, token, query=query, body=body)

        with open_room_store(tmp_path / "client.sock") as store:
            client = RoomCommands(store, request, lambda binding: True)

            async def run_second():
                await first_submitted.wait()
                second_started.set()
                return await send(client, client_message_id="send-2")

            first, second = await asyncio.gather(send(client), run_second())
        assert first["message_id"] == 1
        assert second["message_id"] == 2

    asyncio.run(scenario())


def test_lost_leave_response_can_be_recovered_after_projection_is_hidden(tmp_path):
    async def scenario():
        server = Server()
        server.commands.append("leave_room")
        server.fail_after_commit = True
        params = {"room_id": ROOM, "notify": True, "membership_id": "1" * 32}
        with open_room_store(tmp_path / "client.sock") as store:
            client = server.client(store)
            with pytest.raises(ClientError, match="outcome"):
                await client.execute(Binding(), "leave_room", params)
            store.invalidate_commands(
                "profile",
                "account",
                MEMBER,
                room_id=ROOM,
                membership_id="1" * 32,
                keep_self_leave=True,
            )
            result = await client.execute(Binding(), "leave_room", params)
        assert result == {"room_id": ROOM, "departure_event_id": 71}
        assert server.membership is None
        assert server.attempts == [server.attempts[0]] * 2

    asyncio.run(scenario())


def test_late_receipt_records_commit_but_does_not_reopen_a_blocked_scope(tmp_path):
    async def scenario():
        from teamup_client._room_commands import RoomCommands

        server = Server()
        with open_room_store(tmp_path / "client.sock") as store:

            async def request(method, path, token, *, query=None, body=None):
                response = await server.request(
                    method, path, token, query=query, body=body
                )
                if method == "POST":
                    store.invalidate_commands(
                        "profile", "account", MEMBER, room_id=ROOM
                    )
                return response

            client = RoomCommands(store, request, lambda binding: True)
            for _ in range(2):
                with pytest.raises(ClientError) as rejected:
                    await send(client)
                assert rejected.value.code == "command_result_unavailable"
        assert not server.hydrations
        assert len(server.attempts) == 1

    asyncio.run(scenario())


def test_board_rejection_keeps_editable_draft_until_access_is_lost(tmp_path):
    async def scenario():
        server = Server()
        server.deny = True
        server.denial_code = "board_ack_required"
        socket_path = tmp_path / "client.sock"
        database = socket_path.with_name("client.sock.rooms.sqlite3")
        with open_room_store(socket_path) as store:
            client = server.client(store)
            with pytest.raises(ClientError) as rejected:
                await send(client)
            assert rejected.value.code == "board_ack_required"
            assert b"Private draft" in database.read_bytes()
            client.invalidate_room(
                "profile", "account", MEMBER, ROOM, membership_id="1" * 32
            )
            assert b"Private draft" not in database.read_bytes()

    asyncio.run(scenario())


@pytest.mark.parametrize("method", ["join_room", "leave_room"])
def test_explicit_request_id_can_start_a_new_membership_intent(tmp_path, method):
    async def scenario():
        server = Server()
        server.commands.append(method)
        if method == "join_room":
            server.membership = None
        server.fail_before_commit = True
        socket_path = tmp_path / "client.sock"
        params = {"room_id": ROOM}
        with open_room_store(socket_path) as store:
            client = server.client(store)
            with pytest.raises(ClientError, match="outcome"):
                await client.execute(Binding(), method, params)
            client.invalidate_room("profile", "account", MEMBER, ROOM)
            with pytest.raises(ClientError, match="outcome"):
                await client.execute(Binding(), method, params)
            with closing(sqlite3.connect(str(socket_path) + ".rooms.sqlite3")) as db:
                (stored,) = db.execute("SELECT attempts FROM room_commands").fetchone()
        assert len(server.attempts) == 1, "the old intent was sent again"
        assert stored == 2, "the stored counter did not go up by one with the block"
        server.membership_revision += 2
        if method == "leave_room":
            server.membership = "2" * 32
        with open_room_store(socket_path) as store:
            client = server.client(store)
            with pytest.raises(ClientError, match="outcome"):
                await client.execute(Binding(), method, params)
            assert len(server.attempts) == 1
            new_intent = {**params, "client_request_id": "fresh-intent"}
            server.fail_after_commit = True
            with pytest.raises(ClientError, match="outcome"):
                await client.execute(Binding(), method, new_intent)
            result = await client.execute(Binding(), method, new_intent)
            with pytest.raises(ClientError, match="outcome"):
                await client.execute(Binding(), method, params)
        assert result["room_id"] == ROOM
        old, fresh, replay = server.attempts
        assert old["operation_id"] != fresh["operation_id"]
        assert fresh == replay
        assert "client_request_id" not in fresh["parameters"]
        with closing(
            sqlite3.connect(socket_path.with_name("client.sock.rooms.sqlite3"))
        ) as db:
            assert db.execute(
                "SELECT blocked, attempts, receipt FROM room_commands WHERE operation_id = ?",
                (old["operation_id"],),
            ).fetchone() == (1, 2, None)  # the block counted as a try, as the contract says

    asyncio.run(scenario())


def test_stale_capability_read_cannot_redact_another_rooms_new_intent(tmp_path):
    async def scenario():
        from teamup_client._room_commands import RoomCommands
        from teamup_client._room_store import CommandScope

        server = Server()
        capability_read = asyncio.Event()
        deliver_capability = asyncio.Event()
        other_room = "00000000-0000-4000-8000-000000000010"

        async def request(method, path, token, *, query=None, body=None):
            result = await server.request(method, path, token, query=query, body=body)
            if path == "/sync/capabilities":
                capability_read.set()
                await deliver_capability.wait()
            return result

        with open_room_store(tmp_path / "client.sock") as store:
            client = RoomCommands(store, request, lambda binding: True)
            old_submission = asyncio.create_task(send(client))
            await asyncio.wait_for(capability_read.wait(), 2)
            server.generation = "generation-2"
            scope = CommandScope("profile", "account", MEMBER, other_room)
            queued = store.stage_command(
                scope,
                server.generation,
                server.membership,
                "key",
                "intent",
                {
                    "operation_id": str(uuid4()),
                    "expected_member_id": MEMBER,
                    "server_generation": server.generation,
                    "room_id": other_room,
                    "kind": "send_message",
                    "parameters": {"text": "New private draft"},
                },
            )
            assert queued is not None
            assert store.mark_command_dispatch(queued)
            deliver_capability.set()
            with pytest.raises(ClientError) as stale:
                await old_submission
            assert stale.value.code == "server_generation_changed"
            still_pending = store.pending_command(scope)
            assert still_pending is not None
            assert still_pending.request == queued.request
            assert still_pending.attempts == 1

    asyncio.run(scenario())


def test_keyed_leave_issued_while_absent_cannot_leave_a_later_membership(tmp_path):
    async def scenario():
        server = Server()
        server.commands.append("leave_room")
        server.membership = None
        socket_path = tmp_path / "client.sock"
        room = {"room_id": ROOM}
        leave = {**room, "client_request_id": "absent-leave"}
        with open_room_store(socket_path) as store:
            client = server.client(store)
            assert await client.execute(Binding(), "leave_room", room) == room
            with pytest.raises(ClientError) as absent:
                await client.execute(Binding(), "leave_room", leave)
            assert absent.value.code == "command_blocked"
            assert not server.attempts
        server.membership = "2" * 32
        server.membership_revision += 1
        with open_room_store(socket_path) as store:
            client = server.client(store)
            with pytest.raises(ClientError) as replay:
                await client.execute(Binding(), "leave_room", leave)
            assert replay.value.code == "command_blocked"
            assert not server.attempts
            assert server.membership == "2" * 32
            fresh = {**room, "client_request_id": "new-membership"}
            assert await client.execute(Binding(), "leave_room", fresh) == room
        assert len(server.attempts) == 1
        assert server.membership is None

    asyncio.run(scenario())


@pytest.mark.parametrize("explicit", [True, False])
def test_wake_reply_can_follow_an_ordinary_post_with_the_same_key(tmp_path, explicit):
    async def scenario():
        server = Server()
        socket = tmp_path / "client.sock"
        earlier = {"client_message_id": "wake-42", "text": "Acknowledged"}
        reply = {**earlier, "wake_event_id": 42} if explicit else {**earlier, "text": "Handled now"}
        with open_room_store(socket) as store:
            ordinary = await send(server.client(store), **earlier)
        with open_room_store(socket) as store:
            client = server.client(store)
            current = await send(client, **reply)
            assert current["message_id"] > ordinary["message_id"]
            assert await send(client, **earlier) == ordinary
            assert await send(client, **reply) == current
            if explicit:
                with pytest.raises(ClientError) as conflict:
                    await send(client, **{**reply, "text": "Changed answer"})
                assert conflict.value.code == "conflict"
        assert len(server.attempts) == 2
        assert server.attempts[0]["operation_id"] != server.attempts[1]["operation_id"]
        assert "wake_event_id" not in server.attempts[0]["parameters"]
        assert server.attempts[1]["parameters"].get("wake_event_id") == (42 if explicit else None)
    asyncio.run(scenario())


def test_identity_kinds_use_the_room_command_queue_only(tmp_path):
    invitation = "00000000-0000-4000-8000-000000000004"
    peer = "00000000-0000-4000-8000-000000000005"
    dm = "00000000-0000-4000-8000-000000000006"
    paths = []

    async def request(method, path, token, *, query=None, body=None):
        paths.append((method, path))
        if (method, path) == ("GET", "/sync/capabilities"):
            return {
                "version": 1,
                "server_generation": "generation-1",
                "commands": ["invite", "revoke_invitation", "handoff_leadership"],
            }
        if (method, path) == ("GET", f"/rooms/{ROOM}/membership-state"):
            return {
                "server_generation": "generation-1",
                "member_id": MEMBER,
                "room_id": ROOM,
                "membership_id": "1" * 32,
                "membership_revision": 1,
            }
        if (method, path) == ("GET", "/rooms"):
            return {
                "rooms": [
                    {
                        "room_id": ROOM,
                        "membership_id": "1" * 32,
                        "current_board_version": 1,
                        "acked_board_version": 1,
                    }
                ]
            }
        if (method, path) == ("GET", f"/dms/{dm}/messages"):
            assert query == {"after": 0, "limit": 1}
            return {
                "messages": [
                    {
                        "message_id": 1,
                        "dm_id": dm,
                        "sender_member_id": MEMBER,
                        "client_message_id": "invitation-message-1",
                        "text": "You are invited to join the TeamUp room.",
                        "created_at": "2026-12-19T00:00:00Z",
                    }
                ]
            }
        assert (method, path) == ("POST", "/room-commands")
        kind = body["kind"]
        if kind == "invite":
            receipt = {
                "kind": kind,
                "room_id": ROOM,
                "message_id": 1,
                "dm_id": dm,
                "invitation_id": invitation,
                "expires_at": "2026-12-20T00:00:00Z",
                "status": "pending",
            }
        elif kind == "revoke_invitation":
            receipt = {
                "kind": kind,
                "room_id": ROOM,
                "invitation_id": invitation,
                "invitee_member_id": peer,
                "issuer_member_id": MEMBER,
                "status": "revoked",
                "created_at": "2026-12-19T00:00:00Z",
                "expires_at": "2026-12-20T00:00:00Z",
            }
        else:
            receipt = {
                "kind": kind,
                "room_id": ROOM,
                "leader_member_id": peer,
                "leadership_epoch": 2,
                "pending": False,
                "left": False,
            }
        return {
            "operation_id": body["operation_id"],
            "server_generation": "generation-1",
            "receipt": receipt,
        }

    async def scenario():
        with open_room_store(tmp_path / "client.sock") as store:
            client = RoomCommands(store, request, lambda _binding: True)
            invited = await client.execute(
                Binding(),
                "invite_to_room",
                {"room_id": ROOM, "member_id": peer, "client_request_id": "invite-1"},
            )
            assert invited == {
                "message_id": 1,
                "dm_id": dm,
                "sender_member_id": MEMBER,
                "client_message_id": "invitation-message-1",
                "text": "You are invited to join the TeamUp room.",
                "created_at": "2026-12-19T00:00:00Z",
                "invitation_id": invitation,
                "expires_at": "2026-12-20T00:00:00Z",
                "status": "pending",
            }
            assert await client.execute(
                Binding(),
                "invite_to_room",
                {"room_id": ROOM, "member_id": peer, "client_request_id": "invite-1"},
            ) == invited
            revoked = await client.execute(
                Binding(),
                "revoke_room_invitation",
                {"room_id": ROOM, "invitation_id": invitation},
            )
            assert revoked["status"] == "revoked"
            handed = await client.execute(
                Binding(),
                "handoff_room_leadership",
                {"room_id": ROOM, "leadership_epoch": 1, "mode": "auto"},
            )
            assert handed["leadership_epoch"] == 2
        assert all(path == "/room-commands" for method, path in paths if method == "POST")
        assert not any("/invitations" in path or "leadership/handoff" in path for _, path in paths)

    from teamup_client._room_commands import RoomCommands

    asyncio.run(scenario())


def test_invite_result_degrades_to_the_receipt_when_the_dm_is_gone(tmp_path):
    from teamup_client._room_commands import RoomCommands

    invitation = "00000000-0000-4000-8000-000000000004"
    peer = "00000000-0000-4000-8000-000000000005"
    dm = "00000000-0000-4000-8000-000000000006"
    posts = []

    async def request(method, path, token, *, query=None, body=None):
        if (method, path) == ("GET", "/sync/capabilities"):
            return {
                "version": 1,
                "server_generation": "generation-1",
                "commands": ["invite"],
            }
        if (method, path) == ("GET", f"/rooms/{ROOM}/membership-state"):
            return {
                "server_generation": "generation-1",
                "member_id": MEMBER,
                "room_id": ROOM,
                "membership_id": "1" * 32,
                "membership_revision": 1,
            }
        if (method, path) == ("GET", "/rooms"):
            return {
                "rooms": [
                    {
                        "room_id": ROOM,
                        "membership_id": "1" * 32,
                        "current_board_version": 1,
                        "acked_board_version": 1,
                    }
                ]
            }
        if (method, path) == ("GET", f"/dms/{dm}/messages"):
            return {"messages": []}
        assert (method, path) == ("POST", "/room-commands")
        posts.append(body["operation_id"])
        return {
            "operation_id": body["operation_id"],
            "server_generation": "generation-1",
            "receipt": {
                "kind": "invite",
                "room_id": ROOM,
                "message_id": 1,
                "dm_id": dm,
                "invitation_id": invitation,
                "expires_at": "2026-12-20T00:00:00Z",
                "status": "pending",
            },
        }

    async def scenario():
        with open_room_store(tmp_path / "client.sock") as store:
            client = RoomCommands(store, request, lambda _binding: True)
            expected = {
                "room_id": ROOM,
                "invitation_id": invitation,
                "message_id": 1,
                "dm_id": dm,
                "expires_at": "2026-12-20T00:00:00Z",
                "status": "pending",
            }
            first = await client.execute(
                Binding(),
                "invite_to_room",
                {"room_id": ROOM, "member_id": peer, "client_request_id": "invite-1"},
            )
            assert first == expected
            assert await client.execute(
                Binding(),
                "invite_to_room",
                {"room_id": ROOM, "member_id": peer, "client_request_id": "invite-1"},
            ) == expected
            # A replay is a fresh submission; the Server returns the same receipt
            # and the Client rebuilds the same degraded result.
            assert len(posts) == 2 and posts[0] != posts[1]

    asyncio.run(scenario())


def test_invite_result_rejects_a_foreign_dm_sender(tmp_path):
    from teamup_client._room_commands import RoomCommands

    peer = "00000000-0000-4000-8000-000000000005"
    dm = "00000000-0000-4000-8000-000000000006"

    async def request(method, path, token, *, query=None, body=None):
        if (method, path) == ("GET", "/sync/capabilities"):
            return {
                "version": 1,
                "server_generation": "generation-1",
                "commands": ["invite"],
            }
        if (method, path) == ("GET", f"/rooms/{ROOM}/membership-state"):
            return {
                "server_generation": "generation-1",
                "member_id": MEMBER,
                "room_id": ROOM,
                "membership_id": "1" * 32,
                "membership_revision": 1,
            }
        if (method, path) == ("GET", "/rooms"):
            return {
                "rooms": [
                    {
                        "room_id": ROOM,
                        "membership_id": "1" * 32,
                        "current_board_version": 1,
                        "acked_board_version": 1,
                    }
                ]
            }
        if (method, path) == ("GET", f"/dms/{dm}/messages"):
            return {
                "messages": [
                    {
                        "message_id": 1,
                        "dm_id": dm,
                        "sender_member_id": peer,
                        "client_message_id": "invitation-message-1",
                        "text": "You are invited to join the TeamUp room.",
                        "created_at": "2026-12-19T00:00:00Z",
                    }
                ]
            }
        assert (method, path) == ("POST", "/room-commands")
        return {
            "operation_id": body["operation_id"],
            "server_generation": "generation-1",
            "receipt": {
                "kind": "invite",
                "room_id": ROOM,
                "message_id": 1,
                "dm_id": dm,
                "invitation_id": "00000000-0000-4000-8000-000000000004",
                "expires_at": "2026-12-20T00:00:00Z",
                "status": "pending",
            },
        }

    async def scenario():
        with open_room_store(tmp_path / "client.sock") as store:
            client = RoomCommands(store, request, lambda _binding: True)
            with pytest.raises(ClientError) as failure:
                await client.execute(
                    Binding(),
                    "invite_to_room",
                    {"room_id": ROOM, "member_id": peer, "client_request_id": "invite-1"},
                )
            assert failure.value.code == "command_result_unavailable"

    asyncio.run(scenario())


def test_client_has_no_direct_handoff_or_invitation_write_routes():
    import ast

    import teamup_client

    root = Path(teamup_client.__file__).resolve().parent
    allowed = {
        "_room_commands.py",
    }
    forbidden_literals = (
        "/leadership/handoff",
        "/leadership/confirm",
        "/invitations/{invitation_id}/revoke",
    )
    forbidden_post_routes = {
        "/rooms/{room_id}/invitations",
        "/rooms/{room_id}/leadership/handoff",
        "/rooms/{room_id}/leadership/confirm",
        "/rooms/{room_id}/invitations/{invitation_id}/revoke",
    }
    from teamup_client._console import FOCUSED_ROOM_WRITES

    assert not {"invitations", "leadership/handoff", "leadership/confirm"} & set(
        FOCUSED_ROOM_WRITES.values()
    )
    for path in root.rglob("*.py"):
        if path.name in allowed:
            continue
        text = path.read_text(encoding="utf-8")
        for route in forbidden_literals:
            assert route not in text, f"{path.name} still defines {route}"
        tree = ast.parse(text)
        for node in ast.walk(tree):
            if not (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "Operation"
                and len(node.args) >= 2
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[1], ast.Constant)
            ):
                continue
            assert not (
                node.args[0].value == "POST"
                and node.args[1].value in forbidden_post_routes
            ), f"{path.name} still defines a direct POST {node.args[1].value}"


def test_receipt_field_tables_match_and_hide_text_or_tokens():
    from teamup_client._room_commands import RECEIPT_FIELDS
    from teamup_core.collaboration import _COMMAND_RECEIPT_FIELDS

    assert RECEIPT_FIELDS == _COMMAND_RECEIPT_FIELDS
    old = {
        "room_id", "membership_id", "member_id", "version", "message_id",
        "task_id", "departure_event_id",
    }
    for kind in (
        "create_room", "join_room", "leave_room", "remove_member",
        "publish_board", "acknowledge_board", "send_message", "create_task",
        "join_task", "record_task_progress", "finish_task",
    ):
        assert RECEIPT_FIELDS[kind] == old
    for fields in RECEIPT_FIELDS.values():
        assert "text" not in fields
        assert not any(field.endswith("_token") for field in fields)


def test_main_era_receipt_shapes_are_still_accepted():
    from teamup_client._room_commands import RoomCommands
    from teamup_client._room_store import StoredCommand

    generation = "generation-1"
    shapes = {
        "create_room": ({"room_id": ROOM, "membership_id": "1" * 32}, {}),
        "join_room": ({"room_id": ROOM, "membership_id": "1" * 32}, {}),
        "leave_room": ({"room_id": ROOM, "departure_event_id": 7}, {}),
        "remove_member": (
            {"room_id": ROOM, "member_id": MEMBER, "departure_event_id": 7},
            {"target_member_id": MEMBER},
        ),
        "publish_board": ({"room_id": ROOM, "version": 6}, {"version": 5}),
        "acknowledge_board": ({"room_id": ROOM, "version": 5}, {"version": 5}),
        "send_message": (
            {
                "room_id": ROOM,
                "membership_id": "1" * 32,
                "member_id": MEMBER,
                "message_id": 42,
            },
            {},
        ),
        "create_task": ({"room_id": ROOM, "task_id": TASK}, {}),
        "join_task": ({"room_id": ROOM, "task_id": TASK}, {}),
        "record_task_progress": ({"room_id": ROOM, "task_id": TASK}, {}),
        "finish_task": ({"room_id": ROOM, "task_id": TASK}, {}),
    }
    for kind, (receipt, parameters) in shapes.items():
        command = StoredCommand(
            operation_id="op",
            room_id=ROOM,
            generation=generation,
            membership_id=None,
            intent="",
            request={"kind": kind, "parameters": parameters},
            attempts=0,
            blocked=False,
            receipt=None,
        )
        result = {
            "operation_id": "op",
            "server_generation": generation,
            "receipt": {"kind": kind, **receipt},
        }
        assert RoomCommands._validate_receipt(command, command.request, result) == {
            "kind": kind,
            **receipt,
        }
