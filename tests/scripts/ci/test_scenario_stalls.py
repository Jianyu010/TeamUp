"""A scenario that runs for long leaves its stacks in progress.log (docs/ci/contract.md, Stalls)."""

import json
import shutil
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from tests._env import PROCESS_START_TIMEOUT, allow, minimal_env
from tests._stacks import log_stacks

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


def test_the_stacks_show_where_a_waiting_thread_is_and_stop_with_the_block():
    written, seen = [], threading.Event()

    def write(text):
        written.append(text)
        if " in waits_for_its_own_stack" in text:  # the first dump can come before that call
            seen.set()

    def waits_for_its_own_stack():
        assert seen.wait(allow(PROCESS_START_TIMEOUT))

    with log_stacks("a label", 0.01, write):
        waits_for_its_own_stack()
        assert "log-stacks" in {thread.name for thread in threading.enumerate()}
    assert "log-stacks" not in {thread.name for thread in threading.enumerate()}
    assert all(text.startswith("a label is still running\nThread ") for text in written)
    assert not any("Thread log-stacks" in text for text in written)


def test_a_failed_write_does_not_end_the_later_ones():
    calls, second = [], threading.Event()

    def write(text):
        calls.append(text)
        if len(calls) == 1:
            raise OSError("No space left on device")
        second.set()

    with log_stacks("a label", 0.01, write):
        assert second.wait(allow(PROCESS_START_TIMEOUT))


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
        env=minimal_env({
            "TEAMUP_SCENARIOS": "nightly", "TEAMUP_RESULTS_DIR": str(results),
            "PYTHONPATH": str(SCENARIOS.parents[1]),  # for tests._stacks
        }),
    )
    assert run.returncode == (0 if passes else 1), run.stdout + run.stderr
    log = (results / "progress.log").read_text(encoding="utf-8")
    assert log.splitlines()[-1].split(" ", 1)[1].startswith("NS-X ended after"), log[-2000:]
    (row,) = json.loads((results / "nightly" / "scenarios.json").read_text(encoding="utf-8"))["scenarios"]
    assert row["status"] == ("pass" if passes else "fail")


def _plugin_run(tmp_path, timeout, seconds):
    """pytest in a child, with the plugin of #902 and a test that sleeps ``seconds``."""
    (tmp_path / "test_slow.py").write_text(
        f"import time\n\n\ndef test_slow():\n    time.sleep({seconds})\n", encoding="utf-8"
    )
    return subprocess.run(
        [sys.executable, "-m", "pytest", "test_slow.py", "-q", "--rootdir", str(tmp_path),
         "-p", "no:cacheprovider", "-p", "tests._stall_dump",
         "-o", f"stall_dump_timeout={timeout}"],
        cwd=tmp_path, check=False, capture_output=True, text=True,
        timeout=allow(4 * PROCESS_START_TIMEOUT),
        env=minimal_env({"PYTHONPATH": str(SCENARIOS.parents[1])}),  # for tests._stall_dump
    )


def test_the_pytest_plugin_dumps_a_slow_test_and_stays_quiet_at_zero(tmp_path):
    """The nine Windows steps load it: the dump must reach the job's console."""
    dumped = _plugin_run(tmp_path, 1, 2.0)
    assert dumped.returncode == 0, dumped.stdout + dumped.stderr
    # The process's own stderr: pytest prints nothing of a passing test's captured output.
    assert "::test_slow after 1s is still running" in dumped.stderr
    assert "most recent call first" in dumped.stderr

    quiet = _plugin_run(tmp_path, 0, 0.1)
    assert quiet.returncode == 0, quiet.stdout + quiet.stderr
    assert "stall dump" not in quiet.stderr
