"""Local message controls over the session connection (#1001, step 2, part A).

Contract: docs/modules/room-sync.md, "Local message controls (step 2)", and
docs/modules/mcp-client-v1.md, "Local message controls", at
c81c192801d47cb4c07e9c1c80dd30891ca34594 (pull request 1016). Part A adds the probe
``message_controls``, ``message_status`` for a chat and the owner's ``messages`` list and
``message-status``. Everything here goes through the outer interfaces only: the Client
process over its socket with a session envelope or the owner credential, against a real
Server behind a relay that can drop one reply. Nothing contacts the Server for a control.

The cases here: the probe per caller; a chat's own message after a lost reply and after the
recovery; another chat, a replacement chat and a wrong reference; reconnect and restart
against takeover; the owner's two lists with nothing private in them or in the log. The rows
"Clearly unsent message waits across upgrade without chat origin" and "Legacy message with
no remaining session" need a row written by the v0.5.3 store; they are in the store-level
file of this part, not here.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from threading import Event

import pytest
from teamup_client.ipc import ClientError, call

from tests.contract.backend_parity.private_release_helpers import fixture_directory
from tests.integration.test_loop import Developer, wait_for
from tests.integration.test_lost_reply import (
    _prepare,
    _relay,
    _stack,
    _visible,
)

SESSION = {"id": "test-agent", "kind": "claude-code"}
OTHER = {"id": "other-agent", "kind": "claude-code"}
TEXT = "the private draft of the chat"
KEY = "draft-4100"


def _call_as(sender, key, method, params=None, session=None):
    return asyncio.run(call(sender.socket_path, key, method, params or {}, session))


def _call(sender, method, params=None, session=None):
    return asyncio.run(
        call(sender.socket_path, sender.binding_key, method, params or {}, session)
    )


def _owner(sender, method, params=None):
    """The owner credential of the same profile, without a session object."""
    from teamup_client._config import owner_key, read_config

    key = owner_key(read_config(sender.config_path))
    return asyncio.run(call(sender.socket_path, key, method, params or {}))


def _epoch(sender):
    """The binding epoch the Client reports for the bound session."""
    status = _call(sender, "binding_status")
    found = []

    def walk(value):
        if isinstance(value, dict):
            for name, item in value.items():
                if name == "binding_epoch":
                    found.append(item)
                else:
                    walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)

    walk(status)
    assert found, status
    return max(found)


def _takeover(sender):
    """The owner gives the member to the session again: a new incarnation of the chat."""
    member_id = _call(sender, "binding_status")["bound_member"]["member_id"]
    _owner(
        sender,
        "bind_session",
        {"harness_instance_id": "desktop", "session_key": "test-agent", "member_id": member_id, "owner_override": True, "force": True, "connect_wake": False},
    )


def _status(sender, session=SESSION, key=KEY, room=None):
    return _call(
        sender, "message_status", {"room_id": room, "client_message_id": key}, session
    )


def _message(room):
    return {"room_id": room, "text": TEXT, "client_message_id": KEY}


def test_the_probe_lists_only_the_methods_of_part_a_for_each_caller():
    with fixture_directory() as directory, _relay("send_message", False) as relay:
        sender = Developer(Path(directory), "alice", relay.server_port)
        with _stack(Path(directory), 1, sender, relay) as (api, _child, _reads):
            _prepare(api, sender, "send_message")
            assert _call(sender, "message_controls", session=SESSION) == {
                "methods": ["message_status"]
            }
            listed = _owner(sender, "message_controls")["methods"]
            assert "messages" in listed and "message_status" in listed
            assert not {"withdraw_message", "stop_trying"} & set(listed), (
                "part A advertises no action of B or C"
            )
            assert _call(sender, "message_controls") == {"methods": []}, (
                "a binding key without a session is no chat"
            )
            wait_for(
                lambda: {"/v1/members/me", "/v1/events"} <= _reads, _child, timeout=20
            )


def test_a_chat_asks_about_its_own_message_after_a_lost_reply_and_after_the_recovery():
    """Lost Server reply: the status is unknown with a reference and the slot held; after the
    chat's explicit retry returned the receipt, the status is confirmed."""
    with fixture_directory() as directory, _relay("send_message", True) as relay:
        sender = Developer(Path(directory), "alice", relay.server_port)
        root = Path(directory)
        with _stack(root, 1, sender, relay) as (api, _child, _reads):
            params = _prepare(api, sender, "send_message")
            room = params["room_id"]
            with pytest.raises(ClientError) as lost:
                _call(sender, "send_message", _message(room), SESSION)
            assert lost.value.code == "command_outcome_unknown"
            status = _status(sender, room=room)
            assert status["state"] == "unknown" and status["holds_slot"] is True
            assert status["operation_ref"] and status["operation_ref"] != KEY
            assert (
                status["can_retry"] is True
                and status["can_withdraw"] is False
                and status["can_stop_trying"] is False
            )
            assert (
                "text" not in status
                and KEY not in json.dumps(status)
                and TEXT not in json.dumps(status)
            )
            _call(
                sender, "send_message", _message(room), SESSION
            )  # the explicit retry replays the receipt
            assert _status(sender, room=room)["state"] == "confirmed"
            assert (
                len(relay.posts) == 2
                and _visible(api, sender, {**params, "text": TEXT}) != []
            )


def test_another_chat_a_replacement_chat_and_a_wrong_reference_get_not_found():
    with fixture_directory() as directory, _relay("send_message", True) as relay:
        sender = Developer(Path(directory), "alice", relay.server_port)
        with _stack(Path(directory), 1, sender, relay) as (api, _child, _reads):
            params = _prepare(api, sender, "send_message")
            room = params["room_id"]
            with pytest.raises(ClientError):
                _call(sender, "send_message", _message(room), SESSION)
            # Another chat's session id on this binding is not this chat: it gets no answer about
            # the message. (An authorized second install of the same member cannot be written
            # into this profile, whose binding secrets must be unique; that case is in the
            # store-level file.) A binding key without a session is no chat either.
            for session in (OTHER, None, {"id": "test-agent", "kind": "desktop"}):
                with pytest.raises(ClientError) as no_chat:
                    _status(sender, session=session, room=room)
                assert no_chat.value.code in {
                    "not_found",
                    "unauthorized",
                    "invalid_request",
                }
            with pytest.raises(ClientError) as wrong:
                _status(sender, key="wake-9999", room=room)
            assert wrong.value.code == "not_found"
            with pytest.raises(ClientError) as wrong_ref:
                _owner(
                    sender,
                    "message_status",
                    {"operation_ref": "00000000-0000-4000-8000-000000000000"},
                )
            assert wrong_ref.value.code == "not_found"


class _TwoSessions:
    """One Client with two real, approved sessions, behind the relay that drops one reply.

    ``Installation`` (tests/scenarios/_binding_handoff.py) is the existing setup with real
    sessions: both sessions reach one Client over its install key, and the second takes the
    member over with ``connect_binding`` and ``force``. The owner is signed in with a real
    account before the Client starts, and so before its restart: the Client reads the account
    from its profile on every start, and a takeover needs it. The relay of test_lost_reply
    stands in front, so the Client reaches the Server through it.
    """

    def __init__(self, relay, boot=1):
        from uuid import uuid4

        self.relay = relay
        self.boot = boot
        self.first_thread = str(uuid4())
        self.second_thread = str(uuid4())

    async def __aenter__(self):
        from contextlib import AsyncExitStack
        from types import SimpleNamespace

        from tests.integration.test_loop import private_data_dir, seed_accounts
        from tests.integration.test_lost_reply import _server
        from tests.scenarios._binding_handoff import Installation
        from tests.scenarios._stack import Workspace, new_secret
        from tests.server.src.teamup_server.test_contract import confirm, enroll, join

        stack = self._stack = AsyncExitStack()
        try:
            workspace = Workspace()
            stack.callback(workspace.close)
            through = SimpleNamespace(
                url=f"http://127.0.0.1:{self.relay.server_port}",
                tls=None,
                bin_dir=None,
            )
            client = self.client = Installation(
                workspace, "alice", through, new_secret()
            )
            seed_accounts(private_data_dir(workspace.root) / "server.sqlite3", client)
            api = self.api = stack.enter_context(
                _server(workspace.root, self.boot, client)
            )
            self._stopping = Event()
            self.reads = set()
            self.relay.boot = api, self.reads, self._stopping
            stack.callback(self._stopping.set)
            client.start()
            stack.callback(client.stop)
            self.first = await stack.enter_async_context(
                client.session(thread=self.first_thread)
            )
            self.second = await stack.enter_async_context(
                client.session(thread=self.second_thread)
            )
            member = await self.first(
                "register", name="Sender", description="Tests local message controls."
            )
            self.member = member["member_id"]
            room = self.room = (await self.first("create_room", name="Fixture"))[
                "room_id"
            ]
            board = await self.first("get_board", room_id=room)
            await self.first("ack_board", room_id=room, version=board["version"])
            assert enroll(api, "reader", owner="bob").status_code == 200
            path = f"/rooms/{room}"
            join(api, "reader", path)
            confirm(api, "reader", path)
            status = await self.second("binding_status")
            assert status["bound_member"] is None, (
                "the second session starts without a member"
            )
            assert self.member in {
                row["member_id"] for row in status["account_members"]
            }, "the second session is not an approved session of the owner's account"
        except BaseException:
            # A failed setup leaves no Server, Client or session behind.
            await stack.aclose()
            raise
        return self

    async def __aexit__(self, *exc):
        await self._stack.aclose()

    async def restart(self):
        """The Client restarts; each call of a session opens its own connection to it."""
        self.client.stop()
        reads = self.reads = set()
        self.relay.boot = self.api, reads, self._stopping
        self.client.start()
        await asyncio.to_thread(
            wait_for, lambda: {"/v1/members/me", "/v1/events"} <= reads, timeout=20
        )


def test_a_reconnect_and_a_restart_keep_the_right_and_a_takeover_ends_it():
    with _relay("send_message", True) as relay:

        async def run():
            async with _TwoSessions(relay) as sessions:
                room, first, second = sessions.room, sessions.first, sessions.second
                status = {"room_id": room, "client_message_id": KEY}
                await first(
                    "send_message",
                    error="command_outcome_unknown",
                    room_id=room,
                    text=TEXT,
                    client_message_id=KEY,
                )
                reference = (await first("message_status", **status))["operation_ref"]
                # A reconnect: the same chat's session connects again under its session id.
                async with sessions.client.session(
                    thread=sessions.first_thread
                ) as reconnected:
                    again = await reconnected("message_status", **status)
                assert again["operation_ref"] == reference
                # The Client restarts.
                await sessions.restart()
                assert (await first("message_status", **status))["operation_ref"] == reference
                # A takeover: the second session takes the member over, which changes the
                # incarnation. The predecessor's right ends, and the replacement chat cannot
                # see the predecessor's message.
                before = (await first("binding_status"))["bound_member"]["binding_epoch"]
                taken = await second(
                    "connect_binding",
                    member_id=sessions.member,
                    force=True,
                    connect_wake=False,
                )
                assert taken["binding_epoch"] > before, "the incarnation did not change"
                await first("message_status", error="not_found", **status)
                await second("message_status", error="not_found", **status)
                sends = [
                    request
                    for request, _reply in relay.posts
                    if request["parameters"].get("client_message_id") == KEY
                ]
                assert len(sends) == 1, "the takeover sent the message again"
                visible = _visible(sessions.api, sessions.client, {"room_id": room, "text": TEXT})
                assert len(visible) == 1, "more than one message on the Server"

        asyncio.run(run())


def test_the_owner_sees_a_departed_chat_and_old_rows_without_anything_private(tmp_path):
    with fixture_directory() as directory, _relay("send_message", True) as relay:
        sender = Developer(Path(directory), "alice", relay.server_port)
        with _stack(Path(directory), 1, sender, relay) as (api, _child, _reads):
            params = _prepare(api, sender, "send_message")
            room = params["room_id"]
            with pytest.raises(ClientError):
                _call(sender, "send_message", _message(room), SESSION)
            listed = _owner(
                sender,
                "messages",
                {"harness_instance_id": "desktop", "session_key": "test-agent"},
            )
            rows = [row for row in listed["messages"] if row["room_id"] == room]
            assert len(rows) == 1
            row = rows[0]
            assert (
                row["state"] == "unknown"
                and row["origin_known"] is True
                and row["operation_ref"]
            )
            assert row["binding_epoch"] is not None and row["created_at"].endswith("Z")
            dumped = json.dumps(listed)
            for forbidden in (
                TEXT,
                KEY,
                "client_message_id",
                "text",
                str(sender.socket_path),
            ):
                assert forbidden not in dumped, forbidden
            # The list by member holds only work without a recorded chat: this member's row
            # has a chat, so it is not there; the member is verified and has no such work.
            assert _owner(sender, "messages", {"member_id": row["member_id"]}) == {"messages": []}
            # A member that cannot be verified as the owner's is not_found, not an empty list.
            with pytest.raises(ClientError) as unverified_member:
                _owner(sender, "messages", {"member_id": "00000000-0000-4000-8000-000000000001"})
            assert unverified_member.value.code == "not_found"
            with pytest.raises(ClientError) as unverified:
                asyncio.run(
                    call(
                        sender.socket_path,
                        "not-the-owner-key",
                        "messages",
                        {"member_id": row["member_id"]},
                    )
                )
            assert unverified.value.code == "unauthorized"
            log = sender.log.read_text(encoding="utf-8", errors="replace")
            assert (
                TEXT not in log and KEY not in log and row["operation_ref"] not in log
            )


def _learn_scope(sender, api, room):
    """Send one message with the current Client and read the scope, generation and membership
    it stored, so that a row written by the v0.5.3 store has the same scope."""
    import sqlite3
    from contextlib import closing

    _call(
        sender,
        "send_message",
        {"room_id": room, "text": "scope probe", "client_message_id": "draft-scope"},
        SESSION,
    )
    with closing(sqlite3.connect(str(sender.socket_path) + ".rooms.sqlite3")) as db:
        db.row_factory = sqlite3.Row
        row = db.execute(
            "SELECT * FROM room_commands WHERE kind='send_message'"
        ).fetchone()
    return (
        json.loads(row["actor"]),
        row["generation"],
        row["membership_id"],
        row["request"],
    )


def _older_store():
    """The Client v0.5.3's room store module, from the copy kept as test data; its relative
    imports resolve against the real package, as they did in the older Client."""
    import importlib.util

    path = (
        Path(__file__).resolve().parents[1]
        / "client/shared/src/teamup_client/legacy/room_store_v0_5_3.py"
    )
    spec = importlib.util.spec_from_file_location(
        "teamup_client._room_store_v0_5_3", path
    )
    module = importlib.util.module_from_spec(spec)
    module.__package__ = "teamup_client"
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _old_row(sender, actor, generation, membership_id, room, key, *, blocked=False):
    """A message row as the Client v0.5.3 wrote it: no origin, in a database of that version."""

    old = _older_store()
    database = Path(str(sender.socket_path) + ".rooms.sqlite3")
    database.unlink(missing_ok=True)
    scope = old.CommandScope(actor[0], actor[1], actor[2], room)
    body = {
        "operation_id": "0f0e0d0c-0b0a-4c9d-8e7f-000000000001",
        "expected_member_id": actor[2],
        "server_generation": generation,
        "kind": "send_message",
        "room_id": room,
        "parameters": {
            "membership_id": membership_id,
            "expected_board_version": 1,
            "client_message_id": key,
            "text": TEXT,
        },
    }
    with old.open_room_store(sender.socket_path) as store:
        staged = store.stage_command(
            scope, generation, membership_id, key, "intent-of-" + key, body
        )
        if blocked:
            store.block_command(staged.operation_id, redact=False)
    return staged.operation_id


def test_a_message_written_before_the_update_waits_and_is_sent_once_without_chat_controls():
    """Row: "Clearly unsent message waits across upgrade without chat origin". The Client
    v0.5.3 stored it; the current Client upgrades the database and sends it once when
    eligible, with the same checks as step 1. The chat has no controls for it."""
    with fixture_directory() as directory, _relay("send_message", False) as relay:
        sender = Developer(Path(directory), "alice", relay.server_port)
        with _stack(Path(directory), 1, sender, relay) as (api, child, reads):
            params = _prepare(api, sender, "send_message")
            room = params["room_id"]
            actor, generation, membership_id, _request = _learn_scope(sender, api, room)
        operation = _old_row(sender, actor, generation, membership_id, room, KEY)
        with _stack(Path(directory), 2, sender, relay) as (api, child, reads):
            wait_for(
                lambda: {"/v1/members/me", "/v1/events", "/v1/inbox"} <= reads,
                child,
                timeout=20,
            )
            wait_for(
                lambda: _visible(api, sender, {"room_id": room, "text": TEXT}) != [],
                child,
                timeout=20,
            )
            assert len(_visible(api, sender, {"room_id": room, "text": TEXT})) == 1, (
                "sent more than once"
            )
            sends = [
                request
                for request, _reply in relay.posts
                if request["kind"] == "send_message"
                and request["parameters"].get("client_message_id") == KEY
            ]
            assert len(sends) == 1 and sends[0]["operation_id"] == operation
            with pytest.raises(ClientError) as no_control:
                _status(sender, room=room)
            assert no_control.value.code == "not_found", (
                "a row without origin gave the chat a control"
            )


def test_legacy_work_without_a_session_is_found_by_the_owner_by_member():
    """Row: "Legacy message with no remaining session". A blocked row of the v0.5.3 Client has
    no chat; the verified owner finds it by member with no origin and no action, and an
    unverified owner gets not_found."""
    with fixture_directory() as directory, _relay("send_message", False) as relay:
        sender = Developer(Path(directory), "alice", relay.server_port)
        with _stack(Path(directory), 1, sender, relay) as (api, child, reads):
            params = _prepare(api, sender, "send_message")
            room = params["room_id"]
            actor, generation, membership_id, _request = _learn_scope(sender, api, room)
        _old_row(sender, actor, generation, membership_id, room, KEY, blocked=True)
        with _stack(Path(directory), 2, sender, relay) as (api, child, reads):
            wait_for(
                lambda: {"/v1/members/me", "/v1/events"} <= reads, child, timeout=20
            )
            listed = _owner(sender, "messages", {"member_id": actor[2]})
            rows = [row for row in listed["messages"] if row["room_id"] == room]
            assert len(rows) == 1
            row = rows[0]
            assert row["origin_known"] is False and row["operation_ref"], (
                "a proven legacy row gets a reference"
            )
            assert (
                row["holds_slot"] is False
                and row["can_retry"] is False
                and row["can_withdraw"] is False
                and row["can_stop_trying"] is False
            )
            assert row["reason"] == "legacy_unclassified", "no sixth state: this is a reason"
            assert row["state"] == "refused", "the old row shows no dispatch attempt"
            for forbidden in (TEXT, KEY, "client_message_id", "text"):
                assert forbidden not in json.dumps(listed), forbidden
            # A wrong owner credential is unauthorized, exactly; it never sees the rows.
            with pytest.raises(ClientError) as unverified:
                asyncio.run(
                    call(
                        sender.socket_path,
                        "not-the-owner-key",
                        "messages",
                        {"member_id": actor[2]},
                    )
                )
            assert unverified.value.code == "unauthorized"
            assert TEXT not in unverified.value.message


def test_two_refusals_an_older_writer_left_without_a_link_give_no_reference_and_no_action():
    """An older Client wrote two reviewable refusals for one key and did not link them. The
    verified owner sees both rows, without references and with all three permission flags
    false; a reference asked for by the owner is not_found; and a later eligible submission
    of the same key from the chat can still take the key."""
    with fixture_directory() as directory, _relay("send_message", False) as relay:
        sender = Developer(Path(directory), "alice", relay.server_port)
        with _stack(Path(directory), 1, sender, relay) as (api, child, reads):
            params = _prepare(api, sender, "send_message")
            room = params["room_id"]
            actor, generation, membership_id, _request = _learn_scope(sender, api, room)
        # Two rows of the v0.5.3 store for one key, each refused for a Board reason, unlinked.
        old = _older_store()
        database = Path(str(sender.socket_path) + ".rooms.sqlite3")
        database.unlink(missing_ok=True)
        scope = old.CommandScope(actor[0], actor[1], actor[2], room)
        with old.open_room_store(sender.socket_path) as store:
            for n, code in enumerate(("board_ack_required", "board_read_required"), 1):
                body = {
                    "operation_id": f"0f0e0d0c-0b0a-4c9d-8e7f-{n:012d}",
                    "expected_member_id": actor[2],
                    "server_generation": generation,
                    "kind": "send_message",
                    "room_id": room,
                    "parameters": {
                        "membership_id": membership_id,
                        "expected_board_version": n,
                        "client_message_id": KEY,
                        "text": TEXT,
                    },
                }
                staged = store.stage_command(
                    scope, generation, membership_id, KEY, f"intent-{n}", body
                )
                store.mark_command_dispatch(staged)
                assert store.reject_command(staged.operation_id, code)
        with _stack(Path(directory), 2, sender, relay) as (api, child, reads):
            wait_for(
                lambda: {"/v1/members/me", "/v1/events"} <= reads, child, timeout=20
            )
            listed = _owner(sender, "messages", {"member_id": actor[2]})
            rows = [row for row in listed["messages"] if row["room_id"] == room]
            assert len(rows) == 2, "the owner does not see both rows of the gap"
            for row in rows:
                assert row["operation_ref"] is None, (
                    "a row of an unlinked chain got a reference"
                )
                assert (
                    row["can_retry"] is False
                    and row["can_withdraw"] is False
                    and row["can_stop_trying"] is False
                )
                assert row["state"] == "refused"
            assert TEXT not in json.dumps(listed) and KEY not in json.dumps(listed)
            # Nothing is sent by itself, and the chat can take the key with a fresh submission.
            assert all(
                request["parameters"].get("client_message_id") != KEY
                for request, _reply in relay.posts
            )
            board = _call(sender, "get_board", {"room_id": room})
            _call(sender, "ack_board", {"room_id": room, "version": board["version"]})
            sent = _call(
                sender,
                "send_message",
                {"room_id": room, "text": TEXT, "client_message_id": KEY},
                SESSION,
            )
            assert sent["room_id"] == room
            again = _owner(sender, "messages", {"member_id": actor[2]})
            assert [
                row["state"]
                for row in again["messages"]
                if row["room_id"] == room and row["state"] != "refused"
            ] == [], "a confirmed message is still listed as unfinished"


def test_the_same_members_new_session_retries_the_identical_request_and_gets_only_the_original_result():
    """room-sync.md, "Chat": one chat sends with a key; a new chat of the same member takes it
    over and sends the identical request with the same key. It recovers the original result,
    the Server has one message, and it receives no reference and no action flag of the earlier
    chat."""
    with _relay("send_message", True) as relay:

        async def run():
            async with _TwoSessions(relay) as sessions:
                room, first, second = sessions.room, sessions.first, sessions.second
                message = {"room_id": room, "text": TEXT, "client_message_id": KEY}
                status = {"room_id": room, "client_message_id": KEY}
                await first("send_message", error="command_outcome_unknown", **message)
                earlier = await first("message_status", **status)
                assert earlier["operation_ref"] and earlier["state"] == "unknown"
                # The second session takes the member over: the earlier chat's incarnation ends.
                before = (await first("binding_status"))["bound_member"]["binding_epoch"]
                taken = await second(
                    "connect_binding",
                    member_id=sessions.member,
                    force=True,
                    connect_wake=False,
                )
                assert taken["binding_epoch"] > before, "the incarnation did not change before the retry"
                await second("message_status", error="not_found", **status)
                recovered = await second("send_message", **message)
                assert recovered["room_id"] == room and recovered["text"] == TEXT, "not the original result"
                for foreign in ("operation_ref", "can_retry", "can_withdraw", "can_stop_trying", "holds_slot", "state", "reason"):
                    assert foreign not in recovered, f"the recovered result carries {foreign} of the earlier chat"
                sends = [request for request, _reply in relay.posts if request["parameters"].get("client_message_id") == KEY]
                assert len(sends) == 2 and sends[1]["operation_id"] == sends[0]["operation_id"], "not the same operation"
                visible = _visible(sessions.api, sessions.client, {"room_id": room, "text": TEXT})
                assert len(visible) == 1, "more than one message on the Server"
                await second("message_status", error="not_found", **status)

        asyncio.run(run())


def test_a_takeover_back_to_the_same_session_id_at_a_higher_epoch_keeps_the_reference_hidden():
    """room-sync.md, "Chat": the session ID alone is not the origin. The first chat sends with a
    key, the second takes the member over, and the first takes it back under its own session ID
    at a higher epoch. It still gets no reference of its earlier incarnation, and neither does
    the second chat."""
    with _relay("send_message", True) as relay:

        async def run():
            async with _TwoSessions(relay) as sessions:
                room, first, second = sessions.room, sessions.first, sessions.second
                status = {"room_id": room, "client_message_id": KEY}
                take = {
                    "member_id": sessions.member,
                    "force": True,
                    "connect_wake": False,
                }
                await first(
                    "send_message",
                    error="command_outcome_unknown",
                    room_id=room,
                    text=TEXT,
                    client_message_id=KEY,
                )
                assert (await first("message_status", **status))["operation_ref"]
                # The second session takes the member over.
                before = (await first("binding_status"))["bound_member"]["binding_epoch"]
                taken = await second("connect_binding", **take)
                assert taken["binding_epoch"] > before, "the incarnation did not change"
                # The Server fences the member after a forced takeover, so the first session
                # cannot take it back at once.
                await first("connect_binding", error="binding_cooldown", **take)
                await asyncio.sleep(taken["cooldown_remaining_seconds"] + 1)
                # The first session takes the member back under its own session ID.
                back = await first("connect_binding", **take)
                assert back["binding_epoch"] > taken["binding_epoch"], "the epoch did not rise again"
                state = await first("binding_status")
                assert state["session"]["session_key"] == sessions.first_thread, (
                    "not the original session ID"
                )
                assert state["bound_member"]["binding_epoch"] == back["binding_epoch"]
                # The old reference stays hidden: the same session ID at a higher epoch.
                await first("message_status", error="not_found", **status)
                await second("message_status", error="not_found", **status)
                sends = [
                    request
                    for request, _reply in relay.posts
                    if request["parameters"].get("client_message_id") == KEY
                ]
                assert len(sends) == 1, "the take-back sent the message again"
                visible = _visible(sessions.api, sessions.client, {"room_id": room, "text": TEXT})
                assert len(visible) == 1, "more than one message on the Server"

        asyncio.run(run())


# --- A room whose creator has a real account: the sender is its trusted leader ---------------------------


def _leader_stack(directory, sender, relay, boot):
    """The sender gets a real account before the Server starts (as ``seed_accounts`` does), so
    that the room it creates has it as the trusted leader; the Server of test_lost_reply keeps
    its database at ``server.sqlite3``."""
    from tests.integration.test_loop import private_data_dir, seed_accounts

    seed_accounts(private_data_dir(Path(directory)) / "server.sqlite3", sender)
    return _stack(Path(directory), boot, sender, relay)


def _member_token(sender):
    """The sender's member credential; with its account behind it the sender is the room's
    trusted leader."""
    return json.loads(sender.config_path.read_text(encoding="utf-8"))["bindings"][0]["member_token"]


class _RequestGate:
    """Stands between the relay and the Server: a ``send_message`` request waits here until
    the test opens the gate, so that the Board can change before the Server sees it."""

    def __init__(self, api):
        self.api = api
        self.arrived = Event()
        self.open = Event()

    def request(self, method, path, **kwargs):
        import json as _json

        body = kwargs.get("content")
        if method == "POST" and path == "/v1/room-commands" and body and _json.loads(body).get("kind") == "send_message":
            self.arrived.set()
            assert self.open.wait(30), "the gate never opened"
        return self.api.request(method, path, **kwargs)

    def __getattr__(self, name):
        return getattr(self.api, name)


def _refuse_for_the_board(sender, api, room, relay):
    """Send in a thread; the request waits at the gate before the Server; the room's leader
    changes the Board through the Server's route meanwhile; the request is then let through
    and refused for the stale Board, a reviewable refusal. The chat acknowledges the Board
    afterwards."""
    from threading import Thread

    api, reads, stopping = relay.boot
    gate = _RequestGate(api)
    relay.boot = (gate, reads, stopping)
    outcome = {}

    def send():
        try:
            outcome["result"] = _call(sender, "send_message", {"room_id": room, "text": TEXT, "client_message_id": KEY}, SESSION)
        except ClientError as error:
            outcome["error"] = error

    thread = Thread(target=send, daemon=True)
    thread.start()
    try:
        assert gate.arrived.wait(20), "the send never reached the gate"
        current = _call(sender, "get_board", {"room_id": room})["version"]
        published = api.post(f"/v1/rooms/{room}/board", headers={"Authorization": "Bearer " + _member_token(sender)}, json={"version": current, "rules": "Changed", "protocol": "Changed"})
        assert published.status_code == 200, published.text
        assert _call(sender, "get_board", {"room_id": room})["version"] > current, "the Board change is not committed before the send reaches the Server"
    finally:
        gate.open.set()
        relay.boot = (api, reads, stopping)
        thread.join(30)
    board = _call(sender, "get_board", {"room_id": room})
    _call(sender, "ack_board", {"room_id": room, "version": board["version"]})
    return outcome.get("error")


def test_two_board_refusals_with_a_complete_chain_select_only_the_successor():
    """Row: "Two successive Board refusals with a complete chain". Each refusal keeps the
    draft; the chat's resubmission with the same key links the rows; the status selects only
    the successor, and the earlier reference answers not_found."""
    with fixture_directory() as directory, _relay("send_message", False) as relay:
        sender = Developer(Path(directory), "alice", relay.server_port)
        with _leader_stack(directory, sender, relay, 1) as (api, _child, _reads):
            params = _prepare(api, sender, "send_message")
            room = params["room_id"]
            first = _refuse_for_the_board(sender, api, room, relay)
            assert isinstance(first, ClientError) and first.code in {"board_ack_required", "board_read_required", "conflict"}, first
            status = _status(sender, room=room)
            assert status["state"] == "refused" and status["operation_ref"]
            earlier = status["operation_ref"]
            second = _refuse_for_the_board(sender, api, room, relay)
            assert isinstance(second, ClientError) and second.code in {"board_ack_required", "board_read_required", "conflict"}, second
            status = _status(sender, room=room)
            successor = status["operation_ref"]
            assert status["state"] == "refused" and successor and successor != earlier, "the status did not move to the successor"
            with pytest.raises(ClientError) as superseded:
                _owner(sender, "message_status", {"operation_ref": earlier})
            assert superseded.value.code == "not_found", "the superseded reference still selects a row"
            selected = _owner(sender, "message_status", {"operation_ref": successor})
            assert selected["operation_ref"] == successor and selected["state"] == "refused", "the owner's status does not select the successor"
            # The earlier refusal has lost its text to the successor; only one row keeps it.
            with closing(sqlite3.connect(str(sender.socket_path) + ".rooms.sqlite3")) as db:
                kept = db.execute("SELECT count(*) FROM room_commands WHERE retry_key IS NOT NULL AND request IS NOT NULL").fetchone()[0]
            assert kept == 1
