"""Performance children report exactly their own result and leave no processes."""

import asyncio
import io
import json
import os
import subprocess
import sys
import time
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from tests._env import minimal_env
from tests.scenarios import _results
from tests.scenarios.perf import __main__ as perf

# The intermediate process exits before cleanup, so chasing parent PIDs is insufficient.
HELPER = """
import subprocess
import sys
from pathlib import Path
from tests._env import minimal_env

child = subprocess.Popen(
    [sys.executable, "-c", "import time; time.sleep(300)"], env=minimal_env()
)
Path(sys.argv[1]).write_text(str(child.pid))
"""


def _linux_zombie(pid):
    try:
        stat = Path(f"/proc/{pid}/stat").read_bytes()
    except OSError:
        return False  # Fall back to the signal check if procfs is unavailable.
    return stat.rpartition(b") ")[2].startswith(b"Z ")


def _alive(pid):
    if os.name == "nt":
        listing = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/NH", "/FO", "CSV"],
            capture_output=True,
            text=True,
            errors="replace",
            check=True,
            env=minimal_env(),
        )
        return f'"{pid}"' in listing.stdout
    if sys.platform == "linux" and _linux_zombie(pid):
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


@pytest.mark.parametrize("hang", [False, True])
def test_stopping_a_benchmark_takes_its_grandchild_with_it(tmp_path, hang):
    marker = tmp_path / "grandchild.pid"
    # The benchmark starts the helper, which exits leaving a sleeping grandchild.
    script = """
import subprocess
import sys
import time
from tests._env import minimal_env

subprocess.run([sys.executable, "-c", sys.argv[1], sys.argv[2]], check=True, env=minimal_env())
if sys.argv[3] == "hang":
    time.sleep(300)
"""
    argv = [
        sys.executable,
        "-c",
        script,
        HELPER,
        str(marker),
        "hang" if hang else "exit",
    ]
    with (
        (tmp_path / "log").open("wb") as handle,
        perf._spawn(argv, handle, minimal_env()) as proc,
    ):
        if hang:
            deadline = time.monotonic() + 30
            while not marker.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            with pytest.raises(subprocess.TimeoutExpired):
                proc.wait(timeout=0.2)
        else:
            assert proc.wait(timeout=30) == 0
        pid = int(marker.read_text())
        assert _alive(pid), "the grandchild should be running before the stop"
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and _alive(pid):
        time.sleep(0.1)
    assert not _alive(pid), "a grandchild survived the stop"


def test_child_env_only_passes_required_settings(monkeypatch, tmp_path):
    for name in (
        "TEAMUP_SCENARIO_ONLY",
        "TEAMUP_SCENARIO_EXCLUDE",
        "GITHUB_TOKEN",
        "TEAMUP_MODEL_WORKER_TOKEN",
        "TEAMUP_UNKNOWN",
    ):
        monkeypatch.setenv(name, "unwanted")
    for name in (
        "TEAMUP_SHA",
        "TEAMUP_HOST",
        "PYTHONUTF8",
        "TEAMUP_SCENARIO_TMPDIR",
        "PLAYWRIGHT_BROWSERS_PATH",
    ):
        monkeypatch.setenv(name, "example")
    monkeypatch.setenv("PYTHONIOENCODING", "ascii")
    env = perf.child_env(tmp_path)
    assert env["PYTHONIOENCODING"] == "utf-8"
    assert "unwanted" not in env.values()
    assert env["HOME"] == str(tmp_path)
    assert sum(value == "example" for value in env.values()) == 5


@pytest.mark.parametrize("ids", [[], ["NP-02"], ["NP-01", "NP-02"]])
def test_wrong_child_rows_cannot_pass(tmp_path, ids):
    out = tmp_path / "child.json"
    rows = [_results.scenario_entry(key, "sample", "pass", 0) for key in ids]
    _results.write(out, _results.document("nightly", None, rows, []))
    status, detail, _, runner_detail, _ = perf._read_child(out, "NP-01", "nightly", 0)
    assert status == "error" and "child" in detail and runner_detail


def test_child_exit_cannot_be_hidden_by_checkpoint(tmp_path):
    out = tmp_path / "child.json"
    rows = [_results.scenario_entry("NP-01", "sample", "pass", 0)]
    _results.write(out, _results.document("nightly", None, rows, []))
    assert perf._read_child(out, "NP-01", "nightly", 17)[0] == "error"


def test_informational_children_keep_different_verdicts(
    monkeypatch, tmp_path, inline_perf_children
):
    calls = []

    async def passes(ws, quick, profile):
        calls.append("pass")
        return []

    async def fails(ws, quick, profile):
        calls.append("fail")
        raise AssertionError("deliberate")

    monkeypatch.setattr(
        perf,
        "benchmark_registry",
        lambda _: {
            "NP-01": ("good", passes),
            "NP-02": ("bad", fails),
            "NP-03": ("unused", fails),
        },
    )
    monkeypatch.setenv("TEAMUP_SCENARIO_ONLY", "NP-01,NP-02,NS-55")

    out = tmp_path / "perf.json"
    assert perf.main(["--out", str(out)]) == 1
    rows = json.loads(out.read_text())["scenarios"]
    assert [(row["id"], row["status"]) for row in rows] == [
        ("NP-01", "pass"),
        ("NP-02", "fail"),
    ]
    assert calls == ["pass", "fail"]


def test_budget_caps_running_child_and_preserves_remaining_rows(monkeypatch, tmp_path):
    clock = [0.0]
    waits = []

    @contextmanager
    def hang(argv, handle, env):
        def wait(timeout):
            waits.append(timeout)
            clock[0] += timeout
            raise subprocess.TimeoutExpired(argv, timeout)

        yield SimpleNamespace(wait=wait)

    monkeypatch.setattr(perf, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(perf, "_spawn", hang)
    monkeypatch.setattr(
        perf,
        "benchmark_registry",
        lambda _: {"NP-01": ("first", None), "NP-02": ("second", None)},
    )
    out = tmp_path / "perf.json"
    assert perf.main(["--out", str(out), "--budget", "90"]) == 1
    first, second = json.loads(out.read_text())["scenarios"]
    assert waits == [90]
    assert first["status"] == second["status"] == "error"
    assert first["duration_s"] == 90
    assert "remaining budget" in first["detail"]
    assert "before this benchmark started" in second["detail"]


@pytest.mark.parametrize("suite,limit", [("nightly", 720), ("weekly", 1200)])
def test_batching_guard_covers_all_three_loads_and_setup(suite, limit):
    assert perf.benchmark_limit("NP-28", suite) == perf._stack.allow(limit)


def test_windows_gets_longer_limits(monkeypatch):
    monkeypatch.setattr(perf._stack.os, "name", "posix")
    linux = [perf.benchmark_limit(id_, "nightly") for id_ in ("NP-01", "NP-19")]
    assert linux == [600, 1800]
    monkeypatch.setattr(perf._stack.os, "name", "nt")
    windows = [perf.benchmark_limit(id_, "nightly") for id_ in ("NP-01", "NP-19")]
    assert windows == [2 * limit for limit in linux]


def test_invalid_metric_cannot_break_parent_summary(tmp_path):
    out = tmp_path / "child.json"
    rows = [_results.scenario_entry("NP-01", "sample", "pass", 0)]
    _results.write(out, _results.document("nightly", None, rows, [{}]))
    assert perf._read_child(out, "NP-01", "nightly", 0)[0] == "error"


def test_parent_rejects_conflicting_selection(monkeypatch, tmp_path):
    monkeypatch.setenv("TEAMUP_SCENARIO_ONLY", "NP-01,NP-02")
    monkeypatch.setenv("TEAMUP_SCENARIO_EXCLUDE", "NP-02")
    with pytest.raises(SystemExit) as exc:
        perf.main(["--out", str(tmp_path / "perf.json")])
    assert exc.value.code == 2


def test_child_ignores_both_parent_lists(monkeypatch, tmp_path):
    async def passes(ws, quick, profile):
        return []

    monkeypatch.setenv("TEAMUP_SCENARIO_ONLY", "NP-01")
    monkeypatch.setenv("TEAMUP_SCENARIO_EXCLUDE", "NP-02")
    monkeypatch.setattr(
        perf, "benchmark_registry", lambda _: {"NP-02": ("chosen", passes)}
    )
    out = tmp_path / "child.json"
    assert perf.main(["--child", "--only", "NP-02", "--out", str(out)]) == 0
    (row,) = json.loads(out.read_text())["scenarios"]
    assert row["id"] == "NP-02" and row["status"] == "pass"


@pytest.mark.parametrize("outcome", ["exit", "timeout", "pass"])
def test_only_failed_children_print_the_last_line_after_stop(
    tmp_path, monkeypatch, capsys, outcome
):
    @contextmanager
    def spawn(argv, handle, env):
        def wait(timeout):
            handle.write(b"discard-me" + b"x" * 4100 + b"\n::warning::last line\n")
            if outcome == "timeout":
                raise subprocess.TimeoutExpired(argv, timeout)
            if outcome == "exit":
                return 2
            rows = [_results.scenario_entry("NP-01", "sample", "pass", 0)]
            _results.write(
                tmp_path / "NP-01.json", _results.document("nightly", None, rows, [])
            )
            return 0

        yield SimpleNamespace(wait=wait)
        assert not capsys.readouterr().out

    monkeypatch.setattr(perf, "_spawn", spawn)
    status, detail, *_ = perf.run_in_child("NP-01", "nightly", False, tmp_path, 10)
    output = capsys.readouterr().out
    assert "discard-me" not in output and "last line" not in detail
    if outcome == "pass":
        assert status == "pass" and not output
    else:
        assert status == "error" and "NP-01 | ::warning::last line" in output
        assert f"NP-01 | {detail}" in output


@pytest.mark.parametrize("id_", ["NP-22", "NP-23", "NP-24", "NP-25", "NP-26", "NP-29"])
def test_sensitive_workspace_logs_stay_private(tmp_path, capsys, id_):
    log = tmp_path / "private.log"
    log.write_text("private body")
    perf._failure_log(id_, "fail", "NP-29 seed=123 AssertionError at test:1", log)
    output = capsys.readouterr().out
    assert "private body" not in output
    assert ("seed=123" in output) == (id_ == "NP-29")


def test_sanitized_failure_cannot_emit_workflow_commands(tmp_path, capsys):
    perf._failure_log(
        "NP-29", "fail", "NP-29 seed=123\n::error::synthetic", tmp_path / "private"
    )
    assert capsys.readouterr().out.splitlines() == ["NP-29 | NP-29 seed=123"]


def test_failure_prints_reason_and_bounded_utf8_tail(tmp_path, capsys):
    log = tmp_path / "child.log"
    log.write_text(
        "old line\n" * 70 + "期望值" * 1800 + "\nTraceback (most recent call last):\n",
        encoding="utf-8",
    )
    perf._failure_log("NP-01", "error", "budget exhausted", log)
    output = capsys.readouterr().out
    assert "NP-01 | budget exhausted" in output
    assert "NP-01 | Traceback (most recent call last):" in output
    assert "old line" not in output
    assert len(output.splitlines()) <= 49
    assert len(output.encode("utf-8")) <= 4500


@pytest.mark.parametrize("id_", ["NP-22", "NP-29"])
def test_private_failure_only_allows_runner_diagnostic(tmp_path, capsys, id_):
    log = tmp_path / "private.log"
    log.write_text("private log")
    perf._failure_log(id_, "error", "private detail", log)
    assert not capsys.readouterr().out
    perf._failure_log(
        id_, "error", "child reported invalid metrics", log, runner_detail=True
    )
    assert capsys.readouterr().out == f"{id_} | child reported invalid metrics\n"


def test_parent_handles_ascii_output(monkeypatch, tmp_path):
    buffer = io.BytesIO()
    stream = io.TextIOWrapper(buffer, encoding="ascii", errors="strict")
    monkeypatch.setattr(sys, "stdout", stream)
    monkeypatch.setattr(perf, "benchmark_registry", lambda _: {})
    assert perf.main(["--out", str(tmp_path / "期望值.json")]) == 0
    stream.flush()
    assert b"\\u671f" in buffer.getvalue()


@pytest.mark.parametrize("state,alive", [(b"Z", False), (b"S", True)])
def test_linux_process_liveness_distinguishes_zombies(monkeypatch, state, alive):
    monkeypatch.setattr(
        Path, "read_bytes", lambda _: b"12 (name ) with spaces) " + state + b" 1"
    )
    assert _linux_zombie(12) is not alive


@pytest.mark.parametrize("suffix", ["", "\nfinal marker\n"])
def test_long_final_log_record_keeps_its_utf8_suffix(tmp_path, capsys, suffix):
    log = tmp_path / "child.log"
    log.write_text("字" * 6000 + "終" + suffix, encoding="utf-8")
    perf._failure_log("NP-01", "error", "stopped", log)
    lines = capsys.readouterr().out.splitlines()
    assert any(line.endswith("字終") for line in lines)
    assert all(line.startswith("NP-01 | ") for line in lines)
    assert len("\n".join(lines).encode("utf-8")) < 4100
    if suffix:
        assert lines[-1] == "NP-01 | final marker"


def test_only_running_out_of_time_counts_as_too_slow():
    from tests.scenarios import _stack
    from tests.scenarios.perf.benchmarks import BenchmarkFailure, ran_out_of_time

    def caused_by(error, cause):
        error.__cause__ = cause
        return error

    late, wrong = TimeoutError(), AssertionError("wrong answer")
    for error in (
        late,
        httpx.ReadTimeout("slow"),
        _stack.WaitTimeout("Timed out after 20s"),
        subprocess.TimeoutExpired("client", 30),
        BenchmarkFailure("late", [], too_slow=True),
        caused_by(BenchmarkFailure("late", []), late),
        caused_by(RuntimeError("late"), httpx.ConnectTimeout("slow")),
        ExceptionGroup("late", [late, ExceptionGroup("more", [late])]),
    ):
        assert ran_out_of_time(error), error
    for error in (
        wrong,
        RuntimeError("crash"),
        httpx.ConnectError("refused"),
        BenchmarkFailure("wrong", []),
        caused_by(BenchmarkFailure("wrong", []), wrong),
        ExceptionGroup("both", [late, wrong]),
        caused_by(BenchmarkFailure("both", []), ExceptionGroup("both", [late, wrong])),
    ):
        assert not ran_out_of_time(error), error
    # A wrong answer found while handling a timeout is still a wrong answer.
    try:
        try:
            raise late
        except TimeoutError:
            raise wrong
    except AssertionError as error:
        assert not ran_out_of_time(error)


@pytest.mark.parametrize(
    ("status", "failure", "kept"),
    [("fail", "too_slow", "too_slow"), ("fail", None, None), ("error", "odd", None), ("pass", "too_slow", None)],
)
def test_the_runner_keeps_only_a_known_reason(tmp_path, status, failure, kept):
    rows = [_results.scenario_entry("NP-01", "sample", status, 0, failure=failure)]
    out = tmp_path / "out.json"
    _results.write(out, _results.document("nightly", None, rows, []))
    assert perf._read_child(out, "NP-01", "nightly", 0)[0::4] == (status, kept)


@pytest.mark.parametrize(
    ("row", "kept"),
    [
        (("error", perf.UNFINISHED, None), "too_slow"),
        (("fail", "late", "too_slow"), "too_slow"),
        (("pass", "", None), "too_slow"),
        (("fail", "private wrong answer", None), None),
        (("error", "private crash", None), None),
        (None, "too_slow"),
    ],
)
def test_a_child_stopped_at_its_limit_keeps_an_earlier_failure(
    tmp_path, monkeypatch, capsys, row, kept
):
    @contextmanager
    def spawn(argv, handle, env):
        def wait(timeout):
            if row:
                status, detail, failure = row
                entry = _results.scenario_entry(
                    "NP-22", "sample", status, 0, detail, failure=failure
                )
                document = _results.document("weekly", None, [entry], [])
                _results.write(tmp_path / "NP-22.json", document)
            raise subprocess.TimeoutExpired(argv, timeout)

        yield SimpleNamespace(wait=wait)

    monkeypatch.setattr(perf, "_spawn", spawn)
    status, detail, _, _, failure = perf.run_in_child(
        "NP-22", "weekly", False, tmp_path, 10
    )
    assert (status, failure) == ("error", kept)
    assert "private" not in detail + capsys.readouterr().out


@pytest.mark.parametrize(
    "fault",
    [
        "unreadable",
        "wrong suite",
        "wrong ID",
        "no rows",
        "extra row",
        "invalid metrics after wrong answer",
        "invalid metrics after pass",
        "invalid status",
        "failure with placeholder text",
    ],
)
def test_timeout_cannot_excuse_invalid_output(tmp_path, monkeypatch, capsys, fault):
    row = _results.scenario_entry("NP-22", "sample", "fail", 1, "private wrong answer")
    doc = _results.document("weekly", None, [row], [])
    if fault == "wrong suite":
        doc["suite"] = "nightly"
    elif fault == "wrong ID":
        row["id"] = "NP-23"
    elif fault == "no rows":
        doc["scenarios"] = []
    elif fault == "extra row":
        doc["scenarios"].append(row)
    elif fault == "invalid metrics after pass":
        row.update(status="pass", detail="")
        doc["metrics"] = [{}]
    elif fault == "invalid metrics after wrong answer":
        doc["metrics"] = [{}]
    elif fault == "invalid status":
        row["status"] = "unknown"
    elif fault == "failure with placeholder text":
        row["detail"] = perf.UNFINISHED

    @contextmanager
    def spawn(argv, handle, env):
        def wait(timeout):
            out = tmp_path / "NP-22.json"
            if fault == "unreadable":
                out.write_bytes(b"private incomplete JSON")
            else:
                _results.write(out, doc)
            raise subprocess.TimeoutExpired(argv, timeout)

        yield SimpleNamespace(wait=wait)

    monkeypatch.setattr(perf, "_spawn", spawn)
    status, detail, _, _, failure = perf.run_in_child(
        "NP-22", "weekly", False, tmp_path, 10
    )
    assert (status, failure) == ("error", None)
    assert "private" not in detail + capsys.readouterr().out


@pytest.mark.parametrize("violation", [None, "two leaders"])
def test_running_out_of_time_does_not_hide_a_recorded_violation(monkeypatch, violation):
    from tests.scenarios.perf import leadership_churn as churn
    from tests.scenarios.perf.benchmarks import BenchmarkFailure, ran_out_of_time

    @asynccontextmanager
    async def server(*_args, **_kwargs):
        yield SimpleNamespace(client=None)

    async def admin(_self):
        return None

    async def populate(self):
        if violation:
            self.violate(violation)
        raise TimeoutError

    monkeypatch.setattr(churn, "FocusedServer", server)
    monkeypatch.setattr(churn, "FocusedApi", lambda _client: None)
    monkeypatch.setattr(churn.Crew, "admin", admin)
    monkeypatch.setattr(churn.Churn, "populate", populate)
    with pytest.raises(BenchmarkFailure) as caught:
        asyncio.run(churn.leadership_churn(None, True, "nightly"))
    assert "did not finish within" in str(caught.value)
    assert (violation or "") in str(caught.value)
    assert ran_out_of_time(caught.value) is (violation is None)
