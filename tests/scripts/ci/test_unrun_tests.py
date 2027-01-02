"""Every test file runs in a CI job or is listed as run by hand (docs/ci/contract.md)."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.ci import check, unrun_tests

ROOT = Path(__file__).resolve().parents[3]

WORKFLOW = """\
name: CI
on:
  pull_request:
    types: [opened]
env:
  PYTEST_ADDOPTS: '-m "not macos"'

jobs:
  unit:
    name: Unit
    steps:
      - uses: actions/checkout@v4
      - name: Unit tests of tests/named-in-a-title-only
        run: >-
          uv run --no-sync python -m pytest -q tests/server tests/client/test_member_*.py
          --ignore-glob='*test_slow_*.py' --ignore=./tests/server/skipped
          --ignore-glob='*/whole_dir' --deselect=tests/deselected/test_d.py::test_one
          -p scripts.ci.pytest_outcomes --outcomes-file=results/unit.jsonl
      - name: Listed exclusions
        run: |
          # uv run --no-sync python -m pytest tests/commented
          python -m scripts.ci.windows_pytest run-excluded --out x.jsonl tests/excluded-only
          python -m pytest tests/plain 2>&1 | tee results/tests/teed; ls tests/listed-only
      - name: Node tests
        run: |
          mapfile -t files < <(find tests/web -type f -name '*.test.cjs')
          node --test "${files[@]}" tests/one/only.test.mjs
          echo "see tests/echoed-only"
  suites:
    env:
      TEAMUP_SCENARIOS: nightly
    steps:
      - run: pytest tests/scenarios/nightly tests/scenarios/quiet -q
      - run: pytest tests/install
"""
HOW = "needs a Mac; there: `pytest tests/mac`"


def _repository(
    tmp_path: Path, files: list[str], manual: dict | None = None, workflow: str = WORKFLOW
) -> Path:
    workflows = tmp_path / ".github/workflows"
    workflows.mkdir(parents=True)
    (workflows / "pr.yml").write_text(workflow, encoding="utf-8")
    (tmp_path / ".github/ci").mkdir()
    _policy(tmp_path, manual)
    for file in files:
        _file(tmp_path, file)
    return tmp_path


def _policy(root: Path, manual: object, **more: object) -> None:
    policy = {**({} if manual is None else {"manual_tests": manual}), **more}
    (root / ".github/ci/policy.json").write_text(json.dumps(policy), encoding="utf-8")


def _file(root: Path, file: str, text: str = "") -> None:
    path = root / file
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _unrun(files: list[str]) -> list[str]:
    return sorted(f"no CI job runs {file}" for file in files)


RUN = [
    "tests/server/test_a.py",
    "tests/server/deep/down/b_test.py",
    "tests/client/test_member_x.py",
    "tests/plain/test_p.py",
    "tests/scenarios/nightly/test_ns01.py",
    "tests/install/test_wheels.py",
    "tests/web/ui/page.test.cjs",
    "tests/one/only.test.mjs",
]


def test_the_repository_has_no_test_file_outside_every_job():
    assert unrun_tests.problems(ROOT) == []
    assert unrun_tests.main(["--root", str(ROOT)]) == 0


def test_files_in_a_job_path_pass(tmp_path):
    # A helper module and a fixture are not test files, wherever they are.
    root = _repository(tmp_path, [*RUN, "tests/nowhere/helpers.py", "tests/nowhere/data.cjs"])
    assert unrun_tests.problems(root) == []


def test_a_new_test_file_outside_every_job_fails(tmp_path, capsys):
    root = _repository(tmp_path, [*RUN, "tests/ops/test_new.py", "tests/desktop/new.test.js"])
    assert unrun_tests.problems(root) == [
        "no CI job runs tests/desktop/new.test.js",
        "no CI job runs tests/ops/test_new.py",
    ]
    assert unrun_tests.main(["--root", str(root)]) == 1
    out = capsys.readouterr().out
    assert "::error::no CI job runs tests/ops/test_new.py" in out
    assert "manual_tests" in out


def test_a_path_that_is_not_a_pytest_or_node_argument_does_not_count(tmp_path):
    unrun = [
        "tests/named-in-a-title-only/test_a.py",
        "tests/server/skipped/test_b.py",  # --ignore, written with ./
        "tests/server/test_slow_c.py",  # --ignore-glob on the file
        "tests/server/whole_dir/test_g.py",  # --ignore-glob on its directory
        "tests/deselected/test_d.py",  # the value of --deselect
        "tests/commented/test_e.py",  # a comment
        "tests/excluded-only/test_f.py",  # the step that only runs listed exclusions
        "tests/listed-only/test_h.py",  # ls after the pytest command
        "tests/teed/test_i.py",  # part of a path after the pipe
        "tests/client/test_other.py",  # beside the glob, not matched by it
        "tests/web/test_python_in_a_node_path.py",
        "tests/server/node-in-a-pytest-path.test.cjs",
        "tests/echoed-only/x.test.cjs",  # echo in the node step
    ]
    root = _repository(tmp_path, [*RUN, *unrun])
    assert unrun_tests.problems(root) == _unrun(unrun)


def test_a_step_or_job_that_never_runs_does_not_count(tmp_path):
    step = WORKFLOW.replace(
        "      - run: pytest tests/install\n", "      - if: false\n        run: pytest tests/install\n"
    )
    assert step != WORKFLOW
    root = _repository(tmp_path, RUN, workflow=step)
    assert unrun_tests.problems(root) == _unrun(["tests/install/test_wheels.py"])

    job = WORKFLOW.replace("  suites:\n", "  suites:\n    if: ${{ false }}\n")
    (root / ".github/workflows/pr.yml").write_text(job, encoding="utf-8")
    assert unrun_tests.problems(root) == _unrun(
        ["tests/install/test_wheels.py", "tests/scenarios/nightly/test_ns01.py"]
    )


def test_only_a_workflow_that_starts_without_a_person_counts(tmp_path):
    root = _repository(tmp_path, [*RUN, "tests/brand/test_x.py"])
    # An input called "push" is not the push event.
    other = (
        "name: Other\non:\n  workflow_dispatch:\n    inputs:\n      push:\n        type: boolean\n"
        "\njobs:\n  x:\n    steps:\n      - run: pytest tests/brand\n"
    )
    (root / ".github/workflows/nightly.yaml").write_text(other, encoding="utf-8")
    assert unrun_tests.problems(root) == _unrun(["tests/brand/test_x.py"])

    # gate-tick.yml dispatches the suites named in the policy's cadence.
    _policy(root, None, cadence={"utc_offset_hours": 8, "nightly": {"at": "02:00"}})
    assert unrun_tests.problems(root) == []

    _policy(root, None)
    for trigger in ("on: push", "on: [workflow_dispatch, schedule]", "on:\n  schedule:\n    - cron: x"):
        (root / ".github/workflows/nightly.yaml").write_text(
            other.replace("on:\n  workflow_dispatch:", trigger), encoding="utf-8"
        )
        assert unrun_tests.problems(root) == [], trigger
    (root / ".github/workflows/nightly.yaml").write_text(
        other.replace("on:\n  workflow_dispatch:", "on: pull_request_target"), encoding="utf-8"
    )
    assert unrun_tests.problems(root) == _unrun(["tests/brand/test_x.py"])


def test_a_scenario_suite_needs_its_name_in_the_path_and_in_the_environment(tmp_path):
    unrun = [
        "tests/scenarios/quiet/test_q.py",  # named, but TEAMUP_SCENARIOS leaves it out
        "tests/scenarios/weekly/test_w.py",  # in TEAMUP_SCENARIOS below, but never named
    ]
    workflow = WORKFLOW.replace("TEAMUP_SCENARIOS: nightly", "TEAMUP_SCENARIOS: nightly,weekly")
    root = _repository(tmp_path, [*RUN, *unrun], workflow=workflow)
    assert unrun_tests.problems(root) == _unrun(unrun)

    # Neither the tree nor tests/scenarios alone names a suite's directory.
    (root / ".github/workflows/pr.yml").write_text(
        workflow.replace("pytest tests/scenarios/nightly ", "pytest tests "), encoding="utf-8"
    )
    assert "no CI job runs tests/scenarios/nightly/test_ns01.py" in unrun_tests.problems(root)
    assert "no CI job runs tests/server/test_a.py" not in unrun_tests.problems(root)


MARKED = {
    "tests/server/test_module_mark.py": (
        "import pytest\npytestmark = [pytest.mark.macos, pytest.mark.slow]\n"
        "def test_a(): pass\n"
    ),
    "tests/server/test_each_marked.py": (
        "import pytest\n@pytest.mark.macos\ndef test_a(): pass\n"
        "@pytest.mark.skipif(True, reason='x')\n@pytest.mark.macos\nasync def test_b(): pass\n"
        "@pytest.mark.macos\nclass TestC:\n    def test_c(self): pass\n"
        "def helper(): pass\n"
    ),
}
PARTLY = {
    "tests/server/test_one_unmarked.py": (
        "import pytest\n@pytest.mark.macos\ndef test_a(): pass\ndef test_b(): pass\n"
    ),
    "tests/server/test_param_mark.py": (
        "import pytest\n"
        "@pytest.mark.parametrize('x', [pytest.param(1, marks=pytest.mark.macos), 2])\n"
        "def test_a(x): pass\n"
    ),
    "tests/server/test_other_mark.py": "import pytest\npytestmark = pytest.mark.slow\n",
}


def test_a_file_whose_every_test_the_jobs_deselect_runs_nowhere(tmp_path):
    root = _repository(tmp_path, RUN)
    for file, text in {**MARKED, **PARTLY}.items():
        _file(root, file, text)
    assert unrun_tests.problems(root) == _unrun(list(MARKED))

    _policy(root, dict.fromkeys(MARKED, HOW))
    assert unrun_tests.problems(root) == []


def test_a_listed_file_that_gains_a_test_the_jobs_run_is_stale(tmp_path):
    (file, text), *_ = MARKED.items()
    root = _repository(tmp_path, RUN, {file: HOW})
    _file(root, file, text)
    assert unrun_tests.problems(root) == []

    _file(root, file, text.replace("pytestmark = ", "unused = ") + "def test_new(): pass\n")
    assert unrun_tests.problems(root) == [
        f"manual_tests entry {file} lists files a job runs; narrow or remove it: {file}"
    ]

    # Listed as deselected, but no job deselects the marker any more.
    _file(root, file, text)
    workflow = root / ".github/workflows/pr.yml"
    workflow.write_text(WORKFLOW.replace('-m "not macos"', '-m "not slowest"'), encoding="utf-8")
    assert len(unrun_tests.problems(root)) == 1

    # A marker one job deselects on its command line, while another job runs the file.
    workflow.write_text(
        WORKFLOW.replace("""'-m "not macos"'""", "''")
        .replace("pytest -q tests/server", "pytest -q -m 'not macos' tests/server")
        .replace("pytest tests/install", "pytest tests/install tests/server"),
        encoding="utf-8",
    )
    assert len(unrun_tests.problems(root)) == 1
    workflow.write_text(
        WORKFLOW.replace("""'-m "not macos"'""", "''")
        .replace("pytest -q tests/server", "pytest -q -m 'not macos' tests/server"),
        encoding="utf-8",
    )
    assert unrun_tests.problems(root) == []


def test_the_listed_macos_files_are_wholly_marked():
    policy = json.loads((ROOT / ".github/ci/policy.json").read_text(encoding="utf-8"))
    files = [entry for entry in policy["manual_tests"] if entry.endswith(".py")]
    assert len(files) == 6
    for file in files:
        assert "macos" in unrun_tests.file_marks(ROOT / file), file
    assert "macos" not in unrun_tests.file_marks(ROOT / "tests/system/test_release_feed.py")


def test_a_file_run_by_hand_is_listed_with_its_reason_and_command(tmp_path):
    manual = ["tests/mac/test_app.py", "tests/mac/ui/app.test.cjs"]
    root = _repository(tmp_path, [*RUN, *manual], {"tests/mac": HOW})
    assert unrun_tests.problems(root) == []

    for reason in (" ", "later", "needs a Mac, run pytest there", "see `the docs`", None):
        _policy(root, {"tests/mac": reason})
        (issue,) = unrun_tests.problems(root)
        assert issue.startswith("manual_tests entry tests/mac needs a reason that gives"), reason

    # A prefix of a name is not its directory.
    _policy(root, {"tests/ma": HOW})
    assert unrun_tests.problems(root) == [
        "manual_tests entry tests/ma matches no test file; remove it",
        "no CI job runs tests/mac/test_app.py",
        "no CI job runs tests/mac/ui/app.test.cjs",
    ]

    _policy(root, ["tests/mac"])
    assert len(unrun_tests.problems(root)) == 1


def test_a_listed_path_that_a_job_runs_is_stale(tmp_path):
    root = _repository(
        tmp_path, [*RUN, "tests/server/mac/test_app.py"],
        {"tests/server": HOW, "tests/gone": HOW},
    )
    assert unrun_tests.problems(root) == [
        "manual_tests entry tests/gone matches no test file; remove it",
        (
            "manual_tests entry tests/server lists files a job runs; narrow or remove it: "
            "tests/server/deep/down/b_test.py, tests/server/mac/test_app.py, "
            "tests/server/test_a.py"
        ),
    ]


@pytest.mark.parametrize(
    ("file", "problem"),
    [
        ("client/app/test_x.py", "is named like a test but is outside tests/"),
        ("client/app/x.test.cjs", "is named like a test but is outside tests/"),
        ("scripts/x.spec.ts", "is named like a test but is outside tests/"),
        ("tests/server/x.spec.js", "is not named as the Node steps collect"),
        ("client/app/x.spec.mts", "is named like a test but is outside tests/"),
        ("tests/server/x.spec.jsx", "is not named as the Node steps collect"),
        ("tests/server/x.test.ts", "is not named as the Node steps collect"),
    ],
)
def test_a_file_named_like_a_test_that_no_job_collects_fails(tmp_path, file, problem):
    ignored = ["client/app/node_modules/dep/x.test.js", ".venv/lib/test_x.py", "client/test.py"]
    root = _repository(tmp_path, [*RUN, *ignored, file])
    (issue,) = unrun_tests.problems(root)
    assert issue.startswith(f"{file} {problem}")


def test_the_local_full_check_runs_the_linux_job_paths():
    """scripts/ci/check.py --full runs what the Linux unit jobs, the 3 · Linux ST jobs and the
    worker jobs run."""
    workflow = (ROOT / ".github/workflows/pr.yml").read_text(encoding="utf-8")
    jobs = {
        part.split(":", 1)[0].strip(): part
        for part in re.split(r"\n  (?=[a-z][a-z0-9-]*:\n)", workflow.split("\njobs:\n", 1)[1])
    }

    def of(*names: str) -> list[unrun_tests.Run]:
        found = [run for name in names for run in unrun_tests.runs(jobs[name])]
        return [run for run in found if run.kind == unrun_tests.PYTHON]

    units = [name for name in jobs if name.startswith("linux-ut")]
    assert len(units) == len(of(*units)) == 5
    # The Linux jobs are compared with the Linux commands wherever this test runs:
    # check.commands follows the platform, and 3 · Windows UT runs this file too.
    unit, system = (
        unrun_tests.Run(unrun_tests.PYTHON, [arg for arg in args if arg.startswith("tests/")])
        for args in check.commands(True, "linux")[3:5]
    )
    files = [
        path.relative_to(ROOT).as_posix()
        for pattern in unrun_tests.PATTERNS[unrun_tests.PYTHON]
        for path in (ROOT / "tests").rglob(pattern)
    ]
    workers = sorted(name for name in jobs if name.startswith("linux-st-workers"))
    assert len(workers) >= 2, workers
    for local, runs in ((unit, of(*units)), (system, of("linux-st", "linux-st-identity", "linux-st-chats", "linux-st-messages-joining", *workers))):
        here = {file for file in files if local.covers(file)}
        assert here == {file for file in files if any(run.covers(file) for run in runs)}
        assert here


def _job(script: str, env: str = "", top: str = """'-m "not macos"'""") -> str:
    """A workflow with one job, ``only``, whose single step runs ``script``."""
    lines = "".join(f"          {line}\n" for line in script.splitlines())
    return (
        f"on: push\nenv:\n  PYTEST_ADDOPTS: {top}\n\njobs:\n  only:\n{env}"
        f"    steps:\n      - name: Tests\n        run: |\n{lines}"
    )


def _problems(tmp_path: Path, files: list[str], workflow: str) -> list[str]:
    root = tmp_path / f"r{len(list(tmp_path.iterdir()))}"
    root.mkdir()
    return unrun_tests.problems(_repository(root, files, workflow=workflow))


def test_a_pytest_path_in_a_comment_or_an_inert_command_does_not_count(tmp_path):
    unrun = [
        "tests/quoted/test_a.py",
        "tests/echoed/test_b.py",
        "tests/remarked/test_c.py",
        "tests/installed/test_d.py",
    ]
    workflow = _job(
        'echo "pytest tests/quoted"\n'
        "echo pytest tests/echoed\n"
        "pytest tests/server  # tests/remarked is next\n"
        "pip install pytest tests/installed\n"
        "{ pytest tests/plain; } 2>&1 | tee log\n"
        "if ! FOO=1 uv run --no-sync python3 -m pytest tests/install; then exit 1; fi\n"
    )
    files = ["tests/server/test_a.py", "tests/plain/test_p.py", "tests/install/test_w.py"]
    assert _problems(tmp_path, [*files, *unrun], workflow) == _unrun(unrun)

    # A command the check cannot read as a pytest run is an error, not a silent guess.
    # Nothing else in that job counts until it is rewritten.
    unreadable = _job("pytest tests/server") + "      - run: retry 3 pytest tests/plain\n"
    issue, *rest = _problems(tmp_path, files[:1], unreadable)
    assert issue.startswith("pr.yml job only: cannot tell whether `retry 3 pytest")
    assert rest == _unrun(files[:1])


def test_only_the_node_command_and_the_files_it_is_fed_count(tmp_path):
    workflow = _job(
        "rm -rf tests/stale\n"
        "node scripts/build.js tests/built\n"
        "cp tests/copied/x.test.cjs out/\n"
        "paths=(\n  tests/web\n  tests/dash\n)\n"
        'mapfile -t files < <(\n  find "${paths[@]}" tests/found -type f \\( -name \'*.test.cjs\' \\) | sort\n'
        "  printf '%s\\n' \\\n    tests/one/only.test.mjs\n)\n"
        "other=( tests/unused )\n"
        'node --test --test-reporter=spec --test-reporter-destination tests/report "${files[@]}" '
        "tests/direct 2>&1 | tee tests/teed/x.test.cjs\n"
    )
    run = [
        "tests/web/a.test.cjs", "tests/dash/b.test.cjs", "tests/found/c.test.cjs",
        "tests/one/only.test.mjs", "tests/direct/d.test.js",
    ]
    unrun = [
        "tests/stale/a.test.cjs", "tests/built/b.test.cjs", "tests/copied/x.test.cjs",
        "tests/unused/c.test.cjs", "tests/report/d.test.cjs", "tests/teed/x.test.cjs",
    ]
    assert _problems(tmp_path, [*run, *unrun], workflow) == _unrun(unrun)


def test_every_not_term_deselects_and_any_other_marker_expression_is_an_error(tmp_path):
    files = {
        "tests/server/test_a.py": "def test_a(): pass\n",
        "tests/server/test_slow.py": "import pytest\npytestmark = pytest.mark.slow\ndef test_a(): pass\n",
        "tests/server/test_mac.py": "import pytest\npytestmark = pytest.mark.macos\ndef test_a(): pass\n",
    }

    def problems(script: str, top: str = "''") -> list[str]:
        root = tmp_path / f"r{len(list(tmp_path.iterdir()))}"
        root.mkdir()
        _repository(root, [], workflow=_job(script, top=top))
        for file, text in files.items():
            _file(root, file, text)
        return unrun_tests.problems(root)

    assert problems("pytest tests/server") == []
    assert problems("pytest -m 'not macos and not slow' tests/server") == _unrun(
        ["tests/server/test_mac.py", "tests/server/test_slow.py"]
    )
    assert problems("pytest tests/server", top="""'-m "not slow and not macos"'""") == _unrun(
        ["tests/server/test_mac.py", "tests/server/test_slow.py"]
    )
    # The command line comes after PYTEST_ADDOPTS, and the last -m is the one pytest uses.
    assert problems("pytest -m 'not slow' tests/server", top="""'-m "not macos"'""") == _unrun(
        ["tests/server/test_slow.py"]
    )
    for expression in ("macos", "not macos or slow", "not (macos)", "not macos and slow"):
        issues = problems(f"pytest -m '{expression}' tests/server")
        assert issues[0].startswith(f"pr.yml job only: cannot tell what -m '{expression}'"), issues
        # The command counts for nothing until someone can read it.
        assert issues[1:] == _unrun(list(files))
        issues = problems("pytest tests/server", top=f"'-m \"{expression}\"'")
        assert issues[0].startswith(f"pr.yml job only: cannot tell what -m '{expression}'")


def test_pytest_arguments_are_read_as_pytest_reads_them(tmp_path):
    unrun = [
        "tests/cc/test_a.py", "tests/bt/test_b.py", "tests/de/test_c.py", "tests/rd/test_d.py",
        "tests/cfg/test_e.py", "tests/unk/test_f.py", "tests/attached/test_g.py",
        "tests/node/test_h.py", "tests/ig/test_i.py", "tests/cov/test_j.py",
    ]
    workflow = _job(
        "pytest ./tests/dot -q -x tests/after-flags --confcutdir tests/cc --basetemp tests/bt \\\n"
        "  --deselect tests/de/test_c.py::test_one --rootdir tests/rd -k tests/cfg \\\n"
        "  --frobnicate tests/unk -ptests/attached --junitxml=tests/attached/x.xml \\\n"
        "  tests/node/test_h.py::test_one --ignore tests/ig --cov tests/cov -rfEs tests/last\n"
    )
    run = [
        "tests/dot/test_a.py", "tests/after-flags/test_b.py", "tests/last/test_c.py",
    ]
    assert _problems(tmp_path, [*run, *unrun], workflow) == _unrun(unrun)

    # A command that only lists tests runs none.
    for option in ("--collect-only", "--co"):
        workflow = _job(f"pytest tests/dot {option}")
        assert _problems(tmp_path, run[:1], workflow) == _unrun(run[:1])

    # An ignored path the check cannot read is an error.
    issue, *rest = _problems(
        tmp_path, run[:1], _job('pytest tests/dot --ignore "$PWD/tests/dot/x"')
    )
    assert issue.startswith("pr.yml job only: cannot tell what --ignore $PWD/tests/dot/x")
    assert rest == _unrun(run[:1])


def test_the_nearest_pytest_addopts_wins_and_an_unreadable_one_is_an_error(tmp_path):
    mac = "tests/server/test_mac.py"
    text = "import pytest\npytestmark = pytest.mark.macos\ndef test_a(): pass\n"

    def problems(workflow: str) -> list[str]:
        root = tmp_path / f"r{len(list(tmp_path.iterdir()))}"
        root.mkdir()
        _repository(root, [], workflow=workflow)
        _file(root, mac, text)
        return unrun_tests.problems(root)

    plain = _job("pytest tests/server")
    assert problems(plain) == _unrun([mac])
    # The job's value replaces the workflow's, and the step's replaces the job's.
    job = "    env:\n      PYTEST_ADDOPTS: '-q'\n"
    assert problems(_job("pytest tests/server", env=job)) == []
    after = plain + "    env:\n      PYTEST_ADDOPTS: \"-q\"  # after the steps\n"
    assert problems(after) == []
    step = plain + "        env:\n          PYTEST_ADDOPTS: -q\n"
    assert problems(step) == []
    again = _job("pytest tests/server", env=job) + (
        "        env:\n          PYTEST_ADDOPTS: '-m \"not macos\"'\n"
    )
    assert problems(again) == _unrun([mac])
    assert problems(_job("PYTEST_ADDOPTS= pytest tests/server")) == []
    assert problems(_job("PYTEST_ADDOPTS='-m \"not macos\"' pytest tests/server", top="''")) == _unrun(
        [mac]
    )

    for value in (
        ">-\n    -m\n    \"not macos\"", "|\n    -q", "\n    -q", "-q\n    -x", "${{ vars.ADDOPTS }}",
        "'-m \"not macos\"\n    -q'", "'-m \"not macos'",
    ):
        issues = problems(_job("pytest tests/server", top=value))
        assert issues[0].startswith("pr.yml: cannot read PYTEST_ADDOPTS"), (value, issues)
    flow = plain.replace("env:\n  PYTEST_ADDOPTS: ", "env: {PYTEST_ADDOPTS: '-q'}\nx:\n  y: ", 1)
    assert problems(flow)[0].startswith("pr.yml: cannot read PYTEST_ADDOPTS")
    for script in (
        "export PYTEST_ADDOPTS=-q\npytest tests/server",
        'echo "PYTEST_ADDOPTS=-q" >> "$GITHUB_ENV"\npytest tests/server',
    ):
        issues = problems(_job(script))
        assert issues[0].startswith("pr.yml job only: a script sets PYTEST_ADDOPTS"), issues


def test_the_local_full_check_on_windows_runs_what_the_windows_unit_job_runs():
    """On Windows, check --full leaves out the modules that cannot be imported there."""
    workflow = (ROOT / ".github/workflows/pr.yml").read_text(encoding="utf-8")
    text = workflow.split("\n  windows-unit:\n", 1)[1].split("\n  windows-st:\n", 1)[0]
    (run,) = [run for run in unrun_tests.runs(text) if run.kind == unrun_tests.PYTHON]
    assert run.paths == ["tests/scripts/ci", *check.WINDOWS_OPS]

    linux = check.commands(True, "linux")
    windows = check.commands(True, "win32")
    assert linux == check.commands(True, "darwin")
    assert linux[:3] == windows[:3]
    assert [arg for arg in windows[3] if arg.startswith("tests/")] == [
        "tests/server", "tests/client/shared", "tests/scripts/ci", *check.WINDOWS_OPS,
    ]


def test_the_local_full_check_leaves_out_the_listed_exclusions_on_windows_only():
    """Each suite of check --full does, as each Windows job does (#876)."""
    workflow = (ROOT / ".github/workflows/pr.yml").read_text(encoding="utf-8")
    jobs = [run for run in unrun_tests.runs(workflow) if run.excluding]
    policy = json.loads((ROOT / ".github/ci/policy.json").read_text(encoding="utf-8"))
    files = {node.split("::", 1)[0] for node in policy["windows_exclusions"]["pytest"]}
    # The list also names files that no Windows job runs, for the coverage check.
    excluded = {file for file in files if any(run.covers(file) for run in jobs)}
    assert excluded

    def suites(platform: str) -> list[unrun_tests.Run]:
        return [unrun_tests.Run(unrun_tests.PYTHON, [
            arg for arg in args if arg.startswith("tests/")
        ], excluding="scripts.ci.windows_pytest" in args)
            for args in check.commands(True, platform)[3:]]

    windows = suites("win32")
    assert all(run.excluding for run in windows)
    assert excluded == {file for file in files if any(run.covers(file) for run in windows)}
    assert not any(run.excluding for run in (*suites("linux"), *suites("darwin")))


def test_a_suite_of_the_local_check_does_not_collect_a_listed_exclusion_on_windows():
    policy = json.loads((ROOT / ".github/ci/policy.json").read_text(encoding="utf-8"))
    listed = {
        node for node in policy["windows_exclusions"]["pytest"]
        if node.startswith("tests/contract/")
    }
    (args,) = [args for args in check.commands(True, "win32") if "tests/contract" in args]
    result = subprocess.run(
        [sys.executable, "-m", *args, "--collect-only", "-p", "no:cacheprovider"],
        cwd=ROOT, capture_output=True, text=True, encoding="utf-8", check=False,
    )
    assert result.returncode == 0, result.stdout[-2000:] + result.stderr[-2000:]
    collected = {line for line in result.stdout.splitlines() if "::" in line}
    assert listed and not listed & collected
    # Other tests of the same files are still there.
    assert {node.split("::")[0] for node in listed} <= {node.split("::")[0] for node in collected}


def test_the_answer_does_not_depend_on_line_endings_or_the_platform(tmp_path, monkeypatch):
    """A Windows checkout may give the workflows CRLF line endings."""
    unrun = ["tests/commented/test_e.py", "tests/echoed-only/x.test.cjs", "tests/new/test_n.py"]
    expected = _unrun(unrun)
    for number, ending in enumerate(("\n", "\r\n")):
        root = tmp_path / str(number)
        root.mkdir()
        _repository(root, [*RUN, *unrun])
        workflow = root / ".github/workflows/pr.yml"
        workflow.write_bytes(WORKFLOW.replace("\n", ending).encode())
        assert ending.encode() in workflow.read_bytes()
        assert unrun_tests.problems(root) == expected, repr(ending)
        with monkeypatch.context() as patch:
            patch.setattr(unrun_tests.sys, "platform", "win32")
            patch.setattr(check.sys, "platform", "win32")
            assert unrun_tests.problems(root) == expected
    crlf = (ROOT / ".github/workflows/pr.yml").read_text(encoding="utf-8").replace("\n", "\r\n")
    plain = (ROOT / ".github/workflows/pr.yml").read_text(encoding="utf-8")
    read = [
        [(run.kind, run.paths, run.ignored, run.deselected, run.suites) for run in runs]
        for runs, errors in (unrun_tests.scan(plain), unrun_tests.scan(crlf))
        if not errors
    ]
    assert len(read) == 2 and read[0] == read[1] and len(read[0]) > 10


def test_a_here_document_or_an_expression_beside_a_test_command_is_an_error(tmp_path):
    files = ["tests/server/test_a.py", "tests/web/a.test.cjs"]
    for script, problem in (
        ("python - <<'PY'\nprint('pytest tests/server')\nPY\n", "a here-document in a step"),
        ("cat <<-EOF > notes\nEOF\npytest tests/server\n", "a here-document in a step"),
        ("pytest tests/server ${{ matrix.more }}\n", "cannot tell what `pytest tests/server ${{"),
        ("node --test tests/web ${{ inputs.only }}\n", "cannot tell what `node --test tests/web"),
    ):
        issue, *rest = _problems(tmp_path, files, _job(script))
        assert issue.startswith(f"pr.yml job only: {problem}"), issue
        assert rest == _unrun(files)
    # Neither is an error where no test runner is named, and a here-string is neither.
    quiet = _job("cat <<EOF > notes\n${{ github.sha }}\nEOF\n") + (
        "      - run: pytest tests/server <<< ignored\n      - run: node --test tests/web\n"
    )
    assert _problems(tmp_path, files, quiet) == []


@pytest.mark.parametrize("option", sorted(unrun_tests.DRY))
def test_a_pytest_command_that_runs_no_test_does_not_count(tmp_path, option):
    files = ["tests/server/test_a.py"]
    assert _problems(tmp_path, files, _job(f"pytest tests/server {option}")) == _unrun(files)
    assert _problems(tmp_path, files, _job(f"pytest {option} -q tests/server")) == _unrun(files)


def test_a_wildcard_stays_within_one_path_segment(tmp_path):
    run = [
        "tests/brand/x.test.cjs", "tests/a/unit/test_x.py", "tests/a/unit/deep/test_y.py",
        "tests/members/test_member_a.py",
    ]
    unrun = [
        "tests/brand/deep/in/y.test.cjs",  # the shell's * does not cross a /
        "tests/a/b/unit/test_z.py",
        "tests/members/deep/test_member_b.py",
        "tests/brand/x.test.mjs",
    ]
    workflow = _job(
        "node --test tests/brand/*.test.cjs\npytest tests/*/unit tests/members/test_member_*.py\n"
    )
    assert _problems(tmp_path, [*run, *unrun], workflow) == _unrun(unrun)


def test_a_workflow_value_written_below_the_jobs_applies_to_every_job(tmp_path):
    workflow = (
        "on: push\n\njobs:\n"
        "  first:\n    steps:\n      - run: pytest tests/server\n"
        "  second:\n    steps:\n      - run: pytest tests/client\n"
        "env:\n  PYTEST_ADDOPTS: '-m \"not macos\"'\n"
    )
    root = _repository(tmp_path, [], workflow=workflow)
    marked = "import pytest\npytestmark = pytest.mark.macos\ndef test_a(): pass\n"
    files = ["tests/client/test_mac.py", "tests/server/test_mac.py"]
    for file in files:
        _file(root, file, marked)
    assert unrun_tests.problems(root) == _unrun(files)


def test_only_a_run_key_of_the_step_itself_is_a_script(tmp_path):
    files = ["tests/action/test_a.py", "tests/input/test_b.py", "tests/nested/test_c.py"]
    workflow = _job("pytest tests/server") + (
        "      - uses: some/action@v1\n        with:\n          run: pytest tests/action\n"
        "      - uses: some/other@v1\n        run: pytest tests/input\n"
        "      - name: Not a script\n        env:\n          run: pytest tests/nested\n"
    )
    assert _problems(tmp_path, ["tests/server/test_a.py", *files], workflow) == _unrun(files)


def test_a_command_is_read_across_continued_lines_and_without_its_redirections(tmp_path):
    assert unrun_tests._shell("pytest \\\n  tests/a # not tests/b\necho 'x # y'; ls") == [
        "pytest   tests/a ", "echo 'x # y'", " ls",
    ]
    unrun = [
        "tests/cc/test_a.py",  # the value of an option on the line before
        "tests/out/test_b.py", "tests/err/test_c.py", "tests/in/test_d.py",
        "tests/log/a.test.cjs",
    ]
    workflow = _job(
        "pytest tests/server --confcutdir \\\n  tests/cc \\\n  tests/plain > tests/out 2> tests/err"
        " <tests/in >>tests/out\n"
        "node --test \\\n  tests/web 2> tests/log\n"
    )
    run = ["tests/server/test_a.py", "tests/plain/test_p.py", "tests/web/a.test.cjs"]
    assert _problems(tmp_path, [*run, *unrun], workflow) == _unrun(unrun)


def test_a_variable_is_read_only_from_the_commands_that_list_files(tmp_path):
    unrun = [
        "tests/grepped/a.test.cjs", "tests/sorted/b.test.cjs", "tests/pruned/c.test.cjs",
        "tests/named/d.test.cjs", "tests/format/e.test.cjs",
    ]
    workflow = _job(
        "mapfile -t files < <(\n"
        "  find tests/web -path tests/pruned -prune -o -name tests/named -print\n"
        "  grep -rl describe tests/grepped\n"
        "  sort tests/sorted\n"
        "  printf tests/format tests/dash\n"
        "  ls -1 tests/listed\n"
        ")\n"
        'node --test "${files[@]}"\n'
    )
    run = ["tests/web/a.test.cjs", "tests/dash/b.test.cjs", "tests/listed/c.test.cjs"]
    assert _problems(tmp_path, [*run, *unrun], workflow) == _unrun(unrun)


def test_a_trailing_slash_names_the_same_directory(tmp_path):
    files = ["tests/server/test_a.py", "tests/web/a.test.cjs"]
    workflow = _job("pytest ./tests/server/\nnode --test tests/web/\n")
    assert _problems(tmp_path, files, workflow) == []
    # An ignored directory is ignored with the slash too, as pytest ignores it.
    unrun = ["tests/server/old/test_b.py", "tests/server/older/test_c.py"]
    workflow = _job("pytest tests/server --ignore=tests/server/old/ --ignore ./tests/server/older/\n")
    assert _problems(tmp_path, [*files[:1], *unrun], workflow) == _unrun(unrun)
    for value in (".", "./", "/abs/tests/server"):
        issue, *_ = _problems(tmp_path, files[:1], _job(f"pytest tests/server --ignore={value}"))
        assert issue.startswith("pr.yml job only: cannot tell what --ignore"), value


# Run once by a child interpreter: what real pytest collects for each list of arguments.
PYTEST_DRIVER = """
import json, sys, pytest

class Seen:
    def __init__(self):
        self.files = set()
    def pytest_itemcollected(self, item):
        self.files.add(item.nodeid.split("::")[0])

collected = {}
for key, arguments in json.loads(sys.argv[1]).items():
    seen = Seen()
    pytest.main(
        ["--collect-only", "-q", "-p", "no:cacheprovider", "-c", "empty.ini", "--rootdir", ".",
         *arguments],
        plugins=[seen],
    )
    collected[key] = sorted(seen.files)
print("COLLECTED" + json.dumps(collected))
"""


def _real_pytest(tree: Path, files: list[str], cases: dict[str, list[str]]) -> dict[str, set[str]]:
    """The files real pytest collects in ``tree`` for each case, from one child process."""
    for file in files:
        _file(tree, file, "def test_x(): pass\n")
    _file(tree, "empty.ini", "[pytest]\n")
    env = {key: value for key, value in os.environ.items() if not key.startswith("PYTEST")}
    env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    result = subprocess.run(
        [sys.executable, "-c", PYTEST_DRIVER, json.dumps(cases)],
        cwd=tree, env=env, capture_output=True, text=True, check=False,
    )
    (line,) = [line for line in result.stdout.splitlines() if line.startswith("COLLECTED")] or [
        "COLLECTED" + json.dumps({"": [result.stdout + result.stderr]})
    ]
    collected = {key: set(found) for key, found in json.loads(line[len("COLLECTED"):]).items()}
    assert set(collected) == set(cases), collected
    return collected


GLOB_TREE = [
    "test_slow_root.py",
    "tests/server/test_a.py",
    "tests/server/test_slow_b.py",
    "tests/server/deep/test_c.py",
    "tests/server/whole_dir/test_d.py",
    "tests/client/test_e.py",
]
GLOBS = [
    "test_slow_*.py", "*test_slow_*.py", "tests/server/*.py", "*/whole_dir", "./tests/*/deep",
    "tests/client", "*.py", "tests/server/test_?.py", "*/tests/server/test_a.py", "tests/client/",
]


@pytest.fixture(scope="module")
def globs_in_real_pytest(tmp_path_factory):
    cases = {pattern: [f"--ignore-glob={pattern}", "."] for pattern in GLOBS}
    return _real_pytest(tmp_path_factory.mktemp("globs"), GLOB_TREE, cases)


@pytest.mark.parametrize("pattern", GLOBS)
def test_an_ignored_glob_leaves_out_what_pytest_leaves_out(globs_in_real_pytest, pattern):
    """pytest makes the glob absolute and tries it on each path it enters; so does the check."""
    kept = {file for file in GLOB_TREE if not unrun_tests._ignored(file, True, pattern)}
    assert globs_in_real_pytest[pattern] == kept
    assert kept != set(GLOB_TREE) or pattern == "*/tests/server/test_a.py"


def test_an_ignored_glob_from_the_file_system_root_is_an_error(tmp_path):
    workflow = _job("pytest tests/server --ignore-glob='/home/runner/*/test_a.py'")
    issue, *_ = _problems(tmp_path, ["tests/server/test_a.py"], workflow)
    assert issue.startswith("pr.yml job only: cannot tell what --ignore-glob /home/runner")


def test_markers_on_a_class_body_and_through_the_mark_name_are_read(tmp_path):
    files = {
        "tests/server/test_class_mark.py": (
            "import pytest\nclass TestA:\n    pytestmark = [pytest.mark.macos]\n"
            "    def test_a(self): pass\n"
            "@pytest.mark.macos\ndef test_b(): pass\n"
        ),
        "tests/server/test_mark_name.py": (
            "from pytest import mark\npytestmark = mark.macos\ndef test_a(): pass\n"
        ),
        "tests/server/test_mark_decorator.py": (
            "from pytest import mark\n@mark.macos\ndef test_a(): pass\n"
            "@mark.skipif(True, reason='x')\n@mark.macos()\nclass TestB:\n    def test_b(self): pass\n"
        ),
    }
    run = {
        "tests/server/test_one_class_marked.py": (
            "import pytest\nclass TestA:\n    pytestmark = pytest.mark.macos\n"
            "    def test_a(self): pass\nclass TestB:\n    def test_b(self): pass\n"
        ),
        "tests/server/test_other_name.py": (
            "import marks\n@marks.macos\ndef test_a(): pass\n"
        ),
    }
    root = _repository(tmp_path, [])
    for file, text in {**files, **run}.items():
        _file(root, file, text)
    assert unrun_tests.problems(root) == _unrun(list(files))


def test_yaml_comments_and_a_quoted_on_key_do_not_change_the_answer(tmp_path):
    files = ["tests/server/test_a.py", "tests/install/test_w.py"]
    workflow = (
        '"on":  # every push\n  push:\n\njobs:\n'
        "  first:  # the unit job\n    steps:  # one step\n      - run: pytest tests/server\n"
        "  off:  # disabled\n    if: false  # until the runner is back\n    steps:\n      - run: pytest tests/install\n"
        "  also-off:\n    steps:\n      - if: ${{ false }}  # same\n        run: pytest tests/install\n"
    )
    assert _problems(tmp_path, files, workflow) == _unrun(files[1:])
    assert _problems(tmp_path, files, workflow.replace('"on":', "'on':")) == _unrun(files[1:])
    assert _problems(tmp_path, files, workflow.replace("  push:", "  workflow_dispatch:")) == _unrun(
        files
    )


def test_an_array_with_a_parenthesis_inside_does_not_hide_the_next_command(tmp_path):
    files = ["tests/server/test_a.py", "tests/web/a.test.cjs", "tests/dash/b.test.cjs"]
    workflow = _job(
        'names=( "$(basename "$PWD")" "a ) b" \')\' )\n'
        "pytest tests/server\n"
        'paths=( tests/web "$(echo tests/dash)" )\n'
        'node --test "${paths[@]}"\n'
    )
    assert _problems(tmp_path, files, workflow) == _unrun(files[2:])


def test_the_node_step_reads_a_list_that_a_checked_command_filled(tmp_path):
    """3 · Linux UT fills the list with a command whose failure stops the step."""
    run = ["tests/web/a.test.cjs", "tests/dash/b.test.cjs"]
    unrun = ["tests/other/c.test.cjs"]
    workflow = _job(
        "paths=( tests/web tests/dash )\n"
        'found=$(find "${paths[@]}" -type f -name \'*.test.cjs\' | sort)\n'
        "other=$(find tests/other -type f)\n"
        'test -n "$found" || exit 1\n'
        'mapfile -t files <<< "$found"\n'
        'node --test "${files[@]}"\n'
    )
    assert _problems(tmp_path, [*run, *unrun], workflow) == _unrun(unrun)

    real = (ROOT / ".github/workflows/pr.yml").read_text(encoding="utf-8")
    text = real.split("\n  linux-ut:\n", 1)[1].split("\n  linux-coverage:\n", 1)[0]
    assert "< <(" not in text  # a process substitution hides a failing find
    (node,) = [run for run in unrun_tests.runs(text) if run.kind == unrun_tests.NODE]
    assert node.paths == [
        "tests/client/windows-wsl/desktop", "tests/client/windows/desktop", "tests/dashboards",
        "tests/server",
    ]


ODD_IGNORES = [
    "tests/a/../c", "tests//c", "tests/./c", "././tests/c", "tests/c/.", "tests/a/b/../../c",
    "tests/c//", "{here}/tests/c",
]
ODD_FILES = ["tests/c/test_x.py", "tests/a/b/test_y.py"]


@pytest.fixture(scope="module")
def odd_ignores_in_real_pytest(tmp_path_factory):
    tree = tmp_path_factory.mktemp("odd")
    cases = {
        f"{option}={spelling.format(here=f'../{tree.name}')}": []
        for option in ("--ignore", "--ignore-glob")
        for spelling in ODD_IGNORES
    }
    cases = {key: [key, "tests"] for key in cases}
    return tree.name, _real_pytest(tree, ODD_FILES, cases)


@pytest.mark.parametrize("option", ["--ignore", "--ignore-glob"])
@pytest.mark.parametrize("spelling", ODD_IGNORES)
def test_an_ignored_path_that_pytest_would_normalise_is_an_error(
    tmp_path, odd_ignores_in_real_pytest, option, spelling
):
    """pytest ignores tests/c for each spelling; the check does not normalise, it refuses."""
    name, collected = odd_ignores_in_real_pytest
    value = spelling.format(here=f"../{name}")
    assert collected[f"{option}={value}"] == {"tests/a/b/test_y.py"}

    for form in (f"{option}={value}", f"{option} {value}"):
        workflow = _job(f"pytest {form} tests/a tests/c")
        issue, *rest = _problems(tmp_path, ODD_FILES, workflow)
        assert issue.startswith(f"pr.yml job only: cannot tell what {option} {value} leaves out")
        assert rest == _unrun(ODD_FILES)


def _marked(tmp_path: Path, text: str) -> list[str]:
    root = tmp_path / f"r{len(list(tmp_path.iterdir()))}"
    root.mkdir()
    _repository(root, [])
    _file(root, "tests/server/test_m.py", text)
    return unrun_tests.problems(root)


@pytest.mark.parametrize(
    "text",
    [
        "import pytest\npytestmark: object = pytest.mark.macos\ndef test_a(): pass\n",
        "import pytest\npytestmark: list = [pytest.mark.macos, pytest.mark.slow]\ndef test_a(): pass\n",
        (
            "import pytest\nclass TestA:\n    pytestmark: object = pytest.mark.macos\n"
            "    def test_a(self): pass\n"
        ),
        (
            "import pytest\npytestmark = (pytest.mark.macos, pytest.mark.usefixtures('x'))\n"
            "def test_a(): pass\n"
        ),
    ],
)
def test_an_annotated_pytestmark_is_read(tmp_path, text):
    assert _marked(tmp_path, text) == _unrun(["tests/server/test_m.py"])


@pytest.mark.parametrize(
    "text",
    [
        "import pytest\npytestmark = []\npytestmark += [pytest.mark.macos]\ndef test_a(): pass\n",
        "import pytest\npytestmark, other = pytest.mark.macos, 1\ndef test_a(): pass\n",
        "import pytest\n[pytestmark, *rest] = [pytest.mark.macos]\ndef test_a(): pass\n",
        "import pytest\nMARKS = [pytest.mark.macos]\npytestmark = MARKS\ndef test_a(): pass\n",
        "import pytest\npytestmark = [m for m in (pytest.mark.macos,)]\ndef test_a(): pass\n",
        "import pytest\npytestmark = list((pytest.mark.macos,))\ndef test_a(): pass\n",
        "import pytest\npytestmark = [pytest.mark.slow, MARK]\ndef test_a(): pass\n",
        "import pytest\nif True:\n    pytestmark = pytest.mark.macos\ndef test_a(): pass\n",
        "import pytest\npytestmark = pytest.mark.slow\npytestmark = pytest.mark.macos\ndef test_a(): pass\n",
        "import pytest\npytestmark = pytest.mark.slow\ndel pytestmark\ndef test_a(): pass\n",
        "import pytest\npytestmark: object\ndef test_a(): pass\n",
        "import pytest\nclass TestA:\n    def test_a(self): pass\nTestA.pytestmark = pytest.mark.macos\n",
        (
            "import pytest\nclass TestA:\n    pytestmark = []\n"
            "    pytestmark += [pytest.mark.macos]\n    def test_a(self): pass\n"
        ),
        "import pytest\nfor pytestmark in ([pytest.mark.macos],): pass\ndef test_a(): pass\n",
        "import pytest\nwith open(__file__) as pytestmark: pass\ndef test_a(): pass\n",
        "import pytest\ndef test_a():\n    global pytestmark\n    pytestmark = 1\n",
        "import pytest\nfrom marks import macos as pytestmark\ndef test_a(): pass\n",
        "import pytest\nimport marks as pytestmark\ndef test_a(): pass\n",
        "import pytest\ntry:\n    pass\nexcept Exception as pytestmark:\n    pass\ndef test_a(): pass\n",
        "import pytest\nmatch [pytest.mark.macos]:\n    case pytestmark:\n        pass\ndef test_a(): pass\n",
        "import pytest\nmatch [1]:\n    case [*pytestmark]:\n        pass\ndef test_a(): pass\n",
        "import pytest\nmatch {}:\n    case {**pytestmark}:\n        pass\ndef test_a(): pass\n",
    ],
)
def test_any_other_binding_of_pytestmark_is_an_error_naming_the_file(tmp_path, text):
    issue, *rest = _marked(tmp_path, text)
    assert issue.startswith("tests/server/test_m.py: cannot tell which markers its tests carry"), issue
    assert rest == []


def test_a_list_read_straight_from_a_command_is_read(tmp_path):
    run = ["tests/web/a.test.cjs", "tests/dash/b.test.cjs"]
    workflow = _job(
        "mapfile -t files <<< \"$(find tests/web tests/dash -type f \\( -name '*.test.cjs' \\) | sort)\"\n"
        'node --test "${files[@]}"\n'
    )
    assert _problems(tmp_path, [*run, "tests/other/c.test.cjs"], workflow) == _unrun(
        ["tests/other/c.test.cjs"]
    )
    bare = workflow.replace('<<< "$(', "<<< $(").replace('sort)"', "sort)")
    assert bare != workflow
    assert _problems(tmp_path, run, bare) == []


def test_a_comment_after_any_yaml_key_is_not_part_of_it(tmp_path):
    marked = "import pytest\npytestmark = pytest.mark.macos\ndef test_a(): pass\n"
    workflow = (
        "on: push  # every push\n"
        "env:  # for every job\n"
        "  PYTEST_ADDOPTS: '-m \"not macos\" --ignore=tests/server/old'  # the Mac lane is manual\n"
        "\njobs:  # two of them\n"
        "  first:  # unit\n    name: 'First # not a comment'  # a comment\n"
        "    steps:  # one\n"
        "      - name: Tests  # the tests\n"
        "        run: |  # a block\n"
        "          pytest tests/server  # not tests/remarked\n"
        "          echo 'tests # x'; pytest tests/plain\n"
        "      - run:  # a plain value on the next lines\n"
        "          pytest tests/install\n"
        "      - run: pytest tests/inline  # not tests/after\n"
    )
    root = _repository(tmp_path, [], workflow=workflow)
    run = ["tests/server/test_a.py", "tests/plain/test_p.py", "tests/install/test_w.py",
           "tests/inline/test_i.py"]
    unrun = ["tests/server/old/test_o.py", "tests/remarked/test_r.py", "tests/after/test_x.py"]
    for file in [*run, *unrun]:
        _file(root, file, "def test_a(): pass\n")
    _file(root, "tests/server/test_mac.py", marked)
    assert unrun_tests.problems(root) == _unrun([*unrun, "tests/server/test_mac.py"])


@pytest.mark.parametrize(
    ("line", "bare"),
    [
        ("  # a whole line", ""),
        ("jobs:  # after blanks", "jobs:"),
        ("jobs:\t# after a tab", "jobs:"),
        ('test "${#files[@]}" -gt 0', 'test "${#files[@]}" -gt 0'),
        ("test ${#files[@]} -gt 0; pytest tests/x", "test ${#files[@]} -gt 0; pytest tests/x"),
        ("pytest tests/x --ignore=tests/x/a#b", "pytest tests/x --ignore=tests/x/a#b"),
        ("echo $# args#here", "echo $# args#here"),
        ("name: 'a # b'  # c", "name: 'a # b'"),
        ('echo "a \\" # b" # c', 'echo "a \\" # b"'),
        ("echo 'a \\' # c", "echo 'a \\'"),
        ('echo \\" # c', 'echo \\"'),
        ("echo \\' # c", "echo \\'"),
        ('echo \\\\" # b', 'echo \\\\" # b'),
        ("echo don't # kept, the quote stays open", "echo don't # kept, the quote stays open"),
    ],
)
def test_a_comment_starts_at_a_hash_after_a_blank_outside_quotes(line, bare):
    assert unrun_tests._bare(line) == bare


def test_a_hash_inside_a_word_is_not_a_comment(tmp_path):
    files = ["tests/x/test_a.py", "tests/y/test_b.py", "tests/x/a#b/test_c.py"]
    workflow = _job(
        "test ${#files[@]} -gt 0; pytest tests/x --ignore=tests/x/a#b\n"
        "echo $#; pytest tests/y\n"
    )
    assert _problems(tmp_path, files, workflow) == _unrun(files[2:])


def test_a_module_marker_is_kept_beside_the_markers_of_each_test(tmp_path):
    text = "import pytest\npytestmark = pytest.mark.slow\n@pytest.mark.macos\ndef test_a(): pass\n"
    _file(tmp_path, "test_both.py", text)
    assert unrun_tests.file_marks(tmp_path / "test_both.py") == {"slow", "macos"}
    _file(tmp_path, "test_plain.py", "import pytest\n@pytest.mark.macos\ndef test_a(): pass\n")
    assert unrun_tests.file_marks(tmp_path / "test_plain.py") == {"macos"}


@pytest.mark.parametrize(
    ("line", "bare"),
    [
        # An escaped blank is part of a word, so the # after it is too, as in the shell.
        ("echo foo \\ # kept", "echo foo \\ # kept"),
        ("echo foo \\\t# kept", "echo foo \\\t# kept"),
        ("echo foo \\\\\\ # kept", "echo foo \\\\\\ # kept"),
        # An escaped backslash is followed by a real blank.
        ("echo foo \\\\ # dropped", "echo foo \\\\"),
        ("echo foo \\\\\\\\ # dropped", "echo foo \\\\\\\\"),
        ("echo foo \\\\\t# dropped", "echo foo \\\\"),
    ],
)
def test_a_hash_after_an_escaped_blank_is_not_a_comment(line, bare):
    assert unrun_tests._bare(line) == bare


def test_an_escaped_blank_before_a_hash_does_not_join_the_next_line(tmp_path):
    # Dropping the "comment" would leave a lone backslash, which continues the line.
    swallowed = _job("echo foo \\ # not a comment\npytest tests/x\n")
    assert _problems(tmp_path, ["tests/x/test_a.py"], swallowed) == []
    joined = _job("pytest tests/a \\ # tests/c\ntests/b\n")
    files = ["tests/a/test_a.py", "tests/b/test_b.py", "tests/c/test_c.py"]
    assert _problems(tmp_path, files, joined) == _unrun(files[1:2])
    ended = _job("pytest tests/a \\\\ # tests/c\ntests/b\n")
    assert _problems(tmp_path, files, ended) == _unrun(files[1:])


ABC = ["tests/a/test_a.py", "tests/b/test_b.py", "tests/ab/test_c.py"]


@pytest.mark.parametrize("value", ["run: {}", "run:\n          {}"])
def test_a_backslash_in_a_plain_yaml_value_does_not_keep_the_comment(tmp_path, value):
    """YAML takes the comment away before the shell sees the line (#807)."""
    step = value.format("pytest tests/a \\\\ # tests/b")
    workflow = f"on: push\njobs:\n  only:\n    steps:\n      - {step}\n"
    assert _problems(tmp_path, ABC, workflow) == _unrun(ABC[1:])
    # With one backslash the shell gets one at the end of its script, which is refused.
    workflow = workflow.replace("\\\\", "\\")
    issues = _problems(tmp_path, ABC, workflow)
    assert issues[0].startswith("pr.yml job only: cannot read the quoting")
    assert issues[1:] == _unrun(ABC)


def test_a_comment_line_ends_a_continued_command(tmp_path):
    workflow = _job("pytest tests/a \\\n  # c\n  tests/b\npytest tests/ab\n")
    assert _problems(tmp_path, ABC, workflow) == _unrun(ABC[1:2])


def test_a_continued_line_is_joined_without_a_blank(tmp_path):
    assert _problems(tmp_path, ABC, _job("pytest tests/a\\\nb\n")) == _unrun(ABC[:2])
    # The blanks of the next line that are not the block's indentation do count.
    assert _problems(tmp_path, ABC, _job("pytest tests/a\\\n  tests/b\n")) == _unrun(ABC[2:])


def test_a_comment_in_a_folded_block_hides_the_rest_of_it(tmp_path):
    folded = _job("pytest tests/a # c\ntests/b\n").replace("run: |", "run: >-")
    more = folded + "      - run: |\n          pytest tests/ab\n"
    assert _problems(tmp_path, ABC, more) == _unrun(ABC[1:2])
    plain = folded.replace(" # c", "")
    assert _problems(tmp_path, ABC, plain) == _unrun(ABC[2:])


def test_an_escaped_quote_does_not_keep_a_comment_that_names_a_suite(tmp_path):
    files = ["tests/scenarios/nightly/test_ns.py"]
    for quote in ("\\\"", "\\'"):
        workflow = _job(f"echo {quote} # TEAMUP_SCENARIOS=nightly\npytest tests/scenarios/nightly\n")
        assert _problems(tmp_path, files, workflow) == _unrun(files)


def test_a_block_ends_at_the_next_key(tmp_path):
    """After it, a backslash is a plain character of a YAML value again."""
    after = "      - run: pytest tests/b \\\\ # tests/ab\n"
    for header in ("run: |", "run: >-", "run: |-", "- run: |"):
        block = f"      {header if header[0] == '-' else '- ' + header}\n          pytest tests/a\n\n"
        workflow = f"on: push\njobs:\n  only:\n    steps:\n{block}{after}"
        assert _problems(tmp_path, ABC, workflow) == _unrun(ABC[2:]), header
    # An empty line is part of the block: here the shell gets " #" and tests/ab as arguments.
    inside = _job("pytest tests/a\n\npytest tests/b \\ # tests/ab\n")
    assert _problems(tmp_path, ABC, inside.replace("          \n", "\n")) == []


def test_a_key_in_the_column_of_the_block_s_key_ends_the_block(tmp_path):
    # Read as a line of the name's block, the script would not be known as folded.
    workflow = (
        "on: push\njobs:\n  only:\n    steps:\n      - name: |\n          Tests\n"
        "        run: >-\n          pytest tests/a # c\n          tests/b\n"
    )
    assert _problems(tmp_path, ABC, workflow) == _unrun(ABC[1:])


# The script's first line is line 10 of the workflow that _job writes.
MISREAD = [
    (">-", "pytest tests/a\n\ntests/b", 11, "an empty or deeper line in a folded block"),
    (">-", "pytest tests/a\n  tests/b", 11, "an empty or deeper line in a folded block"),
    (">", "echo x\n# c\n\npytest tests/a", 12, "an empty or deeper line in a folded block"),
    ("|", "pytest tests/a\\\n#b tests/b", 11, "a `#` that continues the word"),
    ("|", "pytest tests/a\\\n\\\n#b", 12, "a `#` that continues the word"),
    (">-", "pytest tests/a \\\n# b", 11, "a `#` that continues the word"),
    ("|2", "  pytest tests/a\ntests/b", 9,
     "a block with an indentation number"),
    (">2-", "\npytest tests/a", 9, "a block with an indentation number"),
    # The word itself may be split.
    ("|", "pyt\\\nest te\\\nsts/a\\\n#b", 13, "a `#` that continues the word"),
    ("|", "py''test tests/a\\\n#b", 11, "a `#` that continues the word"),
    (">-", "echo x # c\n\necho PYTEST_ADDOPTS=-x >> $GITHUB_ENV", 11,
     "an empty or deeper line in a folded block"),
    ("|", "$RUNNER tests/a\\\n#b", 11, "a `#` that continues the word"),
]


@pytest.mark.parametrize(("block", "script", "line", "problem"), MISREAD)
def test_a_line_break_the_check_would_misread_is_an_error(tmp_path, block, script, line, problem):
    workflow = _job(script).replace("run: |", f"run: {block}")
    for after in ("", "      - run: |\n          echo done\n"):
        issues = _problems(tmp_path, ABC, workflow + after)
        assert issues[0].startswith(f"pr.yml job only: line {line}: {problem}")
        assert issues[1:] == _unrun(ABC)


@pytest.mark.parametrize(("block", "script", "line", "problem"), MISREAD)
def test_the_same_line_break_is_fine_where_no_test_can_run(tmp_path, block, script, line, problem):
    plain = re.sub(r"tests/|te\\\nsts/", "docs/", script)
    plain = plain.replace("PYTEST_ADDOPTS", "OTHER")
    plain = re.sub("pytest|pyt\\\\\nest|py''test", "ls", plain)
    other = _job(plain).replace("run: |", f"run: {block}") + "      - run: pytest tests/a\n"
    assert _problems(tmp_path, ABC, other) == _unrun(ABC[1:])
    # Nor does the form matter in a value that is no script.
    value = _job(script).replace("run: |", f"if: {block}") + "      - run: pytest tests/a\n"
    assert _problems(tmp_path, ABC, value) == _unrun(ABC[1:])


def test_line_breaks_the_check_reads_as_the_shell_does_are_no_error(tmp_path):
    for block, script in (
        ("|", "\npytest tests/a\n\n  # c\n    pytest tests/b"),
        ("|", "pytest tests/a \\\n# c\npytest tests/b"),
        ("|", "pytest tests/a # c \\\n# d\npytest tests/b"),
        ("|", "pytest tests/a # c\\\n# d\npytest tests/b"),
        ("|", "pytest tests/a \\\\\n# d\npytest tests/b"),
        (">-", "\npytest tests/a\ntests/b\n\n"),
    ):
        workflow = _job(script).replace("run: |", f"run: {block}")
        assert _problems(tmp_path, ABC, workflow) == _unrun(ABC[2:]), script


def test_pytestmark_written_with_a_compatibility_character_is_the_same_name(tmp_path):
    """Python reads the full-width p as p, so the file's text lacks the plain word."""
    name = "\uff50ytestmark"
    text = f"import pytest\n{name} = pytest.mark.macos\ndef test_a(): pass\n"
    assert "pytestmark" not in text
    _file(tmp_path, "test_wide.py", text)
    assert unrun_tests.file_marks(tmp_path / "test_wide.py") == {"macos"}
    _file(tmp_path, "test_wide_more.py", text + f"{name} += [pytest.mark.slow]\n")
    with pytest.raises(unrun_tests.Unreadable):
        unrun_tests.file_marks(tmp_path / "test_wide_more.py")
