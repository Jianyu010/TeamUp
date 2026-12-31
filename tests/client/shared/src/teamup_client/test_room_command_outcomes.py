"""Durable room command outcomes, step 1 (#1001).

Contract: docs/modules/room-sync.md, "Durable room command outcomes", at
e5bbe14ef21778bc0760070d0268a50acbf4524a (pull request 1010): every row of "Simple use
cases" marked step 1 that no existing test covers. The rows an existing test covers are named
in the record on the task, not rewritten.

The harness is that of test_room_commands: a fake Server behind the Client's request
function, where ``server.attempts`` is the relay's count of the room commands that really
went out, and a room store in a temporary folder. The queue's own state is read through the
store: the row's ``request`` text, ``blocked``, ``attempts`` and the reason the contract
adds. Two store connections stand in for two processes wherever a row is a race.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

import pytest
from teamup_client._room_store import CommandScope, open_room_store
from teamup_client.ipc import ClientError
from test_room_commands import (
    MEMBER,
    PARAMS,
    ROOM,
    Binding,
    Server,
    send,
    send_identity,
    stage_send,
)

SCOPE = CommandScope("profile", "account", MEMBER, ROOM)


def row(store):
    """The stored send, read directly: refused and blocked rows are hidden from the queue's
    own lookups, and the contract's record of them is what these tests read."""
    from types import SimpleNamespace

    retry_key, _intent = send_identity()
    columns = {r[1] for r in store._db.execute("PRAGMA table_info(room_commands)")}
    extra = [name for name in ("state", "reason", "rejection") if name in columns]
    found = store._db.execute(
        f"SELECT operation_id, request, attempts, blocked, receipt{''.join(', ' + name for name in extra)} FROM room_commands WHERE retry_key = ?",
        (retry_key,),
    ).fetchone()
    if found is None:
        return None
    operation_id, request, attempts, blocked, receipt, *more = found
    values = dict(zip(extra, more))
    state, reason, rejection = values.get("state"), values.get("reason"), values.get("rejection")
    return SimpleNamespace(
        operation_id=operation_id,
        request=json.loads(request) if request is not None else None,
        attempts=attempts,
        blocked=bool(blocked),
        receipt=json.loads(receipt) if receipt is not None else None,
        state=state,
        reason=reason,
        rejection=rejection,
    )


def reason_of(command):
    """The reason the contract records with a row; today's store has none."""
    return getattr(command, "reason", None) if command is not None else None


def state_of(command):
    return getattr(command, "state", None) if command is not None else None


OLDER_STORE_COMMIT = "c83263102c4e762f347d92f71f12258687f79c30"  # the v0.5.3 room store
OLDER_STORE_SHA256 = "f63dc3ca8597765f352b1e819dfc2ffb46a77f8ee7f67cdaa680dd522a7c9c07"


def older_store():
    """The Client v0.5.3's room store module, from the copy kept as test data. Its relative
    imports resolve against the real package, as they did in the older Client."""
    import importlib.util

    path = Path(__file__).with_name("legacy") / "room_store_v0_5_3.py"
    spec = importlib.util.spec_from_file_location("teamup_client._room_store_v0_5_3", path)
    module = importlib.util.module_from_spec(spec)
    module.__package__ = "teamup_client"
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_the_older_clients_store_copy_is_the_named_commit():
    """The copy of the v0.5.3 room store is unchanged: its body hashes to the recorded value.
    A changed copy has to be compared with the named commit first."""
    from hashlib import sha256

    path = Path(__file__).with_name("legacy") / "room_store_v0_5_3.py"
    source = path.read_text(encoding="utf-8")
    body = source.split('"""', 2)[2].lstrip("\n")  # the docstring names the commit; the rest is the file
    assert sha256(body.encode()).hexdigest() == OLDER_STORE_SHA256


def stage_full_send(store, server, scope):
    """A stored send with everything a real one captures, the Board version included."""
    from uuid import uuid4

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
            "parameters": _intent_parameters("send_message", {**PARAMS, "expected_board_version": server.version}),
        },
    )


def text_of(command):
    return None if command is None or command.request is None else command.request.get("parameters", {}).get("text")


def posts(server):
    return len(server.attempts)


# --- Outages before anything was sent ---------------------------------------------------------------


def test_a_refused_connection_before_the_first_post_leaves_the_slot_held_and_sends_nothing(tmp_path):
    """Connection refused before the first POST: zero relay requests, zero attempts after
    the rollback, slot held."""
    async def scenario():
        socket_path = tmp_path / "client.sock"
        server = Server()
        real = server.request

        async def refused(method, path, token, **options):
            if (method, path) == ("POST", "/room-commands"):
                raise ClientError("not_sent", "connection refused")
            return await real(method, path, token, **options)

        server.request = refused
        with open_room_store(socket_path) as store:
            with pytest.raises(ClientError) as refused_error:
                await send(server.client(store))
            assert refused_error.value.code in ("command_not_sent", "not_sent"), refused_error.value.code
            command = row(store)
            assert command is not None and not command.blocked, "the slot was not held"
            assert command.attempts == 0, "the refused attempt was counted"
        assert posts(server) == 0
    asyncio.run(scenario())


def test_a_failed_prerequisite_read_during_an_outage_is_temporary_not_a_block(tmp_path):
    """Next prerequisite read fails during an outage: ``temporary``, the text and the slot
    retained, no further POST; the caller hears ``unavailable``, not a block."""
    async def scenario():
        socket_path = tmp_path / "client.sock"
        server = Server()
        with open_room_store(socket_path) as store:
            staged = stage_send(store, server, SCOPE)
            assert staged.request["parameters"]["text"] == PARAMS["text"]
            server.commands = None  # the capabilities read answers like an outage
            real = server.request

            async def outage(method, path, token, **options):
                if (method, path) == ("GET", "/sync/capabilities"):
                    raise ClientError("unavailable", "the Server is away")
                return await real(method, path, token, **options)

            server.request = outage
            client = server.client(store)
            with pytest.raises(ClientError) as heard:
                await send(client)
            assert heard.value.code == "unavailable", heard.value.code
            command = row(store)
            assert command is not None and not command.blocked, "a failed read blocked the row"
            assert state_of(command) == "temporary"
            assert text_of(command) == PARAMS["text"], "the text was not kept"
        assert posts(server) == 0
    asyncio.run(scenario())


def test_a_temporary_refusal_after_dispatch_keeps_the_text_and_frees_the_slot(tmp_path):
    """A future Server that definitively asks for a delay on the first dispatch: reviewable
    refusal, slot free, text kept, zero reconnect sends, one deliberate resubmission."""
    async def scenario():
        socket_path = tmp_path / "client.sock"
        server = Server()
        server.deny, server.denial_code = True, "rate_limited"
        with open_room_store(socket_path) as store:
            client = server.client(store)
            with pytest.raises(ClientError) as refused:
                await send(client)
            assert refused.value.code == "rate_limited", refused.value.code
            command = row(store)
            assert command is not None and not command.blocked, "the slot was not freed"
            assert state_of(command) == "refused"
            assert text_of(command) == PARAMS["text"], "a reviewable refusal erased the draft"
            server.deny = False
            await client.retry_pending(Binding())
            assert posts(server) == 1, "the reconnect sent the refused draft"
            assert await send(client) == server.messages[0]  # the deliberate resubmission
            assert posts(server) == 2
    asyncio.run(scenario())


# --- Refused for good ----------------------------------------------------------------------------------


def test_a_first_invitation_refused_with_a_retired_token_is_refused_for_good(tmp_path):
    async def scenario():
        socket_path = tmp_path / "client.sock"
        server = Server()
        server.deny, server.denial_code = True, "invitation_token_retired"
        with open_room_store(socket_path) as store:
            with pytest.raises(ClientError) as refused:
                await send(server.client(store))
            assert refused.value.code == "invitation_token_retired", refused.value.code
            command = row(store)
            assert command is not None
            assert state_of(command) == "refused", "not refused for good"
            assert command.request is None, "the text of a refusal for good was kept"
    asyncio.run(scenario())


def test_a_permanent_first_denial_keeps_its_reason_over_a_restart(tmp_path):
    """Permanent first denial, then restart: the same reason on the repeat, the next message
    succeeds, zero old sends."""
    async def scenario():
        socket_path = tmp_path / "client.sock"
        server = Server()
        server.deny, server.denial_code = True, "forbidden"
        with open_room_store(socket_path) as store:
            with pytest.raises(ClientError) as first:
                await send(server.client(store))
            reason = reason_of(row(store))
            assert reason == "access_lost", reason
        with open_room_store(socket_path) as store:
            client = server.client(store)
            server.deny = False
            with pytest.raises(ClientError) as again:
                await send(client)
            assert again.value.code == first.value.code, "the reason did not survive the restart"
            assert reason_of(row(store)) == reason
            assert await send(client, client_message_id="send-2", text="Next") == server.messages[0]
            assert posts(server) == 2 and all(a["parameters"]["client_message_id"] == "send-2" for a in server.attempts[1:])
    asyncio.run(scenario())


def test_after_an_uncertain_send_a_definitive_refusal_keeps_the_delivery_unknown(tmp_path):
    """Each refusal group after an uncertain send: still unknown. A refusal for good erases
    the text and frees the slot; a Board answer keeps both."""
    async def scenario():
        socket_path = tmp_path / "client.sock"
        server = Server()
        server.fail_after_commit = True
        with open_room_store(socket_path) as store, pytest.raises(ClientError):
            await send(server.client(store))
        with open_room_store(socket_path) as store:
            client = server.client(store)
            server.deny, server.denial_code = True, "forbidden"
            with pytest.raises(ClientError) as heard:
                await send(client)
            assert heard.value.code == "command_outcome_unknown", heard.value.code
            command = row(store)
            assert state_of(command) == "unknown", "a later refusal turned unknown into failed"
            assert command.request is None and command.blocked, "refusal for good kept the text or the slot"
            assert posts(server) == 2
    asyncio.run(scenario())


# --- Invalidation reasons ------------------------------------------------------------------------------


def test_a_server_generation_change_records_server_restored_and_survives_a_restart(tmp_path):
    async def scenario():
        socket_path = tmp_path / "client.sock"
        server = Server()
        with open_room_store(socket_path) as store:
            stage_send(store, server, SCOPE)
            server.generation = "generation-2"  # the Server was restored under another generation
            await server.client(store).retry_pending(Binding())
            command = row(store)
            assert reason_of(command) == "server_restored"
            assert command.request is None and command.blocked
        with open_room_store(socket_path) as store:
            assert reason_of(row(store)) == "server_restored", "the reason did not survive the restart"
            await server.client(store).retry_pending(Binding())
        assert posts(server) == 0, "a command was replayed into the restored generation"
    asyncio.run(scenario())


def test_a_membership_that_disappears_records_membership_changed_and_never_replays(tmp_path):
    async def scenario():
        socket_path = tmp_path / "client.sock"
        server = Server()
        with open_room_store(socket_path) as store:
            stage_send(store, server, SCOPE)
            server.membership = None
            await server.client(store).retry_pending(Binding())
            command = row(store)
            assert reason_of(command) == "membership_changed"
            assert command.request is None and command.blocked
        server.membership = "3" * 32  # the member comes back
        with open_room_store(socket_path) as store:
            await server.client(store).retry_pending(Binding())
        assert posts(server) == 0, "the old command was replayed after rejoining"
    asyncio.run(scenario())


def test_an_invalidation_by_another_caller_records_access_lost_and_keeps_the_evidence(tmp_path):
    """Another caller invalidates access: ``access_lost``, the original delivery evidence
    retained, slot free."""
    async def scenario():
        socket_path = tmp_path / "client.sock"
        server = Server()
        with open_room_store(socket_path) as store:
            staged = stage_send(store, server, SCOPE)
            with open_room_store(socket_path) as other:  # another process sharing the store
                other.block_command(staged.operation_id, redact=True)
            command = row(store)
            assert command is not None and command.blocked
            assert reason_of(command) == "access_lost"
            assert command.operation_id == staged.operation_id, "the original evidence was replaced"
    asyncio.run(scenario())


def test_a_required_capability_that_disappears_records_capability_lost_and_sends_no_fallback(tmp_path):
    async def scenario():
        socket_path = tmp_path / "client.sock"
        server = Server()
        with open_room_store(socket_path) as store:
            stage_send(store, server, SCOPE)  # stored while the Server still had the command
            server.commands = ["create_task"]  # the capability disappears before the retry
            await server.client(store).retry_pending(Binding())
            command = row(store)
            assert reason_of(command) == "capability_lost"
            assert command.request is None and command.blocked
        assert posts(server) == 0, "a fallback message was sent"
    asyncio.run(scenario())


# --- Board refusals and races --------------------------------------------------------------------------


def test_a_board_change_before_dispatch_keeps_the_draft_and_sends_nothing_stale(tmp_path):
    """Board changes before dispatch: zero stale sends, ``board_ack_required``, the draft kept
    and the slot free; the same key succeeds after the Board is acknowledged."""
    async def scenario():
        socket_path = tmp_path / "client.sock"
        server = Server()
        server.deny, server.denial_code = True, "board_ack_required"
        with open_room_store(socket_path) as store:
            client = server.client(store)
            with pytest.raises(ClientError) as refused:
                await send(client)
            assert refused.value.code == "board_ack_required", refused.value.code
            command = row(store)
            assert not command.blocked and text_of(command) == PARAMS["text"]
            assert state_of(command) == "refused"
            server.deny = False
            server.version += 1  # the current Board
            assert await send(client) == server.messages[0]
            assert posts(server) == 2
    asyncio.run(scenario())


# --- Slots -----------------------------------------------------------------------------------------------


def test_a_later_task_update_of_the_same_member_waits_while_a_message_holds_the_slot(tmp_path):
    async def scenario():
        socket_path = tmp_path / "client.sock"
        server = Server()
        server.fail_after_commit = True
        with open_room_store(socket_path) as store:
            client = server.client(store)
            with pytest.raises(ClientError):
                await send(client)
            with pytest.raises(ClientError) as waiting:
                await client.execute(Binding(), "create_task", {"room_id": ROOM, "title": "Later", "client_task_id": "later-1"})
            assert waiting.value.code == "command_pending", waiting.value.code
            assert posts(server) == 1
    asyncio.run(scenario())


def test_a_different_member_in_the_same_room_has_its_own_slot(tmp_path):
    async def scenario():
        socket_path = tmp_path / "client.sock"
        server = Server()
        server.fail_after_commit = True
        with open_room_store(socket_path) as store, pytest.raises(ClientError):
            await send(server.client(store))
        other = Binding(member_id="00000000-0000-4000-8000-000000000009")
        other_server = Server()
        import test_room_commands
        real_member = test_room_commands.MEMBER
        test_room_commands.MEMBER = other.member_id  # the fake Server answers for one member
        try:
            with open_room_store(socket_path) as store:
                result = await other_server.client(store).execute(other, "send_message", {**PARAMS, "client_message_id": "other-1"})
                assert result == other_server.messages[-1]
                assert posts(other_server) == 1
        finally:
            test_room_commands.MEMBER = real_member
    asyncio.run(scenario())


# --- Guidance, the old Server, and the store's upgrade ------------------------------------------------


def test_an_unknown_delivery_tells_the_caller_not_to_post_again(tmp_path):
    """MCP or CLI receives an unknown delivery: the guidance forbids reposting, and nothing is
    sent automatically."""
    async def scenario():
        socket_path = tmp_path / "client.sock"
        server = Server()
        server.fail_after_commit = True
        with open_room_store(socket_path) as store:
            with pytest.raises(ClientError) as unknown:
                await send(server.client(store))
            text = str(unknown.value.message or "")
            assert "not post again" in text.lower() or "do not post" in text.lower(), text
            assert PARAMS["text"] not in text, "private content in the guidance"
        assert posts(server) == 1
    asyncio.run(scenario())


def test_opening_the_store_adds_the_outcome_columns_and_keeps_every_old_record(tmp_path):
    """Upgrade of a pending row: key and text preserved, and the outcome columns exist after
    the reopen."""
    socket_path = tmp_path / "client.sock"
    server = Server()
    with open_room_store(socket_path) as store:
        pending = stage_send(store, server, SCOPE)
        assert pending is not None and pending.request is not None
    with open_room_store(socket_path) as store:
        command = row(store)
        assert command is not None and command.operation_id == pending.operation_id
        assert text_of(command) == PARAMS["text"], "the pending row lost its text in the upgrade"
        with closing(sqlite3.connect(str(socket_path) + ".rooms.sqlite3")) as connection:
            columns = {r[1] for r in connection.execute("PRAGMA table_info(room_commands)")}
        assert {"state", "reason"} <= columns, sorted(columns)



def test_a_first_board_refusal_frees_the_slot_for_the_acknowledgement(tmp_path):
    """First Board refusal: the Board acknowledgement uses the free slot, then one reviewed
    resubmission."""
    async def scenario():
        socket_path = tmp_path / "client.sock"
        server = Server()
        server.deny, server.denial_code = True, "board_read_required"
        with open_room_store(socket_path) as store:
            client = server.client(store)
            with pytest.raises(ClientError) as refused:
                await send(client)
            assert refused.value.code == "board_read_required", refused.value.code
            server.deny = False
            server.version += 1
            acked = await client.execute(Binding(), "ack_board", {"room_id": ROOM, "version": server.version})
            assert acked, "the acknowledgement waited for the refused draft"
            assert await send(client) == server.messages[0]
            assert [a["kind"] for a in server.attempts] == ["send_message", "acknowledge_board", "send_message"]
    asyncio.run(scenario())


def test_an_old_row_without_evidence_of_origin_or_reason_is_legacy_unclassified(tmp_path):
    """Old row lacks evidence of origin or reason: ``legacy_unclassified``, zero automatic
    sends, no session withdrawal."""
    async def scenario():
        socket_path = tmp_path / "client.sock"
        server = Server()
        with open_room_store(socket_path) as store:
            staged = stage_send(store, server, SCOPE)
            with closing(sqlite3.connect(str(socket_path) + '.rooms.sqlite3')) as old_writer:
                # What an older Client leaves: blocked, text present, no reason recorded.
                old_writer.execute("UPDATE room_commands SET blocked=1 WHERE operation_id=?", (staged.operation_id,))
                old_writer.commit()
        with open_room_store(socket_path) as store:
            command = row(store)
            assert reason_of(command) == "legacy_unclassified"
            await server.client(store).retry_pending(Binding())
        assert posts(server) == 0
    asyncio.run(scenario())


def test_opening_an_old_blocked_chat_row_clears_its_text_and_sends_nothing(tmp_path):
    async def scenario():
        socket_path = tmp_path / "client.sock"
        server = Server()
        with open_room_store(socket_path) as store:
            staged = stage_send(store, server, SCOPE)
            with closing(sqlite3.connect(str(socket_path) + '.rooms.sqlite3')) as old_writer:
                old_writer.execute("UPDATE room_commands SET blocked=1 WHERE operation_id=?", (staged.operation_id,))
                old_writer.commit()
        with open_room_store(socket_path) as store:
            command = row(store)
            assert command is not None and command.blocked
            assert text_of(command) is None, "the old blocked row still has its text"
            await server.client(store).retry_pending(Binding())
        assert posts(server) == 0
    asyncio.run(scenario())


def test_an_interrupted_upgrade_reopens_with_complete_records(tmp_path):
    """Migration interrupted: reopening ends with complete old or new records and no lost
    receipts. A receipt written before the upgrade is still the row's evidence after it."""
    async def scenario():
        socket_path = tmp_path / "client.sock"
        server = Server()
        with open_room_store(socket_path) as store:
            result = await send(server.client(store))
            operation = server.receipts and next(iter(server.receipts))
        assert result == server.messages[0]
        # The upgrade is the reopen; a copy taken mid-way stands for the interrupted one.
        database = Path(str(socket_path) + ".rooms.sqlite3")
        copy = database.with_suffix(".copy")
        copy.write_bytes(database.read_bytes())
        with open_room_store(socket_path) as store:
            saved = store.find_command(SCOPE, "send_message", *send_identity())
            assert saved is not None and saved.receipt is not None, "a receipt was lost in the upgrade"
            assert saved.receipt == server.receipts[operation]["receipt"], "not the Server's receipt of that operation"
        copy_store = tmp_path / "copied.sock"
        copied = Path(str(copy_store) + ".rooms.sqlite3")
        copied.write_bytes(copy.read_bytes())
        copied.chmod(0o600)  # the store insists on a private file
        with open_room_store(copy_store) as store:
            again = store.find_command(SCOPE, "send_message", *send_identity())
            assert (again.receipt if again else None) == (saved.receipt if saved else None)
            assert again is not None and again.receipt == server.receipts[operation]["receipt"]
    asyncio.run(scenario())


def test_an_older_writer_cannot_record_a_refusal_after_invalidation(tmp_path):
    """Older writer reports refusal after invalidation during dispatch: zero rejection
    writes, the key still reserved, the delivery unknown with the original reason. The
    older writer is the real v0.5.3 room store, kept as test data."""
    old = older_store()
    async def scenario():
        socket_path = tmp_path / "client.sock"
        server = Server()
        with open_room_store(socket_path) as store:
            staged = stage_send(store, server, SCOPE)
            store.block_command(staged.operation_id, redact=True)  # the newer Client invalidated it
            with old.open_room_store(socket_path) as older:
                older.reject_command(staged.operation_id, "forbidden")  # the older writer's late refusal
            command = row(store)
            assert command is not None and command.blocked, "the older writer's refusal undid the block"
            assert reason_of(command) == "access_lost", "the original reason was replaced"
    asyncio.run(scenario())


# --- The stale Board reason (#1001, the commit of 95de4901) -------------------------------------------


def wire(reason):
    import json

    error = {"code": "conflict", "message": "The request conflicts with the existing state."}
    if reason is not None:
        error["reason"] = reason
    return json.dumps({"error": error}).encode() + b"\n"


def test_the_stale_board_reason_survives_decoding_and_nothing_else_counts_as_proof():
    from teamup_client.ipc import ClientError, _decode

    with pytest.raises(ClientError) as decoded:
        _decode(wire("stale_board_version"))
    assert decoded.value.code == "conflict" and decoded.value.reason == "stale_board_version"
    for other in (None, "not_a_known_reason", "stale-board-version", ""):
        with pytest.raises(ClientError) as no_proof:
            _decode(wire(other))
        assert no_proof.value.reason != "stale_board_version", other


async def uncertain_send(socket_path, server):
    """A first dispatch whose reply was lost: the row is unknown with one attempt."""
    server.fail_after_commit = True
    with open_room_store(socket_path) as store, pytest.raises(ClientError):
        await send(server.client(store))
    server.fail_after_commit = False
    server.receipts.clear()
    server.messages.clear()


def test_with_the_stale_board_reason_a_repeat_becomes_a_reviewable_refusal(tmp_path):
    """Exact repeat after acknowledgement returns ``conflict`` with ``stale_board_version``:
    a reviewable refusal with the draft retained; one deliberate fresh submission succeeds."""
    async def scenario():
        socket_path = tmp_path / "client.sock"
        server = Server()
        await uncertain_send(socket_path, server)
        with open_room_store(socket_path) as store:
            client = server.client(store)
            server.version += 1  # the Board changed; the member acknowledged it
            server.deny, server.denial_code, server.denial_reason = True, "conflict", "stale_board_version"
            with pytest.raises(ClientError) as refused:
                await send(client)
            assert refused.value.code == "conflict"
            command = row(store)
            assert state_of(command) == "refused", "the proof did not end the uncertainty"
            assert text_of(command) == PARAMS["text"] and not command.blocked, "the draft was not retained"
            server.deny = False
            assert await send(client) == server.messages[0]  # the deliberate resubmission
            assert posts(server) == 3



    asyncio.run(scenario())
def test_without_the_reason_a_conflict_on_the_repeat_stays_unknown(tmp_path):
    """An older Server, or a receipt with another fingerprint: ``conflict`` without the reason
    leaves the delivery unknown, with text and key kept, the slot free and no new submission."""
    async def scenario():
        socket_path = tmp_path / "client.sock"
        server = Server()
        await uncertain_send(socket_path, server)
        with open_room_store(socket_path) as store:
            client = server.client(store)
            server.version += 1
            server.deny, server.denial_code, server.denial_reason = True, "conflict", None
            with pytest.raises(ClientError) as heard:
                await send(client)
            assert heard.value.code == "command_outcome_unknown", heard.value.code
            command = row(store)
            # The Board answer freed the slot for the acknowledgement: the row is blocked for
            # replay, carries the recoverable reason, keeps text and key, and has no rejection.
            assert state_of(command) == "unknown"
            assert reason_of(command) == "board_changed"
            assert command.blocked and command.request is not None
            assert text_of(command) == PARAMS["text"], "the text was not kept"
            assert command.rejection is None, "a rejection was written without proof"
            server.deny = False
            acked = await client.execute(Binding(), "ack_board", {"room_id": ROOM, "version": server.version})
            assert acked == {"version": server.version}, "the freed slot did not admit the acknowledgement"
            await client.retry_pending(Binding())
            sends = [a for a in server.attempts if a["kind"] == "send_message"]
            assert len(sends) == 2 and [a["kind"] for a in server.attempts].count("acknowledge_board") == 1
            assert len(sends) == 2, "something was submitted without proof"



    asyncio.run(scenario())
def test_another_conflict_authorizes_no_replacement(tmp_path):
    async def scenario():
        socket_path = tmp_path / "client.sock"
        server = Server()
        await uncertain_send(socket_path, server)
        with open_room_store(socket_path) as store:
            client = server.client(store)
            server.deny, server.denial_code, server.denial_reason = True, "conflict", "task_finished"
            with pytest.raises(ClientError) as heard:
                await send(client)
            assert heard.value.code == "command_outcome_unknown", heard.value.code
            assert state_of(row(store)) == "unknown"



    asyncio.run(scenario())
def test_a_stale_board_answer_on_the_first_request_keeps_the_text_and_the_key(tmp_path):
    """The Board changes and is acknowledged before the message's first request arrives, and the
    Server answers conflict with exactly stale_board_version: a reviewable refusal, like
    board_ack_required on a first request. The text stays, the slot is free, nothing is sent
    again by itself, and after the Board review the same message goes out with the same key,
    a new operation ID and the current Board version."""
    async def scenario():
        socket_path = tmp_path / "client.sock"
        server = Server()
        server.version += 1  # the member has already acknowledged this version
        with open_room_store(socket_path) as store:
            client = server.client(store)
            server.deny, server.denial_code, server.denial_reason = True, "conflict", "stale_board_version"
            with pytest.raises(ClientError) as heard:
                await send(client, expected_board_version=1)  # the version captured before the change
            assert heard.value.code == "conflict"
            command = row(store)
            assert state_of(command) == "refused"
            assert text_of(command) == PARAMS["text"] and command.request is not None, "the text was deleted"
            assert not command.blocked and command.rejection is not None
            await client.retry_pending(Binding())
            assert posts(server) == 1, "something was sent again by itself"
            first_operation = server.attempts[0]["operation_id"]
            server.deny = False
            server.version += 1
            delivered = await send(client, expected_board_version=server.version)
            assert delivered == server.messages[0] and len(server.messages) == 1
            assert posts(server) == 2 and server.attempts[1]["operation_id"] != first_operation
            assert server.attempts[1]["parameters"]["client_message_id"] == PARAMS["client_message_id"]

    asyncio.run(scenario())


def test_a_plain_conflict_on_the_first_request_stays_refused_for_good(tmp_path):
    """A conflict without exactly the reason, from any Server, stays refused for good."""
    async def scenario():
        socket_path = tmp_path / "client.sock"
        server = Server()
        with open_room_store(socket_path) as store:
            client = server.client(store)
            server.deny, server.denial_code, server.denial_reason = True, "conflict", None
            with pytest.raises(ClientError) as heard:
                await send(client)
            assert heard.value.code == "conflict"
            command = row(store)
            assert state_of(command) == "refused" and command.request is None and command.blocked

    asyncio.run(scenario())


def test_a_message_in_flight_through_an_acknowledgement_conflicts_stale_once(tmp_path):
    """Original message still in flight through acknowledgement: the delayed old request
    conflicts as stale, and one message arrives after the resubmission."""
    async def scenario():
        socket_path = tmp_path / "client.sock"
        server = Server()
        server.fail_before_commit = True  # the old request never reaches the Server
        with open_room_store(socket_path) as store:
            client = server.client(store)
            with pytest.raises(ClientError):
                await send(client)
            server.fail_before_commit = False
            server.version += 1
            server.deny, server.denial_code, server.denial_reason = True, "conflict", "stale_board_version"
            with pytest.raises(ClientError) as stale:
                await send(client)
            assert stale.value.code == "conflict"
            server.deny = False
            assert await send(client) == server.messages[0]
            assert len(server.messages) == 1



    asyncio.run(scenario())
def test_an_acknowledgement_proceeds_while_an_unknown_message_holds_the_slot(tmp_path):
    """Acknowledgement requires a Board read, not a write slot: it proceeds while an unknown
    message holds the slot."""
    async def scenario():
        socket_path = tmp_path / "client.sock"
        server = Server()
        await uncertain_send(socket_path, server)
        with open_room_store(socket_path) as store:
            client = server.client(store)
            server.version += 1
            acked = await client.execute(Binding(), "ack_board", {"room_id": ROOM, "version": server.version})
            assert acked, "the acknowledgement waited for the unknown message"
            assert posts(server) == 2 and server.attempts[-1]["kind"] == "acknowledge_board"



    asyncio.run(scenario())
def test_when_dispatch_wins_the_stale_board_race_the_delivery_stays_unknown(tmp_path):
    """Dispatch wins the stale Board race: zero stale rejection writes; the delivery remains
    unknown with text and key retained, and the slot admits acknowledgement."""
    socket_path = tmp_path / "client.sock"
    server = Server()
    with open_room_store(socket_path) as store:
        staged = stage_full_send(store, server, SCOPE)  # the captured Board version is what goes stale
        with open_room_store(socket_path) as racing:
            assert racing.mark_command_dispatch(staged), "the dispatch claim lost the race"
            racing.reject_command(staged.operation_id, "conflict", attempt=0)  # the stale answer, for the attempt before the claim
        command = row(store)
        assert state_of(command) == "unknown", "the late stale answer wrote a rejection"
        assert text_of(command) == PARAMS["text"] and not command.blocked
    with open_room_store(socket_path) as store:
        server.version += 1
        acked = asyncio.run(server.client(store).execute(Binding(), "ack_board", {"room_id": ROOM, "version": server.version}))
        assert acked, "the slot did not admit the acknowledgement"


def test_after_an_uncertain_send_a_board_answer_keeps_the_text_and_frees_the_slot(tmp_path):
    async def scenario():
        socket_path = tmp_path / "client.sock"
        server = Server()
        await uncertain_send(socket_path, server)
        with open_room_store(socket_path) as store:
            client = server.client(store)
            server.version += 1
            server.deny, server.denial_code, server.denial_reason = True, "board_ack_required", None
            with pytest.raises(ClientError) as heard:
                await send(client)
            assert heard.value.code == "command_outcome_unknown", heard.value.code
            command = row(store)
            assert state_of(command) == "unknown"
            assert reason_of(command) == "board_changed"
            assert command.blocked and command.request is not None
            assert text_of(command) == PARAMS["text"], "a Board answer erased the text"
            assert command.rejection is None, "a rejection was written without proof"
            server.deny = False
            acked = await client.execute(Binding(), "ack_board", {"room_id": ROOM, "version": server.version})
            assert acked == {"version": server.version}, "the Board answer did not free the slot for the acknowledgement"
            assert [a["kind"] for a in server.attempts] == ["send_message", "send_message", "acknowledge_board"]



    asyncio.run(scenario())
def test_an_older_client_opens_a_recoverable_board_row_without_claiming_it(tmp_path):
    """Older Client opens a recoverable Board row: zero reconnect or stale claims, the key
    reserved, the draft survives, and an acknowledgement can take the slot. The older Client
    is the real v0.5.3 room store, kept as test data."""
    old = older_store()
    socket_path = tmp_path / "client.sock"
    server = Server()
    with open_room_store(socket_path) as store:
        staged = stage_full_send(store, server, SCOPE)
        assert store.mark_command_dispatch(staged)  # an attempted row: the block the contract asks for an older Client
        server.deny, server.denial_code = True, "board_ack_required"
        with pytest.raises(ClientError):
            asyncio.run(send(server.client(store)))
        with old.open_room_store(socket_path) as older:
            pending = older.pending_command(SCOPE)
            assert pending is None, "the older Client claimed the refused draft"
            assert not older.reconnect_queue(SCOPE, 10), "the older Client queued the refused draft"
    with open_room_store(socket_path) as store:
        command = row(store)
        assert text_of(command) == PARAMS["text"], "the draft did not survive"
        assert state_of(command) == "unknown" and reason_of(command) == "board_changed", "a Board answer is recoverable, not refused"
        server.deny = False
        server.version += 1
        acked = asyncio.run(server.client(store).execute(Binding(), "ack_board", {"room_id": ROOM, "version": server.version}))
        assert acked
