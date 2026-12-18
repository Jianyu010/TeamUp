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
