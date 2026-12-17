import json
import secrets
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from teamup_mcp import main


def test_profile_uses_the_standard_catalog_and_ipc(tmp_path, monkeypatch):
    for var in ("TEAMUP_SOCKET", "TEAMUP_BINDING_KEY"):
        monkeypatch.delenv(var, raising=False)
    socket = str(tmp_path / "client.sock")
    profile = tmp_path / "agent.json"
    key = secrets.token_urlsafe(32)
    profile.write_text(json.dumps({"socket_path": socket, "binding_key": key}))
    profile.chmod(0o600)
    monkeypatch.setenv("TEAMUP_PROFILE", str(profile))
    serve = AsyncMock()
    monkeypatch.setattr(main, "serve", serve)
    main.main([])
    serve.assert_awaited_once_with(socket, key, zcode=False, identity_source=None)
    tools = {t.name for t in main.TOOLS}
    assert {
        "teamup_register",
        "teamup_list_rooms",
        "teamup_send_message",
        "teamup_read_messages",
        "teamup_notifications",
    } <= tools
    assert not any(t.startswith("teamup_chat_") for t in tools)
    monkeypatch.setenv("TEAMUP_SOCKET", socket)
    with pytest.raises(SystemExit, match="Choose one"):
        main.main([])
    monkeypatch.delenv("TEAMUP_SOCKET")
    monkeypatch.setenv("TEAMUP_PROFILE", str(Path(tmp_path) / "missing"))
    with pytest.raises(SystemExit, match="Cannot open"):
        main.main([])
