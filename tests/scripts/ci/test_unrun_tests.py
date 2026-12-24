"""Every test file is in a CI job's path or listed as run by hand (docs/ci/contract.md)."""

from __future__ import annotations

import json
from pathlib import Path

from scripts.ci import check, unrun_tests
from tests import conftest

ROOT = Path(__file__).resolve().parents[3]

WORKFLOW = """\
jobs:
  unit:
    steps:
      - uses: actions/checkout@v4
      - name: Unit tests of tests/named-in-a-title-only
        run: >-
          uv run --no-sync python -m pytest -q tests/server tests/client/test_member_*.py
          --ignore-glob='*test_slow_*.py' --ignore=tests/server/skipped
          --deselect=tests/deselected/test_d.py::test_one
          -p scripts.ci.pytest_outcomes --outcomes-file=results/unit.jsonl
      - name: Listed exclusions
        run: |
          # uv run --no-sync python -m pytest tests/commented
          python -m scripts.ci.windows_pytest run-excluded --out x.jsonl tests/excluded-only
      - name: Node tests
        run: |
          mapfile -t files < <(find tests/web -type f -name '*.test.cjs')
          node --test "${files[@]}" tests/one/only.test.mjs
  whole-tree:
    steps:
      - run: TEAMUP_SCENARIOS=nightly pytest tests/scenarios/nightly -q
      - run: pytest tests/install
"""


def _repository(tmp_path: Path, files: list[str], manual: dict | None = None) -> Path:
    workflows = tmp_path / ".github/workflows"
    workflows.mkdir(parents=True)
    (workflows / "pr.yml").write_text(WORKFLOW, encoding="utf-8")
    policy = {} if manual is None else {"manual_tests": manual}
    (tmp_path / ".github/ci").mkdir()
    (tmp_path / ".github/ci/policy.json").write_text(json.dumps(policy), encoding="utf-8")
    for file in files:
        path = tmp_path / file
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("", encoding="utf-8")
    return tmp_path


RUN = [
    "tests/server/test_a.py",
    "tests/server/deep/down/b_test.py",
    "tests/client/test_member_x.py",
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
        "tests/server/skipped/test_b.py",  # --ignore
        "tests/server/test_slow_c.py",  # --ignore-glob
        "tests/deselected/test_d.py",  # the value of --deselect
        "tests/commented/test_e.py",  # a comment
        "tests/excluded-only/test_f.py",  # the step that only runs listed exclusions
        "tests/client/test_other.py",  # beside the glob, not matched by it
        "tests/web/test_python_in_a_node_path.py",
        "tests/server/node-in-a-pytest-path.test.cjs",
    ]
    root = _repository(tmp_path, [*RUN, *unrun])
    assert unrun_tests.problems(root) == sorted(f"no CI job runs {file}" for file in unrun)


def test_a_suite_collected_only_by_name_needs_a_job_that_names_it(tmp_path):
    root = _repository(tmp_path, RUN)
    workflow = root / ".github/workflows/pr.yml"
    workflow.write_text(
        WORKFLOW.replace("pytest tests/install", "pytest tests/web tests")
        .replace("pytest tests/scenarios/nightly", "pytest tests/scenarios/weekly"),
        encoding="utf-8",
    )
    # ``pytest tests`` names no directory, and tests/conftest.py would skip tests/install.
    assert unrun_tests.problems(root) == [
        "no CI job runs tests/install/test_wheels.py",
        "no CI job runs tests/scenarios/nightly/test_ns01.py",
    ]
    assert {path.relative_to(ROOT / "tests").as_posix() for path in conftest._OWN_JOB} <= {
        name.removeprefix("tests/") for name in unrun_tests.NAMED_ONLY
    }


def test_a_file_run_by_hand_is_listed_with_its_reason(tmp_path):
    manual = ["tests/mac/test_app.py", "tests/mac/ui/app.test.cjs"]
    root = _repository(tmp_path, [*RUN, *manual], {"tests/mac": "needs a Mac"})
    assert unrun_tests.problems(root) == []

    policy = root / ".github/ci/policy.json"
    policy.write_text(json.dumps({"manual_tests": {"tests/mac": " "}}), encoding="utf-8")
    assert unrun_tests.problems(root) == ["manual_tests entry tests/mac needs a reason"]

    # A prefix of a name is not its directory.
    policy.write_text(json.dumps({"manual_tests": {"tests/ma": "x"}}), encoding="utf-8")
    assert unrun_tests.problems(root) == [
        "manual_tests entry tests/ma matches no test file; remove it",
        "no CI job runs tests/mac/test_app.py",
        "no CI job runs tests/mac/ui/app.test.cjs",
    ]

    policy.write_text(json.dumps({"manual_tests": ["tests/mac"]}), encoding="utf-8")
    assert len(unrun_tests.problems(root)) == 1


def test_a_listed_path_that_a_job_runs_is_stale(tmp_path):
    root = _repository(
        tmp_path, [*RUN, "tests/server/mac/test_app.py"],
        {"tests/server": "nothing here runs", "tests/gone": "deleted long ago"},
    )
    assert unrun_tests.problems(root) == [
        "manual_tests entry tests/gone matches no test file; remove it",
        (
            "manual_tests entry tests/server lists files a job runs; narrow or remove it: "
            "tests/server/deep/down/b_test.py, tests/server/mac/test_app.py, "
            "tests/server/test_a.py"
        ),
    ]


def test_the_local_full_check_runs_the_linux_unit_paths():
    """scripts/ci/check.py --full and 3 · Linux UT name the same pytest paths."""
    workflow = (ROOT / ".github/workflows/pr.yml").read_text(encoding="utf-8")
    job = workflow.split("\n  linux-ut:\n", 1)[1].split("\n  linux-st:\n", 1)[0]
    (linux,) = [run for run in unrun_tests.runs(job) if run.kind == unrun_tests.PYTHON]
    local = next(args for args in check.commands(True) if "--cov" in args)
    assert [arg for arg in local if arg.startswith("tests/")] == linux.paths
