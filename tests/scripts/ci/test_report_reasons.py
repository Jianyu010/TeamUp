"""The report of a red nightly names a missing browser once, and shows why each case failed (#1086).

The browser tests run the scripts of the workflow files themselves: the step that installs the browser,
then the report. Stand-ins replace `uv`, Playwright and everything that would write to GitHub.
"""

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.ci import results
from tests._env import PROCESS_START_TIMEOUT, minimal_env
from tests.scenarios import _results

ROOT = Path(__file__).resolve().parents[3]
SHA = "a" * 40
#: What the table shows of one reason at most.
CELL = 160

posix_only = pytest.mark.skipif(os.name == "nt", reason="the report runs on Linux only, and its steps are bash scripts")

# The end of a real case without a browser. The scenarios keep the last 1,800 characters.
NO_BROWSER = """\
 await zone.run_async(lambda: awaitable)
             ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
.venv/lib/python3.12/site-packages/playwright/_impl/utils/zones.py:58: in run_async
    return await func()
           ^^^^^^^^^^^^
.venv/lib/python3.12/site-packages/playwright/_impl/browser_type.py:176: in launch
    await self._channel.launch(
_ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _

>       return mapper(await awaitable)
                      ^^^^^^^^^^^^^^^
E       playwright._impl._errors.Error: BrowserType.launch: Executable doesn't exist at /tmp/browsers/shell
E       ╔════════════════════════════════════════════════════════════╗
E       ║ Looks like Playwright was just installed or updated.       ║
E       ║     playwright install                                     ║
E       ║ <3 Playwright Team                                         ║
E       ╚════════════════════════════════════════════════════════════╝

.venv/lib/python3.12/site-packages/playwright/_impl/channel_owner.py:398: Error"""

# A real failure in a case's own clean-up, after the code that led to it.
STILL_RUNNING = """\
        finally:
>           desk.stop_clients()

tests/scenarios/nightly/test_ns54_switch_personal.py:121:
_ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _

    def stop_clients(self):
        left = {pid for pid in pids if alive(pid)}
>       assert not left, f"Clients still running: {left}"
               ^^^^^^^^
E       AssertionError: Clients still running: {12000, 11922}

tests/scenarios/_desktop_switch.py:183: AssertionError"""

# One error while another was handled: the last one ended the case.
SECOND_ERROR = STILL_RUNNING + """

During handling of the above exception, another exception occurred:

    def test_switch():
>       raise TimeoutError("the Server never came back")
E       TimeoutError: the Server never came back

tests/scenarios/nightly/test_ns54_switch_personal.py:130: TimeoutError"""

# The forms below are real pytest texts too. A plain assert names no exception in its reason.
PLAIN_ASSERT = """\
    def test_rooms():
        page = {"rooms": 1, "sessions": 2}
>       assert page["rooms"] == 2
E       assert 1 == 2

tests/scenarios/nightly/test_x.py:4: AssertionError"""

EXPIRED = """\
                if remaining <= 0:
>                   raise TimeoutExpired(self.args, timeout)
E                   subprocess.TimeoutExpired: Command '['teamup-client', 'login']' timed out after 20 seconds

/usr/lib/python3.12/subprocess.py:2077: TimeoutExpired"""

GAVE_UP = """\
    def test_server():
>       pytest.fail("the Server never came back")
E       Failed: the Server never came back

tests/scenarios/nightly/test_x.py:14: Failed"""

# The handled error is easy to find, but it isn't why the case failed.
ASSERT_AFTER_ERROR = """\
>           raise ValueError("the first one")
E           ValueError: the first one

tests/scenarios/nightly/test_x.py:9: ValueError

During handling of the above exception, another exception occurred:

>           assert page["rooms"] == 2
E           assert 1 == 2

tests/scenarios/nightly/test_x.py:12: AssertionError"""

# Notes follow the error, for example what the page did last.
WITH_NOTES = """\
>       raise error
E       TimeoutError: the page never answered
E       page events:
E         0.10s GET /rooms 200
E         0.20s error: TypeError: x is undefined

tests/scenarios/nightly/test_x.py:21: TimeoutError"""

# A benchmark keeps Python's own traceback.
BENCHMARK = """\
Traceback (most recent call last):
  File "/home/runner/work/TeamUp/TeamUp/tests/scenarios/perf/__main__.py", line 399, in _child
    metrics = BENCHMARKS[id_](profile)
  File "/home/runner/work/TeamUp/TeamUp/tests/scenarios/perf/console_pressure.py", line 71, in run
    raise RuntimeError("the console showed 3 of 40 rooms")
RuntimeError: the console showed 3 of 40 rooms
"""


def _row(id_, status="fail", detail="", title="a case"):
    return {"id": id_, "title": title, "status": status, "detail": detail, "duration_s": 1}


def _table(*rows):
    """The rows of the table as lists of cells, split as GitHub splits them."""
    summary = {"suite": "nightly", "sha": SHA, "version": "0", "scenarios": list(rows), "metrics": []}
    lines = results.markdown(summary).splitlines()
    first = next(n for n, line in enumerate(lines) if line.startswith("| ---")) + 1
    return [[cell.strip() for cell in re.split(r"(?<!\\)\|", line)[1:-1]] for line in lines[first:]]


# The table ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("detail", "reason"),
    [
        (NO_BROWSER, "Executable doesn't exist"),
        (STILL_RUNNING, "AssertionError: Clients still running: {12000, 11922}"),
        (SECOND_ERROR, "TimeoutError: the Server never came back"),
        (BENCHMARK, "RuntimeError: the console showed 3 of 40 rooms"),
        (PLAIN_ASSERT, "assert 1 == 2"),
        (EXPIRED, "TimeoutExpired: Command '['teamup-client', 'login']' timed out after 20 seconds"),
        (GAVE_UP, "Failed: the Server never came back"),
        (ASSERT_AFTER_ERROR, "assert 1 == 2"),
        (WITH_NOTES, "TimeoutError: the page never answered"),
    ],
    ids=["no browser", "assertion", "second error", "benchmark", "plain assert", "expired command",
         "pytest.fail", "plain assert after a handled error", "error with notes"],
)
def test_the_table_shows_the_error_of_a_long_traceback(detail, reason):
    ((case, _, _, shown),) = _table(_row("NS-54A", detail=detail))
    assert case.startswith("NS-54A")
    assert reason in shown
    assert len(shown) <= CELL


@pytest.mark.parametrize("status", ["fail", "error", "skip"])
def test_a_reason_without_a_traceback_stays_as_it_is(status):
    for detail in ("scenario did not finish", "Linux scenarios timed out at the 2040 second limit.", ""):
        ((_, _, _, shown),) = _table(_row("NS-01", status, detail))
        assert shown == detail


@pytest.mark.parametrize("error", [
    "E       AssertionError: assert 'a | b' == 'a || c'",
    "E       AssertionError: one\r\nE       two | three\rfour\u2028five",
    "E       AssertionError: " + "a|" * 400,
], ids=["pipes", "line breaks", "too long"])
def test_an_error_text_does_not_break_the_table(error):
    detail = f">       check()\n{error}\n\ntests/scenarios/nightly/test_x.py:1: AssertionError"
    rows = _table(_row("NS-01", detail=detail), _row("NS-02", "pass"))
    assert [len(cells) for cells in rows] == [4, 4], rows
    assert "AssertionError" in rows[0][3]
    assert len(rows[0][3].replace("\\|", "|")) <= CELL
    assert rows[1][0].startswith("NS-02")


# The browser --------------------------------------------------------------------------

#: Every job that installs a browser, by workflow.
BROWSER_JOBS = {
    "nightly.yml": ["suites", "windows", "windows-perf", "linux-updates"],
    "weekly.yml": ["performance", "windows"],
}
EACH_JOB = [(workflow, job) for workflow, jobs in BROWSER_JOBS.items() for job in jobs]
BROWSER = re.compile("chromium|browser", re.IGNORECASE)


def _jobs(workflow):
    text = (ROOT / ".github/workflows" / workflow).read_text(encoding="utf-8").split("\njobs:\n")[1]
    parts = re.split(r"(?m)^  ([\w-]+):\n", text)
    return dict(zip(parts[1::2], parts[2::2], strict=True))


def _steps(job):
    return {part.split("\n")[0].strip(): "\n" + part for part in re.split(r"\n      - name:", job)[1:]}


def _mapping(text, key, indent):
    """The `key: value` lines of one block of the workflow file."""
    block = re.search(rf"\n {{{indent}}}{key}:\n((?: {{{indent + 2}}}.+(?:\n|$))+)", text)
    lines = [line.strip().partition(": ") for line in block[1].splitlines()] if block else []
    return {name: value.split(" #")[0].strip().strip("\"'") for name, _, value in lines}


class Workflow:
    """Runs single steps of a workflow file, as far as these tests need it."""

    def __init__(self, tmp_path, name, *, install="works"):
        self.jobs, self.known, self.count = _jobs(name), {}, 0
        self.dir, self.tmp = tmp_path / "work", tmp_path
        self.dir.mkdir()
        self.written = tmp_path / "written"
        self.written.touch()
        for folder in ("scripts", "tests", ".github"):
            (self.dir / folder).symlink_to(ROOT / folder)
        playwright = (
            f'#!/bin/bash\n[[ " $* " == *" playwright "* ]] && exit {0 if install == "works" else 1}\n')
        real = f'exec "{sys.executable}" "$@"\n'
        tools = tmp_path / "tools"
        for path, script in {
            tools / "uv": playwright + "exit 0\n",
            self.dir / ".venv/bin/python": playwright + real,
            self.dir / ".venv/Scripts/python.exe": playwright + real,
            # Publishing and the freeze issue would write to GitHub, and pip would install something.
            tools / "python3":
                '#!/bin/bash\n[[ " $* " == *" pip "* ]] && exit 0\n'
                'if [[ " $* " =~ " "(publish|sync-site|scripts.ci.freeze)" " ]]; then\n'
                f'  printf "%s\\n" "$*" >> "{self.written}"; exit 0\nfi\n' + real,
            tools / "sleep": "#!/bin/bash\n",
            # Not on macOS. The stand-ins never hang.
            tools / "timeout": '#!/bin/bash\nwhile [[ "$1" == -* ]]; do shift; done\nshift\nexec "$@"\n',
        }.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(script)
            path.chmod(0o755)
        self.env = minimal_env({
            "RUNNER_TEMP": str(tmp_path), "TEAMUP_SHA": SHA, "TEAMUP_DEPLOYMENT_E2E": "true",
            "PLAYWRIGHT_BROWSERS_PATH": str(tmp_path / "browsers"),
        })
        self.env["PATH"] = f"{tools}{os.pathsep}{self.env['PATH']}"

    def fill(self, text):
        """The few expressions these steps use; what isn't known is empty, as on GitHub."""
        def value(match):
            names = r"\b(?:steps|needs|github|vars|inputs|env|secrets)\.[\w.-]+"
            code = re.sub(names, lambda name: repr(self.known.get(name[0], "")), match[1])
            code = code.replace("&&", " and ").replace("||", " or ").strip()
            return str(eval(code, {"__builtins__": {}, "format": str.format}))

        return re.sub(r"\$\{\{(.+?)\}\}", value, text)

    def run(self, job, name):
        step = _steps(self.jobs[job])[name]
        script = re.search(r"\n        run: \|\n((?:          .*(?:\n|$)|\n)+)", step)[1]
        self.count += 1
        output = self.tmp / f"output-{self.count}"
        output.touch()
        own = {key: self.fill(value) for key, value in _mapping(step, "env", 8).items()}
        github = {key: str(output) for key in ("GITHUB_OUTPUT", "GITHUB_ENV", "GITHUB_STEP_SUMMARY")}
        return subprocess.run(
            ["bash", "-e", "-c", re.sub(r"(?m)^          ", "", self.fill(script))],
            cwd=self.dir, env=self.env | github | own | {"TEAMUP_SHA": SHA}, capture_output=True, text=True,
            timeout=4 * PROCESS_START_TIMEOUT, check=False)

    def prepare_browser(self, job, outcome=None):
        """Run the step that installs the browser, or only give its outcome, and keep the job's outputs."""
        (name,) = [name for name, step in _steps(self.jobs[job]).items() if "playwright install" in step]
        outcome = outcome or ("success" if self.run(job, name).returncode == 0 else "failure")
        if id_ := re.search(r"\n        id: (\S+)", _steps(self.jobs[job])[name]):
            self.known[f"steps.{id_[1]}.outcome"] = outcome
        for key, value in _mapping("\n" + self.jobs[job], "outputs", 4).items():
            self.known[f"needs.{job}.outputs.{key}"] = self.fill(value)
        for key in [key for key in self.known if key.startswith("steps.")]:
            del self.known[key]
        return outcome

    def report(self):
        """The report's own merge and verdict: the summary, and the text of the issue it would open."""
        for job in self.jobs:
            self.known.setdefault(f"needs.{job}.result", "success")
        for name in _steps(self.jobs["report"]):
            if name in ("Merge the Windows results", "Publish and judge"):
                done = self.run("report", name)
        assert (self.dir / "summary.json").exists(), done.stderr
        summary = json.loads((self.dir / "summary.json").read_text(encoding="utf-8"))
        written = self.written.read_text(encoding="utf-8")
        return summary, written.partition("--reason")[2], done.returncode


def _evidence(workflow, name, status):
    """What the lanes upload: complete, and with 40 cases that failed without a browser if asked."""
    suite = name.removesuffix(".yml")
    excluded = set(results.windows_exclusions(suite))
    kind = "NS" if suite == "nightly" else "NP"
    cases = [_row(f"{kind}-9{n:02}", status, NO_BROWSER if status == "fail" else "") for n in range(40)]
    linux = [*cases, _row("NP-11", "pass"), *(_row(id_, "pass") for id_ in sorted(excluded))]
    windows = [_row(row["id"], "pass") for row in linux if row["id"] not in excluded]
    parts = {
        "nightly": {
            "nightly/summary.json": ("nightly", linux),
            "nightly_windows/nightly/scenarios.json": ("nightly", windows),
            "nightly_windows/nightly/perf.json": ("nightly", []),
            "nightly_linux_updates/scenarios.json": ("nightly_linux_updates", [_row("NS-32", "pass")]),
        },
        "weekly": {
            "agents.json": ("weekly", [_row("WA-01", "pass")]),
            "perf.json": ("weekly", linux),
            "windows/perf.json": ("weekly", windows),
        },
    }[suite]
    for path, (part, rows) in parts.items():
        path = workflow.dir / "incoming" / path
        path.parent.mkdir(parents=True, exist_ok=True)
        document = _results.document(part, _results.utc_now(), rows, []) | {"sha": SHA}
        path.write_text(json.dumps(document), encoding="utf-8")
    return [row["id"] for row in cases]


def _report(tmp_path, name, *, failed=(), install="works", status="fail"):
    workflow = Workflow(tmp_path, name, install=install)
    cases = _evidence(workflow, name, status)
    for job in BROWSER_JOBS[name]:
        outcome = "failure" if job in failed else "success"
        # The step's own script decides, where the stand-in for Playwright fits the job's part.
        script = (job in failed) == (install == "fails") and install != "is stopped"
        assert workflow.prepare_browser(job, None if script else outcome) == outcome
    summary, issue, code = workflow.report()
    own = [row for row in results.red(summary) if row["id"] in cases]
    assert len(own) == (40 if status == "fail" else 0), "a case was hidden, skipped or excused"
    return summary, [row for row in results.red(summary) if row["id"] not in cases], issue, code


def test_every_job_with_a_browser_is_covered():
    for name, jobs in BROWSER_JOBS.items():
        assert [job for job, text in _jobs(name).items() if "playwright install" in text] == jobs


@posix_only
@pytest.mark.parametrize("name", list(BROWSER_JOBS))
@pytest.mark.parametrize("status", ["fail", "pass"])
def test_a_prepared_browser_adds_no_row(tmp_path, name, status):
    _, added, issue, code = _report(tmp_path, name, status=status)
    assert added == []
    assert (code == 0) == (status == "pass")
    assert not re.search("chromium", issue, re.IGNORECASE)


@posix_only
@pytest.mark.parametrize("install", ["fails", "is stopped"])
@pytest.mark.parametrize(("name", "job"), EACH_JOB)
def test_a_browser_that_could_not_be_prepared_is_one_row_of_its_own(tmp_path, name, job, install):
    """Either the install fails, or GitHub stops it at its limit: then only its outcome is left."""
    summary, (row,), issue, code = _report(tmp_path, name, failed=[job], install=install)
    assert code != 0
    assert row["status"] == "error"
    assert BROWSER.search(row["title"]), row
    (shown,) = [cells for cells in _table(*summary["scenarios"]) if cells[0].startswith(row["id"])]
    assert BROWSER.search(shown[0]), shown
    # The issue has room for a few rows only, and 40 cases failed.
    assert row["title"] in issue, issue


@posix_only
@pytest.mark.parametrize("name", list(BROWSER_JOBS))
def test_browsers_missing_in_several_jobs_are_still_one_row(tmp_path, name):
    _, added, issue, _ = _report(tmp_path, name, failed=BROWSER_JOBS[name], install="is stopped")
    assert len(added) == 1, added
    assert added[0]["title"] in issue


@posix_only
@pytest.mark.parametrize(("name", "job"), EACH_JOB)
def test_a_missing_browser_is_red_even_if_every_case_passed(tmp_path, name, job):
    _, added, _, code = _report(tmp_path, name, failed=[job], install="is stopped", status="pass")
    assert len(added) == 1
    assert code != 0
