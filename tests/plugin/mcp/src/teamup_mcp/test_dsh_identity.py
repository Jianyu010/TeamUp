"""Which chat ID `teamup-mcp` accepts from DSH (#957, #1051): docs/modules/dsh-chat-identity.md.

tests/integration/test_dsh_identity_source.py runs the same rules through real processes.
"""

import pytest
from teamup_client.ipc import ClientError
from teamup_mcp.main import dsh_session

PIN = "TEAMUP_DSH_SESSION"
NATIVE = "DSH_SESSION_ID"
NO_CHAT_ID = "DSH supplied no chat ID. Use the per-chat TeamUp entry from TeamUp's DSH plugin."
BLANKS = pytest.mark.parametrize("blank", [" ", "   ", "\t", " \r\n", "\u3000"], ids=ascii)


def assert_no_chat(environ, **mode):
    with pytest.raises(ClientError) as refused:
        dsh_session(environ, **mode)
    assert (refused.value.code, str(refused.value)) == ("invalid_request", NO_CHAT_ID)


@BLANKS
@pytest.mark.parametrize("explicit", [True, False], ids=["per-chat", "autodetected"])
def test_a_blank_pin_is_a_missing_chat_id_whatever_dsh_says(blank, explicit):
    for native in ({}, {NATIVE: ""}, {NATIVE: "a-live-chat"}, {NATIVE: blank}):
        assert_no_chat({PIN: blank, **native}, explicit=explicit)


@BLANKS
def test_a_blank_native_id_without_a_pin_is_a_missing_chat_id(blank):
    for pin in ({}, {PIN: ""}):
        assert_no_chat({**pin, NATIVE: blank})


def test_an_empty_pin_counts_as_none():
    assert dsh_session({}) is None
    assert dsh_session({PIN: "", NATIVE: ""}) is None
    assert dsh_session({PIN: "", NATIVE: "a-chat"}) == {"id": "a-chat", "kind": "dsh"}
    for native in ({}, {NATIVE: "a-chat"}):
        assert_no_chat({PIN: "", **native}, explicit=True)


@pytest.mark.parametrize("chat", ["a-chat", "A-Chat", " a-chat", "a-chat ", "a chat"])
def test_an_id_that_is_not_blank_is_never_trimmed(chat):
    expected = {"id": chat, "kind": "dsh"}
    assert dsh_session({PIN: chat}, explicit=True) == expected
    assert dsh_session({PIN: chat}) == dsh_session({NATIVE: chat}) == expected
    assert dsh_session({PIN: chat, NATIVE: chat}) == expected
    with pytest.raises(ClientError, match="different DSH chats"):
        dsh_session({PIN: chat, NATIVE: f"{chat} "})
