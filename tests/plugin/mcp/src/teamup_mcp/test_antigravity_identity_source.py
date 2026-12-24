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


SUPPORTED = (
    "A shared Desktop MCP entry cannot give each chat its own identity. Remove the pin. "
    "The supported route is a dedicated launch per conversation where the host offers one: "
    "a launcher that starts one teamup-mcp process per conversation with "
    "--identity-source antigravity, sets ANTIGRAVITY_CONVERSATION_ID to that conversation's "
    "UUID and uses a per-session installation key. Otherwise a per-conversation identity is "
    'not supported yet. See "Conversation identity and recovery" in '
    "docs/modules/antigravity-wake.md."
)
EXPLICIT_RETIRED = (
    "member_retired: This TeamUp identity has been retired A retired conversation cannot "
    "be reused. For a new Antigravity chat, remove any global conversation pin and "
    "reconnect with its own dedicated launch and the existing installation key."
)
PIN_TOOLS = ("teamup_register", "teamup_binding_status", "teamup_release_binding")
RESULT = {
    "state": "bound",
    "session": {"session_key": "recorded", "harness": "antigravity"},
    "bound_member": {"member_id": "m", "rooms": [1, 2]},
    "pending_invitations": 0,
}


def pin_retired(pin):
    return (
        "member_retired: This TeamUp identity has been retired The MCP entry that started "
        f"this process pins Antigravity conversation {pin} with "
        "TEAMUP_ANTIGRAVITY_CONVERSATION, and that conversation is retired. The pin is the "
        "cause: every chat that uses this entry reaches TeamUp as the pinned conversation, "
        f"and reloading MCP changes nothing. A retired conversation cannot be reused. {SUPPORTED}"
    )


def pin_notice(pin):
    return (
        f"TeamUp: this MCP entry pins Antigravity conversation {pin} with "
        "TEAMUP_ANTIGRAVITY_CONVERSATION. Every chat that uses this entry is answered as "
        "that conversation, whichever chat made the call. If this is a different chat, "
        f"the pin is the cause. The pin is deprecated. {SUPPORTED}"
    )


class FakeClient:
    """Records the session of every IPC request and answers from a script."""

    def __init__(self):
        self.presented = []
        self.failure = None

    async def __call__(self, socket, key, method, params, session=None):
        self.presented.append(session)
        if method == "mention_status":
            return {}
        if self.failure is not None:
            raise self.failure
        return RESULT


def exercise_mcp(monkeypatch, scenario, **options):
    import asyncio

    from mcp.shared.memory import create_connected_server_and_client_session
    from teamup_mcp import main

    ipc = FakeClient()
    monkeypatch.setattr(main, "call", ipc)
    for name in ("ANTIGRAVITY_CONVERSATION_ID", "CLAUDE_CODE_SESSION_ID", "TEAMUP_KIMI_CONVERSATION"):
        monkeypatch.delenv(name, raising=False)

    async def run():
        server = main.create_mcp("test.sock", "install", **options)
        async with create_connected_server_and_client_session(server) as client:
            await scenario(client, ipc)

    asyncio.run(run())


def test_pinned_autodetection_names_the_pin_and_presents_only_it(monkeypatch):
    pin = str(uuid4())
    monkeypatch.setenv("TEAMUP_ANTIGRAVITY_CONVERSATION", pin)

    async def scenario(client, ipc):
        for name in PIN_TOOLS:
            result = await client.call_tool(name, {})
            assert not result.isError
            assert [item.text for item in result.content][1:] == [pin_notice(pin)]
        plain = await client.call_tool("teamup_list_rooms", {})
        assert len(plain.content) == 1

        ipc.failure = ClientError("member_retired", "This TeamUp identity has been retired")
        for name in (*PIN_TOOLS, "teamup_list_rooms"):
            result = await client.call_tool(name, {})
            assert result.isError and result.content[0].text == pin_retired(pin)
        ipc.failure = ClientError("session_pending", "Ask the owner")
        result = await client.call_tool("teamup_register", {})
        assert [item.text for item in result.content] == ["session_pending: Ask the owner"]
        # Every request carried the pinned conversation and no other.
        assert ipc.presented and all(
            item == {"kind": "antigravity", "id": pin} for item in ipc.presented
        )

    exercise_mcp(monkeypatch, scenario)


def test_pin_notice_leaves_the_result_unchanged(monkeypatch):
    """The same Client answer, with the pin and with a launcher-supplied conversation."""
    pin = str(uuid4())
    seen = {}

    async def scenario(client, ipc):
        for label in ("pinned", "native"):
            if label == "native":
                monkeypatch.delenv("TEAMUP_ANTIGRAVITY_CONVERSATION")
                monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", pin)
            for name in PIN_TOOLS:
                result = await client.call_tool(name, {})
                seen[label, name] = (
                    result.isError, result.structuredContent, result.content[0].text,
                    len(result.content),
                )
        for name in PIN_TOOLS:
            assert seen["pinned", name][:3] == seen["native", name][:3] == (
                False, RESULT, seen["native", name][2]
            )
            assert (seen["pinned", name][3], seen["native", name][3]) == (2, 1)
        assert all(item == {"kind": "antigravity", "id": pin} for item in ipc.presented)

    monkeypatch.setenv("TEAMUP_ANTIGRAVITY_CONVERSATION", pin)
    exercise_mcp(monkeypatch, scenario)


@pytest.mark.parametrize("identity_source", [None, "antigravity"])
def test_launcher_supplied_conversation_is_not_a_pin(monkeypatch, identity_source):
    """The pin variable equal to the launcher's conversation carries no pin text."""
    conversation = str(uuid4())
    monkeypatch.setenv("TEAMUP_ANTIGRAVITY_CONVERSATION", conversation)

    async def scenario(client, ipc):
        monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", conversation)
        for name in PIN_TOOLS:
            result = await client.call_tool(name, {})
            assert not result.isError and len(result.content) == 1
            assert result.structuredContent == RESULT
        ipc.failure = ClientError("member_retired", "This TeamUp identity has been retired")
        for name in PIN_TOOLS:
            result = await client.call_tool(name, {})
            assert [item.text for item in result.content] == [EXPLICIT_RETIRED]
        assert all(item == {"kind": "antigravity", "id": conversation} for item in ipc.presented)

    exercise_mcp(monkeypatch, scenario, identity_source=identity_source)


@pytest.mark.parametrize(
    "option, kind", [("claude", "claude-code"), ("kimi", "kimi")]
)
def test_another_harness_session_with_the_pin_variable_set_has_no_pin_text(
    monkeypatch, option, kind
):
    session = {"kind": kind, "id": "other-" + str(uuid4())}
    monkeypatch.setenv("TEAMUP_ANTIGRAVITY_CONVERSATION", str(uuid4()))

    async def scenario(client, ipc):
        for name in PIN_TOOLS:
            result = await client.call_tool(name, {})
            assert not result.isError and len(result.content) == 1
        ipc.failure = ClientError("member_retired", "This TeamUp identity has been retired")
        for name in PIN_TOOLS:
            result = await client.call_tool(name, {})
            assert [item.text for item in result.content] == [
                "member_retired: This TeamUp identity has been retired"
            ]
        assert all(item == session for item in ipc.presented)

    exercise_mcp(monkeypatch, scenario, **{option: session})
