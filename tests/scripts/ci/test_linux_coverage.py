"""The Linux unit jobs and their combined coverage (docs/ci/contract.md)."""

from __future__ import annotations

import json
import re
import shutil
import tomllib
from pathlib import Path

import coverage
import pytest

from scripts.ci import gate, linux_coverage, unrun_tests

ROOT = Path(__file__).resolve().parents[3]
UNIT = ("linux-ut-server", "linux-ut-server-core", "linux-ut-client", "linux-ut-operations", "linux-ut")
# Minutes each unit job may take. The server job has more because its suite is the longest, and
# the operations job because its server update tests are; the other two keep the ordinary limit
# (docs/ci/README.md, "split it rather than raise the limit").
UNIT_LIMITS = {
    "linux-ut-server": 30, "linux-ut-server-core": 20, "linux-ut-client": 15, "linux-ut-operations": 20, "linux-ut": 15,
}
# The Server files with a job of their own (task 332). They took 402 of the 1051 seconds.
SERVER_CORE = {
    f"tests/server/src/teamup_server/test_{name}.py"
    for name in (
        "admin_console", "admin_server_updates", "archived_roster_roles", "child_rooms", "console_server", "contract",
        "direct_messages", "disabled_account_cleanup", "dm_retention", "event_stream_authorization", "health_check",
        "health_signs", "held_connection",
    )
}
# Where the unit tests are; the macOS and native Windows directories have their own rules.
UNIT_TREES = ("tests/server/", "tests/client/shared/", "tests/client/windows-wsl/", "tests/scripts/")


def _jobs() -> dict[str, str]:
    workflow = (ROOT / ".github/workflows/pr.yml").read_text(encoding="utf-8")
    workflow = re.sub(r"(?m)^\s*#.*\n", "", workflow)
    parts = re.split(r"\n  (?=[a-z][a-z0-9-]*:\n)", workflow.split("\njobs:\n", 1)[1])
    return {part.strip().split(":", 1)[0]: part for part in parts}


def _pytest_run(job: str) -> unrun_tests.Run:
    (run,) = [run for run in unrun_tests.runs(_jobs()[job]) if run.kind == unrun_tests.PYTHON]
    return run


def _label(job: str) -> str:
    """The name a unit job's check runs under."""
    return re.search(r"^    name: (.+)$", _jobs()[job], re.MULTILINE)[1].strip()


def test_every_unit_test_file_is_in_exactly_one_unit_job():
    runs = {job: _pytest_run(job) for job in UNIT}
    files = [
        path.relative_to(ROOT).as_posix()
        for tree in UNIT_TREES
        for pattern in unrun_tests.PATTERNS[unrun_tests.PYTHON]
        for path in (ROOT / tree).rglob(pattern)
    ]
    assert len(files) > 100
    # Files that do not exist yet land in one job too, wherever they are added.
    files += [
        "tests/server/src/teamup_server/test_member_new.py",
        "tests/server/src/teamup_server/test_new.py",
        "tests/server/src/teamup_server/new_test.py",
        # Names like the ones of the fixed list, and the same name in another folder.
        "tests/server/src/teamup_server/test_health_check_new.py",
        "tests/server/src/teamup_server/nested/test_health_check.py",
        "tests/server/src/teamup_server/test_contract_new.py",
        "tests/server/src/teamup_server/new/test_member_new.py",
        "tests/server/new/test_member_new.py",
        "tests/server/test_member_new.py",
        "tests/client/shared/new/test_member_new.py",
        "tests/client/windows-wsl/new/test_new.py",
        "tests/scripts/new/test_new.py",
        # The operations tests have a job of their own since #1089; every other name under
        # tests/scripts stays in 3 · Linux UT.
        "tests/scripts/test_new.py",
        "tests/scripts/new_test.py",
        "tests/scripts/ci/test_new.py",
        "tests/scripts/ci/new/test_new.py",
        "tests/scripts/ops/test_new.py",
        "tests/scripts/ops/new/test_new.py",
        "tests/scripts/ops/server_update/test_new.py",
        "tests/scripts/ops/server_update/new/test_new.py",
        "tests/scripts/ops_test.py",
        "tests/scripts/operations/test_new.py",
    ]
    for file in files:
        assert len([job for job, run in runs.items() if run.covers(file)]) == 1, file


def test_the_server_core_job_runs_exactly_its_files():
    """Every split that runs each file once passes the check above, also one that puts them back
    into the job for all other Server files."""
    files = {
        path.relative_to(ROOT).as_posix()
        for pattern in unrun_tests.PATTERNS[unrun_tests.PYTHON]
        for path in (ROOT / "tests").rglob(pattern)
    }
    assert SERVER_CORE <= files, sorted(SERVER_CORE - files)
    core, rest = _pytest_run("linux-ut-server-core"), _pytest_run("linux-ut-server")
    assert {file for file in files if core.covers(file)} == SERVER_CORE
    assert not {file for file in SERVER_CORE if rest.covers(file)}


@pytest.mark.parametrize("breakage", ["back_in_the_remainder", "a_later_file"])
def test_the_check_of_the_server_core_job_fails_when_its_files_change(breakage, monkeypatch):
    """Both still run every file exactly once, so only that check can notice."""
    broken, folder = _jobs(), "tests/server/src/teamup_server"
    core, rest = "linux-ut-server-core", "linux-ut-server"
    file, other = f"{folder}/test_contract.py", f"{folder}/test_wal_header.py"
    option = re.search(rf"--ignore(?:-glob)?=(['\"]?){re.escape(file)}\1", broken[rest])
    assert option and broken[core].count(file) == 1
    if breakage == "back_in_the_remainder":
        # A line with nothing else goes as a whole: a blank one would end the folded command.
        broken[rest] = re.sub(rf"(?:\n *(?=\S+\n))?{re.escape(option[0])}", "", broken[rest])
        broken[core] = re.sub(rf"(?:\n *(?=\S+\n))?{re.escape(file)}", "", broken[core])
    else:
        broken[rest] = broken[rest].replace(option[0], f"{option[0]} {option[0].replace(file, other)}")
        broken[core] = broken[core].replace(file, f"{file} {other}")
    monkeypatch.setitem(globals(), "_jobs", lambda: broken)
    test_every_unit_test_file_is_in_exactly_one_unit_job()
    with pytest.raises(AssertionError):
        test_the_server_core_job_runs_exactly_its_files()


def test_the_coverage_job_waits_for_every_job_that_measures_coverage():
    jobs = _jobs()
    measuring = {name for name, job in jobs.items() if "--cov" in job}
    assert measuring == set(UNIT)
    for name in measuring:
        job = jobs[name]
        assert f"COVERAGE_FILE: results/{name}.coverage\n" in job
        assert f"name: coverage-{name}\n          path: results/{name}.coverage\n" in job
        assert "--cov --cov-report= --cov-fail-under=0\n" in job
        # Each job has exactly its own limit: no job inherits the server's longer one.
        limits = re.findall(r"\n    timeout-minutes: (\d+)\n", job)
        assert limits == [str(UNIT_LIMITS[name])], (name, limits)
    (needs,) = re.findall(r"\n    needs: \[(.+)\]\n", jobs["linux-coverage"])
    assert set(needs.split(", ")) == measuring


def test_the_coverage_job_is_skipped_only_on_a_draft_or_in_a_cancelled_run():
    jobs = _jobs()
    draft = "github.event_name != 'pull_request' || !github.event.pull_request.draft"
    assert f"\n    if: ${{{{ !cancelled() && ({draft}) }}}}\n" in jobs["linux-coverage"]
    assert "NEEDS: ${{ toJSON(needs) }}\n" in jobs["linux-coverage"]
    # The unit jobs wait for nothing, so only a draft can skip them.
    for name in UNIT:
        assert f"\n    if: ${{{{ {draft} }}}}\n" in jobs[name]
        assert "\n    needs:" not in jobs[name]


def test_no_unit_or_coverage_job_ignores_a_failure():
    jobs = _jobs()
    for name in (*UNIT, "linux-coverage"):
        assert "continue-on-error" not in jobs[name], name
        # The step that judges is one plain command, so its exit code is the step's.
        steps = re.split(r"\n      - ", jobs[name])[1:]
        (step,) = [step for step in steps if re.search(r"-m (pytest|scripts\.ci\.linux_cov)", step)]
        assert not re.search(r"(?m)^\s*(if|shell):", step), name
        command = " ".join(step.split("\n        run: ", 1)[1].removeprefix(">-").split())
        assert command.startswith("uv run --no-sync python -m "), name
        assert not re.search(r"[|;&<>`$()]", command), name


@pytest.mark.parametrize("result", ["failure", "timed_out", "cancelled"])
@pytest.mark.parametrize("coverage_result", ["failure", "cancelled", "skipped"])
@pytest.mark.parametrize("job", UNIT)
def test_the_gate_blocks_a_unit_job_that_did_not_pass(job, result, coverage_result):
    required = gate.load_policy()["required_checks"]
    label = _label(job)
    assert {label, "3 · Linux Coverage"} <= set(required)
    ended = {label: result, "3 · Linux Coverage": coverage_result}
    runs = [
        {"name": name, "status": "completed", "conclusion": ended.get(name, "success")}
        for name in required
    ]
    problems = gate.tier1_problems(runs, required)
    assert len(problems) == 2 and f"`{label}` concluded" in problems[0]
    # A skipped coverage job alone is no pass either.
    runs[required.index(label)]["conclusion"] = "success"
    assert len(gate.tier1_problems(runs, required)) == 1


def test_the_coverage_minimum_is_not_lowered():
    config = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert config["tool"]["coverage"]["report"]["fail_under"] >= 48


def _part(folder: Path, job: str, source: Path, lines: list[int]) -> Path:
    path = folder / f"coverage-{job}" / f"{job}.coverage"
    path.parent.mkdir(parents=True)
    data = coverage.CoverageData(basename=str(path))
    data.add_lines({str(source): lines})
    data.write()
    data.close()
    return path


@pytest.fixture
def parts(tmp_path, monkeypatch):
    """Two jobs that each run four of ten lines, and a minimum neither reaches alone."""
    source = tmp_path / "module.py"
    source.write_text("".join(f"x{n} = {n}\n" for n in range(1, 11)), encoding="utf-8")
    config = tmp_path / "pyproject.toml"
    config.write_text("[tool.coverage.report]\nfail_under = 80\n", encoding="utf-8")
    monkeypatch.setattr(linux_coverage, "CONFIG", config)
    folder = tmp_path / "coverage"
    _part(folder, "one", source, [1, 2, 3, 4])
    _part(folder, "two", source, [5, 6, 7, 8])
    return folder


def _judge(monkeypatch, folder: Path, **results: str) -> int:
    needs = {job: {"result": result, "outputs": {}} for job, result in results.items()}
    monkeypatch.setenv("NEEDS", json.dumps(needs))
    return linux_coverage.main(["--dir", str(folder)])


def test_the_parts_together_reach_a_minimum_none_reaches_alone(parts, monkeypatch, capsys):
    assert _judge(monkeypatch, parts, one="success", two="success") == 0
    assert "80.00% (fail_under=80, 2 parts)" in capsys.readouterr().out


def test_a_total_below_the_minimum_fails(parts, monkeypatch, capsys):
    shutil.rmtree(parts / "coverage-two")
    _part(parts, "two", parts.parent / "module.py", [4, 5, 6, 7])
    assert _judge(monkeypatch, parts, one="success", two="success") == 1
    assert "is 70.00%, below fail_under=80" in capsys.readouterr().out


@pytest.mark.parametrize("result", ["failure", "cancelled", "skipped"])
def test_a_unit_job_that_did_not_pass_fails_even_with_every_part_present(
    parts, monkeypatch, capsys, result
):
    assert _judge(monkeypatch, parts, one="success", two=result) == 1
    output = capsys.readouterr().out
    assert f"two ended {result}" in output
    assert "fail_under" not in output  # no total is printed


def _missing(part: Path, other: Path) -> None:
    part.unlink()


def _zero_bytes(part: Path, other: Path) -> None:
    part.write_bytes(b"")


def _garbage(part: Path, other: Path) -> None:
    part.write_bytes(b"not a database, but long enough to look like one\n" * 20)


def _nothing_measured(part: Path, other: Path) -> None:
    part.unlink()
    data = coverage.CoverageData(basename=str(part))
    data.add_lines({"module.py": []})
    data.write()
    data.close()


def _copied(part: Path, other: Path) -> None:
    shutil.copyfile(other, part)


def _same_measurements(part: Path, other: Path) -> None:
    source = part.parents[2] / "module.py"
    shutil.rmtree(part.parent)
    _part(part.parents[1], "two", source, [4, 3, 2, 1])


def _extra(part: Path, other: Path) -> None:
    _part(part.parents[1], "three", part.parents[2] / "module.py", [9])


def _wrong_name(part: Path, other: Path) -> None:
    part.rename(part.with_name("one.coverage"))


@pytest.mark.parametrize(
    ("damage", "problem"),
    [
        (_missing, "two left no coverage file"),
        (_zero_bytes, "two: the coverage file holds no measured line"),
        (_garbage, "two: unreadable coverage file"),
        (_nothing_measured, "two: the coverage file holds no measured line"),
        (_copied, "two and one hold the same measurements"),
        (_same_measurements, "two and one hold the same measurements"),
        (_extra, "three.coverage belongs to no job in NEEDS"),
        (_wrong_name, "one.coverage belongs to no job in NEEDS"),
    ],
)
def test_a_part_that_cannot_be_counted_on_fails(parts, monkeypatch, capsys, damage, problem):
    damage(parts / "coverage-two/two.coverage", parts / "coverage-one/one.coverage")
    assert _judge(monkeypatch, parts, one="success", two="success") == 1
    output = capsys.readouterr().out
    assert problem in output
    assert "fail_under" not in output


def test_no_downloaded_parts_or_no_jobs_fail(tmp_path, monkeypatch, capsys):
    assert _judge(monkeypatch, tmp_path / "absent", one="success") == 1
    assert "one left no coverage file" in capsys.readouterr().out
    assert _judge(monkeypatch, tmp_path / "absent") == 1
    assert "no unit job is named" in capsys.readouterr().out


def test_a_configuration_without_a_minimum_fails(parts, monkeypatch, capsys):
    (parts.parent / "pyproject.toml").write_text("[tool.coverage.report]\n", encoding="utf-8")
    assert _judge(monkeypatch, parts, one="success", two="success") == 1
    assert "sets no fail_under" in capsys.readouterr().out
