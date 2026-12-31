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
from pathlib import Path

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


def test_a_reconnect_and_a_restart_keep_the_right_and_a_takeover_ends_it():
    with fixture_directory() as directory, _relay("send_message", True) as relay:
        sender = Developer(Path(directory), "alice", relay.server_port)
        root = Path(directory)
        with _stack(root, 1, sender, relay) as (api, _child, _reads):
            params = _prepare(api, sender, "send_message")
            room = params["room_id"]
            with pytest.raises(ClientError):
                _call(sender, "send_message", _message(room), SESSION)
            reference = _status(sender, room=room)["operation_ref"]
            # The same connection after a reconnect (the relay lets the stream end).
            assert _status(sender, room=room)["operation_ref"] == reference
        with _stack(root, 2, sender, relay) as (
            api,
            _child,
            _reads,
        ):  # the Client restarts
            wait_for(
                lambda: {"/v1/members/me", "/v1/events"} <= _reads, _child, timeout=20
            )
            assert _status(sender, room=room)["operation_ref"] == reference
            # A takeover: the owner connects the binding to the member again with force, which
            # changes the incarnation. The predecessor's right ends; the same session id, now a
            # replacement chat, cannot see the predecessor's message.
            member_id = _call(sender, "binding_status")["bound_member"]["member_id"]
            _owner(
                sender,
                "connect_binding",
                {"member_id": member_id, "force": True, "connect_wake": False},
            )
            with pytest.raises(ClientError) as ended:
                _status(sender, room=room)
            assert ended.value.code in {"not_found", "unauthorized"}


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
            # Work without a recorded chat: by member, with no origin and no action.
            by_member = _owner(sender, "messages", {"member_id": row["member_id"]})
            assert [r["operation_ref"] for r in by_member["messages"]] == [
                row["operation_ref"]
            ]
            assert _owner(
                sender,
                "messages",
                {"member_id": "00000000-0000-4000-8000-000000000001"},
            ) == {"messages": []}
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
