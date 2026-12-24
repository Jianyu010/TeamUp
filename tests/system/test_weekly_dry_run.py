"""Every weekly scenario must be able to pass with scripted agents.

The real-agent weekly runs only on `main`. This runs the same scenarios, stack and
judgments through real MCP sessions with scripted agents and no model, so a scenario
that the harness or an outdated judgment makes impossible to pass fails on the PR
(#517: six of eleven could not pass, and only the weekly would have said so).
"""

import json

import pytest

from tests.scenarios.weekly import cli
from tests.scenarios.weekly.scenarios import SCENARIOS


@pytest.mark.parametrize("scenario", [scenario.id for scenario in SCENARIOS])
def test_scenario_passes_with_scripted_agents(scenario, tmp_path, monkeypatch):
    monkeypatch.setenv("TEAMUP_RESULTS_DIR", str(tmp_path))
    out = tmp_path / "summary.json"

    code = cli.main(["--dry-run", "--only", scenario, "--out", str(out)])

    (row,) = json.loads(out.read_text(encoding="utf-8"))["scenarios"]
    assert row["status"] in ("pass", "skip"), row["detail"]
    assert code == 0
