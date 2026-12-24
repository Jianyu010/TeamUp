from uuid import uuid4

import pytest
from teamup_client.ipc import ClientError
from teamup_mcp.main import antigravity_session


def test_requires_native_conversation_in_explicit_mode():
    conversation = str(uuid4())
    legacy = {"TEAMUP_ANTIGRAVITY_CONVERSATION": conversation}
    expected = {"kind": "antigravity", "id": conversation}
    assert antigravity_session({}) is None
    assert antigravity_session(legacy) == expected
    for env in ({}, legacy, {"ANTIGRAVITY_CONVERSATION_ID": "not-a-uuid"}):
        with pytest.raises(ClientError, match="dedicated MCP"):
            antigravity_session(env, explicit=True)
    assert (
        antigravity_session(
            {**legacy, "ANTIGRAVITY_CONVERSATION_ID": conversation.upper()},
            explicit=True,
        )
        == expected
    )
    with pytest.raises(ClientError, match="dedicated MCP"):
        antigravity_session({**legacy, "ANTIGRAVITY_CONVERSATION_ID": str(uuid4())})


def test_empty_placeholders_are_absent_only_for_autodetection():
    empty = {"ANTIGRAVITY_CONVERSATION_ID": "", "TEAMUP_ANTIGRAVITY_CONVERSATION": ""}
    assert antigravity_session(empty) is None
    native = str(uuid4())
    mixed = empty | {"ANTIGRAVITY_CONVERSATION_ID": native}
    assert antigravity_session(mixed)["id"] == native
    for env in (empty, mixed):
        with pytest.raises(ClientError, match="dedicated MCP"):
            antigravity_session(env, explicit=True)


def test_explicit_mode_does_not_reuse_previous_identity(monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock

    from mcp.shared.memory import create_connected_server_and_client_session
    from teamup_mcp import main

    ipc = AsyncMock(return_value={})
    monkeypatch.setattr(main, "call", ipc)
    monkeypatch.delenv("TEAMUP_ANTIGRAVITY_CONVERSATION", raising=False)
    key = "ANTIGRAVITY_CONVERSATION_ID"
    monkeypatch.delenv(key, raising=False)

    async def exercise():
        server = main.create_mcp("test.sock", "static", identity_source="antigravity")
        async with create_connected_server_and_client_session(server) as client:
            missing = await client.call_tool("teamup_binding_status", {})
            assert missing.isError
            ipc.assert_not_called()
            native = str(uuid4())
            monkeypatch.setenv(key, native)
            assert not (await client.call_tool("teamup_binding_status", {})).isError
            assert ipc.await_args.kwargs["session"]["id"] == native
            ipc.reset_mock()
            monkeypatch.delenv(key)
            for name in ("teamup_binding_status", "teamup_release_binding"):
                result = await client.call_tool(name, {})
                assert (
                    result.isError
                    and "consistent conversation UUID" in result.content[0].text
                )
            ipc.assert_not_called()

    asyncio.run(exercise())


@pytest.mark.parametrize(
    "pin", ["TEAMUP_ANTIGRAVITY_CONVERSATION", "ANTIGRAVITY_CONVERSATION_ID"]
)
def test_per_call_refuses_pins_before_profile_or_socket(monkeypatch, pin):
    from teamup_mcp import main

    monkeypatch.setenv(pin, "")
    monkeypatch.setattr(
        main, "call", lambda *args: pytest.fail("Unexpected Client call")
    )
    monkeypatch.setattr(
        main, "profile_binding", lambda *args: pytest.fail("Unexpected profile read")
    )
    with pytest.raises(SystemExit, match="Remove conversation pins"):
        main.main(["--identity-source", "antigravity-per-call"])


def test_pin_is_only_the_sole_autodetection_source():
    from teamup_mcp.main import antigravity_pin

    pin, native = str(uuid4()), str(uuid4())
    key = "TEAMUP_ANTIGRAVITY_CONVERSATION"
    assert antigravity_pin({key: pin}) == pin
    assert antigravity_pin({key: pin, "ANTIGRAVITY_CONVERSATION_ID": ""}) == pin
    assert antigravity_pin({key: pin, "ANTIGRAVITY_CONVERSATION_ID": pin}) is None
    assert antigravity_pin({key: "", "ANTIGRAVITY_CONVERSATION_ID": native}) is None
    assert antigravity_pin({}) is None


def test_pinned_autodetection_names_the_pin_and_presents_only_it(monkeypatch):
    import asyncio

    from mcp.shared.memory import create_connected_server_and_client_session
    from teamup_mcp import main

    pin, other = str(uuid4()), str(uuid4())
    supported = (
        "Supported launch: remove the pin and start one teamup-mcp process per conversation "
        "with --identity-source antigravity, ANTIGRAVITY_CONVERSATION_ID set to that "
        "conversation's UUID, and a per-session installation key."
    )
    retired = (
        "member_retired: This TeamUp identity has been retired The MCP entry that started "
        f"this process pins Antigravity conversation {pin} with "
        "TEAMUP_ANTIGRAVITY_CONVERSATION, and that conversation is retired. The pin is the "
        "cause: every chat that uses this entry reaches TeamUp as the pinned conversation, "
        "so a new chat cannot get its own identity here and reloading MCP changes nothing. "
        f"A retired conversation cannot be reused. {supported}"
    )
    notice = (
        f"TeamUp: this MCP entry pins Antigravity conversation {pin} with "
        "TEAMUP_ANTIGRAVITY_CONVERSATION. Every chat that uses this entry is answered as "
        "that conversation, whichever chat made the call. If this is a different chat, "
        f"the pin is the cause. The pin is deprecated. {supported}"
    )
    tools = ("teamup_register", "teamup_binding_status", "teamup_release_binding")
    presented = []
    failure = None

    async def ipc(socket, key, method, params, session=None):
        presented.append(session)
        if method == "mention_status":
            return {}
        if failure is not None:
            raise failure
        # A Client that knows a more recent conversation. The plugin must ignore it.
        return {"session": {"session_key": other}, "recent_conversation": other}

    monkeypatch.setattr(main, "call", ipc)
    monkeypatch.delenv("ANTIGRAVITY_CONVERSATION_ID", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    monkeypatch.setenv("TEAMUP_ANTIGRAVITY_CONVERSATION", pin)

    async def exercise():
        nonlocal failure
        server = main.create_mcp("test.sock", "install")
        async with create_connected_server_and_client_session(server) as client:
            for name in tools:
                result = await client.call_tool(name, {})
                assert not result.isError
                assert [item.text for item in result.content][1:] == [notice]
                assert result.structuredContent["recent_conversation"] == other
            plain = await client.call_tool("teamup_list_rooms", {})
            assert len(plain.content) == 1

            failure = ClientError("member_retired", "This TeamUp identity has been retired")
            for name in (*tools, "teamup_list_rooms"):
                result = await client.call_tool(name, {})
                assert result.isError and result.content[0].text == retired
            failure = ClientError("session_pending", "Ask the owner")
            result = await client.call_tool("teamup_register", {})
            assert result.content[0].text == "session_pending: Ask the owner"
            # Every request carried the pinned conversation and no other.
            assert presented and all(
                item == {"kind": "antigravity", "id": pin} for item in presented
            )

            # A launcher-supplied conversation is not a pin: the answer is unchanged.
            presented.clear()
            monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", pin)
            failure = ClientError("member_retired", "This TeamUp identity has been retired")
            result = await client.call_tool("teamup_binding_status", {})
            assert "pins" not in result.content[0].text
            assert "dedicated launch" in result.content[0].text
            failure = None
            result = await client.call_tool("teamup_binding_status", {})
            assert len(result.content) == 1
            assert all(item["id"] == pin for item in presented)

    asyncio.run(exercise())
