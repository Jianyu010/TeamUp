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
