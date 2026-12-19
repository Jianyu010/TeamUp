"""The native hook must not authorize non-MCP Client operations."""

from teamup_client._ipc_operations import MCP_TOOL_NAMES
from teamup_mcp.main import TOOLS


def test_native_hook_matches_published_mcp_catalog():
    assert MCP_TOOL_NAMES == {tool.name for tool in TOOLS}
