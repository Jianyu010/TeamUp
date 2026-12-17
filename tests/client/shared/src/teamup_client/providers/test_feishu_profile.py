import asyncio
import json
from pathlib import Path

import pytest
from teamup_client import chat
from teamup_client.communication import ProviderError, TextMessage
from teamup_client.providers.feishu import FeishuProfile

STATE = {
    "brand": "feishu",
    "appId": "cli_test",
    "profile": "pilot",
    "identity": "bot",
    "tokenStatus": "ready",
    "available": True,
}


def test_profile_uses_only_bot_and_checks_access_before_replay(tmp_path, monkeypatch):
    for key, value in {
        "PROVIDER": "feishu",
        "WORKSPACE": "cli_test",
        "ROOM": "oc_test",
        "AGENT": "alice",
        "FEISHU_PROFILE": "pilot",
    }.items():
        monkeypatch.setenv("TEAMUP_CHAT_" + key, value)
    monkeypatch.delenv("TEAMUP_CHAT_CREDENTIAL", raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    rows = []
    denied = False

    async def run(executable, args, body):
        assert executable == "lark-cli" and args[-2:] == ["--profile", "pilot"]
        if args[0] == "whoami":
            return 0, json.dumps(STATE).encode()
        assert args[2:5] == ["/open-apis/im/v1/messages", "--as", "bot"]
        assert "synthetic" not in str(args)
        if args[1] == "POST":
            data = json.loads(body)
            assert data["receive_id"] == "oc_test"
            rows.append(
                {
                    "chat_id": "oc_test",
                    "message_id": "om_1",
                    "msg_type": "text",
                    "sender": {"id": "cli_test"},
                    "body": {"content": data["content"]},
                }
            )
            response = rows[0]
        elif denied:
            return 1, b'{"ok":false,"error":{"type":"authorization","code":230027}}'
        else:
            response = {"items": rows, "has_more": False}
        return 0, json.dumps({"identity": "bot", "ok": True, "data": response}).encode()

    monkeypatch.setattr(chat, "run_json_command", run)
    assert asyncio.run(
        chat.invoke("send", target="bob", text="synthetic", request_id="r")
    ) == {"message_id": "om_1"}
    monkeypatch.setenv("TEAMUP_CHAT_AGENT", "bob")
    assert asyncio.run(chat.invoke("read"))["messages"][0]["text"] == "synthetic"
    denied = True
    assert asyncio.run(chat.invoke("read")) == {"error": "access_denied"}
    monkeypatch.setenv("TEAMUP_CHAT_CREDENTIAL", "unrelated")
    assert asyncio.run(chat.invoke("read")) == {"error": "ambiguous_configuration"}


@pytest.mark.parametrize(
    "field,value",
    [
        ("brand", "lark"),
        ("identity", "user"),
        ("appId", "cli_other"),
        ("profile", "other"),
        ("available", False),
        ("tokenStatus", "expired"),
    ],
)
def test_mismatched_profile_is_denied(field, value):
    async def run(args, body):
        assert args[0] == "whoami"
        return 0, json.dumps({**STATE, field: value}).encode()

    with pytest.raises(ProviderError, match="access_denied"):
        asyncio.run(FeishuProfile(run, "pilot", "cli_test", "oc_test").authorize())


def test_timeout_after_dispatch_is_unknown():
    async def run(args, body):
        raise TimeoutError

    room = FeishuProfile(run, "pilot", "cli_test", "oc_test")
    with pytest.raises(ProviderError, match="outcome_unknown"):
        asyncio.run(room.send_message(TextMessage("oc_test", "r", "hello")))


def test_missing_executable_is_definitely_not_sent():
    async def run(args, body):
        raise FileNotFoundError

    room = FeishuProfile(run, "pilot", "cli_test", "oc_test")
    with pytest.raises(ProviderError, match="not_sent"):
        asyncio.run(room.send_message(TextMessage("oc_test", "r", "hello")))


def test_mailbox_setup_failure_is_local(monkeypatch, tmp_path):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    (tmp_path / ".teamup").write_text("not a directory")
    for key, value in {
        "PROVIDER": "feishu",
        "WORKSPACE": "cli_test",
        "ROOM": "oc_test",
        "AGENT": "alice",
        "FEISHU_PROFILE": "pilot",
    }.items():
        monkeypatch.setenv("TEAMUP_CHAT_" + key, value)
    monkeypatch.delenv("TEAMUP_CHAT_CREDENTIAL", raising=False)
    assert asyncio.run(
        chat.invoke("send", target="bob", text="hello", request_id="r")
    ) == {"error": "local_storage_error"}
