"""Source search paths for launching TeamUp without an editable install."""

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CORE_SOURCE = "client/shared/core/src"
CLIENT_SOURCES = (CORE_SOURCE, "client/shared/src", "client/shared/harnesses")
CLIENT_PYTHONPATH = os.pathsep.join(str(ROOT / source) for source in CLIENT_SOURCES)
SERVER_SOURCES = ("server/src", CORE_SOURCE)
SERVER_PYTHONPATH = os.pathsep.join(str(ROOT / source) for source in SERVER_SOURCES)
MCP_SOURCES = ("plugin/mcp/src", *CLIENT_SOURCES)
MCP_PYTHONPATH = os.pathsep.join(str(ROOT / source) for source in MCP_SOURCES)
