"""Every test file runs in a CI job or is listed as run by hand (docs/ci/contract.md)."""

from __future__ import annotations

import json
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
    assert len(files) == 5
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
        ("tests/server/x.test.ts", "is not named as the Node steps collect"),
    ],
)
def test_a_file_named_like_a_test_that_no_job_collects_fails(tmp_path, file, problem):
    ignored = ["client/app/node_modules/dep/x.test.js", ".venv/lib/test_x.py", "client/test.py"]
    root = _repository(tmp_path, [*RUN, *ignored, file])
    (issue,) = unrun_tests.problems(root)
    assert issue.startswith(f"{file} {problem}")


def test_the_local_full_check_runs_the_linux_job_paths():
    """scripts/ci/check.py --full names the pytest paths of 3 · Linux UT and 3 · Linux ST."""
    workflow = (ROOT / ".github/workflows/pr.yml").read_text(encoding="utf-8")
    local = [
        [arg for arg in args if arg.startswith("tests/")] for args in check.commands(True)[3:]
    ]
    for job, following, paths in zip(
        ("linux-ut", "linux-st"), ("linux-st", "linux-st-cross"), local, strict=False
    ):
        text = workflow.split(f"\n  {job}:\n", 1)[1].split(f"\n  {following}:\n", 1)[0]
        (run,) = [run for run in unrun_tests.runs(text) if run.kind == unrun_tests.PYTHON]
        assert run.paths == paths, job
    # The unit job is at its time limit, so the newly run tests are in the other one.
    assert local[0] == ["tests/server", "tests/client/shared", "tests/scripts/ci"]
