import asyncio
import json
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

from teamup_client import _session_hook as hook


def test_native_hook_requires_unambiguous_conversation_and_workspace(
    tmp_path, monkeypatch
):
    conversation = str(uuid4()).upper()
    install = SimpleNamespace(harness_instance_id="ag", binding_key="test")
    config = SimpleNamespace(socket_path="socket", installs=[install])
    monkeypatch.setattr(hook, "read_config", lambda _: config)
    ipc = AsyncMock()
    monkeypatch.setattr(hook, "call", ipc)

    def dispatch(event):
        asyncio.run(
            hook.register_session(
                None,
                "ag",
                BytesIO(json.dumps(event).encode()),
                kind="antigravity",
                workspace=tmp_path,
            )
        )

    native = {
        "hookEventName": "SessionStart",
        "workspacePaths": [str(tmp_path)],
        "conversationId": conversation,
    }
    for change in (
        {"conversationId": None},
        {"conversationId": None, "session_id": conversation},
        {"session_id": "invalid"},
        {"session_id": str(uuid4())},
        {"workspacePaths": []},
        {"workspacePaths": [str(tmp_path), str(tmp_path.parent)]},
        {"hook_event_name": "Stop"},
    ):
        dispatch(native | change)
    ipc.assert_not_called()
    dispatch(native | {"session_id": None})
    dispatch(native | {"hookEventName": "Stop"})
    dispatch(
        {
            "hook_event_name": "SessionStart",
            "cwd": str(tmp_path),
            "conversation_id": conversation,
            "session_id": None,
        }
    )
    assert [c.args[2] for c in ipc.await_args_list] == [
        "register_session",
        "turn_settled",
        "register_session",
    ]
    for call in ipc.await_args_list:
        assert call.kwargs["session"] == {"kind": "antigravity", "id": conversation}


def test_legacy_aliases_cannot_choose_between_two_approvals(tmp_path):
    import pytest
    from teamup_client._bindings import BindingManager
    from teamup_client._config import Install
    from teamup_client._notices import open_store
    from teamup_client.ipc import ClientError

    install = Install("installation-key", "ag-local")
    config = SimpleNamespace(
        server_url="https://example.invalid",
        account_token="account",
        enrollment_key=None,
        bindings=(),
        installs=(install,),
    )
    native = "abcdef12-1234-4abc-abcd-123456789abc"
    with open_store(tmp_path / "client.sock") as store:
        for key in (native.upper(), native):
            store.add_session("ag-local", key, str(uuid4()), "pending", "antigravity")
        manager = BindingManager(config, None, store, AsyncMock(), {})
        with pytest.raises(ClientError, match="Ambiguous Antigravity"):
            manager.identity(install.binding_key, {"kind": "antigravity", "id": native})


def test_static_antigravity_binding_requires_context_on_every_call(tmp_path):
    import pytest
    from teamup_client._bindings import BindingManager
    from teamup_client._config import Binding
    from teamup_client._notices import open_store
    from teamup_client.ipc import ClientError

    native = str(uuid4())
    config = SimpleNamespace(
        server_url="https://example.invalid",
        account_token="account",
        enrollment_key=None,
        bindings=(
            Binding("typed", "tokenA", "instance", native, harness="antigravity"),
            Binding("plain", "tokenB", "other", "local"),
        ),
        installs=(),
    )
    with open_store(tmp_path / "client.sock") as store:
        manager = BindingManager(config, None, store, AsyncMock(), {})
        plain, _ = manager.identity("plain", None)
        assert plain == ("other", "local")
        ref = {"id": native, "kind": "antigravity"}
        assert manager.identity("typed", ref)[0] == ("instance", native)
        with pytest.raises(ClientError, match="every request"):
            manager.identity("typed", None)
        manager.identify(plain, "antigravity")
        with pytest.raises(ClientError, match="every request"):
            manager.identity("plain", None)
