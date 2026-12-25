"""A test that every job deselects is listed with its reason (docs/ci/contract.md)."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from scripts.ci import deselected_tests, unrun_tests

ROOT = Path(__file__).resolve().parents[3]
HOW = "needs a Mac; there: `pytest tests/unit`"
MIXED = """\
import pytest

mac = pytest.mark.macos


def test_everywhere():
    raise SystemExit("the check must not run a test")


@mac
def test_marked_through_an_alias():
    pass


@pytest.mark.parametrize("case", ["any", pytest.param("mac", marks=mac)])
def test_cases(case):
    pass
"""
ALIAS = "tests/unit/test_mixed.py::test_marked_through_an_alias"
CASE = "tests/unit/test_mixed.py::test_cases[mac]"
LISTED = {ALIAS: HOW, CASE: HOW}


def _repository(tmp_path: Path, manual: object, *commands: str, env: str = "") -> Path:
    steps = "".join(f"      - run: {command}\n" for command in commands)
    files = {
        ".github/workflows/pr.yml": (
            "on: push\nenv:\n  PYTEST_ADDOPTS: '-m \"not macos\"'\n\n"
            f"jobs:\n  only:\n{env}    steps:\n{steps}"
        ),
        ".github/ci/policy.json": json.dumps({"manual_tests": manual}),
        "pytest.ini": "[pytest]\nmarkers = macos\n",
        "tests/unit/test_mixed.py": MIXED,
    }
    for name, text in files.items():
        file = tmp_path / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text, encoding="utf-8")
    return tmp_path


def _unlisted(*nodes: str) -> list[str]:
    return [f"every job that collects {node} deselects it" for node in sorted(nodes)]


def test_a_test_or_parameter_every_job_deselects_must_be_listed(tmp_path, capsys):
    root = _repository(tmp_path, {}, "pytest tests/unit")
    assert unrun_tests.problems(root) == [], "the file check cannot see them"
    assert deselected_tests.problems(root) == (_unlisted(ALIAS, CASE), {ALIAS, CASE})
    assert deselected_tests.main(["--root", str(root)]) == 1
    assert f"::error::every job that collects {CASE} deselects it" in capsys.readouterr().out

    # A node ID is exact: a function's name does not stand for its parameters.
    function = "tests/unit/test_mixed.py::test_cases"
    root = _repository(tmp_path, {function: HOW, ALIAS: HOW}, "pytest tests/unit")
    assert deselected_tests.problems(root)[0] == [
        f"manual_tests entry {function} matches no collected test; remove it", *_unlisted(CASE),
    ]

    root = _repository(tmp_path, LISTED, "pytest tests/unit")
    assert unrun_tests.problems(root) == []
    assert deselected_tests.main(["--root", str(root)]) == 0


def test_one_job_that_selects_the_test_is_enough_and_makes_its_entry_stale(tmp_path):
    commands = ["pytest tests/unit", "pytest -m '' tests/unit/test_*.py"]
    root = _repository(tmp_path, {}, *commands)
    assert deselected_tests.problems(root) == ([], set())

    root = _repository(tmp_path, LISTED, *commands)
    assert deselected_tests.problems(root)[0] == [
        f"manual_tests entry {node} lists tests a job runs; narrow or remove it: {node}"
        for node in sorted(LISTED)
    ]


def test_a_wrong_entry_is_an_error(tmp_path):
    gone = "tests/unit/test_mixed.py::test_gone"
    root = _repository(tmp_path, {**LISTED, gone: HOW}, "pytest tests/unit")
    assert deselected_tests.problems(root)[0] == [
        f"manual_tests entry {gone} matches no collected test; remove it"
    ]
    root = _repository(tmp_path, {"tests/unit": HOW}, "pytest tests/unit")
    (issue,) = deselected_tests.problems(root)[0]
    assert issue.startswith("manual_tests entry tests/unit lists tests a job runs")

    # The file check, which runs without pytest, reads the entry's file and reason.
    root = _repository(
        tmp_path, {ALIAS: "later", "tests/no/test_a.py::test_b": HOW, "tests/unit::test_b": HOW},
        "pytest tests/unit",
    )
    issues = unrun_tests.problems(root)
    assert issues[0].startswith("manual_tests entry tests/no/test_a.py::test_b matches no test file")
    assert issues[1].startswith(f"manual_tests entry {ALIAS} needs a reason that gives")
    assert issues[2].startswith("manual_tests entry tests/unit::test_b matches no test file")
    assert len(issues) == 3


@pytest.mark.parametrize(
    "option", ["-k 'not everywhere'", "--deselect=tests/unit/test_mixed.py::test_everywhere",
               "--deselect tests/unit/test_mixed.py::test_everywhere"],
)
def test_what_a_command_leaves_out_by_name_counts_as_deselected(tmp_path, option):
    root = _repository(tmp_path, LISTED, f"pytest {option} tests/unit")
    assert deselected_tests.problems(root)[0] == _unlisted("tests/unit/test_mixed.py::test_everywhere")


def test_a_listed_windows_exclusion_that_linux_deselects_runs_nowhere(tmp_path):
    linux = "pytest tests/unit"
    windows = "pytest -m '' -p scripts.ci.windows_pytest tests/unit"
    for commands, runs_nowhere in (
        ([linux, windows], True),
        ([windows], True),
        ([linux, windows.replace("windows_pytest", "pytest_outcomes")], False),
        ([linux, windows, "pytest -m '' tests/unit/test_mixed.py"], False),
        # A Linux command with the same options for another path does not select it.
        ([linux, windows, "pytest -m '' tests/other"], True),
    ):
        root = _repository(tmp_path, {}, *commands)
        policy = {"windows_exclusions": {"pytest": {ALIAS: "no-equivalent: x"}}}
        (root / ".github/ci/policy.json").write_text(json.dumps(policy), encoding="utf-8")
        (root / "tests/other").mkdir(exist_ok=True)
        (root / "tests/other/test_plain.py").write_text("def test_plain(): pass\n", encoding="utf-8")
        assert deselected_tests.problems(root)[0] == (_unlisted(ALIAS) if runs_nowhere else [])


def test_an_ignored_file_is_not_collected_for_that_command(tmp_path):
    # The second command would run the marked tests, but it ignores their file.
    other = "pytest -m '' --ignore-glob='tests/unit/test_m*.py' tests/unit"
    root = _repository(tmp_path, {}, "pytest tests/unit", other)
    (root / "tests/unit/test_plain.py").write_text("def test_plain(): pass\n", encoding="utf-8")
    assert deselected_tests.problems(root)[0] == _unlisted(ALIAS, CASE)


def test_the_scenario_suites_of_the_job_reach_the_collection(tmp_path, monkeypatch):
    monkeypatch.setenv("TEAMUP_SCENARIOS", "of-the-caller")
    monkeypatch.setenv("PYTEST_ADDOPTS", "-k nothing")
    root = _repository(
        tmp_path, {}, "pytest tests/scenarios/nightly",
        env="    env:\n      TEAMUP_SCENARIOS: nightly\n",
    )
    file = root / "tests/scenarios/nightly/test_ns.py"
    file.parent.mkdir(parents=True)
    file.write_text(
        "import os\nimport pytest\n\n"
        "@pytest.mark.parametrize('suite', [os.environ.get('TEAMUP_SCENARIOS')])\n"
        "@pytest.mark.macos\ndef test_suite(suite): pass\n\ndef test_plain(): pass\n",
        encoding="utf-8",
    )
    assert deselected_tests.problems(root)[0] == _unlisted(
        "tests/scenarios/nightly/test_ns.py::test_suite[nightly]"
    )


def test_a_collection_that_fails_or_selects_nothing_is_an_error(tmp_path, capsys):
    root = _repository(tmp_path, LISTED, "pytest tests/unit", "pytest tests/gone/test_*.py")
    (issue,) = deselected_tests.problems(root)[0]
    assert issue == "collecting `pytest -m not macos tests/gone/test_*.py tests/unit` ended with 4"

    root = _repository(tmp_path, LISTED, "pytest tests/unit")
    (root / "tests/unit/test_broken.py").write_text("import no_such_module\n", encoding="utf-8")
    (issue,) = deselected_tests.problems(root)[0]
    assert issue.endswith("ended with 2")
    assert "no_such_module" in capsys.readouterr().err
    (root / "tests/unit/test_broken.py").unlink()

    root = _repository(tmp_path, LISTED, "ls tests/unit")
    (issue,) = deselected_tests.problems(root)[0]
    assert issue.startswith("no job selects any test")

    root = _repository(tmp_path, LISTED, "pytest -m macos tests/unit")
    (issue,) = deselected_tests.problems(root)[0]
    assert issue.startswith("pr.yml job only: cannot tell what -m 'macos' leaves out")


def test_the_linux_unit_job_runs_the_check():
    """Not run on the real tree here: its collection takes longer than this whole file."""
    workflow = (ROOT / ".github/workflows/pr.yml").read_text(encoding="utf-8")
    job = re.search(r"\n  linux-ut:\n(.*?)\n  [a-z-]+:\n", workflow, re.DOTALL)
    assert job
    steps = [step for step in job.group(1).split("\n      - ") if "deselected_tests" in step]
    assert [step.splitlines()[1:] for step in steps] == [[
        "        if: ${{ !cancelled() }}",
        "        run: uv run --no-sync python -m scripts.ci.deselected_tests",
    ]]
