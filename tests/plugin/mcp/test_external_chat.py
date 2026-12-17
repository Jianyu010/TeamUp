import asyncio

from teamup_mcp.chat import server, teamup_chat_read


def test_external_tools_are_opt_in_and_bound(monkeypatch):
    for key in (
        "PROVIDER",
        "WORKSPACE",
        "ROOM",
        "AGENT",
        "CREDENTIAL",
        "FEISHU_PROFILE",
    ):
        monkeypatch.delenv(f"TEAMUP_CHAT_{key}", raising=False)
    tools = asyncio.run(server.list_tools())
    assert {tool.name: set(tool.inputSchema["properties"]) for tool in tools} == {
        "teamup_chat_read": {"after", "limit"},
        "teamup_chat_send": {"target", "text", "request_id"},
    }
    assert asyncio.run(teamup_chat_read()) == {"error": "missing_configuration"}
