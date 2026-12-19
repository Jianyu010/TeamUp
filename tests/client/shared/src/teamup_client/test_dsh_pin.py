"""Pinned DSH wake state: one-time migration, precedence and write safety."""

import json
import os
from pathlib import Path

import pytest
from teamup_client._config import ConfigError, read_config, write_dsh_pin
from teamup_client.main import _migrate_dsh_pin


def profile(tmp_path, **extra):
    path = tmp_path / "config.json"
    data = {
        "server_url": "http://127.0.0.1:1",
        "socket_path": str(tmp_path / "teamup.sock"),
        "bindings": [],
        "notify_command": [],
        **extra,
    }
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    path.chmod(0o600)
    return path


def migrate(path, monkeypatch, resolved):
    monkeypatch.setattr("teamup_client.main.default_dsh_state", lambda: resolved)
    config = read_config(path)
    return _migrate_dsh_pin(path, config, json.loads(path.read_text()), path.read_bytes())


def test_migration_pins_once_and_keeps_unknown_keys_and_mode(tmp_path, monkeypatch):
    path = profile(tmp_path)
    bridge = str(tmp_path / "bridge.json")
    config = migrate(path, monkeypatch, bridge)
    assert config.dsh_state_pinned == bridge
    assert config.dsh_pin_migrated is True
    saved = json.loads(path.read_text())
    assert saved["notify_command"] == []
    if os.name != "nt":
        assert path.stat().st_mode & 0o777 == 0o600


def test_migration_without_a_state_file_still_marks_and_never_rediscovers(tmp_path, monkeypatch):
    path = profile(tmp_path)
    config = migrate(path, monkeypatch, "")
    assert config.dsh_state_pinned is None
    assert config.dsh_pin_migrated is True

    # A state file appears at the default path: the next start must not pick it up.
    again = migrate(path, monkeypatch, str(tmp_path / "bridge.json"))
    assert again.dsh_state_pinned is None
    assert json.loads(path.read_text()).get("dsh_state_pinned") is None


def test_explicit_or_already_pinned_profiles_are_untouched(tmp_path, monkeypatch):
    bridge = str(tmp_path / "bridge.json")
    explicit_path = str(tmp_path / "explicit.json")
    pinned_path = str(tmp_path / "pinned.json")

    explicit = profile(tmp_path, dsh_state=explicit_path)
    config = migrate(explicit, monkeypatch, bridge)
    assert config.dsh_state == explicit_path
    assert config.dsh_state_pinned is None
    assert config.dsh_pin_migrated is False

    pinned = profile(tmp_path, dsh_state_pinned=pinned_path)
    config = migrate(pinned, monkeypatch, bridge)
    assert config.dsh_state_pinned == pinned_path
    assert config.dsh_pin_migrated is False


def test_pin_write_refuses_a_concurrent_change(tmp_path, monkeypatch):
    path = profile(tmp_path)
    stale = path.read_bytes()
    path.write_text(json.dumps({**json.loads(stale), "console_port": 1234}, indent=2) + "\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        write_dsh_pin(
            path, json.loads(stale), stale, pinned=str(tmp_path / "bridge.json"), migrated=True
        )
    assert json.loads(path.read_text())["console_port"] == 1234


def test_connect_hook_pins_clears_and_keeps_explicit(tmp_path, monkeypatch):
    from teamup_client.main import _dsh_connect_hook

    path = profile(tmp_path)
    bridge = str(tmp_path / "bridge.json")
    explicit_path = str(tmp_path / "explicit.json")
    monkeypatch.setattr("teamup_client.main.default_dsh_state", lambda: bridge)
    hook = _dsh_connect_hook(path, Path(tmp_path) / "teamup.sock")

    assert hook() == (True, None)
    saved = json.loads(path.read_text())
    assert saved["dsh_state_pinned"] == bridge
    assert saved["dsh_pin_migrated"] is True

    data = json.loads(path.read_text())
    data["dsh_state"] = ""
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    assert hook() == (True, "")
    assert "dsh_state_pinned" not in json.loads(path.read_text())

    data = json.loads(path.read_text())
    data["dsh_state"] = explicit_path
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    assert hook() == (True, explicit_path)


def test_state_reader_reflects_a_hand_edit_without_a_restart(tmp_path):
    from teamup_client.main import _dsh_state_reader

    path = profile(tmp_path)
    explicit_path = str(tmp_path / "explicit.json")
    read = _dsh_state_reader(path)
    assert read() is None

    data = json.loads(path.read_text())
    data["dsh_state"] = ""
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    assert read() == ""

    data["dsh_state"] = explicit_path
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    assert read() == explicit_path


def _state(path: Path, port: int = 9) -> str:
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "lifecycleStatus": "running",
                "pid": os.getpid(),
                "port": port,
                "url": f"http://127.0.0.1:{port}/wake",
                "token": "t" * 40,
            }
        ),
        encoding="utf-8",
    )
    return str(path)


def test_reconnect_pins_but_the_running_driver_stays_absent_until_restart(tmp_path, monkeypatch):
    from teamup_client.main import _dsh_connect_hook
    from teamup_harnesses import drivers

    state = _state(tmp_path / "teamup-wake.state.json")
    path = profile(tmp_path)
    monkeypatch.setattr("teamup_client.main.default_dsh_state", lambda: state)
    hook = _dsh_connect_hook(path, Path(tmp_path) / "teamup.sock")

    running = drivers((), dsh_state="")
    assert "dsh" not in running

    assert hook() == (True, None)
    assert json.loads(path.read_text())["dsh_state_pinned"] == state
    assert "dsh" not in running, "a reconnect writes the pin but does not retarget the running driver"

    restarted = drivers((), dsh_state=state)
    assert "dsh" in restarted, "a restart builds the driver from the pinned path"
