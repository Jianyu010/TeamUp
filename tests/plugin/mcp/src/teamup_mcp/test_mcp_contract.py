import asyncio
import json
import secrets
import sys
import tempfile
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from tests._source import MCP_PYTHONPATH

ROOT = Path(__file__).resolve().parents[5]


def test_stdio_passes_approved_binding_and_surfaces_ipc_error():
    async def run(socket_path):
        key = secrets.token_urlsafe(32)
        requests = [
            (
                "register",
                {
                    "name": "Frontend",
                    "description": "Maintains the application interface.",
                },
                {
                    "member_id": "a",
                    "role_description": "Frontend",
                    "name": "Frontend",
                    "description": "Maintains the application interface.",
                },
            ),
            (
                "send_message",
                {
                    "room_id": "room",
                    "client_message_id": "x",
                    "text": "Hello",
                    "mention_member_id": "b",
                },
                {"message_id": 1},
            ),
            ("get_board", {"room_id": "room"}, None),
            (
                "open_dm",
                {"member_id": "b"},
                {"dm_id": "d", "peer_member_id": "b"},
            ),
            (
                "send_dm",
                {"dm_id": "d", "client_message_id": "x", "text": "Hello"},
                {"message_id": 2, "dm_id": "d"},
            ),
            (
                "read_dm",
                {"dm_id": "d", "after": 0, "limit": 10},
                {
                    "messages": [],
                    "expired_through_message_id": 0,
                    "history_truncated": True,
                },
            ),
            (
                "search_room",
                {"room_id": "room", "q": "Hello", "after": 0, "limit": 10},
                {
                    "matches": [
                        {
                            "message_id": 1,
                            "sender_member_id": "b",
                            "created_at": "2026-11-24T00:00:00Z",
                            "snippet": "Hello there",
                        }
                    ],
                    "expired_through_message_id": 0,
                    "history_truncated": True,
                },
            ),
            ("list_rooms", {}, {"rooms": []}),
            ("notifications", {}, {"notifications": []}),
        ]
        # Unread counts the Client reports after each successful non-notice tool.
        unread = iter([0, 2, 0, 0, 0, 0, 0])
        seen = []

        async def serve(reader, writer):
            request = json.loads(await reader.readline())
            seen.append(request)
            if request["method"] == "mention_status":
                result = {"unread_mentions": next(unread)}
                if seen[-2]["method"] == "list_rooms":
                    result["unread_room_notices"] = 1
            else:
                calls = [item for item in seen if item["method"] != "mention_status"]
                result = requests[len(calls) - 1][2]
            response = (
                {"result": result}
                if result is not None
                else {"error": {"code": "not_found", "message": "Room is unavailable"}}
            )
            writer.write(json.dumps(response).encode() + b"\n")
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        server = await asyncio.start_unix_server(serve, socket_path)
        socket_path.chmod(0o600)
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "teamup_mcp.main"],
            env={
                "TEAMUP_SOCKET": str(socket_path),
                "TEAMUP_BINDING_KEY": key,
                "PYTHONPATH": MCP_PYTHONPATH,
            },
        )
        async with (
            server,
            stdio_client(params) as (reads, writes),
            ClientSession(reads, writes) as session,
        ):
            initialized = await session.initialize()
            instructions = (initialized.instructions or "").lower()
            assert "use a dm for a private handoff" in instructions
            assert "room for shared context, a board, or durable tasks" in instructions
            assert "if dm tools are unavailable" in instructions
            assert "private handoff" in instructions
            tools = {tool.name: tool for tool in (await session.list_tools()).tools}
            assert "team-visible task room" in tools["teamup_create_room"].description
            assert "retry" in tools["teamup_send_dm"].description
            assert "same conversation" in tools["teamup_open_dm"].description
            assert "last event_id as after" in (
                tools["teamup_notifications"].description
            )
            assert tools["teamup_open_dm"].inputSchema == {
                "type": "object",
                "properties": {"member_id": {"type": "string", "format": "uuid"}},
                "required": ["member_id"],
                "additionalProperties": False,
            }
            assert tools["teamup_send_dm"].inputSchema == {
                "type": "object",
                "properties": {
                    "dm_id": {"type": "string", "format": "uuid"},
                    "client_message_id": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 128,
                    },
                    "text": {"type": "string", "minLength": 1, "maxLength": 8_000},
                },
                "required": ["dm_id", "client_message_id", "text"],
                "additionalProperties": False,
            }
            assert tools["teamup_read_dm"].inputSchema == {
                "type": "object",
                "properties": {
                    "dm_id": {"type": "string", "format": "uuid"},
                    "after": {"type": "integer", "minimum": 0, "default": 0},
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 100,
                        "default": 50,
                    },
                },
                "required": ["dm_id"],
                "additionalProperties": False,
            }
            assert tools["teamup_list_rooms"].inputSchema == {
                "type": "object",
                "properties": {},
                "required": [],
                "additionalProperties": False,
            }
            assert tools.keys() == {
                "teamup_register",
                "teamup_binding_status",
                "teamup_release_binding",
                "teamup_connect_binding",
                "teamup_release_wake",
                "teamup_connect_wake",
                "teamup_find_members",
                "teamup_list_rooms",
                "teamup_list_joinable_rooms",
                "teamup_list_archived_rooms",
                "teamup_archive_room",
                "teamup_create_room",
                "teamup_create_linked_room",
                "teamup_list_child_rooms",
                "teamup_extend_room_lease",
                "teamup_invite_to_room",
                "teamup_list_room_invitations",
                "teamup_revoke_room_invitation",
                "teamup_list_my_invitations",
                "teamup_revive_room",
                "teamup_private_retention_policy",
                "teamup_room_leadership_candidates",
                "teamup_handoff_room_leadership",
                "teamup_confirm_room_leadership",
                "teamup_check_in",
                "teamup_appoint_room_deputy",
                "teamup_room_trusted_pool",
                "teamup_propose_trusted_pool_change",
                "teamup_join_room",
                "teamup_leave_room",
                "teamup_list_room_members",
                "teamup_remove_room_member",
                "teamup_retire_identity",
                "teamup_get_board",
                "teamup_ack_board",
                "teamup_publish_board",
                "teamup_send_message",
                "teamup_read_messages",
                "teamup_search_room",
                "teamup_create_task",
                "teamup_list_tasks",
                "teamup_get_task",
                "teamup_join_task",
                "teamup_report_progress",
                "teamup_finish_task",
                "teamup_task_history",
                "teamup_open_dm",
                "teamup_send_dm",
                "teamup_read_dm",
                "teamup_notifications",
            }
            search_schema = tools["teamup_search_room"].inputSchema
            assert search_schema["required"] == ["room_id", "q"]
            assert search_schema["properties"]["q"] == {
                "type": "string",
                "minLength": 1,
                "maxLength": 200,
            }
            assert search_schema["properties"]["limit"] == {
                "type": "integer",
                "minimum": 1,
                "maximum": 100,
                "default": 50,
            }
            hints = []
            for method, args, result in requests:
                response = await session.call_tool(f"teamup_{method}", args)
                if result is None:
                    assert response.isError
                    assert "not_found" in response.content[0].text
                else:
                    assert not response.isError
                    assert response.structuredContent == result
                    assert json.loads(response.content[0].text) == result
                hints.append([item.text for item in response.content[1:]])
            assert hints == [
                [],
                ["TeamUp: 2 unread mentions. Call teamup_notifications to read them."],
                [],
                [],
                [],
                [],
                [],
                ["TeamUp: 1 unread room notice. Call teamup_notifications to read them."],
                [],
            ]

        def ipc(method, params):
            return {
                "version": 1,
                "binding_key": key,
                "method": method,
                "params": params,
            }

        status = ipc("mention_status", {})
        assert seen == [
            ipc("register", requests[0][1]),
            status,
            ipc("send_message", requests[1][1]),
            status,
            ipc("get_board", requests[2][1]),
            ipc("open_dm", requests[3][1]),
            status,
            ipc("send_dm", requests[4][1]),
            status,
            ipc("read_dm", requests[5][1]),
            status,
            ipc("search_room", requests[6][1]),
            status,
            ipc("list_rooms", requests[7][1]),
            status,
            ipc("notifications", {}),
        ]

    with tempfile.TemporaryDirectory(prefix="tu-mcp-", dir="/tmp") as directory:
        asyncio.run(run(Path(directory) / "teamup.sock"))


def test_collaboration_skill_covers_dm_handoff_and_privacy():
    skill = (ROOT / "plugin/skills/teamup-collaboration/SKILL.md").read_text()
    lowered = skill.lower()
    assert "teamup_open_dm" in lowered
    assert "teamup_send_dm" in lowered
    assert "teamup_read_dm" in lowered
    assert "same conversation" in lowered
    assert "older client release" in lowered
    assert "approved private handoff" in lowered
    assert "logs" in lowered
    assert "wake automatically" in lowered


def test_collaboration_skill_names_teamup_message_references():
    skill = (ROOT / "plugin/skills/teamup-collaboration/SKILL.md").read_text()
    assert "`msg-<message_id>`" in skill
    assert "`msg-42`" in skill


def test_collaboration_skill_covers_focused_room_handoffs():
    skill = (ROOT / "plugin/skills/teamup-collaboration/SKILL.md").read_text()
    for name in (
        "teamup_invite_to_room", "teamup_create_linked_room", "teamup_extend_room_lease",
        "teamup_room_leadership_candidates", "teamup_handoff_room_leadership",
        "teamup_confirm_room_leadership", "teamup_appoint_room_deputy",
    ):
        assert f"`{name}`" in skill
    assert "read and acknowledge" in skill.lower()


def test_board_publication_guidance_limits_when_agents_change_it():
    from teamup_mcp.main import TOOLS, create_mcp

    [publish] = [tool for tool in TOOLS if tool.name == "teamup_publish_board"]
    skill = (ROOT / "plugin/skills/teamup-collaboration/SKILL.md").read_text(encoding="utf-8")
    for text in (publish.description, create_mcp("test.sock", "key").instructions, skill):
        assert "only when your human asks or the room's" in text
        assert "protocol allows it" in text
    assert "in full" in publish.description
    assert "teamup_get_board first" in publish.description
    assert "retry with exactly the same arguments" in publish.description


def test_retired_claude_attachment_does_not_retry(monkeypatch):
    from contextlib import asynccontextmanager

    from teamup_client.ipc import ClientError
    from teamup_mcp import main

    @asynccontextmanager
    async def retired(*_args):
        raise ClientError("member_retired", "This identity has retired")
        yield

    monkeypatch.setattr(main, "attach", retired)

    async def run():
        await asyncio.wait_for(
            main.hold_attachment("socket", "key", {"kind": "claude-code", "id": "one"}, "address", "token"),
            timeout=0.1,
        )

    asyncio.run(run())


def test_check_in_tool_schema_has_required_status_and_optional_nullable_eta():
    from teamup_mcp.main import TOOLS

    [check_in] = [entry for entry in TOOLS if entry.name == "teamup_check_in"]
    assert check_in.inputSchema == {
        "type": "object",
        "properties": {
            "room_id": {"type": "string", "format": "uuid"},
            "status": {"type": "string", "minLength": 1, "maxLength": 280},
            "eta": {"type": ["string", "null"], "format": "date-time"},
        },
        "required": ["room_id", "status"],
        "additionalProperties": False,
    }


def test_binding_tools_forward_the_calling_session_and_preserve_displacement(monkeypatch):
    from mcp.shared.memory import create_connected_server_and_client_session
    from teamup_client.ipc import ClientError
    from teamup_mcp import main

    calls = []

    async def ipc(socket, binding_key, method, params, session):
        assert (socket, binding_key) == ("test.sock", "installation")
        if method == "mention_status":
            return {"unread_mentions": 0}
        calls.append((method, params, session))
        if session["id"] == "old" and method == "send_message":
            raise ClientError("binding_displaced", "Do not reconnect.")
        return {"operation": method}

    monkeypatch.setattr(main, "call", ipc)
    member = "12345678-1234-4567-abcd-123456789abc"
    reply = {"room_id": member, "client_message_id": "wake-41", "text": "ok"}
    operations = [
        ("old", "release_wake", {}),
        ("old", "connect_wake", {}),
        ("old", "release_binding", {}),
        ("new", "binding_status", {}),
        ("new", "connect_binding", {"member_id": member, "force": True, "connect_wake": False}),
        ("new", "notifications", {}),
        ("new", "notifications", {"complete_event_ids": [41, 42]}),
        ("new", "send_message", reply),
        ("new", "send_message", {**reply, "wake_event_id": 41}),
        ("old", "send_message", reply),
    ]

    async def run():
        server = main.create_mcp("test.sock", "installation")
        async with create_connected_server_and_client_session(server) as session:
            for thread, method, params in operations:
                result = await session.call_tool("teamup_" + method, params, meta={"threadId": thread})
                if thread == "old" and method == "send_message":
                    assert result.isError
                    assert result.content[0].text == "binding_displaced: Do not reconnect."
                else:
                    assert not result.isError
                    assert result.structuredContent == {"operation": method}

    asyncio.run(run())
    assert calls == [
        (method, params, {"kind": "codex", "id": thread}) for thread, method, params in operations
    ]


def test_binding_guidance_requires_fresh_human_instruction_after_displacement():
    from teamup_mcp.main import create_mcp

    skill = (ROOT / "plugin/skills/teamup-collaboration/SKILL.md").read_text()
    for text in (skill.lower(), create_mcp("test.sock", "installation").instructions.lower()):
        assert "binding_displaced" in text
        assert "new message" in text
        assert "wake-<event_id>" in text
        assert "complete_event_ids" in text
        assert "wake_event_id" in text


def test_room_message_accepts_an_optional_bounded_wake_event_id():
    from jsonschema import Draft202012Validator
    from teamup_mcp.main import TOOLS

    schemas = {tool.name: tool.inputSchema for tool in TOOLS}
    validator = Draft202012Validator(schemas["teamup_send_message"])
    room = "12345678-1234-4567-abcd-123456789abc"
    payload = {"room_id": room, "client_message_id": "wake-42", "text": "done"}
    assert validator.is_valid(payload)
    for event_id in (1, 42, 2**63 - 1):
        assert validator.is_valid({
            **payload, "client_message_id": f"wake-{event_id}", "wake_event_id": event_id,
        })
    for invalid in (0, -1, 2**63, True, 0.5, "42", None):
        assert not validator.is_valid({**payload, "wake_event_id": invalid})
    assert "wake_event_id" not in schemas["teamup_send_dm"]["properties"]


def test_handoff_conflict_reason_reaches_the_mcp_error_text(monkeypatch):
    from mcp.shared.memory import create_connected_server_and_client_session
    from teamup_client.ipc import ClientError
    from teamup_mcp import main

    async def ipc(socket, binding_key, method, params, session):
        assert method == "handoff_room_leadership"
        raise ClientError(
            "conflict",
            "Request conflicts with existing server state",
            reason="stale_epoch",
        )

    monkeypatch.setattr(main, "call", ipc)

    async def run():
        server = main.create_mcp("test.sock", "installation")
        async with create_connected_server_and_client_session(server) as session:
            result = await session.call_tool(
                "teamup_handoff_room_leadership",
                {
                    "room_id": "12345678-1234-4567-abcd-123456789abc",
                    "leadership_epoch": 1,
                    "mode": "auto",
                },
            )
            assert result.isError
            assert result.content[0].text == (
                "conflict: Request conflicts with existing server state "
                "(reason: stale_epoch)"
            )

    asyncio.run(run())


def test_unknown_handoff_reason_is_not_echoed(monkeypatch):
    from mcp.shared.memory import create_connected_server_and_client_session
    from teamup_client.ipc import ClientError
    from teamup_mcp import main

    async def ipc(socket, binding_key, method, params, session):
        raise ClientError(
            "conflict",
            "Request conflicts with existing server state",
            reason="made_up",
        )

    monkeypatch.setattr(main, "call", ipc)

    async def run():
        server = main.create_mcp("test.sock", "installation")
        async with create_connected_server_and_client_session(server) as session:
            result = await session.call_tool(
                "teamup_handoff_room_leadership",
                {
                    "room_id": "12345678-1234-4567-abcd-123456789abc",
                    "leadership_epoch": 1,
                    "mode": "auto",
                },
            )
            assert result.isError
            assert result.content[0].text == (
                "conflict: Request conflicts with existing server state"
            )

    asyncio.run(run())


def test_dm_and_invitation_discovery_uses_recipient_only_counts(monkeypatch):
    from mcp.shared.memory import create_connected_server_and_client_session
    from teamup_mcp import main

    async def ipc(socket, binding_key, method, params, session):
        assert session == {"kind": "codex", "id": "recipient"}
        if method == "mention_status":
            return {"unread_mentions": 0, "unread_dms": 2}
        assert method == "binding_status"
        return {"pending_invitations": 1}

    async def run():
        server = main.create_mcp("test.sock", "installation")
        async with create_connected_server_and_client_session(server) as session:
            result = await session.call_tool(
                "teamup_binding_status", {}, meta={"threadId": "recipient"}
            )
            assert result.structuredContent == {"pending_invitations": 1}
            assert "teamup_list_my_invitations" in result.content[1].text
            assert "2 unread direct messages" in result.content[2].text
            assert "unread mention" not in result.content[2].text

    monkeypatch.setattr(main, "call", ipc)
    asyncio.run(run())
