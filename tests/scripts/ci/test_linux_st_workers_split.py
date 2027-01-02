"""The split of ``3 · Linux ST`` into four system jobs and the worker jobs (#992, #1045, #1052, #1118, #1128,
#1143, tasks 326 and 332).

The worker jobs run exactly ``tests/integration/test_worker_*.py``. ``3 · Linux ST · Identity``
names its files, ``3 · Linux ST · Chats`` takes ``tests/integration/test_own_chat_mark*``, and
``3 · Linux ST`` runs everything else under both roots, so a new file always has a job. ``3 · Linux ST · Messages and Joining`` takes the message controls, next step, joining and DSH status files (task 326). Since #1045 several worker jobs share those files: fixed ones
name their files, the last one takes what the shell's GLOBIGNORE leaves of the glob. Every job
writes its own outcomes file, every one of these jobs is a required check, and the comparisons that
read outcomes must read every file. Each check here is derived from the workflow's own
commands, so a file that runs twice, a file that runs nowhere, or a job that is not required
fails on the workflow text.
"""

from __future__ import annotations

import fnmatch
import json
import re
import subprocess
from pathlib import Path

import pytest
from test_linux_coverage import _jobs
from test_system_jobs import _conclusion, _key, _needs

from scripts.ci import gate, labels
from tests._env import PROCESS_START_TIMEOUT, allow, minimal_env

ROOT = Path(__file__).resolve().parents[3]
SYSTEM = "linux-st"
IDENTITY = "linux-st-identity"
CHATS = "linux-st-chats"
CHAT_FILES = "tests/integration/test_own_chat_mark"  # And whatever follows.
MESSAGES_JOINING = "linux-st-messages-joining"
MESSAGES_JOINING_FILES = (
    "tests/integration/test_message_controls.py",
    "tests/integration/test_next_step_in_every_answer.py",
    "tests/integration/test_joining_*",
    "tests/integration/test_dsh_status.py",
)
NOTICES = "linux-st-workers-notices"
NOTICE_FILES = tuple(
    f"tests/integration/test_worker_{name}.py" for name in ("first_turn_permission", "open_notice", "turn_outage")
)
ANSWERS = "linux-st-workers-answers"
ANSWER_FILE = "tests/integration/test_worker_finished_answer.py"
LOCAL_ERRORS = "linux-st-workers-local-errors"
LOCAL_ERROR_FILE = "tests/integration/test_worker_local_read_error.py"
WORKERS_GLOB = "tests/integration/test_worker_*.py"
ROOTS = ("tests/integration", "tests/plugin/mcp")
# Files that do not exist yet, or that a later task adds.
NEW = {
    "tests/integration/test_worker_new.py",
    "tests/integration/test_worker_early_mentions.py",
    "tests/integration/test_worker_finished_answer.py",
    "tests/integration/test_worker_background.py",
    # Names like the ones a fixed part takes.
    "tests/integration/test_worker_approval_new.py",
    "tests/integration/test_worker_notice_recovery_new.py",
    "tests/integration/test_worker_sharing_new.py",
    "tests/integration/test_worker_launch_outage_new.py",
    "tests/integration/test_worker_turn_outage_new.py",
    "tests/integration/test_worker_finished_answer_new.py",
    "tests/integration/test_worker_first_turn_permission_new.py",
    "tests/integration/test_worker_open_notice_new.py",
    "tests/integration/test_worker_local_read_error_new.py",
    # Folders instead of files.
    "tests/integration/test_worker_new/test_new.py",
    "tests/integration/test_worker_new/new/test_worker_open_notice.py",
    "tests/integration/test_worker_open_notice/test_new.py",
    # Files of the system jobs: a new name, names like the ones the identity job takes,
    # the same name in another folder, and the second root.
    "tests/integration/test_new.py",
    "tests/integration/test_dsh_new.py",
    "tests/integration/test_dsh_chat_identity_new.py",
    "tests/integration/test_wake_new.py",
    "tests/integration/test_remote_workers_new.py",
    "tests/integration/nested/test_wake.py",
    "tests/plugin/mcp/test_new.py",
    "tests/plugin/mcp/test_wake.py",
    # Names like the ones the chats job takes, and the same name in another folder and root.
    "tests/integration/test_own_chat_mark_new.py",
    "tests/integration/test_own_chat_mark_new/test_new.py",
    "tests/integration/test_own_chat_new.py",
    "tests/integration/nested/test_own_chat_mark.py",
    "tests/plugin/mcp/test_own_chat_mark.py",
    # Names like the ones the messages and joining job takes, and the same names in another folder.
    "tests/integration/test_message_controls_new.py",
    "tests/integration/test_next_step_in_every_answer_new.py",
    "tests/integration/test_joining_new.py",
    "tests/integration/test_dsh_status_new.py",
    "tests/integration/nested/test_message_controls.py",
    "tests/integration/nested/test_next_step_in_every_answer.py",
    "tests/integration/nested/test_dsh_status.py",
}


def jobs() -> dict[str, str]:
    """The workflow's jobs, by name."""
    return _jobs()


def pytest_command(job: str) -> str:
    """The pytest invocation of a job, with its line continuations joined."""
    steps = re.findall(r"(?m)^      - name: .*\n(?:        .*\n?)+", job)
    commands = [step for step in steps if "pytest" in step]
    assert len(commands) == 1, [step.splitlines()[0] for step in commands]
    lines = [line.strip().rstrip("\\") for line in commands[0].splitlines()[1:]]
    lines[0] = re.sub(r"^run: >-\s*", "", lines[0])
    return " ".join(lines)


def shell_ignored(job: str) -> list[str]:
    """The patterns a job's GLOBIGNORE removes from a glob before pytest sees it."""
    found = re.findall(r"(?m)^\s*GLOBIGNORE=(\S+)\s*$", job)
    assert len(found) <= 1
    return [pattern for value in found for pattern in value.strip("'\"").split(":") if pattern]


def covers(command: str, file: str, ignored: tuple[str, ...] = ()) -> bool:
    """Whether a pytest command runs ``file``: under one of its paths or globs, not excluded by
    one of its ``--ignore-glob`` options, and not removed by the shell before pytest starts."""
    tokens = command.split()
    ignore = [token.split("=", 1)[1].strip("'\"") for token in tokens if token.startswith("--ignore-glob=")]
    if any(fnmatch.fnmatch(file, pattern) for pattern in ignore):
        return False
    if any(fnmatch.fnmatch(file, pattern) for pattern in ignored):
        return False
    named = [token for token in tokens if token.startswith("tests/") and not token.startswith("--")]
    return any(fnmatch.fnmatch(file, token) or file.startswith(token.rstrip("/") + "/") for token in named)


def test_files() -> list[str]:
    files = sorted(
        path.relative_to(ROOT).as_posix()
        for root in ROOTS for path in (ROOT / root).rglob("test_*.py")
    )
    assert files, ROOTS
    return files


def is_worker(file: str) -> bool:
    return fnmatch.fnmatch(file, WORKERS_GLOB)


def worker_jobs(jobs_: dict[str, str]) -> list[str]:
    """The Linux jobs that run worker files: every job but the system job whose command
    covers one of them."""
    return sorted(
        name for name, job in jobs_.items()
        if name.startswith("linux-st") and name != SYSTEM
        and any(covers(pytest_command(job), file, tuple(shell_ignored(job)))
                for file in test_files() if is_worker(file))
    )


def split_jobs(jobs_: dict[str, str]) -> list[str]:
    """Every job of the split: the system jobs and all worker jobs."""
    workers = worker_jobs(jobs_)
    assert len(workers) >= 2, workers
    assert IDENTITY in jobs_, "the identity tests have no job of their own"
    assert CHATS in jobs_, "the chat tests have no job of their own"
    assert MESSAGES_JOINING in jobs_, "the message and joining tests have no job of their own"
    return [SYSTEM, IDENTITY, CHATS, MESSAGES_JOINING, *workers]


def test_every_system_test_file_runs_in_exactly_one_job():
    jobs_ = jobs()
    commands = {
        name: (pytest_command(jobs_[name]), tuple(shell_ignored(jobs_[name]))) for name in split_jobs(jobs_)
    }
    for root in ROOTS:
        assert root in commands[SYSTEM][0].split()
    assert any(covers(commands[IDENTITY][0], file) for file in test_files())
    missing, twice = [], []
    for file in sorted(set(test_files()) | NEW):
        ran = [name for name, (command, ignored) in commands.items() if covers(command, file, ignored)]
        if not ran:
            missing.append(file)
        elif len(ran) > 1:
            twice.append(file)
        else:
            assert (ran[0] in (SYSTEM, IDENTITY, CHATS, MESSAGES_JOINING)) is (not is_worker(file)), file
    assert not missing, f"in no job: {missing}"
    assert not twice, f"in several jobs: {twice}"


def test_the_chats_job_runs_exactly_the_files_about_the_mark_of_own_chats():
    """Every split that runs each file once passes the check above, also one that puts them back
    into the job that had no room for them (#1118)."""
    planned = {file for file in {*test_files(), *NEW} if file.startswith(CHAT_FILES)}
    assert len(planned & set(test_files())) >= 3, planned
    job = jobs()[CHATS]
    command, ignored = pytest_command(job), tuple(shell_ignored(job))
    assert {file for file in {*test_files(), *NEW} if covers(command, file, ignored)} == planned


def test_the_messages_and_joining_job_runs_exactly_its_files():
    """They filled the system job to its limit (task 326). Every split that runs each file once
    passes the check above, also one that puts them back into the job for all other files."""
    planned = {file for file in {*test_files(), *NEW}
               if any(fnmatch.fnmatch(file, pattern) for pattern in MESSAGES_JOINING_FILES)}
    assert len(planned & set(test_files())) >= 6, planned
    job = jobs()[MESSAGES_JOINING]
    command, ignored = pytest_command(job), tuple(shell_ignored(job))
    assert {file for file in {*test_files(), *NEW} if covers(command, file, ignored)} == planned


@pytest.mark.parametrize("breakage", ["no_job", "in_both", "in_none"])
def test_the_messages_and_joining_split_checks_fail_when_the_workflow_is_broken(breakage, monkeypatch):
    """The wrong splits of task 326, made from the workflow's own four patterns."""
    real = jobs()
    for pattern in MESSAGES_JOINING_FILES:
        assert real[SYSTEM].count(f"--ignore-glob='{pattern}'") == 1, pattern
    broken = dict(real)
    if breakage == "no_job":
        del broken[MESSAGES_JOINING]
    elif breakage == "in_both":
        for pattern in MESSAGES_JOINING_FILES:
            broken[SYSTEM] = broken[SYSTEM].replace(f"--ignore-glob='{pattern}'", "")
    else:
        for pattern in MESSAGES_JOINING_FILES:
            broken[MESSAGES_JOINING] = broken[MESSAGES_JOINING].replace(pattern, f"{pattern}x")
    monkeypatch.setitem(globals(), "jobs", lambda: broken)
    message = {"no_job": "no job of their own", "in_both": "in several jobs", "in_none": "in no job"}
    with pytest.raises(AssertionError, match=message[breakage]):
        test_every_system_test_file_runs_in_exactly_one_job()


def worker_files_of(label: str) -> set[str]:
    """The worker files, with those that do not exist yet, that the job with this label runs."""
    (job,) = [job for job in jobs().values() if re.search(rf"(?m)^    name: {re.escape(label)}$", job)]
    command, ignored = pytest_command(job), tuple(shell_ignored(job))
    return {file for file in set(test_files()) | NEW if is_worker(file) and covers(command, file, ignored)}


@pytest.mark.parametrize("label, name", [("Mentions", "early_mentions"), ("Answers", "finished_answer")],
                         ids=["mentions", "answers"])
def test_the_mentions_and_answers_jobs_run_exactly_one_file_each(label, name):
    """The early mentions (#1055) and the cases of a worker's finished answer (#1003) took 16 minutes
    33 s together (task 332). Every split that runs each file once passes the check above, also one
    that puts them back into one job or into the job for all other files."""
    file = f"tests/integration/test_worker_{name}.py"
    assert (ROOT / file).is_file(), file
    assert worker_files_of(f"3 · Linux ST · Workers · {label}") == {file}
    rest = worker_files_of("3 · Linux ST · Workers")
    assert file not in rest
    # Background came with #1060; the others stand for any new file.
    assert {
        "tests/integration/test_worker_background.py", "tests/integration/test_worker_new.py",
        "tests/integration/test_worker_finished_answer_new.py",
    } <= rest


def test_the_notices_job_runs_exactly_its_files():
    """No other worker job has room for them in its 20 minutes (#1128, #1176). Every split that runs each
    file once passes the first check, also one that puts them back into another job."""
    for file in NOTICE_FILES:
        assert (ROOT / file).is_file(), file
    assert worker_files_of("3 · Linux ST · Workers · Notices") == set(NOTICE_FILES)
    for name in worker_jobs(jobs()):
        if name != NOTICES:
            command, ignored = pytest_command(jobs()[name]), tuple(shell_ignored(jobs()[name]))
            assert not [file for file in NOTICE_FILES if covers(command, file, ignored)], name


def test_the_local_errors_job_runs_exactly_its_file():
    """No other worker job has room for it in its 20 minutes (#1143). Every split that runs each
    file once passes the first check, also one that puts it back into another job."""
    assert (ROOT / LOCAL_ERROR_FILE).is_file()
    assert worker_files_of("3 · Linux ST · Workers · Local Errors") == {LOCAL_ERROR_FILE}
    for name in worker_jobs(jobs()):
        if name != LOCAL_ERRORS:
            command, ignored = pytest_command(jobs()[name]), tuple(shell_ignored(jobs()[name]))
            assert not covers(command, LOCAL_ERROR_FILE, ignored), name


def test_bash_gives_every_worker_file_and_folder_to_exactly_one_job(tmp_path):
    """Bash expands the globs, and its ``*`` stops at a slash, unlike the one of the checks above.
    So a glob that ends in ``.py`` would leave a new folder out of every job."""
    from test_server_worker_splits import _bash  # That module imports this one.

    files = {file for file in {*test_files(), *NEW} if is_worker(file)}
    for file in files:
        (tmp_path / file).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / file).touch()
    jobs_ = jobs()
    given = {}
    for name in worker_jobs(jobs_):
        paths = " ".join(word for word in pytest_command(jobs_[name]).split() if word.startswith("tests/"))
        ignored = ":".join(shell_ignored(jobs_[name]))
        given[name] = subprocess.run(
            [_bash(), "-c", f"GLOBIGNORE='{ignored}'\nprintf '%s\\n' {paths}"], cwd=tmp_path,
            env=minimal_env(), capture_output=True, text=True, check=True, timeout=allow(PROCESS_START_TIMEOUT),
        ).stdout.split()
    for file in sorted(files):
        ran = [name for name, paths in given.items() for path in paths if f"{file}/".startswith(f"{path}/")]
        assert len(ran) == 1, (file, ran)


def test_every_worker_job_keeps_its_limit_of_20_minutes():
    """A job that grows too long is split; its limit stays."""
    assert {NOTICES, ANSWERS, LOCAL_ERRORS} <= set(worker_jobs(jobs()))
    for name in worker_jobs(jobs()):
        assert _key(jobs()[name], "timeout-minutes") == "20", name


@pytest.mark.parametrize("part", [NOTICES, ANSWERS, LOCAL_ERRORS], ids=["notices", "answers", "local errors"])
@pytest.mark.parametrize("event", ["pull_request", "workflow_dispatch"])
@pytest.mark.parametrize("result, ended", [
    ("success", "success"), ("failure", "failure"), (None, "failure"),
    # GitHub does not start Windows Coverage then, so it ends without a verdict, never green.
    ("cancelled", "skipped"), ("skipped", "skipped"),
], ids=["passed", "failed", "missing", "cancelled", "skipped"])
def test_windows_coverage_is_green_only_when_each_later_worker_job_passed(result, ended, event, part):
    """Its first step runs here as the workflow has it, with the results GitHub would give it."""
    jobs_ = jobs()
    coverage = jobs_["windows-coverage"]
    results = {**dict.fromkeys(_needs(coverage), "success"), part: result}
    assert part in _needs(coverage)
    told = {name: value for name, value in results.items() if value}
    assert _conclusion(coverage, event, False, told) == ended

    # What the merge gate says about the two checks of this run.
    required = [_key(jobs_[name], "name") for name in (part, "windows-coverage")]
    assert set(required) <= set(gate.load_policy()["required_checks"])
    runs = [
        {"id": number, "name": name, "workflow": "pr.yml", "status": "completed", "conclusion": conclusion,
         "started_at": "2026-12-30T10:00:00Z"}
        for number, (name, conclusion) in enumerate(zip(required, (result, ended), strict=True)) if conclusion
    ]
    problems = gate.tier1_problems(runs, required)
    for name in required:
        assert any(name in problem for problem in problems) is (result != "success"), (name, problems)


def test_the_two_long_outage_files_do_not_share_a_job():
    """Together they took three quarters of a job that came within two minutes of its limit
    (#1055). Every split that runs each file once passes the first check, also one that puts
    them together again."""
    launch, turn = (f"tests/integration/test_worker_{name}_outage.py" for name in ("launch", "turn"))
    assert (ROOT / launch).is_file() and (ROOT / turn).is_file()
    lifecycle = worker_files_of("3 · Linux ST · Workers · Lifecycle")
    notices = worker_files_of("3 · Linux ST · Workers · Notices")
    rest = worker_files_of("3 · Linux ST · Workers")
    assert launch in lifecycle and launch not in notices | rest
    assert turn in notices and turn not in lifecycle | rest
    # The exclusions take those two files only.
    assert {f"tests/integration/test_worker_{name}_outage_new.py" for name in ("launch", "turn")} <= rest


def test_every_path_and_exclusion_of_these_jobs_names_an_existing_file():
    """A typing error made in both jobs leaves the real file in the remainder job, so the check
    above stays green while the identity job asks pytest for a file that does not exist."""
    jobs_ = jobs()
    for name in split_jobs(jobs_):
        words = [word.strip("'\"") for word in pytest_command(jobs_[name]).split()]
        named = [word for word in words if word.startswith("tests/")]
        excluded = [word.split("=", 1)[1].strip("'\"") for word in words if word.startswith("--ignore")]
        assert named, name
        for pattern in [*named, *excluded, *shell_ignored(jobs_[name])]:
            assert list(ROOT.glob(pattern)), f"{name}: nothing is named {pattern}"


def test_every_job_is_a_required_check_with_its_label_and_the_gate_waits_for_it():
    policy = json.loads((ROOT / ".github/ci/policy.json").read_text(encoding="utf-8"))
    checks = policy["required_checks"]
    jobs_ = jobs()
    (needs,) = re.findall(r"\n    needs: \[(.+)\]\n", jobs_["windows-coverage"])
    text = (ROOT / "scripts/ci/labels.py").read_text(encoding="utf-8")
    for name in split_jobs(jobs_):
        label = re.search(r"^    name: (.+)$", jobs_[name], re.MULTILINE)[1].strip()
        assert label in checks, label
        assert label in labels.GATE_LABELS, label
        assert f'"{label}": "{labels.GATE_LABELS[label]}"' in text
        assert name in needs.split(", ")


def test_every_job_writes_its_own_outcomes_file():
    jobs_ = jobs()
    for name in split_jobs(jobs_):
        job = jobs_[name]
        assert f"--outcomes-file=results/{name}.jsonl" in job, name
        assert f"name: outcomes-{name}\n          path: results/*.jsonl\n" in job, name
        assert "if-no-files-found: error" in job, name


def test_the_comparisons_read_the_outcomes_of_every_job():
    """The Windows-covers-Linux comparison names every Linux outcomes file the jobs write,
    so a job whose outcomes are missing from it fails here."""
    jobs_ = jobs()
    # Every Linux system job's outcomes are compared; contract and install have no twin.
    system_written = {f"outcomes-{name}" for name in (*split_jobs(jobs_), "linux-st-console", "linux-st-cross")}
    gate = jobs_["windows-coverage"]
    linux_list = gate.split("--linux ", 1)[1].split("--windows", 1)[0]  # the folded command
    listed = set(re.findall(r"outcomes/(outcomes-\S+?)/", linux_list))
    assert system_written <= listed, sorted(system_written - listed)
    # The unrun comparison is test_unrun_tests.py's own: it reads the runs of the jobs it
    # names, and that test names every worker job (see its system side).


@pytest.mark.parametrize("breakage", ["no_job", "left_out", "twice"])
def test_the_split_checks_fail_when_the_workflow_is_broken(breakage, monkeypatch):
    """The same checks on a broken workflow: the worker jobs missing, the worker files left
    out of every job, or running in the system job as well. Each must fail."""
    real = jobs()

    def broken():
        copy = dict(real)
        workers = worker_jobs(real)
        if breakage == "no_job":
            for name in workers:
                del copy[name]
        elif breakage == "left_out":
            for name in workers:
                copy[name] = copy[name].replace("tests/integration/test_worker_", "tests/integration/test_nothing_")
        else:
            copy[SYSTEM] = re.sub(r"--ignore-glob='tests/integration/test_worker_[^']*'\s*", "", copy[SYSTEM])
        return copy

    monkeypatch.setitem(globals(), "jobs", broken)
    with pytest.raises(AssertionError):
        test_every_system_test_file_runs_in_exactly_one_job()
    if breakage == "no_job":
        with pytest.raises((AssertionError, KeyError)):
            test_every_job_writes_its_own_outcomes_file()
        with pytest.raises((AssertionError, KeyError)):
            test_every_job_is_a_required_check_with_its_label_and_the_gate_waits_for_it()
        # The comparisons test reads the gate's own text, which a deleted job does not change.


@pytest.mark.parametrize("breakage", [
    "no_job", "in_both", "in_none", "typing_error_in_the_job", "typing_error_in_the_exclusion",
    "typing_error_in_both",
])
def test_the_identity_split_checks_fail_when_the_workflow_is_broken(breakage, monkeypatch):
    """The wrong splits of #1052, made from the workflow's own first named file."""
    real = jobs()
    file = next(
        word for word in pytest_command(real[IDENTITY]).split()
        if word.startswith("tests/") and (ROOT / word).is_file()
    )
    wrong = file.replace("test_", "test_x", 1)
    assert not (ROOT / wrong).exists()
    broken = dict(real)

    def change(name, old, new):
        assert old in broken[name], (name, old)
        broken[name] = broken[name].replace(old, new)

    exclusion = re.search(rf"--ignore(?:-glob)?=['\"]?{re.escape(file)}['\"]?", real[SYSTEM])
    assert exclusion, f"{SYSTEM} does not leave {file} out"
    if breakage == "no_job":
        del broken[IDENTITY]
    elif breakage == "in_both":
        change(SYSTEM, exclusion[0], "")
    elif breakage == "in_none":
        change(IDENTITY, file, "")
    if breakage in ("typing_error_in_the_job", "typing_error_in_both"):
        change(IDENTITY, file, wrong)
    if breakage in ("typing_error_in_the_exclusion", "typing_error_in_both"):
        change(SYSTEM, file, wrong)
    monkeypatch.setitem(globals(), "jobs", lambda: broken)
    message = {
        "no_job": "no job of their own", "in_both": "in several jobs", "in_none": "in no job",
        "typing_error_in_the_job": "in no job", "typing_error_in_the_exclusion": "in several jobs",
    }
    if breakage == "typing_error_in_both":
        test_every_system_test_file_runs_in_exactly_one_job()  # It still has a job: the remainder.
    else:
        with pytest.raises(AssertionError, match=message[breakage]):
            test_every_system_test_file_runs_in_exactly_one_job()
    if breakage.startswith("typing_error"):
        with pytest.raises(AssertionError, match="nothing is named"):
            test_every_path_and_exclusion_of_these_jobs_names_an_existing_file()


@pytest.mark.parametrize("breakage", ["no_job", "in_both", "in_none", "one_left_behind"])
def test_the_chats_split_checks_fail_when_the_workflow_is_broken(breakage, monkeypatch):
    """The wrong splits of #1118. The last one still runs every file exactly once."""
    real = jobs()
    exclusion = f"--ignore-glob='{CHAT_FILES}*'"
    path = f" {CHAT_FILES}*"
    assert real[SYSTEM].count(exclusion) == 1 and real[CHATS].count(path) == 1
    broken = dict(real)
    if breakage == "no_job":
        del broken[CHATS]
    elif breakage == "in_both":
        broken[SYSTEM] = broken[SYSTEM].replace(exclusion, "")
    elif breakage == "in_none":
        broken[CHATS] = broken[CHATS].replace(path, " tests/integration/test_own_chat_nothing*")
    else:
        broken[SYSTEM] = broken[SYSTEM].replace(exclusion, f"--ignore-glob='{CHAT_FILES}_*'")
        broken[CHATS] = broken[CHATS].replace(path, f" {CHAT_FILES}_*")
    monkeypatch.setitem(globals(), "jobs", lambda: broken)
    if breakage == "one_left_behind":
        test_every_system_test_file_runs_in_exactly_one_job()
        with pytest.raises(AssertionError):
            test_the_chats_job_runs_exactly_the_files_about_the_mark_of_own_chats()
        return
    message = {"no_job": "no job of their own", "in_both": "in several jobs", "in_none": "in no job"}
    with pytest.raises(AssertionError, match=message[breakage]):
        test_every_system_test_file_runs_in_exactly_one_job()


@pytest.mark.parametrize("label, name", [("Mentions", "early_mentions"), ("Answers", "finished_answer")],
                         ids=["mentions", "answers"])
@pytest.mark.parametrize("breakage", ["swapped", "a_later_file", "back_in_the_remainder", "together_again"])
def test_the_check_of_the_mentions_and_answers_jobs_fails_when_a_file_moves(breakage, label, name, monkeypatch):
    """Each of these still runs every file exactly once, so only that check can notice."""
    real = jobs()
    file = f"tests/integration/test_worker_{name}.py"
    (own,) = [name for name in worker_jobs(real) if file in pytest_command(real[name]).split()]
    (rest,) = [name for name in worker_jobs(real) if shell_ignored(real[name])]
    other = "tests/integration/test_worker_" + ("background.py" if breakage == "a_later_file" else "memory.py")
    broken = dict(real)
    for job in (own, rest):
        assert broken[job].count(file) == 1, job
        if breakage == "swapped":
            broken[job] = broken[job].replace(file, other)
        elif breakage == "a_later_file":
            broken[job] = broken[job].replace(file, f"{file}{':' if job == rest else ' '}{other}")
        elif breakage == "back_in_the_remainder":
            broken[job] = re.sub(rf":{re.escape(file)}|{re.escape(file)}:?", "", broken[job])
    if breakage == "together_again":
        pair = {"linux-st-workers-mentions": "early_mentions", ANSWERS: "finished_answer"}
        (neighbour, its_file), = [(job, f"tests/integration/test_worker_{kept}.py")
                                  for job, kept in pair.items() if job != own]
        broken[own] = broken[own].replace(file, "")
        broken[neighbour] = broken[neighbour].replace(its_file, f"{its_file} {file}")
    monkeypatch.setitem(globals(), "jobs", lambda: broken)
    test_every_system_test_file_runs_in_exactly_one_job()
    with pytest.raises(AssertionError):
        test_the_mentions_and_answers_jobs_run_exactly_one_file_each(label, name)


@pytest.mark.parametrize("file", NOTICE_FILES)
@pytest.mark.parametrize("breakage", ["back_in_the_remainder", "in_lifecycle", "a_later_file"])
def test_the_check_of_the_notices_job_fails_when_its_files_change(breakage, file, monkeypatch):
    """Each of these still runs every file exactly once, so only that check can notice."""
    broken = dict(jobs())
    (rest,) = [name for name in worker_jobs(broken) if shell_ignored(broken[name])]
    assert broken[rest].count(file) == broken[NOTICES].count(file) == 1
    if breakage == "a_later_file":
        other = "tests/integration/test_worker_memory.py"
        broken[NOTICES] = broken[NOTICES].replace(file, f"{file} {other}")
        broken[rest] = broken[rest].replace(file, f"{file}:{other}")
    else:
        broken[NOTICES] = broken[NOTICES].replace(file, "")
        if breakage == "in_lifecycle":
            first = "tests/integration/test_worker_approval.py"
            broken["linux-st-workers-lifecycle"] = broken["linux-st-workers-lifecycle"].replace(
                first, f"{first} {file}")
        else:
            broken[rest] = broken[rest].replace(f"{file}:", "")
    monkeypatch.setitem(globals(), "jobs", lambda: broken)
    test_every_system_test_file_runs_in_exactly_one_job()
    with pytest.raises(AssertionError):
        test_the_notices_job_runs_exactly_its_files()


@pytest.mark.parametrize("breakage", ["back_in_the_remainder", "in_lifecycle", "a_later_file"])
def test_the_check_of_the_local_errors_job_fails_when_its_file_changes(breakage, monkeypatch):
    """Each of these still runs every file exactly once, so only that check can notice."""
    broken, file = dict(jobs()), LOCAL_ERROR_FILE
    (rest,) = [name for name in worker_jobs(broken) if shell_ignored(broken[name])]
    assert broken[rest].count(file) == broken[LOCAL_ERRORS].count(file) == 1
    other = "tests/integration/test_worker_memory.py"
    if breakage == "a_later_file":
        broken[LOCAL_ERRORS] = broken[LOCAL_ERRORS].replace(file, f"{file} {other}")
        broken[rest] = broken[rest].replace(file, f"{file}:{other}")
    elif breakage == "in_lifecycle":
        # The two jobs swap a file, so that the new job still runs one.
        first = "tests/integration/test_worker_approval.py"
        broken["linux-st-workers-lifecycle"] = broken["linux-st-workers-lifecycle"].replace(first, file)
        broken[LOCAL_ERRORS] = broken[LOCAL_ERRORS].replace(file, first)
    else:
        broken[LOCAL_ERRORS] = broken[LOCAL_ERRORS].replace(file, other)
        broken[rest] = broken[rest].replace(file, other)
    monkeypatch.setitem(globals(), "jobs", lambda: broken)
    test_every_system_test_file_runs_in_exactly_one_job()
    with pytest.raises(AssertionError):
        test_the_local_errors_job_runs_exactly_its_file()


@pytest.mark.parametrize("breakage", ["back_in_the_remainder", "both_moved", "both_in_notices"])
def test_the_check_of_the_outage_files_fails_when_they_share_a_job(breakage, monkeypatch):
    """Each of these still runs every file exactly once, so only that check can notice."""
    broken = dict(jobs())
    launch, turn = (f"tests/integration/test_worker_{name}_outage.py" for name in ("launch", "turn"))
    (own,) = [name for name in worker_jobs(broken) if launch in pytest_command(broken[name]).split()]
    (rest,) = [name for name in worker_jobs(broken) if shell_ignored(broken[name])]
    for name, file in ((own, launch), (NOTICES, turn), (rest, launch), (rest, turn)):
        assert broken[name].count(file) == 1, (name, file)
    if breakage == "both_moved":
        broken[NOTICES] = broken[NOTICES].replace(turn, "")
        broken[own] = broken[own].replace(launch, f"{launch} {turn}")
    elif breakage == "both_in_notices":
        broken[own] = broken[own].replace(launch, "")
        broken[NOTICES] = broken[NOTICES].replace(turn, f"{turn} {launch}")
    else:
        for name, file in ((own, launch), (NOTICES, turn)):
            broken[name] = broken[name].replace(file, "")
            broken[rest] = broken[rest].replace(f"{file}:", "")
    monkeypatch.setitem(globals(), "jobs", lambda: broken)
    test_every_system_test_file_runs_in_exactly_one_job()
    together = [name for name in worker_jobs(broken)
                if all(covers(pytest_command(broken[name]), file, tuple(shell_ignored(broken[name])))
                       for file in (launch, turn))]
    assert len(together) == 1
    with pytest.raises(AssertionError):
        test_the_two_long_outage_files_do_not_share_a_job()
