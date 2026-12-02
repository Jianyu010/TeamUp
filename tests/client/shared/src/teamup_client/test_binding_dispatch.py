import json
from types import SimpleNamespace

import pytest
from teamup_client import main

MEMBER_ID = "109e4cdd-e64e-44a5-a64b-6e0c1ff6d7b2"


@pytest.mark.parametrize(
    ("arguments", "method", "fields"),
    [
        (
            ["release", "install", "thread"],
            "release_session",
            {"owner_override": False},
        ),
        (
            ["bind", "install", "thread", MEMBER_ID, "--force", "--no-wake", "--force-cooldown"],
            "bind_session",
            {"member_id": MEMBER_ID, "force": True, "connect_wake": False, "owner_override": True},
        ),
    ],
)
def test_owner_session_binding_commands(monkeypatch, capsys, tmp_path, arguments, method, fields):
    config = SimpleNamespace(socket_path=tmp_path / "client.sock", account_token="login", enrollment_key=None)
    monkeypatch.setattr(main, "read_config", lambda path: config)

    async def call(socket, key, operation, params):
        assert socket == config.socket_path and key == main.owner_key(config)
        assert operation == method
        assert params == {"harness_instance_id": "install", "session_key": "thread", **fields}
        return {"ok": True}

    monkeypatch.setattr(main, "call", call)
    main.main(["sessions", "--config", str(tmp_path / "profile"), *arguments])
    assert json.loads(capsys.readouterr().out) == {"ok": True}


@pytest.mark.parametrize(
    ("method", "params"),
    [
        ("release_binding", {"owner_override": True}),
        ("connect_binding", {"member_id": MEMBER_ID, "force": True, "owner_override": True}),
        ("release_session", {"harness_instance_id": "install", "session_key": "thread", "owner_override": True}),
        ("connect_binding", {"member_id": MEMBER_ID, "force": "true"}),
        ("notifications", {"complete_event_ids": [True]}),
        ("notifications", {"complete_event_ids": [2**63]}),
        ("notifications", {"complete_event_ids": list(range(1, 102))}),
    ],
)
def test_agent_ipc_checks_binding_authority_and_event_ids_before_network(tmp_path, method, params):
    import asyncio

    from teamup_client._config import Binding
    from teamup_client._notices import open_store
    from teamup_client.ipc import ClientError

    config = SimpleNamespace(
        server_url="http://localhost", account_token="account", enrollment_key=None,
        installs=(), bindings=(Binding("agent", "token", "install", "thread"),),
    )
    with open_store(tmp_path / "client.sock") as notices:
        coordinator = main.build_coordinator(config, None, notices, None, None, {})
        with pytest.raises(ClientError) as exc:
            asyncio.run(coordinator.execute("agent", method, params))
        assert exc.value.code == "invalid_request"
