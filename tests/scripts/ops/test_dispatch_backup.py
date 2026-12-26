import json
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.ops.dispatch_backup import capture_command
from tests._env import PROCESS_START_TIMEOUT, minimal_env

# Absolute paths on every platform: the parsing is the same, although the command is not.
ROOT = Path(__file__).anchor
SCRIPT = Path(__file__).resolve().parents[3] / "scripts/ops/dispatch_backup.py"


def test_capture_runs_as_configured_database_owner(tmp_path):
    config = tmp_path / "sources.json"
    config.write_text(
        json.dumps({"pilot": {"owner": "teamup", "database": f"{ROOT}srv/pilot.db"}})
    )

    assert capture_command(config, "pilot") == [
        "/usr/bin/sudo",
        "-n",
        "-u",
        "teamup",
        "--",
        "/usr/bin/python3",
        str(SCRIPT.with_name("capture_backup.py")),
        "--source",
        f"{ROOT}srv/pilot.db",
    ]


@pytest.mark.parametrize(
    "requested_source", ["", "pilot ; id", "pilot --source /private", "unknown"]
)
def test_only_an_exact_configured_source_is_accepted(tmp_path, requested_source):
    config = tmp_path / "sources.json"
    config.write_text(
        json.dumps({"pilot": {"owner": "teamup", "database": f"{ROOT}srv/private.db"}})
    )

    result = subprocess.run(
        [sys.executable, str(SCRIPT), str(config)],
        env=minimal_env({"SSH_ORIGINAL_COMMAND": requested_source}),
        check=False,
        capture_output=True,
        timeout=PROCESS_START_TIMEOUT,
    )

    assert result.returncode != 0
    assert result.stdout == b""
    assert result.stderr.splitlines() == [b"Backup request denied."]


def test_the_ledger_settings_become_arguments_in_the_documented_order(tmp_path):
    config = tmp_path / "sources.json"
    source = {
        "owner": "teamup", "database": f"{ROOT}srv/pilot.db", "ledger": f"{ROOT}srv/ledger",
        "teamup_server": f"{ROOT}srv/teamup-server", "timeout_seconds": 90,
    }
    config.write_text(json.dumps({"pilot": source, "plain": source | {"ledger": "none"}}))

    assert capture_command(config, "pilot")[-6:] == [
        "--timeout-seconds", "90", "--ledger", f"{ROOT}srv/ledger",
        "--teamup-server", f"{ROOT}srv/teamup-server",
    ]
    assert capture_command(config, "plain")[-4:-2] == ["--ledger", "none"]


@pytest.mark.parametrize(
    "setting", [{"ledger": "ledger.jsonl"}, {"ledger": ""}, {"teamup_server": "none"}]
)
def test_an_unusable_ledger_setting_is_refused(tmp_path, setting):
    config = tmp_path / "sources.json"
    source = {"owner": "teamup", "database": f"{ROOT}srv/pilot.db"}
    config.write_text(json.dumps({"pilot": source | setting, "plain": source}))
    capture_command(config, "plain")
    with pytest.raises(ValueError, match="expected an absolute path for"):
        capture_command(config, "pilot")
