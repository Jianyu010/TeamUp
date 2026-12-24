"""The native Antigravity hook may obtain a ticket for its own installation only (#428)."""

import asyncio
import json
from io import BytesIO
from types import SimpleNamespace
from uuid import uuid4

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
SESSION = {"harness_instance_id": "ag-a", "session_key": "0c4f0f0e-6d0b-4f0c-9d2b-3f1f5f3f9a10"}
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
        assert run_hook(monkeypatch, tmp_path, other_owner, coordinator)[0] == DENIED
        reduced = main.build_coordinator(
            profile(installs=config.installs[1:]), None, notices, None, None, {}
        )
        output, requests = run_hook(monkeypatch, tmp_path, config, reduced)
        assert output == DENIED and len(requests) == 1
        assert run_hook(monkeypatch, tmp_path, profile(account_token=None), coordinator) == (
            DENIED, [],
        )
