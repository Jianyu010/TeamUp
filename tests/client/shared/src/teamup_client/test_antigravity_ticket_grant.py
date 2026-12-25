"""The native Antigravity hook may obtain a ticket for its own installation only (#428)."""

import asyncio
import base64
import hashlib
import hmac
import json
import socket
import sys
import tempfile
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from teamup_client import _session_hook as hook
from teamup_client import main
from teamup_client._antigravity_tickets import Tickets
from teamup_client._config import Install, owner_key
from teamup_client._notices import open_store
from teamup_client.ipc import ClientError, argument_digest

TOOL = "teamup_list_rooms"
DIGEST = argument_digest({})
MEMBER = "109e4cdd-e64e-44a5-a64b-6e0c1ff6d7b2"
DENIED = {"decision": "deny", "reason": "TeamUp could not authorize this call."}
# What anyone could compute if an empty secret produced a grant for "ag-a".
PUBLIC_GRANT = (
    base64.urlsafe_b64encode(
        hmac.new(b"", b"teamup-antigravity-ticket-v1\0ag-a", hashlib.sha256).digest()
    ).decode().rstrip("=")
)
RESTART = {
    "decision": "deny",
    "reason": "TeamUp could not authorize this call. If TeamUp was updated or its "
    "profile changed, restart the TeamUp Client.",
}
# A fixed conversation ID, built here so the secret scan does not read it as a key.
SESSION = {"harness_instance_id": "ag-a", "session_key": str(UUID(int=428))}
OWNER_REQUESTS = [
    ("sessions", {}),
    ("decide_session", {**SESSION, "state": "approved"}),
    ("set_wake", {**SESSION, "rooms": [], "senders": []}),
    ("set_dm_wake", {**SESSION, "senders": [], "all_senders": True}),
    ("leave_session_room", {**SESSION, "room_id": MEMBER}),
    ("retire_session", SESSION),
    ("release_session", {**SESSION, "owner_override": True}),
    ("bind_session", {**SESSION, "member_id": MEMBER, "force": True, "owner_override": True}),
]
AGENT_REQUESTS = [
    ("register", {"name": "Reviewer", "description": "Reviews changes."}, None),
    ("register_session", {"name": "Reviewer", "description": "Reviews changes."},
     {"kind": "antigravity", "id": SESSION["session_key"]}),
    ("binding_status", {}, {"kind": "antigravity", "id": SESSION["session_key"]}),
    ("list_rooms", {}, None),
    ("retire_identity", {}, None),
    ("turn_settled", {"outcome": "completed"}, None),
]


def profile(**changes):
    values = {
        "server_url": "http://localhost", "socket_path": "socket", "account_token": "account",
        "enrollment_key": None, "bindings": (),
        "installs": (Install("key-a", "ag-a"), Install("key-b", "ag-b", auto_approve=True)),
    }
    return SimpleNamespace(**values | changes)


@pytest.fixture
def client(tmp_path):
    config = profile()
    with open_store(tmp_path / "client.sock") as notices:
        yield config, main.build_coordinator(config, None, notices, None, None, {})


def event(workspace, conversation, arguments=None):
    return {
        "hookEventName": "PreToolUse",
        "workspacePaths": [str(workspace)],
        "conversationId": conversation,
        "toolCall": {"id": str(uuid4()), "name": f"mcp_agtest_{TOOL}", "args": arguments or {}},
    }


def run_hook(monkeypatch, workspace, config, coordinator, install="ag-a", conversation=None):
    """Run the real hook entry against the Coordinator; return its output and its requests."""
    requests = []

    async def call(socket_path, credential, method, params, session=None):
        requests.append((credential, method, params, session))
        return await coordinator.execute(credential, method, params, session)

    monkeypatch.setattr(hook, "read_config", lambda _: config)
    monkeypatch.setattr(hook, "call", call)
    data = json.dumps(event(workspace, conversation or str(uuid4()))).encode()
    output = asyncio.run(
        hook.authorize_antigravity(None, install, "agtest", workspace, BytesIO(data))
    )
    return output, requests


def hook_credential(monkeypatch, workspace, config, coordinator, install="ag-a"):
    output, requests = run_hook(monkeypatch, workspace, config, coordinator, install)
    assert "overwrite" in output
    [(credential, *_)] = requests
    return credential


def refused(coordinator, key, method, params, session=None):
    with pytest.raises(ClientError) as failure:
        asyncio.run(coordinator.execute(key, method, params, session))
    return failure.value.code, failure.value.message


def redeem(coordinator, key, ticket):
    return asyncio.run(coordinator.execute(
        key, "antigravity_redeem_ticket",
        {"ticket": ticket, "tool": TOOL, "payload_digest": DIGEST},
    ))


def test_hook_presents_a_ticket_only_request(client, monkeypatch, tmp_path):
    config, coordinator = client
    conversation = str(uuid4())
    output, requests = run_hook(
        monkeypatch, tmp_path, config, coordinator, conversation=conversation
    )
    [(credential, method, params, session)] = requests
    assert method == "antigravity_mint_ticket" and session is None
    assert credential not in {owner_key(config), "key-a", "key-b", "account"}
    assert params.keys() == {"conversation", "tool", "payload_digest", "tool_call_id"}
    ticket = output["overwrite"]["teamup_authorization"]
    assert redeem(coordinator, "key-a", ticket) == {"conversation": conversation}


@pytest.mark.parametrize(("method", "params"), OWNER_REQUESTS)
def test_hook_credential_cannot_run_an_owner_operation(
    client, monkeypatch, tmp_path, method, params
):
    config, coordinator = client
    credential = hook_credential(monkeypatch, tmp_path, config, coordinator)
    assert refused(coordinator, credential, method, params) == (
        "unauthorized", "This credential only issues Antigravity call tickets.",
    )


def test_hook_credential_cannot_open_the_console(client, monkeypatch, tmp_path):
    config, coordinator = client
    credential = hook_credential(monkeypatch, tmp_path, config, coordinator)
    assert refused(coordinator, credential, "console_open", {"profile": "profile"}) == (
        "unauthorized", "Console attachment requires the Client owner",
    )


@pytest.mark.parametrize(("method", "params", "session"), AGENT_REQUESTS)
def test_hook_credential_cannot_act_as_an_agent(
    client, monkeypatch, tmp_path, method, params, session
):
    config, coordinator = client
    credential = hook_credential(monkeypatch, tmp_path, config, coordinator)
    assert refused(coordinator, credential, method, params, session) == (
        "unauthorized", "This credential only issues Antigravity call tickets.",
    )
    assert not coordinator.bindings.sessions
    report = asyncio.run(coordinator.execute(owner_key(config), "sessions", {}))
    assert report == {"sessions": []}  # No stale-launcher warning either.


def test_hook_credential_cannot_redeem(client, monkeypatch, tmp_path):
    config, coordinator = client
    output, [(credential, *_)] = run_hook(monkeypatch, tmp_path, config, coordinator)
    ticket = output["overwrite"]["teamup_authorization"]
    for key in (credential, owner_key(config)):
        with pytest.raises(ClientError, match="Invalid Antigravity authorization"):
            redeem(coordinator, key, ticket)
    assert "conversation" in redeem(coordinator, "key-a", ticket)


def test_hook_credential_cannot_name_another_installation(client, monkeypatch, tmp_path):
    config, coordinator = client
    credential = hook_credential(monkeypatch, tmp_path, config, coordinator)
    request = {"conversation": str(uuid4()), "tool": TOOL, "payload_digest": DIGEST}
    for target in ("ag-b", "ag-a", "missing"):
        assert refused(
            coordinator, credential, "antigravity_mint_ticket",
            request | {"harness_instance_id": target},
        ) == ("invalid_request", "Invalid Antigravity authorization")
    ticket = asyncio.run(
        coordinator.execute(credential, "antigravity_mint_ticket", request)
    )["ticket"]
    with pytest.raises(ClientError, match="Invalid Antigravity authorization"):
        redeem(coordinator, "key-b", ticket)
    # The refused cross-install attempt did not burn the ticket.
    assert redeem(coordinator, "key-a", ticket) == {"conversation": request["conversation"]}


def test_each_installation_has_its_own_hook_credential(client, monkeypatch, tmp_path):
    config, coordinator = client
    first = hook_credential(monkeypatch, tmp_path, config, coordinator, "ag-a")
    output, [(second, *_)] = run_hook(monkeypatch, tmp_path, config, coordinator, "ag-b")
    assert first != second
    ticket = output["overwrite"]["teamup_authorization"]
    with pytest.raises(ClientError, match="Invalid Antigravity authorization"):
        redeem(coordinator, "key-a", ticket)
    assert "conversation" in redeem(coordinator, "key-b", ticket)


@pytest.mark.parametrize("extra", [{}, {"harness_instance_id": "ag-a"}])
@pytest.mark.parametrize("key", ["owner", "key-a", "unknown"])
def test_only_the_hook_credential_mints(client, key, extra):
    config, coordinator = client
    request = {"conversation": str(uuid4()), "tool": TOOL, "payload_digest": DIGEST}
    assert refused(
        coordinator, owner_key(config) if key == "owner" else key,
        "antigravity_mint_ticket", request | extra,
    ) == ("invalid_request", "Invalid Antigravity authorization")
    # The owner keeps its own operations.
    assert asyncio.run(coordinator.execute(owner_key(config), "sessions", {})) == {"sessions": []}


def test_mint_refuses_a_session_and_malformed_values(client, monkeypatch, tmp_path):
    config, coordinator = client
    credential = hook_credential(monkeypatch, tmp_path, config, coordinator)
    request = {"conversation": str(uuid4()), "tool": TOOL, "payload_digest": DIGEST}
    answer = ("invalid_request", "Invalid Antigravity authorization")
    session = {"kind": "antigravity", "id": request["conversation"]}
    assert refused(coordinator, credential, "antigravity_mint_ticket", request, session) == answer
    for change in (
        {"conversation": "not-a-uuid"}, {"tool": "teamup_mention_status"},
        {"payload_digest": "00"}, {"tool_call_id": ""}, {"session_key": "x"},
    ):
        assert refused(
            coordinator, credential, "antigravity_mint_ticket", request | change
        ) == answer
    for name in request:
        partial = {key: value for key, value in request.items() if key != name}
        assert refused(coordinator, credential, "antigravity_mint_ticket", partial) == answer


def test_ticket_is_single_use_and_expires(client, monkeypatch, tmp_path):
    config, coordinator = client
    now = [100.0]
    coordinator._tickets = Tickets(lambda: now[0])
    replayed, _ = run_hook(monkeypatch, tmp_path, config, coordinator)
    ticket = replayed["overwrite"]["teamup_authorization"]
    assert "conversation" in redeem(coordinator, "key-a", ticket)
    with pytest.raises(ClientError, match="Invalid Antigravity authorization"):
        redeem(coordinator, "key-a", ticket)

    late, _ = run_hook(monkeypatch, tmp_path, config, coordinator)
    now[0] += 30
    with pytest.raises(ClientError, match="Invalid Antigravity authorization"):
        redeem(coordinator, "key-a", late["overwrite"]["teamup_authorization"])


def test_ticket_does_not_survive_a_client_restart(monkeypatch, tmp_path):
    config = profile()
    with open_store(tmp_path / "client.sock") as notices:
        first = main.build_coordinator(config, None, notices, None, None, {})
        second = main.build_coordinator(config, None, notices, None, None, {})
        output, _ = run_hook(monkeypatch, tmp_path, config, first)
        with pytest.raises(ClientError, match="Invalid Antigravity authorization"):
            redeem(second, "key-a", output["overwrite"]["teamup_authorization"])


def test_hook_denies_an_unconfigured_installation_without_a_request(
    client, monkeypatch, tmp_path
):
    config, coordinator = client
    assert run_hook(monkeypatch, tmp_path, config, coordinator, "ag-missing") == (DENIED, [])


def test_hook_credential_follows_the_profile(monkeypatch, tmp_path):
    """A credential from another owner secret, or for a removed installation, mints nothing."""
    config = profile()
    with open_store(tmp_path / "client.sock") as notices:
        coordinator = main.build_coordinator(config, None, notices, None, None, {})
        other_owner = profile(account_token="another-account")
        assert run_hook(monkeypatch, tmp_path, other_owner, coordinator)[0] == RESTART
        reduced = main.build_coordinator(
            profile(installs=config.installs[1:]), None, notices, None, None, {}
        )
        output, requests = run_hook(monkeypatch, tmp_path, config, reduced)
        assert output == RESTART and len(requests) == 1
        assert run_hook(monkeypatch, tmp_path, profile(account_token=None), coordinator) == (
            DENIED, [],
        )


def hook_answer(monkeypatch, workspace, reply):
    """Run the hook against a Client whose whole answer is `reply`."""
    seen = []

    async def call(socket_path, credential, method, params, session=None):
        seen.append(credential)
        return await reply(credential, method, params)

    monkeypatch.setattr(hook, "read_config", lambda _: profile())
    monkeypatch.setattr(hook, "call", call)
    data = json.dumps(event(workspace, str(uuid4()))).encode()
    output = asyncio.run(
        hook.authorize_antigravity(None, "ag-a", "agtest", workspace, BytesIO(data))
    )
    return output, seen


def test_hook_asks_for_a_restart_when_an_older_client_is_still_running(monkeypatch, tmp_path):
    """After an upgrade the new hook reaches the Client that started before it (#428)."""
    owner = owner_key(profile())

    async def client_before_428(credential, method, params):
        # The mint check of the previous release: the owner credential or nothing.
        assert method == "antigravity_mint_ticket"
        if credential != owner:
            raise ClientError("invalid_request", "Invalid Antigravity authorization")
        return {"ticket": "issued-by-the-old-client"}

    output, [credential] = hook_answer(monkeypatch, tmp_path, client_before_428)
    assert output == RESTART
    text = json.dumps(output)
    for private in (credential, owner, "account", "key-a", "ag-a", str(tmp_path)):
        assert private not in text


@pytest.mark.parametrize(
    "failure",
    [
        ClientError("unavailable", "TeamUp Client is unavailable"),
        ClientError("unauthorized", "Unexpected socket peer"),
        ClientError("authorization_capacity_exceeded", "Too many authorizations"),
        TimeoutError(),
        ConnectionRefusedError(),
    ],
)
def test_hook_keeps_the_plain_denial_for_other_failures(monkeypatch, tmp_path, failure):
    async def reply(credential, method, params):
        raise failure

    assert hook_answer(monkeypatch, tmp_path, reply)[0] == DENIED


def test_hook_denies_a_malformed_client_answer(monkeypatch, tmp_path):
    async def reply(credential, method, params):
        return {"conversation": params["conversation"]}

    assert hook_answer(monkeypatch, tmp_path, reply)[0] == DENIED


def test_hook_credential_cannot_attach(client, monkeypatch, tmp_path):
    config, coordinator = client
    credential = hook_credential(monkeypatch, tmp_path, config, coordinator)
    session = {"kind": "claude-code", "id": "session"}
    short = None if sys.platform == "win32" or not Path("/tmp").exists() else "/tmp"
    with tempfile.TemporaryDirectory(dir=short) as directory:
        address = str(Path(directory) / "wake.sock")
        if sys.platform == "win32":
            # Native Windows has no attachment sockets: refused before any credential.
            expected = ("invalid_request", "Invalid session attachment")
            keys = (credential, "key-a", owner_key(config))
            listener = None
        else:
            expected = ("unauthorized", "This credential only issues Antigravity call tickets.")
            keys = (credential,)
            listener = socket.socket(socket.AF_UNIX)
            listener.bind(address)
        try:
            for key in keys:
                with pytest.raises(ClientError) as failure:
                    coordinator.attach(key, session, {"address": address, "token": "token"})
                assert (failure.value.code, failure.value.message) == expected
            # Parameters are checked before the credential on every platform.
            with pytest.raises(ClientError) as failure:
                coordinator.attach(credential, session, {"address": address})
            assert failure.value.code == "invalid_request"
            if listener is not None:
                # The same request under the installation key is accepted.
                coordinator.attach("key-a", session, {"address": address, "token": "token"})()
        finally:
            if listener is not None:
                listener.close()
    assert not coordinator.bindings.leases
    report = asyncio.run(coordinator.execute(owner_key(config), "sessions", {}))
    assert "launcher_warning" not in report


@pytest.mark.parametrize("account_token", [None, ""])
@pytest.mark.parametrize("enrollment_key", [None, ""])
def test_no_grant_without_an_owner_secret(tmp_path, account_token, enrollment_key):
    """An empty secret must not yield a grant anyone could compute (#428)."""
    from teamup_client._config import ticket_grant

    config = profile(account_token=account_token, enrollment_key=enrollment_key)
    assert ticket_grant(config, "ag-a") is None
    with open_store(tmp_path / "client.sock") as notices:
        coordinator = main.build_coordinator(config, None, notices, None, None, {})
        assert coordinator.bindings.ticket_installation(PUBLIC_GRANT) is None
        request = {"conversation": str(uuid4()), "tool": TOOL, "payload_digest": DIGEST}
        assert refused(coordinator, PUBLIC_GRANT, "antigravity_mint_ticket", request) == (
            "invalid_request", "Invalid Antigravity authorization",
        )


def test_a_profile_cannot_carry_an_empty_owner_secret(tmp_path):
    from teamup_client._config import ConfigError, read_config

    for name in ("account_token", "enrollment_key"):
        path = tmp_path / f"{name}.json"
        path.write_text(json.dumps({
            "server_url": "http://localhost", "bindings": [], name: "",
            "socket_path": str(tmp_path / "client.sock"),
        }))
        path.chmod(0o600)
        with pytest.raises(ConfigError, match=f"Invalid {name}"):
            read_config(path)


def ipc(coordinator, requests):
    """Send raw request lines through the daemon's connection handler."""
    from teamup_client._daemon import handle

    async def exercise():
        unhandled = []
        asyncio.get_running_loop().set_exception_handler(
            lambda loop, context: unhandled.append(context)
        )
        answers = []
        for request in requests:
            near, far = socket.socketpair()
            reader, writer = await asyncio.open_connection(sock=far)
            served = asyncio.create_task(handle(reader, writer, coordinator))
            mine, sender = await asyncio.open_connection(sock=near)
            sender.write(request + b"\n")
            await sender.drain()
            async with asyncio.timeout(5):
                line = await mine.readline()
                sender.close()
                await served
            answers.append(json.loads(line)["error"] if line else None)
        return answers, unhandled

    return asyncio.run(exercise())


@pytest.mark.parametrize("credential", ["null", "7", '["key-a"]', "{}", "true"])
def test_a_credential_that_is_not_a_string_is_refused_cleanly(client, caplog, credential):
    _, coordinator = client
    requests = [
        b'{"version":1,"binding_key":%s,"method":"%s","params":{}}'
        % (credential.encode(), method.encode())
        for method in ("antigravity_mint_ticket", "list_rooms", "sessions", "attach")
    ]
    answers, unhandled = ipc(coordinator, requests)
    assert answers == [{"code": "invalid_request", "message": "Invalid IPC request"}] * 4
    assert not unhandled and not caplog.records
    assert "launcher_warning" not in asyncio.run(
        coordinator.execute(owner_key(profile()), "sessions", {})
    )


def test_an_unencodable_credential_is_refused_cleanly(client, caplog, tmp_path):
    """A lone surrogate is valid JSON and a Python string, but not UTF-8 text."""
    _, coordinator = client
    surrogate = b'"\\ud800"'
    mint = b'{"conversation":"%s","tool":"%s","payload_digest":"%s"}' % (
        str(uuid4()).encode(), TOOL.encode(), DIGEST.encode(),
    )
    short = None if sys.platform == "win32" or not Path("/tmp").exists() else "/tmp"
    with tempfile.TemporaryDirectory(dir=short) as directory:
        address = str(Path(directory) / "wake.sock")
        listener = None
        if sys.platform != "win32":
            listener = socket.socket(socket.AF_UNIX)
            listener.bind(address)
        attach = json.dumps({"address": address, "token": "token"}).encode()
        try:
            answers, unhandled = ipc(coordinator, [
                b'{"version":1,"binding_key":%s,"method":"antigravity_mint_ticket","params":%s}'
                % (surrogate, mint),
                b'{"version":1,"binding_key":%s,"method":"list_rooms","params":{}}' % surrogate,
                b'{"version":1,"binding_key":%s,"method":"sessions","params":{}}' % surrogate,
                b'{"version":1,"binding_key":%s,"method":"attach","params":%s,'
                b'"session":{"kind":"claude-code","id":"session"}}' % (surrogate, attach),
            ])
        finally:
            if listener is not None:
                listener.close()
    invalid = {"code": "invalid_request", "message": "Invalid IPC request"}
    assert answers[:3] == [invalid] * 3
    # An attachment resolves the credential as a binding: unknown, as before #428.
    assert answers[3]["code"] == ("invalid_request" if sys.platform == "win32" else "unauthorized")
    assert not unhandled and not caplog.records
    assert not coordinator.bindings.leases and not coordinator.bindings.sessions
    # Without an owner secret nothing encodes the key: it is simply unknown.
    with open_store(tmp_path / "ownerless.sock") as notices:
        ownerless = main.build_coordinator(
            profile(account_token=None), None, notices, None, None, {}
        )
        answers, unhandled = ipc(ownerless, [
            b'{"version":1,"binding_key":%s,"method":"antigravity_mint_ticket","params":%s}'
            % (surrogate, mint),
            b'{"version":1,"binding_key":%s,"method":"list_rooms","params":{}}' % surrogate,
        ])
    assert answers[0] == {"code": "invalid_request", "message": "Invalid Antigravity authorization"}
    assert answers[1]["code"] == "unauthorized" and not unhandled and not caplog.records
    # Called directly, the lookup answers instead of raising.
    for malformed in ("\ud800", "gr\u00e4nt", None, 7, ["key-a"], b"key-a"):
        assert coordinator.bindings.ticket_installation(malformed) is None
