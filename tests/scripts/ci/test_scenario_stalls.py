"""A scenario that runs for long leaves its stacks in progress.log (docs/ci/contract.md, Stalls)."""

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests._env import PROCESS_START_TIMEOUT, allow, minimal_env

SCENARIOS = Path(__file__).resolve().parents[2] / "scenarios"
SUITE = """
import os
import threading
from pathlib import Path

import pytest

LOG = Path(os.environ["TEAMUP_RESULTS_DIR"]) / "progress.log"


def function(size):
    names = {{}}
    values = "; ".join(f"a{{i}} = (n, {{i}})" for i in range(size)) or "pass"
    exec(f"def call(n):\\n    {{values}}\\n    return n and call(n - 1)", names)
    return names["call"]


@pytest.fixture
def slow():
    yield
    slow_teardown()


def slow_teardown():
    # Frames of many sizes and threads that end: what a dump must not read while they go.
    calls = [function(size) for size in range(0, 40, 3)]
    while LOG.read_text(encoding="utf-8").count(" in slow_teardown") < 20:
        for call in calls:
            call(12)
            thread = threading.Thread(target=call, args=(12,))
            thread.start()
            thread.join()


@pytest.mark.scenario("NS-X", "slow to clean up")
def test_slow(slow):
    assert {passes}
"""


@pytest.mark.parametrize("passes", [True, False])
def test_the_stacks_of_a_busy_scenario_change_no_result(tmp_path, passes):
    """Also after a failure: the teardown that follows it can be what hangs."""
    shutil.copy(SCENARIOS / "_results.py", tmp_path)
    source = (SCENARIOS / "conftest.py").read_text(encoding="utf-8")
    assert source.count("STACKS_AFTER_SECONDS = 300\n") == 1
    (tmp_path / "conftest.py").write_text(
        source.replace("STACKS_AFTER_SECONDS = 300\n", "STACKS_AFTER_SECONDS = 0.01\n"), encoding="utf-8"
    )
    (tmp_path / "nightly").mkdir()
    (tmp_path / "nightly" / "test_slow.py").write_text(SUITE.format(passes=passes), encoding="utf-8")
    results = tmp_path / "results"
    run = subprocess.run(
        [sys.executable, "-m", "pytest", "nightly", "-q", "--rootdir", str(tmp_path), "-p", "no:cacheprovider"],
        cwd=tmp_path, check=False, capture_output=True, text=True, timeout=allow(4 * PROCESS_START_TIMEOUT),
        env=minimal_env({"TEAMUP_SCENARIOS": "nightly", "TEAMUP_RESULTS_DIR": str(results)}),
    )
    assert run.returncode == (0 if passes else 1), run.stdout + run.stderr
    log = (results / "progress.log").read_text(encoding="utf-8")
    assert log.splitlines()[-1].split(" ", 1)[1].startswith("NS-X ended after"), log[-2000:]
    (row,) = json.loads((results / "nightly" / "scenarios.json").read_text(encoding="utf-8"))["scenarios"]
    assert row["status"] == ("pass" if passes else "fail")
