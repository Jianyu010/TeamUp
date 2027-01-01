"""The ``teamup_message_status`` tool of the MCP adapter (#1001, step 2, part A).

Contract: docs/modules/mcp-client-v1.md, "Local message controls", at
c81c192801d47cb4c07e9c1c80dd30891ca34594 (pull request 1016). Part A adds the tool with the
required parameters ``room_id`` (UUID) and ``client_message_id`` (nonblank, at most 128
characters). The adapter probes the running Client with ``message_controls`` for the calling
connection and never caches support across connections. A missing method, or an older Client
refusing the probe, is ``unsupported_capability``; a lost reply is ``unavailable``. The tool
carries the disposition as structured content and a safe text: no message text, caller key,
receipt, credentials or private path, in content or in errors.
"""

from __future__ import annotations

import asyncio

import pytest
from teamup_client.ipc import ClientError

MEMBER = "12345678-1234-4567-abcd-123456789abc"
ROOM = "11111111-2222-4333-8444-555555555555"
REF = "a4f0c2f1-6b7e-4d3a-9f1a-2b3c4d5e6f70"
DISPOSITION = {
    "state": "unknown",
    "reason": "board_changed",
    "holds_slot": True,
    "can_retry": False,
    "can_withdraw": False,
    "can_stop_trying": False,
    "operation_ref": REF,
}
SESSION = {"id": "thread", "kind": "claude-code"}


def adapter(monkeypatch, answer):
    """The adapter with a stand-in for the local connection; it returns the recorded calls."""
    from teamup_mcp import main

    calls = []

    async def call(socket, key, method, params, session):
        calls.append((method, params, session))
        result = answer(method, params) if callable(answer) else answer
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(main, "call", call)
    return calls


async def tool(name, arguments, session=SESSION):
    """A Claude Code chat: its identity comes from CLAUDE_CODE_SESSION_ID, as in a real one.
    (A ``threadId`` in the call's metadata would be a Codex chat.)"""
    import os

    from mcp.shared.memory import create_connected_server_and_client_session
    from teamup_mcp import main

    previous = os.environ.get("CLAUDE_CODE_SESSION_ID")
    os.environ["CLAUDE_CODE_SESSION_ID"] = session["id"]
    try:
        # The identity is passed explicitly: nothing in the environment may stand in for it.
        server = main.create_mcp("test.sock", "installation", claude=session)
        async with create_connected_server_and_client_session(server) as client:
            return await client.call_tool(name, arguments)
    finally:
        if previous is None:
            os.environ.pop("CLAUDE_CODE_SESSION_ID", None)
        else:
            os.environ["CLAUDE_CODE_SESSION_ID"] = previous


def test_the_tool_returns_the_disposition_and_a_safe_text(monkeypatch):
    calls = adapter(
        monkeypatch,
        lambda method, params: (
            {"methods": ["message_status"]}
            if method == "message_controls"
            else DISPOSITION
        ),
    )
    result = asyncio.run(
        tool("teamup_message_status", {"room_id": ROOM, "client_message_id": "wake-41"})
    )
    assert not result.isError
    assert result.structuredContent == DISPOSITION
    assert calls[0] == ("message_controls", {}, SESSION)
    assert calls[1] == (
        "message_status",
        {"room_id": ROOM, "client_message_id": "wake-41"},
        SESSION,
    )
    text = result.content[0].text
    assert "Delivery unknown" in text and "Do not post again" in text
    for forbidden in ("wake-41", "Private draft", REF, "text"):
        assert forbidden not in text


@pytest.mark.parametrize("older", [False, True], ids=["this-client", "older-client"])
def test_a_failed_send_carries_both_flags_as_data_and_says_the_state_in_the_text(monkeypatch, older):
    """The error of ``teamup_send_message`` carries the whole disposition as metadata. The
    text names the state in words and holds no JSON (room-sync.md, #1102). An older Client
    reports neither flag nor a reference; each missing flag counts as false (mcp-client-v1.md,
    "Results")."""
    flags = {"can_withdraw": False, "can_stop_trying": False}
    known = {k: v for k, v in DISPOSITION.items() if k not in {*flags, "operation_ref"}}
    reported = known if older else DISPOSITION
    adapter(
        monkeypatch,
        ClientError("command_outcome_unknown", "The outcome is unknown.", disposition=reported),
    )
    result = asyncio.run(
        tool("teamup_send_message", {"room_id": ROOM, "client_message_id": "wake-41", "text": "Private draft"})
    )
    assert result.isError
    assert result.meta["disposition"] == reported | flags
    text = result.content[0].text
    assert text.startswith("command_outcome_unknown:")
    assert "State: unknown." in text
    # Only a Client that gives the message a reference can also answer for its status.
    advice = "State: unknown. Check teamup_message_status before deciding whether to retry."
    assert (advice in text) is not older
    for forbidden in ("{", "holds_slot", "can_retry", *flags, REF, "operation_ref", "wake-41", "Private draft"):
        assert forbidden not in text


@pytest.mark.parametrize(("code", "state", "reason", "can_retry"), [
    ("forbidden", "refused", "access_lost", False),
    ("board_ack_required", "refused", "board_ack_required", True),
    ("unavailable", "temporary", "unavailable", True),
    ("command_not_sent", "never_sent", "not_sent", True),
    ("command_result_unavailable", "confirmed", "confirmed", False),
])
def test_only_an_unknown_send_points_to_the_status(monkeypatch, code, state, reason, can_retry):
    """In every other state the text already says what to do, and a second advice would contradict it.
    So the text is the same with and without a reference."""
    texts = []
    for reference in ({"operation_ref": REF}, {}):
        disposition = {"state": state, "reason": reason, "holds_slot": False, "can_retry": can_retry,
                       "can_withdraw": False, "can_stop_trying": False, **reference}
        adapter(monkeypatch, ClientError(code, "What the Client says.", disposition=disposition))
        result = asyncio.run(
            tool("teamup_send_message", {"room_id": ROOM, "client_message_id": "wake-41", "text": "Private draft"}))
        assert result.isError and result.meta["disposition"] == disposition
        texts.append(result.content[0].text)
    assert f"State: {state}." in texts[0]
    assert "teamup_message_status" not in texts[0]
    assert texts[0] == texts[1]


@pytest.mark.parametrize(
    "arguments",
    [
        {"room_id": ROOM},
        {"client_message_id": "wake-41"},
        {"room_id": "not-a-uuid", "client_message_id": "wake-41"},
        {"room_id": ROOM, "client_message_id": "   "},
        {"room_id": ROOM, "client_message_id": "x" * 129},
        {"room_id": ROOM, "client_message_id": "wake-41", "text": "extra"},
        {"room_id": ROOM, "client_message_id": "wake-41", "operation_ref": REF},
    ],
)
def test_wrong_parameters_are_invalid_and_reach_no_client(monkeypatch, arguments):
    calls = adapter(monkeypatch, {"methods": ["message_status"]})
    result = asyncio.run(tool("teamup_message_status", arguments))
    assert result.isError
    assert "Unknown TeamUp tool" not in result.content[0].text, (
        "the tool does not exist yet"
    )
    assert result.content[0].text.startswith("invalid_request"), result.content[0].text
    assert calls == [], calls


def test_foreign_or_missing_work_is_not_found_without_detail(monkeypatch):
    def answer(method, params):
        if method == "message_controls":
            return {"methods": ["message_status"]}
        raise ClientError("not_found", "No such operation.")

    adapter(monkeypatch, answer)
    result = asyncio.run(
        tool("teamup_message_status", {"room_id": ROOM, "client_message_id": "wake-41"})
    )
    assert result.isError
    text = result.content[0].text
    assert text.startswith("not_found") and "wake-41" not in text and REF not in text


def test_an_older_client_refusing_the_probe_means_not_supported(monkeypatch):
    def answer(method, params):
        raise ClientError("invalid_request", "Unknown method.")

    calls = adapter(monkeypatch, answer)
    result = asyncio.run(
        tool("teamup_message_status", {"room_id": ROOM, "client_message_id": "wake-41"})
    )
    assert result.isError
    assert result.content[0].text.startswith("unsupported_capability")
    assert [c[0] for c in calls] == ["message_controls"], (
        "the question was sent although the support was unknown"
    )


def test_a_lost_probe_reply_is_unavailable_and_sends_nothing(monkeypatch):
    def answer(method, params):
        if method == "message_controls":
            raise ClientError("unavailable", "No reply.")
        raise AssertionError("the question must not be sent without support")

    calls = adapter(monkeypatch, answer)
    result = asyncio.run(
        tool("teamup_message_status", {"room_id": ROOM, "client_message_id": "wake-41"})
    )
    assert result.isError
    assert result.content[0].text.startswith("unavailable")
    assert [c[0] for c in calls] == ["message_controls"]


def test_support_is_probed_for_each_connection_and_never_cached(monkeypatch):
    answers = iter([{"methods": ["message_status"]}, {"methods": []}])
    calls = adapter(
        monkeypatch,
        lambda method, params: (
            next(answers) if method == "message_controls" else DISPOSITION
        ),
    )
    first = asyncio.run(
        tool("teamup_message_status", {"room_id": ROOM, "client_message_id": "wake-41"})
    )
    second = asyncio.run(
        tool("teamup_message_status", {"room_id": ROOM, "client_message_id": "wake-41"})
    )
    assert not first.isError
    assert second.isError and second.content[0].text.startswith(
        "unsupported_capability"
    )
    assert [c[0] for c in calls] == [
        "message_controls",
        "message_status",
        "message_controls",
    ]


def test_the_tool_is_listed_only_with_its_two_parameters():
    from teamup_mcp import main

    server = main.create_mcp("test.sock", "installation")

    async def listed():
        from mcp.shared.memory import create_connected_server_and_client_session

        async with create_connected_server_and_client_session(server) as client:
            return (await client.list_tools()).tools

    names = {tool_.name for tool_ in asyncio.run(listed())}
    assert "teamup_message_status" in names
    assert not {"teamup_withdraw_message", "teamup_stop_trying"} & names, (
        "part A advertises no action of B or C"
    )
