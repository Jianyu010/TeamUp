"""Pytest outcome files and the Windows pull request coverage rule (docs/ci/contract.md)."""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import textwrap
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts.ci import pytest_outcomes, unrun_tests, windows_pytest
from tests._env import PROCESS_START_TIMEOUT, allow, minimal_env

ROOT = Path(__file__).resolve().parents[3]

SAMPLE = '''
import pytest

@pytest.mark.parametrize("value", ["a/b", "1.5", "x::y"])
def test_param(value):
    assert value

def test_pass():
    pass

@pytest.mark.skip(reason="no")
def test_skip():
    pass

@pytest.mark.xfail(reason="known")
def test_xfail():
    assert False

@pytest.mark.xfail(reason="fixed", strict=True)
def test_strict_xpass():
    pass

@pytest.mark.xfail(reason="fixed")
def test_loose_xpass():
    pass

def test_fail():
    assert False

@pytest.fixture
def broken_setup():
    raise RuntimeError("setup")

def test_setup_error(broken_setup):
    pass

@pytest.fixture
def broken_teardown():
    yield
    raise RuntimeError("teardown")

def test_teardown_error(broken_teardown):
    pass
'''


def _run(tmp_path: Path) -> dict[str, str]:
    folder = tmp_path / "suite"
    folder.mkdir()
    (folder / "test_sample.py").write_text(textwrap.dedent(SAMPLE), encoding="utf-8")
    out = tmp_path / "out.jsonl"
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
         "-p", "scripts.ci.pytest_outcomes", f"--outcomes-file={out}",
         "--rootdir", str(tmp_path), "-c", str(tmp_path / "pytest.ini"), str(folder)],
        cwd=ROOT, env={**__import__("os").environ, "PYTHONPATH": str(ROOT)},
        capture_output=True, check=False,
    )
    return pytest_outcomes.read([out])


def test_a_real_run_records_one_result_per_node_by_the_worst_phase(tmp_path):
    results = _run(tmp_path)
    by_name = {node.split("::", 1)[1]: outcome for node, outcome in results.items()}
    assert by_name == {
        "test_param[a/b]": "pass",
        "test_param[1.5]": "pass",
        "test_param[x::y]": "pass",
        "test_pass": "pass",
        "test_skip": "skip",
        "test_xfail": "skip",
        "test_strict_xpass": "fail",
        "test_loose_xpass": "pass",
        "test_fail": "fail",
        "test_setup_error": "error",
        "test_teardown_error": "fail",
    }
    # Node IDs use "/" and carry no temporary path, so both platforms produce the same key.
    assert all(node.startswith("suite/test_sample.py::") for node in results)
    assert pytest_outcomes.platform_specific(results) == []


def test_a_passed_setup_without_a_call_is_an_error():
    phases = [{"nodeid": "t.py::a", "when": "setup", "outcome": "pass"}]
    assert pytest_outcomes.node_results(phases) == {"t.py::a": "error"}


def test_merge_keeps_the_worst_result_for_a_node_seen_by_two_jobs():
    assert pytest_outcomes.merge({"t.py::a": "pass"}, {"t.py::a": "fail"}) == {"t.py::a": "fail"}


def test_a_missing_or_unreadable_outcome_file_is_refused(tmp_path):
    with pytest.raises(ValueError):
        pytest_outcomes.read([tmp_path / "absent.jsonl"])
    bad = tmp_path / "bad.jsonl"
    bad.write_text("{not json\n", encoding="utf-8")
    with pytest.raises(ValueError):
        pytest_outcomes.read([bad])
    odd = tmp_path / "odd.jsonl"
    odd.write_text(json.dumps({"nodeid": "a", "when": "call", "outcome": "weird"}) + "\n")
    with pytest.raises(ValueError):
        pytest_outcomes.read([odd])


@pytest.mark.parametrize(
    "node",
    [
        "t.py::test[C:\\Users\\r\\AppData\\Local\\Temp\\pytest-of-r\\x]",
        "t.py::test[/tmp/pytest-of-runner/x]",
        "t.py::test[D:\\a\\_temp\\pytest-0\\x]",
        "t.py::test[/var/folders/ab/x]",
        "t.py::test[/tmp/tmpab12cd]",
        "t.py::test[D:\\tu-ci-tests\\tmpab12cd\\x]",
    ],
    ids=["appdata-temp", "pytest-of", "runner-temp", "var-folders", "mkdtemp", "fast-drive"],
)
def test_a_node_id_with_a_runtime_temporary_path_is_flagged(node):
    assert pytest_outcomes.platform_specific([node, "t.py::fine[a/b]"]) == [node]


def test_a_literal_path_parameter_is_the_same_everywhere_and_allowed():
    literal = ["t.py::test[C:/x]", "t.py::test[D:\\a]", "t.py::test[/tmp/x]"]
    assert pytest_outcomes.platform_specific(literal) == []


def _details(issues):
    return " | ".join(issue["detail"] for issue in issues)


def test_coverage_is_clean_when_windows_matches_linux():
    linux = {"t.py::a": "pass", "t.py::b": "skip"}
    assert windows_pytest.coverage(linux, {"t.py::a": "pass"}, {}) == []


def test_a_linux_pass_missing_or_skipped_on_windows_is_an_error():
    linux = {"t.py::a": "pass", "t.py::b": "pass"}
    issues = windows_pytest.coverage(linux, {"t.py::b": "skip"}, {})
    assert "missing or skipped: t.py::a, t.py::b" in _details(issues)


def test_a_windows_failure_counts_as_run_and_is_left_to_its_own_job():
    assert windows_pytest.coverage({"t.py::a": "pass"}, {"t.py::a": "fail"}, {}) == []


def test_an_excluded_test_may_fail_and_a_passing_one_warns(capsys):
    linux = {"t.py::a": "pass", "t.py::b": "pass"}
    windows = {"t.py::a": "fail", "t.py::b": "pass"}
    exclusions = {"t.py::a": "no-equivalent: Linux only", "t.py::b": "no-equivalent: was broken"}
    assert windows_pytest.coverage(linux, windows, exclusions) == []
    assert "t.py::b passes on Windows" in capsys.readouterr().out


def test_an_excluded_id_that_linux_did_not_report_is_an_error():
    issues = windows_pytest.coverage({}, {}, {"t.py::gone": "no-equivalent: x"})
    assert "t.py::gone (not reported by Linux)" in _details(issues)


def test_a_reason_without_a_known_prefix_is_an_error_and_does_not_exclude():
    issues = windows_pytest.coverage({"t.py::a": "pass"}, {}, {"t.py::a": "because"})
    details = _details(issues)
    assert "must start with covered-by: or no-equivalent: for t.py::a" in details
    assert "missing or skipped: t.py::a" in details


def test_a_covering_test_must_pass_on_windows_in_the_same_run():
    linux = {"t.py::a": "pass", "t.py::cover": "pass"}
    exclusions = {"t.py::a": "covered-by: t.py::cover (why)"}
    ok = windows_pytest.coverage(linux, {"t.py::cover": "pass"}, exclusions)
    assert ok == []
    issues = windows_pytest.coverage(linux, {"t.py::cover": "fail"}, exclusions)
    assert "t.py::a (covered by t.py::cover" in _details(issues)


@pytest.mark.parametrize(
    ("node", "expected"),
    [
        ("tests/server/x/test_a.py::t", True),
        ("tests/server/x/test_member_a.py::t", False),
        ("tests/serverx/test_a.py::t", False),
        ("tests/client/test_a.py::t", False),
    ],
)
def test_run_excluded_only_takes_ids_under_the_job_paths(node, expected):
    assert windows_pytest.under(node, ["tests/server"], ["*test_member_*.py"]) is expected


@pytest.mark.parametrize("path", [".", "./tests/server", "tests/server/", ".\\tests\\server"])
def test_run_excluded_accepts_the_usual_path_spellings(path):
    assert windows_pytest.under("tests/server/x/test_a.py::t", [path], []) is True


def test_a_failed_collection_is_not_reported_as_nothing_to_run(tmp_path, monkeypatch, capsys):
    policy = tmp_path / "policy.json"
    policy.write_text(json.dumps({"windows_exclusions": {"pytest": {
        "suite/test_x.py::t": "no-equivalent: x"}}}))
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    code = windows_pytest.main(["--policy", str(policy), "run-excluded", "--out",
                                str(tmp_path / "x.jsonl"), "suite"])
    assert code == 1
    assert "pytest --collect-only exited 4" in capsys.readouterr().out


def test_run_excluded_writes_an_empty_file_when_no_listed_id_applies(tmp_path):
    policy = tmp_path / "policy.json"
    policy.write_text(json.dumps({"windows_exclusions": {"pytest": {
        "tests/server/test_a.py::t": "no-equivalent: x"}}}))
    out = tmp_path / "x.excluded.jsonl"
    code = windows_pytest.main(["--policy", str(policy), "run-excluded", "--out", str(out),
                                "tests/client"])
    assert code == 0
    assert out.read_text() == ""


def test_coverage_command_fails_on_a_missing_file(tmp_path, capsys):
    linux = tmp_path / "linux.jsonl"
    linux.write_text("")
    code = windows_pytest.main(["coverage", "--linux", str(linux),
                                "--windows", str(tmp_path / "absent.jsonl")])
    assert code == 1
    assert "missing or unreadable" in capsys.readouterr().out


def test_the_checked_in_exclusions_are_well_formed():
    exclusions = windows_pytest.listed(ROOT / ".github/ci/policy.json")
    assert exclusions
    for node, reason in exclusions.items():
        assert "::" in node and node.startswith("tests/")
        assert reason.startswith(windows_pytest.PREFIXES), node
        if reason.startswith("covered-by:"):
            assert all("::" in node for node in windows_pytest.covered_by(reason))
            assert windows_pytest.covered_by(reason)


def test_the_windows_steps_use_the_shared_options_and_fit_the_job_limit():
    workflow = (ROOT / ".github/workflows/pr.yml").read_text(encoding="utf-8")
    options = " ".join(windows_pytest.PYTEST_OPTIONS[:-2])
    windows = workflow.split("# Native Windows layer 3", 1)[1].split("windows-javascript:", 1)[0]
    # Thirteen jobs since #1129 gave the joining and worker tests their own: twelve before it.
    for text in (
        f"python -m pytest {options}", "-p no:cacheprovider",
        # The plugin reads the listed exclusions; the step that runs them must not load it.
        "-p scripts.ci.windows_pytest --outcomes-file=results/", "-p scripts.ci.windows_pytest",
        "windows_pytest run-excluded",
        # main step 20 + excluded step 5 + setup fit inside #599's 30-minute pull request limit.
        "    timeout-minutes: 30\n", "        timeout-minutes: 20\n", "        timeout-minutes: 5\n",
    ):
        assert windows.count(text) == 13, text
    assert "continue-on-error" not in windows  # it would hide a crash of the step (#848)


def _windows_process_substitutions(workflow: str) -> list[str]:
    """Lines of the jobs on a Windows runner that hold ``<(`` or ``>(``, without comments.

    It reads text, as no YAML parser is installed. It takes a job for a Windows job when
    ``windows`` stands in its ``runs-on``, or in its ``strategy`` when ``runs-on`` names the
    matrix. It does not see a runner chosen by any other expression or by a label without that
    word, a reusable workflow or action, a script file, or ``<(`` right after a word
    (``cat<(x)``).
    """
    found = []
    for job in unrun_tests._JOB.split(unrun_tests._uncommented(workflow)):
        keys = dict(re.findall(r"^    ([\w-]+):(.*(?:\n(?: {5}|    -).*)*)", job, re.MULTILINE))
        runner = keys.get("runs-on", "")
        if "matrix." in runner:
            runner += keys.get("strategy", "")
        if re.search(r"\bwindows\b", runner, re.IGNORECASE):
            found += [
                line.strip() for line in job.splitlines()
                if re.search(r"(?<![^\s<>|&;(=])[<>]\(", line)
            ]
    return found


def test_no_windows_step_uses_a_process_substitution():
    """It hides its command's exit status and can crash Git Bash (#794, #848)."""
    workflows = sorted((ROOT / ".github/workflows").glob("*.y*ml"))
    assert ROOT / ".github/workflows/pr.yml" in workflows
    for path in workflows:
        assert _windows_process_substitutions(path.read_text(encoding="utf-8")) == [], path.name


WINDOWS_AND_LINUX = """\
on: push
jobs:
  windows:
    runs-on: {}
    steps:
      - run: |
          {}
  linux:  # a comment on the key
    needs: [windows]
    runs-on: ubuntu-24.04
    steps:
      - run: |
          mapfile -t linux < <(ls)
"""


@pytest.mark.parametrize("line", ["mapfile -t a < <(find x)", "diff <(a) b", "a | tee >(b)", "x=<(ls)", "x=>(cmd)"])
@pytest.mark.parametrize(
    "runner",
    ["windows-2025", "windows-latest  # why", "windows-11-arm", "[self-hosted, Windows]",
     "\n      - self-hosted\n      - windows", "\n    - windows",
     "${{ matrix.os }}\n    strategy:\n      matrix:\n        os: [ubuntu-24.04, windows-2025]"],
)
def test_a_process_substitution_is_refused_in_a_windows_job_only(runner, line):
    workflow = WINDOWS_AND_LINUX.format(runner, line)
    assert _windows_process_substitutions(workflow) == [line]
    assert _windows_process_substitutions(WINDOWS_AND_LINUX.format("macos-15", line)) == []


@pytest.mark.parametrize("line", ["grep -P '(?P<n>(a))' x", 'x="<("', "ls  # not < <(ls)", "# < <(ls)"])
def test_what_is_no_process_substitution_is_allowed(line):
    assert _windows_process_substitutions(WINDOWS_AND_LINUX.format("windows-2025", line)) == []


LISTED = "suite/test_listed.py"


def _suite(tmp_path: Path, body: str, nodes: list[str], newline: str = "\n") -> Path:
    """A suite whose ``test_listed.py`` holds ``body``, and a policy that lists ``nodes``."""
    (tmp_path / "suite").mkdir()
    (tmp_path / LISTED).write_text("import os, time\n" + textwrap.dedent(body), encoding="utf-8")
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    policy = tmp_path / "policy.json"
    listed = {"windows_exclusions": {"pytest": {node: "no-equivalent: x" for node in nodes}}}
    policy.write_bytes(json.dumps(listed, indent=2).replace("\n", newline).encode())
    return policy


def _pytest(tmp_path: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-v", "-p", "no:cacheprovider", *arguments, "suite"],
        cwd=tmp_path, capture_output=True, text=True, check=False,
        env=minimal_env({"PYTHONPATH": str(ROOT), "CI_POLICY": str(tmp_path / "policy.json")}),
        timeout=allow(PROCESS_START_TIMEOUT),
    )


PLUGIN = ("-p", "scripts.ci.windows_pytest")
THREE = """
import pytest
def test_a(): pass
@pytest.mark.parametrize("value", ["x y", "p,q"])
def test_b(value): pass
def test_c(): pass
"""


@pytest.mark.parametrize("newline", ["\n", "\r\n"], ids=["lf", "crlf"])
def test_the_plugin_deselects_what_the_options_would(tmp_path, newline):
    nodes = [f"{LISTED}::test_a", f"{LISTED}::test_b[p,q]"]
    _suite(tmp_path, THREE, nodes, newline)

    def ran(result):
        assert result.returncode == 0, result.stdout + result.stderr
        assert "2 deselected" in result.stdout.splitlines()[-1]
        return re.findall(r"^(suite/.+) PASSED", result.stdout, re.MULTILINE)

    plugin = _pytest(tmp_path, *PLUGIN)
    assert ran(plugin) == [f"{LISTED}::test_b[x y]", f"{LISTED}::test_c"]
    assert ran(plugin) == ran(_pytest(tmp_path, *(f"--deselect={node}" for node in nodes)))
    assert "listed Windows exclusions: 2 loaded" in plugin.stdout


def test_the_plugin_keeps_a_deselect_option_of_the_command(tmp_path):
    _suite(tmp_path, THREE, [f"{LISTED}::test_a"])
    result = _pytest(tmp_path, *PLUGIN, f"--deselect={LISTED}::test_c")
    assert "2 passed, 2 deselected" in result.stdout
    assert "listed Windows exclusions: 1 loaded" in result.stdout


def test_an_empty_list_excludes_nothing(tmp_path):
    _suite(tmp_path, THREE, [])
    result = _pytest(tmp_path, *PLUGIN)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "listed Windows exclusions: 0 loaded" in result.stdout
    assert "4 passed" in result.stdout


@pytest.mark.parametrize(
    "policy", [None, "", "{broken", "{}", '{"windows_exclusions": {"nightly": {}}}',
               '{"windows_exclusions": {"pytest": ["a"]}}', '{"windows_exclusions": []}'],
    ids=["missing", "blank", "broken", "no-key", "no-suite", "a-list", "no-object"],
)
def test_pytest_does_not_start_without_a_readable_list(tmp_path, policy):
    file = _suite(tmp_path, THREE, [])
    file.unlink() if policy is None else file.write_text(policy, encoding="utf-8")
    result = _pytest(tmp_path, *PLUGIN)
    assert result.returncode == 4, result.stdout + result.stderr
    assert "ERROR: " in result.stderr and "xclusions" in result.stderr
    assert "PASSED" not in result.stdout


def _excluded(tmp_path: Path, monkeypatch, body: str, *names: str) -> int:
    policy = _suite(tmp_path, body, [f"{LISTED}::{name}" for name in names])
    monkeypatch.setenv("PYTHONPATH", str(ROOT))
    monkeypatch.chdir(tmp_path)
    return windows_pytest.main(["--policy", str(policy), "run-excluded", "--out",
                                str(tmp_path / "x.jsonl"), "suite"])


RESULTS = """
import pytest
@pytest.fixture
def broken(): raise RuntimeError
def test_pass(): pass
def test_fail(): assert False
def test_error(broken): pass
def test_skip(): pytest.skip("no")
"""


def test_the_results_of_listed_tests_never_fail_the_step(tmp_path, monkeypatch, capfd):
    names = ["test_pass", "test_fail", "test_error", "test_skip"]
    assert _excluded(tmp_path, monkeypatch, RESULTS, *names) == 0
    assert "::" not in re.sub(r"\S+\.py::", "", capfd.readouterr().out)
    outcomes = pytest_outcomes.read([tmp_path / "x.jsonl"])
    assert [outcomes[f"{LISTED}::{name}"] for name in names] == ["pass", "fail", "error", "skip"]


def test_a_listed_test_that_ends_the_process_is_a_warning_with_the_code(
    tmp_path, monkeypatch, capfd
):
    body = "def test_a(): pass\ndef test_b(): os._exit(7)\ndef test_c(): pass\n"
    assert _excluded(tmp_path, monkeypatch, body, "test_a", "test_b", "test_c") == 0
    out = capfd.readouterr().out
    assert "\n::warning::pytest ended with 7 (0x7) while a listed test ran" in out
    assert f"without a result: {LISTED}::test_b, {LISTED}::test_c" in out


def test_a_listed_test_that_hangs_is_stopped_with_a_warning(tmp_path, monkeypatch, capfd):
    monkeypatch.setattr(windows_pytest, "EXCLUDED_LIMIT", 5)
    body = "def test_a(): time.sleep(600)\n"
    assert _excluded(tmp_path, monkeypatch, body, "test_a") == 0
    warning = f"\n::warning::Stopped after 5 s; listed tests without a result: {LISTED}::test_a"
    assert warning in capfd.readouterr().out


def test_the_time_of_the_collection_comes_off_the_limit_of_the_tests(tmp_path, monkeypatch):
    clock, limits = [1000.0], []

    def collected(_paths, _globs):
        clock[0] += 70
        return {f"{LISTED}::test_a"}

    def call(_command, limit):
        limits.append(limit)

    monkeypatch.setattr(windows_pytest.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(windows_pytest, "collected", collected)
    monkeypatch.setattr(windows_pytest, "_call", call)
    assert _excluded(tmp_path, monkeypatch, "", "test_a") == 0
    assert limits == [windows_pytest.EXCLUDED_LIMIT - 70]


def test_a_collection_that_hangs_fails_the_step_and_runs_nothing(tmp_path, monkeypatch, capfd):
    monkeypatch.setattr(windows_pytest, "COLLECT_LIMIT", 1)
    monkeypatch.setattr(windows_pytest, "_call", lambda *_: pytest.fail("ran the tests"))
    assert _excluded(tmp_path, monkeypatch, "time.sleep(60)\ndef test_a(): pass\n", "test_a") == 1
    assert "\n::error::Listed IDs not run: pytest --collect-only took over 1 s" in capfd.readouterr().out


def test_a_stopped_run_takes_its_children_along_on_windows(monkeypatch):
    calls = []

    class Hung:
        pid = 4321

        def __init__(self, command):
            calls.append(command)

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def wait(self, limit):
            raise subprocess.TimeoutExpired("pytest", limit)

        def kill(self):
            calls.append("kill")

    monkeypatch.setattr(windows_pytest, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(windows_pytest.subprocess, "Popen", Hung)
    monkeypatch.setattr(windows_pytest.subprocess, "run",
                        lambda command, check: calls.append(command))
    assert windows_pytest._call(["pytest"], 1) is None
    # First the tree: once the parent is gone, taskkill no longer finds its children.
    assert calls == [["pytest"], ["taskkill", "/T", "/F", "/PID", "4321"], "kill"]


CHILD = """
import subprocess, sys
def child():
    process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
    with open("pids", "a") as pids:
        print(process.pid, file=pids)
"""


@pytest.fixture
def children(tmp_path):
    yield
    for pid in (tmp_path / "pids").read_text().split():
        os.kill(int(pid), signal.SIGTERM)


@pytest.mark.usefixtures("children")
@pytest.mark.parametrize(
    ("body", "shown"),
    [
        ("def test_a():\n    child()\n    os._exit(7)\n", "\n::warning::pytest ended with 7 (0x7)"),
        ("child()\ndef test_a(): pass\n", " PASSED "),
    ],
    ids=["test", "collection"],
)
def test_a_child_that_outlives_pytest_does_not_hold_the_step(tmp_path, body, shown):
    """It inherits pytest's capture file, not the step's pipe, so ``tee`` ends with pytest.

    That holds for the default capture only. A child started with ``-s``, ``--capture=sys`` or
    ``capfd.disabled()``, or while pytest exits, keeps the pipe, and the step then fails at its
    5-minute limit. No test does that today.
    """
    policy = _suite(tmp_path, CHILD + body, [f"{LISTED}::test_a"])
    # Reading to the end of the output, as the step's tee does.
    result = subprocess.run(
        [sys.executable, "-m", "scripts.ci.windows_pytest", "--policy", str(policy),
         "run-excluded", "--out", "x.jsonl", "suite"],
        cwd=tmp_path, env=minimal_env({"PYTHONPATH": str(ROOT)}),
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, check=False,
        timeout=allow(2 * PROCESS_START_TIMEOUT),
    )
    assert result.returncode == 0, result.stdout
    assert shown in result.stdout


def test_the_limits_fit_the_step():
    # 60 s of the step stay for its start and for ending a hung test; the tests get past
    # their 120 s stack dump even after the longest collection.
    assert windows_pytest.EXCLUDED_LIMIT <= 5 * 60 - 60
    assert windows_pytest.EXCLUDED_LIMIT - windows_pytest.COLLECT_LIMIT > 120


@pytest.mark.parametrize(
    ("code", "phases", "shown"),
    [
        (0x80000004, [], "2147483652 (0x80000004)"),  # before the first test
        (0x80000004, ["setup", "call", "teardown"], "2147483652 (0x80000004)"),  # after the last
        (-11, [], "-11 (0xfffffff5)"),
        (1, [], "1 (0x1)"),  # Python's own error, such as a failed import
        (0, [], "0 (0x0)"),
        (3, ["setup"], "3 (0x3)"),
        (4, [], "4 (0x4)"),
        (5, [], "5 (0x5)"),
    ],
)
def test_a_crash_of_pytest_itself_fails_the_step(
    tmp_path, monkeypatch, capsys, code, phases, shown
):
    def crash(_command, _limit):
        rows = [{"nodeid": f"{LISTED}::test_a", "when": when, "outcome": "pass"} for when in phases]
        (tmp_path / "x.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows))
        return code

    monkeypatch.setattr(windows_pytest, "_call", crash)
    assert _excluded(tmp_path, monkeypatch, "def test_a(): pass\n", "test_a") == 1
    assert f"\n::error::pytest itself ended with {shown}" in capsys.readouterr().out


def test_a_line_cut_short_by_a_crash_is_passed_over(tmp_path):
    out = tmp_path / "x.jsonl"
    whole = b'{"nodeid": "a", "when": "teardown", "outcome": "pass"}\n'
    out.write_bytes(whole + '{"nodeid": "b[\u00e9'.encode()[:-1])  # inside a character
    assert windows_pytest._progress(out) == ({"a"}, True)


def test_the_coverage_job_reads_every_outcome_file_a_job_writes():
    """A Linux file left out would weaken the comparison without any error."""
    workflow = (ROOT / ".github/workflows/pr.yml").read_text(encoding="utf-8")
    parts = re.split(r"\n  (?=[a-z][a-z0-9-]*:\n)", workflow.split("\njobs:\n", 1)[1])
    jobs = {part.strip().split(":", 1)[0]: part for part in parts}
    reader = jobs.pop("windows-coverage")
    linux, windows = reader.split("--linux ", 1)[1].split("--windows ", 1)
    needs = re.findall(r"needs: \[(.+)\]", reader)[0].split(", ")
    written: dict[str, list[str]] = {"linux": [], "windows": []}
    writers = []
    for name, job in jobs.items():
        files = re.findall(r"(?:--outcomes-file=|--out )results/(\S+\.jsonl)", job)
        # However a job names its file, the plugin or the artifact gives it away.
        assert bool(files) == ("pytest_outcomes" in job) == ("name: outcomes-" in job), name
        if not files:
            continue
        writers.append(name)
        (artifact,) = re.findall(r"name: (outcomes-\S+)\n          path: results/\*\.jsonl\n", job)
        platform = "windows" if "runs-on: windows" in job else "linux"
        written[platform] += [f"outcomes/{artifact}/{file}" for file in files]
    assert sorted(needs) == sorted(writers)
    # The splits are expected: the worker tests and the identity tests in jobs of their own, and
    # the cross-component tests in three parts. A workflow with one of them missing fails here, not by a count.
    worker_files = sorted(
        path.relative_to(ROOT).as_posix() for path in (ROOT / "tests/integration").glob("test_worker_*.py")
    )
    worker_jobs = [
        name for name in writers if name.startswith("linux-st") and name != "linux-st" and any(
            run.covers(file) for run in unrun_tests.runs(jobs[name]) if run.kind == unrun_tests.PYTHON
            for file in worker_files
        )
    ]
    assert len(worker_jobs) >= 2, worker_jobs
    for part in ("linux-st-identity", "linux-st-chats", "windows-st-chats", "linux-st-cross", "linux-st-cross-move", "linux-st-cross-personal"):
        assert part in writers, part
    assert "windows-st-cross" in writers
    assert sorted(linux.replace("\\", " ").split()) == sorted(written["linux"])
    assert sorted(windows.replace("\\", " ").split()) == sorted(written["windows"])


NETWORK_SERVICE = "S-1-5-20"


class _Drive:
    """A drive root whose owner the fake Windows commands read and change."""

    def __init__(self, monkeypatch, root, *, setowner=0, after="S-1-5-32-544", read=0):
        self.root, self.owner, self.after = root, NETWORK_SERVICE, after
        self.setowner, self.read, self.calls = setowner, read, []
        real = subprocess.run

        def run(command, **options):
            if command[0] == "powershell":
                assert f"'{root}'" in command[-1] and "SecurityIdentifier" in command[-1]
                self.calls.append("owner")
                return subprocess.CompletedProcess(
                    command, self.read, f"{self.owner}\n", "denied")
            if command[0] == "icacls":
                assert command[1] == str(root)
                self.calls.append(" ".join(command[2:]) or "list")
                if command[2:] and not self.setowner:
                    self.owner = self.after
                return subprocess.CompletedProcess(command, self.setowner if command[2:] else 0)
            assert command[1:4] == ["-m", "teamup_server.main", "provision"]
            assert options.get("check") is True
            self.calls.append("provision")
            return real(command, **options)

        monkeypatch.setattr(windows_pytest.subprocess, "run", run)
        monkeypatch.setattr(windows_pytest, "FAST_DRIVE", root)


@pytest.fixture
def github_env(tmp_path, monkeypatch):
    # A drive that no test path is on, on any platform.
    monkeypatch.setenv("SystemDrive", "Q:")
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    env = tmp_path / "env"
    monkeypatch.setenv("GITHUB_ENV", str(env))
    return env


@pytest.fixture
def root(tmp_path):
    folder = tmp_path / "root"
    folder.mkdir()
    return folder


CHANGE = "/setowner *S-1-5-32-544"


def test_a_runner_without_the_fast_drive_changes_nothing(
    tmp_path, monkeypatch, github_env, capsys
):
    drive = _Drive(monkeypatch, tmp_path / "missing")
    assert windows_pytest.main(["use-fast-drive"]) == 0
    assert "::warning::" in capsys.readouterr().out
    assert drive.calls == [] and not github_env.exists()


@pytest.mark.parametrize(("arguments", "name", "variables"), [
    ([], "tu-ci-tests", ["TEMP", "TMP"]),
    (["tu-ci-np", "--env", "TEAMUP_SCENARIO_TMPDIR"], "tu-ci-np",
     ["TEMP", "TMP", "TEAMUP_SCENARIO_TMPDIR"]),
    (["tu-ci-np", "--env", "TEAMUP_SCENARIO_TMPDIR", "--env", "TMPDIR"], "tu-ci-np",
     ["TEMP", "TMP", "TEAMUP_SCENARIO_TMPDIR", "TMPDIR"]),
], ids=["pull-request", "nightly", "weekly"])
def test_the_fast_drive_holds_a_private_folder_for_later_steps(
    root, monkeypatch, github_env, capsys, arguments, name, variables
):
    drive = _Drive(monkeypatch, root)
    assert windows_pytest.main(["use-fast-drive", *arguments]) == 0
    # The owner is printed, changed for the root alone and read back before anything is made.
    assert drive.calls == ["owner", "list", CHANGE, "owner", "provision"]
    out = capsys.readouterr().out
    assert f"is owned by {NETWORK_SERVICE}" in out and "is now owned by S-1-5-32-544" in out
    folder = root / name
    assert [path.name for path in root.iterdir()] == [name] and folder.is_dir()
    assert github_env.read_text(encoding="utf-8") == "".join(
        f"{variable}={folder}\n" for variable in variables)


@pytest.mark.parametrize(("fault", "calls", "message"), [
    ({"setowner": 5}, ["owner", "list", CHANGE], "/setowner exited 5"),
    ({"after": NETWORK_SERVICE}, ["owner", "list", CHANGE, "owner"],
     f"is owned by {NETWORK_SERVICE} after the change"),
    ({"after": "S-1-5-32-5440"}, ["owner", "list", CHANGE, "owner"],
     "is owned by S-1-5-32-5440 after the change"),
    ({"read": 1}, ["owner", "list", CHANGE, "owner"],
     "is owned by an unknown account after the change"),
], ids=["setowner-fails", "owner-unchanged", "another-owner", "owner-unreadable"])
def test_a_drive_whose_owner_cannot_be_put_right_stops_the_job(
    root, monkeypatch, github_env, capsys, fault, calls, message
):
    drive = _Drive(monkeypatch, root, **fault)
    assert windows_pytest.main(["use-fast-drive"]) == 1
    errors = [line for line in capsys.readouterr().out.splitlines()
              if line.startswith("::error::")]
    assert len(errors) == 1 and message in errors[0]
    # Nothing is provisioned, and no later step is pointed at another place.
    assert drive.calls == calls and list(root.iterdir()) == [] and not github_env.exists()


@pytest.mark.parametrize(("variable", "value"), [
    ("GITHUB_ACTIONS", None), ("GITHUB_ACTIONS", ""), ("GITHUB_ACTIONS", "false"),
    ("GITHUB_ENV", None), ("GITHUB_ENV", ""),
])
def test_outside_github_actions_the_drive_is_left_alone(
    root, monkeypatch, github_env, capsys, variable, value
):
    drive = _Drive(monkeypatch, root)
    if value is None:
        monkeypatch.delenv(variable)
    else:
        monkeypatch.setenv(variable, value)
    assert windows_pytest.main(["use-fast-drive"]) == 1
    out = capsys.readouterr().out
    assert out.startswith("::error::") and "only in GitHub Actions" in out
    assert drive.calls == [] and drive.owner == NETWORK_SERVICE
    assert list(root.iterdir()) == [] and not github_env.exists()


def test_a_folder_that_cannot_be_provisioned_stops_the_job(root, monkeypatch, github_env):
    drive = _Drive(monkeypatch, root)
    (root / "tu-ci-tests").write_text("in the way", encoding="utf-8")
    # Nothing catches this, so the command exits with an error.
    with pytest.raises(subprocess.CalledProcessError) as failed:
        windows_pytest.main(["use-fast-drive"])
    assert failed.value.returncode != 0 and drive.calls[-1] == "provision"
    assert not github_env.exists()


@pytest.mark.parametrize("system", ["D:", "d:", None])
def test_the_system_drive_is_never_touched(monkeypatch, github_env, capsys, system):
    drive = _Drive(monkeypatch, Path("D:/"))
    if system is None:
        monkeypatch.delenv("SystemDrive")
    else:
        monkeypatch.setenv("SystemDrive", system)
    assert windows_pytest.main(["use-fast-drive"]) == 1
    assert "::error::" in capsys.readouterr().out
    assert drive.calls == [] and not github_env.exists()


@pytest.mark.parametrize("arguments", [
    [""], [".."], ["tu-ci-"], ["other"], ["tu-ci-x/../y"], ["tu-ci-x\\y"], ["C:\\tu-ci-x"],
    ["--env", "A=B"], ["--env", ""], ["--env", "A\nB"],
])
def test_a_folder_or_variable_of_another_form_is_refused(
    root, monkeypatch, github_env, arguments
):
    drive = _Drive(monkeypatch, root)
    with pytest.raises(SystemExit) as stop:
        windows_pytest.main(["use-fast-drive", *arguments])
    assert stop.value.code == 2 and drive.calls == []


def _fails_the_job(job):
    """The step that prepares the drive always runs, and its failure stops the job."""
    (step,) = [part for part in job.split("\n      - ") if "use-fast-drive" in part]
    assert not re.search(r"^\s+(continue-on-error|if|shell):", step, re.MULTILINE), step
    assert "||" not in step, step


@pytest.mark.parametrize(("workflow", "job", "arguments"), [
    ("nightly", "windows-perf", "tu-ci-np --env TEAMUP_SCENARIO_TMPDIR"),
    ("weekly", "windows", "tu-ci-np --env TEAMUP_SCENARIO_TMPDIR --env TMPDIR"),
])
def test_the_performance_jobs_use_the_same_command_in_bash(workflow, job, arguments):
    text = (ROOT / f".github/workflows/{workflow}.yml").read_text(encoding="utf-8")
    # No workflow prepares the drive by itself, whatever the job.
    assert text.count("use-fast-drive") == 1
    assert "teamup_server.main provision" not in text and "D:\\" not in text
    (body,) = [part for part in re.split(r"\n  (?=[\w-]+:\n)", text)
               if part.startswith(f"{job}:\n")]
    command = "        run: uv run --no-sync python -m scripts.ci.windows_pytest use-fast-drive"
    assert f"{command} {arguments}\n" in body
    assert body.index("uv sync") < body.index(command) < body.index("tests.scenarios.perf")
    _fails_the_job(body)
    # A folder made from pwsh has an owner that provision refuses.
    assert re.search(r"    defaults:\n      run:\n        shell: bash\n", body)
    assert "shell: pwsh" not in body


def test_every_windows_pytest_job_keeps_its_files_on_the_faster_drive():
    workflow = (ROOT / ".github/workflows/pr.yml").read_text(encoding="utf-8")
    jobs = re.split(r"\n  (?=[\w-]+:\n)", workflow)[1:]
    tested = [job for job in jobs if job.startswith("windows-") and "python -m pytest" in job]
    assert len(tested) == 13  # twelve before #1129 gave the joining and worker tests their own job
    for job in tested:
        drive = job.index("python -m scripts.ci.windows_pytest use-fast-drive")
        assert job.index("uv sync") < drive < job.index("python -m pytest"), job[:40]
        _fails_the_job(job)
        assert "    defaults:\n      run:\n        shell: bash\n" in job, job[:40]
        assert "shell: pwsh" not in job, job[:40]


def test_coverage_lists_every_uncovered_node_on_its_own_line(tmp_path, capsys, monkeypatch):
    nodes = [f"tests/a/test_{i:02d}.py::test_long_name_{'x' * 80}" for i in range(40)]
    linux = tmp_path / "linux.jsonl"
    linux.write_text("".join(
        json.dumps({"nodeid": n, "when": w, "outcome": "pass"}) + "\n"
        for n in nodes for w in ("setup", "call", "teardown")))
    windows = tmp_path / "windows-unit.jsonl"
    windows.write_text("".join(
        json.dumps({"nodeid": n, "when": "setup", "outcome": "skip"}) + "\n" for n in nodes[1:]))
    policy = tmp_path / "policy.json"
    policy.write_text(json.dumps({"windows_exclusions": {"pytest": {}}}))
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    code = windows_pytest.main(["--policy", str(policy), "coverage", "--linux", str(linux),
                                "--windows", str(windows)])
    out = capsys.readouterr().out
    assert code == 1
    assert f"uncovered: {nodes[0]} (Windows: missing; file in: no Windows outcome file)" in out
    for node in nodes[1:]:
        assert f"uncovered: {node} (Windows: skip; file in: windows-unit.jsonl)" in out
    assert summary.read_text().count("| `tests/a/") == 40


def test_every_node_a_covered_by_reason_names_must_pass_on_windows():
    reason = "covered-by: t.py::one, t.py::two[a/b] (why, with a comma)"
    assert windows_pytest.covered_by(reason) == ["t.py::one", "t.py::two[a/b]"]
    linux = {"t.py::a": "pass", "t.py::one": "pass", "t.py::two[a/b]": "pass"}
    exclusions = {"t.py::a": reason}
    both = {"t.py::one": "pass", "t.py::two[a/b]": "pass"}
    assert windows_pytest.coverage(linux, both, exclusions) == []
    issues = windows_pytest.coverage(linux, {**both, "t.py::two[a/b]": "skip"}, exclusions)
    assert "t.py::a (covered by t.py::one, t.py::two[a/b])" in _details(issues)


def test_run_excluded_skips_ids_this_platform_never_collects(tmp_path, monkeypatch):
    folder = tmp_path / "suite"
    folder.mkdir()
    (folder / "test_x.py").write_text("def test_real():\n    pass\n", encoding="utf-8")
    real, ghost = "suite/test_x.py::test_real", "suite/test_x.py::test_ghost[True]"
    policy = tmp_path / "policy.json"
    policy.write_text(json.dumps({"windows_exclusions": {"pytest": {
        real: "no-equivalent: x", ghost: "no-equivalent: never generated here"}}}))
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PYTHONPATH", str(ROOT))
    out = tmp_path / "x.excluded.jsonl"
    code = windows_pytest.main(["--policy", str(policy), "run-excluded", "--out", str(out),
                                "suite"])
    assert code == 0
    assert pytest_outcomes.read([out]) == {real: "pass"}


WINDOWS_COMMAND_LIMIT = 32_767  # characters, for the program and all its arguments


def test_a_list_longer_than_a_windows_command_reaches_pytest(tmp_path, monkeypatch):
    """Windows ends the step before pytest starts when the command is too long (#1103)."""
    commands = []

    class Recorded(subprocess.Popen):
        def __init__(self, command, *args, **options):
            commands.append(subprocess.list2cmdline(map(str, command)))
            super().__init__(command, *args, **options)

    monkeypatch.setattr(subprocess, "Popen", Recorded)
    body = """
    import pytest
    @pytest.mark.parametrize("value", [f"{'long' * 15}-{number}" for number in range(400)])
    def test_a(value): pass
    def test_not_listed(): pass
    """
    names = [f"test_a[{'long' * 15}-{number}]" for number in range(400)]
    nodes = {f"{LISTED}::{name}" for name in names}
    assert sum(map(len, nodes)) > WINDOWS_COMMAND_LIMIT
    assert _excluded(tmp_path, monkeypatch, body, *names) == 0
    assert pytest_outcomes.read([tmp_path / "x.jsonl"]) == dict.fromkeys(nodes, "pass")
    assert len(commands) == 2  # the collection and the tests
    assert max(map(len, commands)) < WINDOWS_COMMAND_LIMIT / 4, "the command grows with the list"


def test_listed_ids_run_exactly_as_they_are_written(tmp_path, monkeypatch):
    body = """
    import pytest
    @pytest.mark.parametrize("value", [
        "two  words", " outer ", "[x]", "it's", 'say "hi"', "back\\\\slash", "a::b", "a,b", "#1", "@file",
        "-k none", "$HOME %PATH%", "\u00e9", "", "two", "words",
    ])
    def test_a(value): pass
    def test_gr\u00f6\u00dfe(): pass
    def test_not_listed(): pass
    """
    values = ["two  words", " outer ", "[x]", "it's", 'say "hi"', r"back\\slash", "a::b", "a,b", "#1", "@file",
              "-k none", "$HOME %PATH%", r"\xe9", ""]  # pytest escapes a parameter, not a name
    names = [*(f"test_a[{value}]" for value in values), "test_gr\u00f6\u00dfe"]
    assert _excluded(tmp_path, monkeypatch, body, *names) == 0
    ran = pytest_outcomes.read([tmp_path / "x.jsonl"])
    assert ran == {f"{LISTED}::{name}": "pass" for name in names}


def test_a_list_from_an_earlier_run_has_no_effect(tmp_path, monkeypatch):
    body = "def test_a(): pass\ndef test_b(): pass\ndef test_c(): pass\n"
    assert _excluded(tmp_path, monkeypatch, body, "test_a", "test_b") == 0
    policy = tmp_path / "policy.json"
    policy.write_text(policy.read_text().replace("::test_a", "::test_c").replace("::test_b", "::test_gone"))
    assert windows_pytest.main(["--policy", str(policy), "run-excluded", "--out",
                                str(tmp_path / "x.jsonl"), "suite"]) == 0
    assert pytest_outcomes.read([tmp_path / "x.jsonl"]) == {f"{LISTED}::test_c": "pass"}


def test_covered_by_keeps_parameters_with_spaces_and_brackets():
    reason = "covered-by: t.py::a[x y], t.py::b[(1)] (why)"
    assert windows_pytest.covered_by(reason) == ["t.py::a[x y]", "t.py::b[(1)]"]


def test_covered_by_keeps_commas_and_parentheses_inside_parameters():
    reason = "covered-by: t.py::a[x, y], t.py::b[foo (bar)] (why, with a comma)"
    assert windows_pytest.covered_by(reason) == ["t.py::a[x, y]", "t.py::b[foo (bar)]"]


def test_windows_checks_cannot_fail_the_ci_run_until_they_are_required():
    """The merge gate fails a PR whose CI run fails (gate.tier1_workflow_failed), so an
    informational job must not be able to fail the run; a required one must be able to."""
    import json as _json
    import re

    workflow = (ROOT / ".github/workflows/pr.yml").read_text(encoding="utf-8")
    required = set(_json.loads((ROOT / ".github/ci/policy.json").read_text(encoding="utf-8"))["required_checks"])
    jobs = re.split(r"\n  (?=[a-z][a-z0-9-]*:\n)", workflow.split("\njobs:\n", 1)[1])
    windows = {}
    for job in jobs:
        name = re.search(r"^    name: (.+)$", job, re.MULTILINE)
        if name and "Windows" in name.group(1):
            windows[name.group(1).strip()] = "\n    continue-on-error: true" in job
    assert len(windows) == 15  # fourteen before #1129 gave the joining and worker tests their own job
    for name, informational in windows.items():
        assert informational is (name not in required), name


@pytest.mark.parametrize("suite", ["weekly", "nightly"])
@pytest.mark.parametrize("outcome", ["pass", "skip", "fail", "error", "missing", "wrong-param"])
def test_pr_checks_each_scenario_cover_against_windows_outcomes(tmp_path, suite, outcome, capsys):
    node = "tests/system/test_views.py::test_view[loopback-board]"
    other = "tests/system/test_views.py::test_view[shared, (peer)]"
    policy = tmp_path / "policy.json"
    policy.write_text(json.dumps({"windows_exclusions": {
        suite: {"NP-22": f"covered-by: NP-11, {other}, {node} (history)"}
    }}))
    rows = [{"nodeid": other, "when": "call", "outcome": "pass"}]
    if outcome == "wrong-param":
        rows.append({"nodeid": node.replace("board", "room"), "when": "call", "outcome": "pass"})
    elif outcome != "missing":
        rows.append({"nodeid": node, "when": "call", "outcome": outcome})
    outcomes = tmp_path / "outcomes.jsonl"
    outcomes.write_text("".join(json.dumps(row) + "\n" for row in rows))
    code = windows_pytest.main(["--policy", str(policy), "coverage", "--linux", str(outcomes),
                                "--windows", str(outcomes)])
    assert code == (0 if outcome == "pass" else 1)
    if outcome != "pass":
        output = capsys.readouterr().out
        assert node in output and suite in output and "NP-22" in output


@pytest.mark.parametrize("target", ["tests/system/test_x.py", "NP-1I", "tests/x.py::", "NS-01,"])
def test_pr_rejects_malformed_scenario_reference(tmp_path, target, capsys):
    policy = tmp_path / "policy.json"
    policy.write_text(json.dumps({"windows_exclusions": {
        "weekly": {"NP-22": f"covered-by: {target} (history)"}
    }}))
    outcomes = tmp_path / "outcomes.jsonl"
    outcomes.write_text("")
    code = windows_pytest.main(["--policy", str(policy), "coverage", "--linux", str(outcomes),
                                "--windows", str(outcomes)])
    assert code == 1
    assert "weekly NP-22" in capsys.readouterr().out
