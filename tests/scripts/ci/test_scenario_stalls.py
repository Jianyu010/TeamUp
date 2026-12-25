"""A scenario that hangs leaves its stacks in progress.log (docs/ci/contract.md, Stalls)."""

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests._env import PROCESS_START_TIMEOUT, allow, minimal_env

SCENARIOS = Path(__file__).resolve().parents[2] / "scenarios"
SUITE = """
import time

import pytest


@pytest.fixture
def slow():
    yield
    slow_teardown()


def slow_teardown():
    time.sleep(2)


@pytest.mark.scenario("NS-X", "slow to clean up")
def test_slow(slow):
    assert {passes}
"""


@pytest.mark.parametrize("passes", [True, False])
def test_a_slow_teardown_leaves_stacks_and_changes_no_result(tmp_path, passes):
    shutil.copy(SCENARIOS / "_results.py", tmp_path)
    source = (SCENARIOS / "conftest.py").read_text(encoding="utf-8")
    assert source.count("STACKS_AFTER_SECONDS = 300\n") == 1
    (tmp_path / "conftest.py").write_text(
        source.replace("STACKS_AFTER_SECONDS = 300\n", "STACKS_AFTER_SECONDS = 0.5\n"), encoding="utf-8"
    )
    (tmp_path / "nightly").mkdir()
    (tmp_path / "nightly" / "test_slow.py").write_text(SUITE.format(passes=passes), encoding="utf-8")
    results = tmp_path / "results"
    run = subprocess.run(
        [sys.executable, "-m", "pytest", "nightly", "-q", "--rootdir", str(tmp_path), "-p", "no:cacheprovider"],
        cwd=tmp_path, check=False, capture_output=True, text=True, timeout=allow(2 * PROCESS_START_TIMEOUT),
        env=minimal_env({"TEAMUP_SCENARIOS": "nightly", "TEAMUP_RESULTS_DIR": str(results)}),
    )
    assert run.returncode == (0 if passes else 1), run.stdout + run.stderr
    log = (results / "progress.log").read_text(encoding="utf-8")
    assert "in slow_teardown" in log, log
    assert log.splitlines()[-1].split(" ", 1)[1].startswith("NS-X ended after"), log
    (row,) = json.loads((results / "nightly" / "scenarios.json").read_text(encoding="utf-8"))["scenarios"]
    assert row["status"] == ("pass" if passes else "fail")
