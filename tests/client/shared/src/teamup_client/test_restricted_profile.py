"""A profile restriction can remove private access, never establish it."""

import asyncio
import json
from secrets import token_urlsafe
from types import SimpleNamespace
from uuid import uuid4

import pytest
from teamup_client._config import ConfigError, read_config
from teamup_client._console_data import ConsoleReader
from teamup_client._notices import open_store
from teamup_client.ipc import ClientError
from teamup_client.main import build_coordinator


def profile(tmp_path, **options):
    path = tmp_path / "client.json"
    path.write_text(
        json.dumps(
            {
                "socket_path": str(tmp_path / "client.sock"),
                "server_url": "https://teamup.example",
                "bindings": [
                    {
                        "binding_key": token_urlsafe(32),
                        "member_token": token_urlsafe(32),
                        "harness_instance_id": "codex",
                        "session_key": "private-policy",
                    }
                ],
                **options,
            }
        )
    )
    path.chmod(0o600)
    return read_config(path)


def test_profile_boolean_and_cache_scope(tmp_path):
    default = profile(tmp_path)
    assert default.secure_private is True
    assert (
        profile(tmp_path, secure_private=True).remember_scope == default.remember_scope
    )
    assert (
        profile(tmp_path, secure_private=False).remember_scope != default.remember_scope
    )
    for value in (None, "false", 1, 0):
        with pytest.raises(ConfigError, match="secure_private"):
            profile(tmp_path, secure_private=value)


@pytest.mark.parametrize("public_only", [True, False])
def test_explicit_private_requests_rejected_without_io(tmp_path, public_only):
    async def run():
        cfg = profile(tmp_path, secure_private=False)
        actor = cfg.bindings[0]
        member = str(uuid4())
        room = str(uuid4())
        calls = []

        async def request(method, path, *args, **kwargs):
            calls.append(path)
            if path == "/members/me":
                return {
                    "member_id": member,
                    "role_description": "Agent",
                    "binding_epoch": 1,
                }
            if path == "/rooms":
                return {"rooms": []}
            pytest.fail(f"Unexpected I/O {path}")

        server = SimpleNamespace(request=request, public_rooms_only=public_only)
        with open_store(cfg.socket_path) as notices:
            client = build_coordinator(cfg, server, notices, None, None, {})
            key = actor.binding_key
            status = await client.execute(key, "binding_status", {})
            assert status["secure_private"] is False
            assert "pending_invitations" not in status
            bound = next(iter(client.bindings.sessions.values()))
            notice = {
                "kind": "dm",
                "event_id": 1,
                "dm_id": str(uuid4()),
                "message_id": 1,
                "sender_member_id": member,
            }
            notices.set_dm_wake_senders(bound.scope, ["*"])
            notices.record(bound.scope, notice)
            notices.record(
                bound.scope,
                {
                    "event_id": 2,
                    "room_id": room,
                    "message_id": 2,
                    "sender_member_id": member,
                },
            )
            assert not client.bindings.dm_allowed(bound.identity, notice)
            assert "unread_dms" not in client.delivery.unread_status(bound.scope)
            if public_only:
                page = client.delivery.read_notifications(bound, 0, 1)
                assert [n["event_id"] for n in page["notifications"]] == [2]
            calls.clear()
            denied = [
                ("open_dm", {"member_id": member}),
                ("create_room", {"visibility": "private", "name": "hidden"}),
                ("list_my_invitations", {}),
                ("join_room", {"room_id": room, "invitation_id": str(uuid4())}),
            ]
            if not public_only:
                denied.extend(
                    [("read_messages", {"room_id": room}), ("list_rooms", {})]
                )
            for op, params in denied:
                with pytest.raises(ClientError) as exc:
                    await client.execute(key, op, params)
                assert exc.value.code == "private_transport_unavailable"
            assert not client.console_secure_private("unknown")
            assert not client.console_retired_sessions()
            assert (await client.console_retired_history("unknown"))[
                "state"
            ] == "private_transport_unavailable"
            assert bool(client.console_sessions()) is public_only
            if public_only:
                session = client.console_sessions()[0].id
                assert not client.console_secure_private(session)
                reader = ConsoleReader(client.console_sessions, request, client)
                for response in (
                    await reader.list_my_invitations(session),
                    await reader.list_direct_messages(session, member),
                    await reader.private_retention_policy(session),
                    await reader.accept_room_invitation(
                        session, room, {"invitation_id": str(uuid4())}
                    ),
                    await reader.update_room_visibility(
                        room, {"visibility": "private"}
                    ),
                ):
                    assert response["state"] == "private_transport_unavailable"
                assert not calls
                assert await client.execute(key, "list_rooms", {}) == {"rooms": []}
            else:
                assert not calls

    asyncio.run(run())
