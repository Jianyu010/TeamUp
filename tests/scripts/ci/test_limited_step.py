"""The Linux nightly ends its scenarios before it measures, and says when they ran out of time (#1078).

The stand-ins only sleep. Each one writes its process ID to a file, and every test stops what it
started itself, so a failing test leaves nothing behind.
"""

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from scripts.ci import nightly, results
from tests._env import PROCESS_START_TIMEOUT, minimal_env

ROOT = Path(__file__).resolve().parents[3]
SCENARIOS = ROOT / "tests" / "scenarios"
SHA = "a" * 40
STEP = "scripts.ci.limited_step"
#: Long enough to outlive every test, short enough to end by itself if a test run is killed.
SLEEP = 300

linux_only = pytest.mark.skipif(
    sys.platform != "linux", reason="the step runs only in the Linux lane, and only Linux hands it its orphans")

SLEEPER = f"""
import os, signal, sys, time
from pathlib import Path
if "stubborn" in sys.argv[2:]:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
path = Path(sys.argv[1])
path.with_suffix(".tmp").write_text(str(os.getpid()))
path.with_suffix(".tmp").replace(path)  # the ID is there at once or not at all
time.sleep({SLEEP})
"""
# Starts one process, waits until it runs, then ends with a code or keeps waiting.
PARENT = f"""
import subprocess, sys, time
from pathlib import Path
pid, session, then = Path(sys.argv[1]), sys.argv[2] == "own-session", sys.argv[3]
subprocess.Popen([sys.executable, "-c", {SLEEPER!r}, str(pid), "stubborn"], start_new_session=session)
while not pid.exists():
    time.sleep(0.01)
if then == "wait":
    time.sleep({SLEEP})
sys.exit(int(then))
"""


def _alive(pid):
    """Whether the process still runs; one that ended and waits to be collected doesn't."""
    state = subprocess.run(
        ["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, check=False
    ).stdout.strip()
    return bool(state) and not state.startswith("Z")


@pytest.fixture
def pid_file(tmp_path):
    """Where a stand-in writes its ID; it is stopped afterwards, whatever the test did."""
    path = tmp_path / "leftover.pid"
    yield path
    if path.exists():
        try:
            os.kill(int(path.read_text()), signal.SIGKILL)
        except ProcessLookupError:
            pass


class Step:
    """One call of the wrapper, as the workflow makes it."""

    def __init__(self, tmp_path, command, *, limit, launcher=("-m", STEP)):
        self.part, self.output = tmp_path / "nightly" / "step.json", tmp_path / "github-output"
        self.output.touch()
        # To a file: a pipe would stay open for as long as a leftover process holds it.
        log = tmp_path / "step.log"
        with log.open("w", encoding="utf-8") as handle:
            self.returncode = subprocess.run(
                [sys.executable, *launcher, "--limit", str(limit), "--out", str(self.part), "--", *command],
                cwd=ROOT, check=False, stdout=handle, stderr=subprocess.STDOUT,
                timeout=4 * PROCESS_START_TIMEOUT,
                env=minimal_env({"GITHUB_OUTPUT": str(self.output), "TEAMUP_SHA": SHA}),
            ).returncode
        self.log = log.read_text(encoding="utf-8")
        assert "No module named" not in self.log, self.log

    @property
    def rows(self):
        return json.loads(self.part.read_text(encoding="utf-8"))["scenarios"]

    @property
    def may_measure(self):
        return "no_children_left=true" in self.output.read_text().splitlines()


def _sleeps(tmp_path, pid_file, *, session="same-session", then="wait", limit=3, **kwargs):
    return Step(tmp_path, [sys.executable, "-c", PARENT, str(pid_file), session, then], limit=limit, **kwargs)


def _report(tmp_path, monkeypatch, *parts):
    """The nightly's own verdict on these part files: merged on Linux, then judged."""
    monkeypatch.setenv("TEAMUP_SHA", SHA)
    summary = tmp_path / "nightly" / "summary.json"
    summary.write_text(json.dumps(results.merge("nightly", list(parts))), encoding="utf-8")
    return nightly.judge(
        tmp_path, expected_sha=SHA, deployment_enabled=False,
        conclusions={"base": "success", "linux-updates": "skipped"},
    )


def _passing_scenarios(tmp_path):
    path = tmp_path / "nightly" / "scenarios.json"
    path.parent.mkdir(exist_ok=True)
    row = {"id": "NS-01", "title": "passes", "status": "pass", "detail": "", "duration_s": 1}
    path.write_text(json.dumps({
        "schema": 1, "suite": "nightly", "sha": SHA, "version": None, "host": None,
        "started_at": None, "finished_at": None, "scenarios": [row], "metrics": [],
    }), encoding="utf-8")
    return path


def test_a_case_that_did_not_finish_makes_the_nightly_red_and_is_named(tmp_path, monkeypatch):
    """The suite is killed in its second case: the report names that one and the one after it."""
    suite = tmp_path / "suite"
    (suite / "nightly").mkdir(parents=True)
    shutil.copy(SCENARIOS / "_results.py", suite)
    shutil.copy(SCENARIOS / "conftest.py", suite)
    started = tmp_path / "started"
    (suite / "nightly" / "test_cases.py").write_text(
        "import time\nfrom pathlib import Path\nimport pytest\n"
        "@pytest.mark.scenario('NS-X1', 'finishes')\ndef test_1():\n    pass\n"
        "@pytest.mark.scenario('NS-X2', 'hangs')\ndef test_2():\n"
        f"    Path({str(started)!r}).touch()\n    time.sleep({SLEEP})\n"
        "@pytest.mark.scenario('NS-X3', 'never starts')\ndef test_3():\n    pass\n",
        encoding="utf-8",
    )
    proc = subprocess.Popen(
        [sys.executable, "-m", "pytest", "nightly", "-q", "--rootdir", str(suite), "-p", "no:cacheprovider"],
        cwd=suite, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        env=minimal_env({
            "TEAMUP_SCENARIOS": "nightly", "TEAMUP_RESULTS_DIR": str(tmp_path),
            "TEAMUP_SHA": SHA, "PYTHONPATH": str(ROOT),
        }),
    )
    try:
        deadline = time.monotonic() + 4 * PROCESS_START_TIMEOUT
        while not started.exists():
            assert proc.poll() is None and time.monotonic() < deadline, "the second case never started"
            time.sleep(0.05)
    finally:
        proc.kill()
        proc.wait()
    summary = _report(tmp_path, monkeypatch, tmp_path / "nightly" / "scenarios.json")
    assert [(row["id"], row["status"], row["detail"]) for row in results.red(summary)] == [
        ("NS-X2", "error", "scenario did not finish"),
        ("NS-X3", "error", "scenario did not finish"),
    ]


@linux_only
def test_the_report_names_the_limit_that_was_hit(tmp_path, monkeypatch, pid_file):
    """Also when every case has a result: green here would hide that the limit is too short."""
    scenarios = _passing_scenarios(tmp_path)
    step = _sleeps(tmp_path, pid_file)
    assert step.returncode == 124, step.log
    (row,) = results.red(_report(tmp_path, monkeypatch, scenarios, step.part))
    assert (row["id"], row["status"]) == ("scenarios-step", "error")
    assert re.search(r"\b3 s", row["detail"]), row["detail"]


@linux_only
@pytest.mark.parametrize("code", [0, 1])
def test_a_step_that_ends_in_time_keeps_its_exit_code_and_adds_nothing(tmp_path, monkeypatch, code):
    scenarios = _passing_scenarios(tmp_path)
    step = Step(tmp_path, [sys.executable, "-c", f"print('last line'); raise SystemExit({code})"], limit=60)
    assert step.returncode == code, step.log
    assert "last line" in step.log
    assert step.rows == []
    assert step.may_measure
    assert not results.red(_report(tmp_path, monkeypatch, scenarios, step.part))


@linux_only
@pytest.mark.parametrize("then", ["wait", "0"], ids=["at the limit", "after a normal end"])
@pytest.mark.parametrize("session", ["same-session", "own-session"])
def test_nothing_the_step_started_runs_on(tmp_path, pid_file, session, then):
    """Servers and Clients move into their own session, and this one ignores SIGTERM too."""
    step = _sleeps(tmp_path, pid_file, session=session, then=then, limit=3 if then == "wait" else 60)
    assert pid_file.exists(), step.log
    assert not _alive(int(pid_file.read_text()))
    assert step.may_measure


# Starts a process through a launcher that ends at once, as the desktop launcher starts a Client.
ORPHAN = """
import os, signal, subprocess, sys, time
def orphan(seconds):
    code = (
        "import subprocess, sys; print(subprocess.Popen("
        "[sys.executable, '-c', 'import time; time.sleep(%s)'], "
        "stdout=subprocess.DEVNULL, start_new_session=True).pid)" % seconds
    )
    return int(subprocess.check_output([sys.executable, "-c", code]))
def there(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True
"""


@linux_only
def test_an_orphan_that_ends_during_the_step_is_gone_at_once(tmp_path):
    """The step adopts Clients whose launcher has ended. Cases stop such a Client and check that its ID is
    gone. Until the step collects it, it still looks like a running one. Three end at once here, and none
    of them may replace the command's own exit code."""
    command = ORPHAN + f"""
pids = [orphan({SLEEP}) for _ in range(3)]
for pid in pids:
    os.kill(pid, signal.SIGTERM)
deadline = time.monotonic() + 5  # a second or two, and some room for a busy machine
while any(map(there, pids)):
    if time.monotonic() > deadline:
        sys.exit("the orphans ended, but their IDs still exist")
    time.sleep(0.05)
sys.exit(7)
"""
    step = Step(tmp_path, [sys.executable, "-c", command], limit=3 * PROCESS_START_TIMEOUT)
    assert step.returncode == 7, step.log
    assert step.rows == []
    assert step.may_measure


@linux_only
def test_a_command_ended_by_a_signal_is_not_a_success(tmp_path):
    """Also when an orphan ended well just before it."""
    command = ORPHAN + "orphan(0)\ntime.sleep(0.5)\nos.kill(os.getpid(), signal.SIGKILL)\n"
    step = Step(tmp_path, [sys.executable, "-c", command], limit=3 * PROCESS_START_TIMEOUT)
    assert step.returncode not in (0, 124), step.log
    assert step.rows == []
    assert step.may_measure


@linux_only
def test_orphans_that_keep_ending_do_not_move_the_limit(tmp_path):
    command = ORPHAN + "while True:\n    orphan(0)\n"
    start = time.monotonic()
    step = Step(tmp_path, [sys.executable, "-c", command], limit=3)
    assert step.returncode == 124, step.log
    assert time.monotonic() - start < 3 + PROCESS_START_TIMEOUT
    assert [row["id"] for row in step.rows] == ["scenarios-step"]
    assert step.may_measure


@linux_only
def test_a_process_the_step_did_not_start_is_left_alone(tmp_path, pid_file):
    other = tmp_path / "other.pid"
    proc = subprocess.Popen([sys.executable, "-c", SLEEPER, str(other)])
    try:
        deadline = time.monotonic() + PROCESS_START_TIMEOUT
        while not other.exists():
            assert time.monotonic() < deadline, "the other process never started"
            time.sleep(0.01)
        step = _sleeps(tmp_path, pid_file)
        assert step.returncode == 124, step.log
        assert proc.poll() is None
    finally:
        proc.kill()
        proc.wait()


@linux_only
def test_without_a_clean_end_nothing_is_measured_and_the_report_says_so(tmp_path, pid_file):
    """Signals do nothing here, as for a process that hangs in the kernel."""
    code = (
        "import os, runpy, signal; "
        "os.kill = os.killpg = signal.pidfd_send_signal = lambda *a: None; "
        f"runpy.run_module({STEP!r}, run_name='__main__', alter_sys=True)"
    )
    parent = tmp_path / "parent.pid"
    command = [sys.executable, "-c", f"import os; open({str(parent)!r}, 'w').write(str(os.getpid()))\n" + PARENT,
               str(pid_file), "same-session", "wait"]
    try:
        step = Step(tmp_path, command, limit=3, launcher=("-c", code))
        assert _alive(int(pid_file.read_text())), "the stand-in was stopped after all"
        assert not step.may_measure
        rows = {row["id"]: row for row in step.rows}
        assert set(rows) == {"scenarios-step", "scenarios-cleanup"}
        assert {row["status"] for row in step.rows} == {"error"}
        detail = rows["scenarios-cleanup"]["detail"]
        assert "performance" in detail.lower(), detail
        assert str(pid_file) not in detail, "a command line can hold a path or a password"
    finally:
        if parent.exists():
            os.kill(int(parent.read_text()), signal.SIGKILL)


# Starts a process, waits until it runs, then ends itself with SIGKILL.
KILLED = f"""
import os, signal, subprocess, sys, time
from pathlib import Path
pid = Path(sys.argv[1])
subprocess.Popen([sys.executable, "-c", {SLEEPER!r}, str(pid), "stubborn"], start_new_session=True)
while not pid.exists():
    time.sleep(0.01)
os.kill(os.getpid(), signal.SIGKILL)
"""


def _names(row, word):
    """Whether a row of the report names this fault, in its title or its detail."""
    return word in f"{row['title']} {row['detail']}".lower()


@linux_only
def test_a_command_that_cannot_start_is_named_as_a_start_failure(tmp_path):
    """The command could not start at all: the report says that the start failed, holds neither
    the path nor an argument of the command, and does not name the cleanup (#1119, F18)."""
    missing = tmp_path / "no-such-command"
    step = Step(tmp_path, [str(missing), "an-argument"], limit=60)
    assert step.returncode != 0, step.log
    # The command was never started, so the speed tests stay skipped (Loop Lab msg-75077).
    assert not step.may_measure, "a start failure permits the speed tests"
    assert "scenarios-cleanup" not in {row["id"] for row in step.rows}, step.rows
    named = [row for row in step.rows if row["status"] == "error" and _names(row, "start")]
    assert named, step.rows
    report = json.dumps(step.rows)
    assert str(missing) not in report and "an-argument" not in report, "a path or an argument is in the report"


@linux_only
def test_a_wait_that_fails_still_ends_every_process_the_step_started(tmp_path, pid_file):
    """The wait fails after the start, with a child still running: the cleanup runs all the
    same, the child is gone, and the report names the waiting fault (#1102, F14)."""
    parent = tmp_path / "parent.pid"
    # One ChildProcessError from the wait, once the child has written its ID.
    code = (
        "import os, runpy\n"
        "from pathlib import Path\n"
        f"real, seen, failed = os.waitpid, Path({str(pid_file)!r}), False\n"
        "def waitpid(pid, options):\n"
        "    global failed\n"
        "    if seen.exists() and not failed:\n"
        "        failed = True\n"
        "        raise ChildProcessError(10, 'No child processes')\n"
        "    return real(pid, options)\n"
        "os.waitpid = waitpid\n"
        f"runpy.run_module({STEP!r}, run_name='__main__', alter_sys=True)\n"
    )
    command = [sys.executable, "-c", f"import os; open({str(parent)!r}, 'w').write(str(os.getpid()))\n" + PARENT,
               str(pid_file), "same-session", "wait"]
    try:
        step = Step(tmp_path, command, limit=60, launcher=("-c", code))
        assert pid_file.exists(), step.log
        assert not _alive(int(pid_file.read_text())), "a process the step started runs on after the wait failed"
        # The command was started and no process is left; the waiting fault keeps the step red.
        assert step.may_measure, "a proven cleanup after a failed wait is not reported"
        assert step.returncode != 0, "a failed wait is not red"
        assert "scenarios-cleanup" not in {row["id"] for row in step.rows}, step.rows
        named = [row for row in step.rows if row["status"] == "error" and _names(row, "wait")]
        assert named, step.rows
        assert str(pid_file) not in json.dumps(step.rows), "a command line can hold a path or a password"
    finally:
        if parent.exists():
            try:
                os.kill(int(parent.read_text()), signal.SIGKILL)
            except ProcessLookupError:
                pass


@linux_only
def test_a_command_ended_by_a_signal_and_a_failed_cleanup_are_both_named(tmp_path, pid_file):
    """The command is ended by a signal and the cleanup fails: the report names both faults,
    and nothing of the command line (#1102, F17)."""
    code = (
        "import os, runpy, signal; "
        "os.kill = os.killpg = signal.pidfd_send_signal = lambda *a: None; "
        f"runpy.run_module({STEP!r}, run_name='__main__', alter_sys=True)"
    )
    step = Step(tmp_path, [sys.executable, "-c", KILLED, str(pid_file)], limit=60, launcher=("-c", code))
    assert pid_file.exists(), step.log
    assert _alive(int(pid_file.read_text())), "the stand-in was stopped although signals do nothing"
    assert not step.may_measure
    rows = step.rows
    assert {row["status"] for row in rows} == {"error"}, rows
    assert [row for row in rows if row["id"] == "scenarios-cleanup"], rows
    ended = [row for row in rows if row["id"] != "scenarios-cleanup" and _names(row, "signal")]
    assert ended, rows
    assert str(pid_file) not in json.dumps(rows), "a command line can hold a path or a password"


def _job_steps():
    workflow = (ROOT / ".github/workflows/nightly.yml").read_text(encoding="utf-8")
    job = workflow.split("\n  suites:\n")[1].split("\n\n  ")[0]
    return {step.split("\n")[0].strip(): step for step in re.split(r"\n      - name:", job)[1:]}


def test_the_linux_lane_ends_its_scenarios_before_it_measures():
    steps = _job_steps()
    names = list(steps)
    scenarios, perf = steps["Scenarios (NS)"], steps["Performance (NP)"]
    assert names.index("Scenarios (NS)") < names.index("Performance (NP)") < names.index("Summary")
    minutes = int(re.search(r"timeout-minutes: (\d+)", scenarios)[1])
    assert minutes == 35
    assert STEP in scenarios
    limit = int(re.search(r"--limit (\d+)", scenarios)[1])
    assert 30 * 60 <= limit <= minutes * 60 - 30, "the step must act before GitHub stops it"
    step_id = re.search(r"\n        id: (\S+)", scenarios)[1]
    condition = re.search(r"\n        if: (.+)", perf)[1]
    assert f"steps.{step_id}.outputs.no_children_left == 'true'" in condition
    part = re.search(r"--out (\S+)", scenarios)[1]
    assert part in steps["Summary"], "the report never reads the step's own result"
