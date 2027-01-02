import asyncio
import io
import json
from types import SimpleNamespace

import pytest
from teamup_client import _session_hook, main
from teamup_client._ipc_operations import OWNER_OPERATIONS, valid_params

MEMBER_ID = "109e4cdd-e64e-44a5-a64b-6e0c1ff6d7b2"


@pytest.mark.parametrize(
    ("arguments", "method", "fields"),
    [
        (["approve", "install", "thread"], "decide_session", {"state": "approved"}),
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
@pytest.mark.parametrize("config_first", [True, False])
def test_owner_session_binding_commands(monkeypatch, capsys, tmp_path, arguments, method, fields, config_first):
    config = SimpleNamespace(socket_path=tmp_path / "client.sock", account_token="login", enrollment_key=None)
    def read_config(path):
        assert path == tmp_path / "profile"
        return config
    monkeypatch.setattr(main, "read_config", read_config)

    async def call(socket, key, operation, params):
        assert socket == config.socket_path and key == main.owner_key(config)
        if operation == "server_address":
            assert method == "release_session" and params == {}
            return {"server": "https://server.example"}
        # The address is on the screen before anything is released.
        shown = "Server: https://server.example\n" if method == "release_session" else ""
        assert capsys.readouterr().err == shown
        assert operation == method
        assert params == {"harness_instance_id": "install", "session_key": "thread", **fields}
        return {"ok": True}

    monkeypatch.setattr(main, "call", call)
    config_arg = ["--config", str(tmp_path / "profile")]
    main.main(["sessions", *(config_arg + arguments if config_first else arguments + config_arg)])
    assert json.loads(capsys.readouterr().out) == {"ok": True}


@pytest.mark.parametrize("terminal, typed, option, requests, code", [
    (False, "yes\n", [], [{}], 1),  # Without a terminal, only the option counts.
    (False, "", ["--discard-credential"], [{"discard_credential": True}], 0),
    (True, "\n", [], [{}], 1),
    (True, "yes\n", [], [{}, {"discard_credential": True}], 0),
])
def test_a_release_that_loses_a_credential_is_confirmed(
    monkeypatch, capsys, tmp_path, terminal, typed, option, requests, code
):
    config = SimpleNamespace(socket_path=tmp_path / "client.sock", account_token="login", enrollment_key=None)
    monkeypatch.setattr(main, "read_config", lambda path: config)
    stdin = io.StringIO(typed)
    stdin.isatty = lambda: terminal
    monkeypatch.setattr(main.sys, "stdin", stdin)
    # This input has no console behind it, which the check on Windows asks for.
    monkeypatch.setattr(main, "_can_prompt", lambda *_: terminal, raising=False)
    seen = []

    async def call(socket, key, operation, params):
        if operation == "server_address":
            return {"server": "https://server.example"}
        extra = {k: v for k, v in params.items() if k == "discard_credential"}
        seen.append(extra)
        assert valid_params(OWNER_OPERATIONS[operation], params)
        if not extra:
            raise main.ClientError("confirmation_required", "there is no way back")
        return {"ok": True}

    monkeypatch.setattr(main, "call", call)
    arguments = ["sessions", "--config", str(tmp_path / "profile"), "release", "install", "thread"]
    assert (main.main([*arguments, *option]) or 0) == code
    assert seen == requests
    assert ("there is no way back" in capsys.readouterr().err) == (not option)


def test_the_session_start_hook_says_nothing_when_a_registration_stops(monkeypatch, capsys, tmp_path):
    install = SimpleNamespace(harness_instance_id="install", binding_key="key")
    config = SimpleNamespace(socket_path=tmp_path / "client.sock", installs=(install,))
    monkeypatch.setattr(_session_hook, "read_config", lambda path: config)
    called = []

    async def call(*args, **kwargs):
        called.append(args[2])
        raise main.ClientError("conflict", "The Server does not accept this session's credential")

    monkeypatch.setattr(_session_hook, "call", call)
    event = {"hook_event_name": "SessionStart", "session_id": MEMBER_ID, "cwd": str(tmp_path)}
    asyncio.run(_session_hook.register_session(
        tmp_path / "profile", "install", io.BytesIO(json.dumps(event).encode()),
        kind="codex", workspace=tmp_path,
    ))
    shown = capsys.readouterr()
    assert (called, shown.out, shown.err) == (["register_session"], "", "")


@pytest.mark.parametrize(
    "arguments",
    [
        ["sessions"],
        ["wake", "install", "thread"],
        ["dm-wake", "install", "thread", "--all-senders"],
    ],
)
def test_owner_commands_refuse_a_directory_before_any_request(monkeypatch, capsys, tmp_path, arguments):
    def unexpected(*args):
        pytest.fail("a directory must be refused first")

    monkeypatch.setattr(main, "read_config", unexpected)
    monkeypatch.setattr(main, "call", unexpected)
    command, *rest = arguments
    assert main.main([command, "--config", str(tmp_path), *rest]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "--config must name a Client profile file, not a directory\n"


@pytest.mark.parametrize(
    ("method", "params"),
    [
        ("release_binding", {"owner_override": True}),
        ("connect_binding", {"member_id": MEMBER_ID, "force": True, "owner_override": True}),
        ("release_session", {"harness_instance_id": "install", "session_key": "thread", "owner_override": True}),
        ("connect_binding", {"member_id": MEMBER_ID, "force": "true"}),
        ("publish_board", {"room_id": MEMBER_ID, "version": 1, "rules": "r", "protocol": "p"}),
        ("publish_board", {"room_id": MEMBER_ID, "rules": "r", "protocol": "p"}),
        ("publish_board", {"room_id": MEMBER_ID, "expected_version": 1, "rules": "r"}),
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


def test_send_forwards_explicit_wake_event_and_rejects_mismatches(tmp_path):
    import asyncio

    from teamup_client._config import Binding
    from teamup_client._notices import open_store
    from teamup_client.ipc import ClientError

    config = SimpleNamespace(
        server_url="http://localhost", account_token=None, enrollment_key=None,
        installs=(), bindings=(Binding("agent", "token", "install", "thread"),),
    )
    calls = []

    async def request(method, path, token, *, body):
        assert (method, path, token) == ("POST", f"/rooms/{MEMBER_ID}/messages", "token")
        calls.append(body)
        return {"room_id": MEMBER_ID, "message_id": 100, **body}

    async def exercise():
        with open_store(tmp_path / "client.sock") as notices:
            client = main.build_coordinator(
                config, SimpleNamespace(request=request), notices, None, None, {}
            )
            params = {"room_id": MEMBER_ID, "client_message_id": "wake-42", "text": "done"}
            for key, event in (("wake-42", 41), ("wake-042", 42), ("wake-0", 0),
                               ("wake-42", True), ("wake-42", 2**63)):
                with pytest.raises(ClientError) as exc:
                    await client.execute("agent", "send_message", {
                        **params, "client_message_id": key, "wake_event_id": event,
                    })
                assert exc.value.code == "invalid_request"
            assert not calls
            await client.execute("agent", "send_message", {**params, "wake_event_id": 42})
            await client.execute("agent", "send_message", params)
            assert calls == [{"client_message_id": "wake-42", "text": "done", "wake_event_id": 42},
                             {"client_message_id": "wake-42", "text": "done"}]
    asyncio.run(exercise())
