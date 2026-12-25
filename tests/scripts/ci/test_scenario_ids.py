"""Each nightly scenario has an ID of its own; the nightly report refuses duplicates.

The scenarios run only on main, so without this test a duplicate ID shows first as a red
nightly that freezes merges. ``-m "not macos"`` is the selection of nightly.yml.
"""

import json
import subprocess
import sys
from collections import Counter
from pathlib import Path

from tests._env import PROCESS_START_TIMEOUT, allow, minimal_env

ROOT = Path(__file__).resolve().parents[3]


def test_no_two_nightly_scenarios_share_an_id(tmp_path):
    collected = subprocess.run(
        [sys.executable, "-m", "pytest", "tests/scenarios/nightly", "--collect-only",
         "-q", "-m", "not macos", "-p", "no:cacheprovider"],
        cwd=ROOT, check=False, capture_output=True, text=True, timeout=allow(4 * PROCESS_START_TIMEOUT),
        env=minimal_env({"TEAMUP_SCENARIOS": "nightly", "TEAMUP_RESULTS_DIR": str(tmp_path)}),
    )
    assert collected.returncode == 0, collected.stdout[-2000:] + collected.stderr[-2000:]
    report = json.loads((tmp_path / "nightly" / "scenarios.json").read_text(encoding="utf-8"))
    ids = Counter(row["id"] for row in report["scenarios"])
    assert len(ids) > 50
    assert [id_ for id_, count in ids.items() if count > 1] == []
