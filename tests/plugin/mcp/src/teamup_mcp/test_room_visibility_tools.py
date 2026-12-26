"""MCP tools for hidden rooms (docs/modules/room-visibility.md#callers)."""

import asyncio

from mcp.shared.memory import create_connected_server_and_client_session
from teamup_client.ipc import ClientError
from teamup_mcp import main

ROOM = "00000000-0000-4000-8000-000000000003"
BARE = "Invalid agent method or parameters"
UNSUPPORTED = (
    "unsupported_capability",
    (
        "This TeamUp Server does not offer hidden rooms (room_visibility), so nothing was sent "
        "and no room was created or changed."
    ),
)
HIDDEN_REQUESTS = [
    ("teamup_create_room", {"name": "Plan", "visible_to": ["bobby"]}),
    ("teamup_create_room", {"name": "Plan", "visible_to": []}),
    ("teamup_room_visible_to", {"room_id": ROOM}),
    ("teamup_grant_room_visibility", {"room_id": ROOM, "username": "bobby"}),
]


def _session(monkeypatch, answer):
    seen = []

    async def ipc(socket, key, method, params, session):
        if method == "mention_status":
            return {"unread_mentions": 0}
        seen.append((method, params))
        if isinstance(answer["value"], Exception):
            raise answer["value"]
        return answer["value"]

    monkeypatch.setattr(main, "call", ipc)
    server = main.create_mcp("test.sock", "key", {"kind": "claude-code", "id": "session"})
    return seen, create_connected_server_and_client_session(server)


def test_the_tools_pass_their_arguments_to_the_client_unchanged(monkeypatch):
    answer = {"value": {"room_id": ROOM, "visible_to_enabled": True, "visible_to": ["alice", "bobby"]}}
    seen, session = _session(monkeypatch, answer)

    async def exercise():
        async with session as client:
            for name, arguments in HIDDEN_REQUESTS:
                result = await client.call_tool(name, arguments)
                assert not result.isError, result.content
                assert result.structuredContent == answer["value"]

    asyncio.run(exercise())
    assert seen == [(name.removeprefix("teamup_"), arguments) for name, arguments in HIDDEN_REQUESTS]


def test_a_null_visible_to_is_left_out_of_the_request(monkeypatch):
    """So a local Client from before hidden rooms creates the ordinary room too."""
    seen, session = _session(monkeypatch, {"value": {"room_id": ROOM}})

    async def exercise():
        async with session as client:
            result = await client.call_tool("teamup_create_room", {"name": "Plan", "visible_to": None})
            assert not result.isError, result.content

    asyncio.run(exercise())
    assert seen == [("create_room", {"name": "Plan"})]


def test_a_server_without_hidden_rooms_is_reported_in_the_clients_plain_words(monkeypatch):
    answer = {"value": ClientError(*UNSUPPORTED)}
    _, session = _session(monkeypatch, answer)

    async def exercise():
        async with session as client:
            for name, arguments in HIDDEN_REQUESTS:
                result = await client.call_tool(name, arguments)
                assert result.isError
                # The Client's sentence, and nothing that guesses at another cause.
                assert result.content[0].text == f"{UNSUPPORTED[0]}: {UNSUPPORTED[1]}"

    asyncio.run(exercise())


def test_an_older_local_client_is_named_as_a_possible_cause(monkeypatch):
    answer = {"value": ClientError("invalid_request", "Invalid agent method or parameters")}
    _, session = _session(monkeypatch, answer)

    async def exercise():
        async with session as client:
            for name, arguments in HIDDEN_REQUESTS:
                text = (await client.call_tool(name, arguments)).content[0].text
                assert text.startswith("invalid_request: Invalid agent method or parameters")
                assert "Nothing was created or changed" in text
                assert "may be older than this plugin and not know hidden rooms" in text
                assert "update the TeamUp Client" in text
                assert "Do not create an ordinary room instead" in text
            # An ordinary request that is refused says nothing about hidden rooms.
            for name, arguments in (
                ("teamup_create_room", {"name": "Plan"}),
                ("teamup_room_trusted_pool", {"room_id": ROOM}),
            ):
                text = (await client.call_tool(name, arguments)).content[0].text
                assert "hidden rooms" not in text

    asyncio.run(exercise())


def test_a_refusal_the_client_explained_is_passed_on_with_its_reason_and_no_guess(monkeypatch):
    refusals = (
        ClientError("invalid_request", "No enabled TeamUp account has this username."),
        ClientError("conflict", "The Server has no ledger.", reason="reconciliation_ledger_required"),
    )
    answer = {}
    _, session = _session(monkeypatch, answer)

    async def exercise():
        async with session as client:
            texts = []
            for answer["value"] in refusals:
                result = await client.call_tool(
                    "teamup_grant_room_visibility", {"room_id": ROOM, "username": "bobby"}
                )
                assert result.isError
                texts.append(result.content[0].text)
            return texts

    assert asyncio.run(exercise()) == [
        "invalid_request: No enabled TeamUp account has this username.",
        "conflict: The Server has no ledger. (reason: reconciliation_ledger_required)",
    ]


def test_the_hint_survives_malformed_arguments():
    for arguments in (None, [], "visible_to", {"visible_to": None}):
        for code in ("invalid_request", "unsupported_capability", "not_found"):
            assert isinstance(main.hidden_room_support_hint("teamup_create_room", arguments, code, BARE), str)
    assert main.hidden_room_support_hint("teamup_create_room", {"name": "x"}, "invalid_request", BARE) == ""
    assert main.hidden_room_support_hint("teamup_room_visible_to", {}, "not_found", BARE) == ""


def test_the_descriptions_say_what_a_hidden_room_is_and_what_cannot_be_undone(monkeypatch):
    _, session = _session(monkeypatch, {"value": {}})

    async def exercise():
        async with session as client:
            return {tool.name: tool for tool in (await client.list_tools()).tools}

    tools = asyncio.run(exercise())
    create = tools["teamup_create_room"]
    visible_to = create.inputSchema["properties"]["visible_to"]
    assert "visible_to" not in create.inputSchema["required"]
    assert visible_to["maxItems"] == 50
    for phrase in ("hidden room", "sign-in usernames", "Nobody else can tell it exists",
                   "cannot be undone", "only by a trusted human"):
        assert phrase in visible_to["description"], phrase
    assert "only when your human asks" in create.description
    assert "unsupported_capability and creates nothing" in create.description
    # A child takes its parent's list, so the child tool offers no list of its own.
    child = tools["teamup_create_linked_room"]
    assert "visible_to" not in child.inputSchema["properties"]
    assert "hidden too" in child.description
    grant = tools["teamup_grant_room_visibility"]
    assert grant.inputSchema["required"] == ["room_id", "username"]
    for phrase in ("leader or deputy", "trusted pool", "gives no role", "invites nobody",
                   "only when your human asks", "only a trusted human can remove"):
        assert phrase in grant.description, phrase
    assert "can_grant" in tools["teamup_room_visible_to"].description
    # Removing an account and hiding an existing room are for a human, not a tool.
    assert not [name for name in tools if "revoke_room_visib" in name or "enable" in name]
