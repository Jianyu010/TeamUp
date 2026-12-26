"""File-level concurrency, durability and recovery for the deployment ledger."""

import errno
import json
import multiprocessing
import os
import stat
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from teamup_core.reconciliation_ledger import (
    ReconciliationLedger,
    ReconciliationLedgerError,
    load_and_verify_ledger,
)

from tests._env import PROCESS_START_TIMEOUT, minimal_env


def append(writer, number):
    return writer.append("account_disabled", {"account": number}, "2026-12-19T00:00:00Z")


def read(path):
    return load_and_verify_ledger(path, expected_deployment_id="pilot")


def compete(path, barrier, number):
    writer = ReconciliationLedger(path, "pilot")
    barrier.wait(timeout=20)
    append(writer, number)


def test_concurrent_processes_and_long_lived_writers(tmp_path):
    path = tmp_path / "nested" / "ledger"
    a = ReconciliationLedger(path, "pilot")
    b = ReconciliationLedger(path, "pilot")
    ctx = multiprocessing.get_context("spawn")
    barrier = ctx.Barrier(2)
    workers = [ctx.Process(target=compete, args=(path, barrier, n)) for n in (1, 2)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(timeout=25)
        if worker.is_alive():
            worker.kill()
            worker.join()
        assert worker.exitcode == 0
    assert append(a, 3).seq == 3
    assert append(b, 4).seq == 4
    assert sorted(e.payload["account"] for e in read(path)) == [1, 2, 3, 4]


def test_interrupted_and_short_writes(tmp_path, monkeypatch):
    path = tmp_path / "ledger"
    write = os.write
    interrupted = False

    def short(fd, data):
        nonlocal interrupted
        if not interrupted:
            interrupted = True
            raise InterruptedError
        return write(fd, data[:11])

    monkeypatch.setattr(os, "write", short)
    entry = append(ReconciliationLedger(path, "pilot"), 1)
    assert read(path) == [entry]


def test_reader_and_constructor_wait_for_complete_record(tmp_path, monkeypatch):
    path = tmp_path / "ledger"
    writer = ReconciliationLedger(path, "pilot")
    started = threading.Event()
    release = threading.Event()
    readers = threading.Barrier(3)
    write = os.write

    def pause(fd, data):
        count = write(fd, data[:10])
        started.set()
        assert release.wait(5)
        return count

    def observe(construct):
        readers.wait(timeout=5)
        if construct:
            ReconciliationLedger(path, "pilot")
        return read(path)

    with ThreadPoolExecutor(max_workers=3) as pool:
        monkeypatch.setattr(os, "write", pause)
        result = pool.submit(append, writer, 1)
        try:
            assert started.wait(5)
            pending = [pool.submit(observe, flag) for flag in (True, False)]
            readers.wait(timeout=5)
            for future in pending:
                with pytest.raises(TimeoutError):
                    future.result(timeout=0.1)
        finally:
            release.set()
        for future in pending:
            assert future.result() == [result.result()]


@pytest.mark.parametrize("partial", [False, True])
def test_failed_write_never_advances_cached_state(tmp_path, monkeypatch, partial):
    path = tmp_path / "ledger"
    writer = ReconciliationLedger(path, "pilot")
    write = os.write

    def fail(fd, data):
        if not partial:
            return 0
        if os.fstat(fd).st_size == 0:
            return write(fd, data[:5])
        raise OSError(errno.ENOSPC, "disk full")

    with monkeypatch.context() as patch:
        patch.setattr(os, "write", fail)
        with pytest.raises(OSError):
            append(writer, 1)
    assert path.read_bytes() == b""
    assert append(writer, 2).seq == 1


@pytest.mark.parametrize("directory", [False, True] if os.name == "posix" else [False])
def test_sync_failure_and_retry(tmp_path, monkeypatch, directory):
    path = tmp_path / "nested" / "ledger"
    writer = ReconciliationLedger(path, "pilot")
    sync = os.fsync
    failed = []

    def fault(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode) == directory:
            failed.append(True)
            raise OSError(errno.EIO, "sync failed")
        sync(fd)

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", fault)
        with pytest.raises(OSError):
            append(writer, 1)
        if directory:
            with pytest.raises(OSError):
                append(writer, 2)
    assert failed
    existing = read(path)
    entry = append(writer, 3)
    assert entry.seq == len(existing) + 1
    assert read(path) == [*existing, entry]


@pytest.mark.parametrize("damage", ["newline", "digest", "deployment", "sequence"])
def test_reverify_on_open_and_before_append(tmp_path, damage):
    path = tmp_path / "ledger"
    writer = ReconciliationLedger(path, "pilot")
    entry = append(writer, 1)
    raw = path.read_bytes()
    damaged = {
        "newline": raw.rstrip(b"\n"),
        "digest": raw.replace(entry.digest.encode(), b"invalid"),
        "deployment": raw.replace(b"pilot", b"other"),
        "sequence": raw.replace(b'"seq":1', b'"seq":2'),
    }[damage]
    path.write_bytes(damaged)
    with pytest.raises(ReconciliationLedgerError):
        read(path)
    with pytest.raises(ReconciliationLedgerError):
        ReconciliationLedger(path, "pilot")
    with pytest.raises(ReconciliationLedgerError):
        append(writer, 2)
    assert path.read_bytes() == damaged


def test_shared_instance_serializes_threads(tmp_path):
    path = tmp_path / "ledger"
    writer = ReconciliationLedger(path, "pilot")
    barrier = threading.Barrier(4)

    def compete_in_thread(number):
        barrier.wait(timeout=10)
        return append(writer, number)

    with ThreadPoolExecutor(max_workers=4) as pool:
        receipts = list(pool.map(compete_in_thread, range(4)))
    assert sorted(e.seq for e in receipts) == [1, 2, 3, 4]
    assert sorted(receipts, key=lambda e: e.seq) == read(path)


@pytest.mark.parametrize(("payload", "timestamp"), [
    ({"item": "sensitive-value"}, 123),
    (["sensitive-value"], "now"),
    ({"nested": [{2: "sensitive-value", 10: "other"}]}, "now"),
    ({"nested": {1: "sensitive-value"}}, "now"),
    ({"nested": ("sensitive-value",)}, "now"),
    ({"sensitive-value": float("nan")}, "now"),
    ({"sensitive-value": float("inf")}, "now"),
    ({"sensitive-value": object()}, "now"),
])
def test_invalid_append_preserves_prefix_and_sequence(tmp_path, payload, timestamp):
    path = tmp_path / "ledger"
    writer = ReconciliationLedger(path, "pilot")
    first = append(writer, 1)
    prefix = path.read_bytes()
    with pytest.raises(ValueError) as failure:
        writer.append("membership_revoked", payload, timestamp)
    assert "sensitive-value" not in str(failure.value)
    assert path.read_bytes() == prefix
    second = append(writer, 2)
    assert second.seq == 2
    assert read(path) == [first, second]


def test_append_returns_snapshot_of_verified_bytes(tmp_path):
    path = tmp_path / "ledger"
    payload = {"nested": [{"id": "before", "count": 3, "active": False}]}
    entry = ReconciliationLedger(path, "pilot").append("membership_revoked", payload, "now")
    payload["nested"][0]["id"] = "after"
    assert read(path) == [entry]


def test_existing_ledger_requires_directory_sync_on_first_append(tmp_path, monkeypatch):
    path = tmp_path / "ledger"
    first = append(ReconciliationLedger(path, "pilot"), 1)
    writer = ReconciliationLedger(path, "pilot")
    sync = os.fsync
    directories = []

    def fault(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            directories.append(True)
            raise OSError(errno.EIO, "directory sync failed")
        sync(fd)

    if os.name != "posix":
        monkeypatch.setattr(os, "fsync", fault)
        second = append(writer, 2)
        assert read(path) == [first, second]
        assert not directories
        return
    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", fault)
        for _ in range(2):
            with pytest.raises(OSError):
                append(writer, 2)
            assert read(path) == [first]
    assert len(directories) == 2
    assert append(writer, 2).seq == 2
    monkeypatch.setattr(os, "fsync", fault)
    assert append(writer, 3).seq == 3


def fail_append(patch, point, error, *, undo=None):
    """Make the next append fail at ``point``, and with ``undo`` what takes it back too."""
    write, sync = os.write, os.fsync
    written = []

    def faulty_write(fd, data):
        if point == "nothing written" or (point == "partial" and written):
            raise error
        if point == "no progress" and written:
            return 0
        written.append(True)
        return write(fd, data if point == "fsync" else data[:40])

    def faulty_sync(fd):
        if written and written.pop():
            raise error
        sync(fd)

    patch.setattr(os, "write", faulty_write)
    if point == "fsync":
        patch.setattr(os, "fsync", faulty_sync)
    if undo is not None:
        def faulty_truncate(_fd, _size):
            raise undo
        patch.setattr(os, "ftruncate", faulty_truncate)


@pytest.mark.parametrize("kept", [0, 2])
@pytest.mark.parametrize("error", [OSError(errno.ENOSPC, "disk full"), KeyboardInterrupt("stop")])
@pytest.mark.parametrize("point", ["nothing written", "partial", "no progress", "fsync"])
def test_a_failed_append_leaves_the_ledger_as_it_was(tmp_path, monkeypatch, kept, error, point):
    path = tmp_path / "ledger"
    writer = ReconciliationLedger(path, "pilot")
    for number in range(kept):
        append(writer, number)
    before = path.read_bytes() if kept else b""
    with monkeypatch.context() as patch:
        fail_append(patch, point, error)
        with pytest.raises((OSError, KeyboardInterrupt)) as raised:
            append(writer, 7)
    if point == "no progress":
        assert "made no progress" in str(raised.value)
    else:
        assert raised.value is error
    assert path.read_bytes() == before
    assert ReconciliationLedger(path, "pilot").path == path
    entry = append(writer, 8)
    assert entry.seq == kept + 1
    assert read(path)[kept:] == [entry]


@pytest.mark.parametrize(("error", "undo"), [
    (OSError(errno.ENOSPC, "disk full"), OSError(errno.EIO, "cannot cut")),
    (KeyboardInterrupt("disk full"), OSError(errno.EIO, "cannot cut")),
    (OSError(errno.ENOSPC, "disk full"), KeyboardInterrupt("cannot cut")),
], ids=["errors", "interrupt", "interrupt while undoing"])
def test_a_line_that_cannot_be_taken_back_is_reported_and_blocks(
    tmp_path, monkeypatch, error, undo
):
    path = tmp_path / "ledger"
    writer = ReconciliationLedger(path, "pilot")
    append(writer, 1)
    before = path.read_bytes()
    with monkeypatch.context() as patch:
        fail_append(patch, "partial", error, undo=undo)
        with pytest.raises((OSError, KeyboardInterrupt)) as raised:
            append(writer, 2)
    if isinstance(raised.value, OSError):
        assert raised.value.errno == errno.ENOSPC
        assert raised.value.__cause__ is undo and undo.__context__ is error
        said = str(raised.value)
    else:
        assert raised.value in (error, undo)
        [said] = raised.value.__notes__
    stopped = KeyboardInterrupt in (type(error), type(undo))
    assert isinstance(raised.value, KeyboardInterrupt) == stopped
    assert "disk full" in said and "cannot cut" in said and path.name in said
    assert len(path.read_bytes()) == len(before) + 40
    with pytest.raises(ReconciliationLedgerError, match="unterminated entry"):
        append(writer, 3)
    with pytest.raises(ReconciliationLedgerError, match="unterminated entry"):
        read(path)


def test_a_cut_that_the_disk_does_not_confirm_is_reported(tmp_path, monkeypatch):
    path = tmp_path / "ledger"
    writer = ReconciliationLedger(path, "pilot")
    append(writer, 1)
    before = path.read_bytes()
    sizes = []

    def broken(fd):
        sizes.append(os.fstat(fd).st_size)
        raise OSError(errno.EIO, f"sync {len(sizes)} failed")

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", broken)
        with pytest.raises(OSError, match="sync 1 failed.*could not be undone.*sync 2 failed"):
            append(writer, 2)
    assert sizes[0] > sizes[1] == len(before)
    assert path.read_bytes() == before
    assert append(writer, 3).seq == 2


@pytest.mark.parametrize("end", ["shorter", "longer", "other bytes"])
def test_an_end_that_this_append_did_not_write_is_left_alone(tmp_path, monkeypatch, end):
    path = tmp_path / "ledger"
    writer = ReconciliationLedger(path, "pilot")
    append(writer, 1)
    before = path.read_bytes()
    changed = {
        "shorter": before[:-5], "longer": before + b"y" * 4096, "other bytes": before + b"y" * 40,
    }[end]
    write = os.write

    def replaced(fd, _data):
        os.ftruncate(fd, 0)
        write(fd, changed)
        raise OSError(errno.ENOSPC, "disk full")

    with monkeypatch.context() as patch:
        patch.setattr(os, "write", replaced)
        with pytest.raises(OSError, match="disk full.*not what this append wrote"):
            append(writer, 2)
    assert path.read_bytes() == changed


# Appends to a copy of the ledger once for each line that an append executes, and is
# interrupted at that line. Each write takes 100 bytes, so an append needs several.
STOP_AT_EVERY_STEP = """
import json, os, shutil, sys
from pathlib import Path
from teamup_core import reconciliation_ledger as module

source = Path(sys.argv[1])
write = os.write
os.write = lambda fd, data: write(fd, data[:100])


def run(stop_at):
    path = source.with_name(f"stop-{stop_at}")
    shutil.copyfile(source, path)
    writer = module.ReconciliationLedger(path, "pilot")
    steps, place = 0, None

    def each_line(frame, event, _argument):
        nonlocal steps, place
        if event == "line":
            steps += 1
            if steps == stop_at:
                place = frame.f_code.co_name
                raise KeyboardInterrupt("stop")
        return each_line

    sys.settrace(lambda frame, *_: each_line if frame.f_code.co_filename == module.__file__ else None)
    try:
        writer.append("account_disabled", {"account": 2}, "2026-12-19T00:00:00Z")
        raised = False
    except KeyboardInterrupt:
        raised = True
    finally:
        sys.settrace(None)
    return steps, place, raised


whole = run(0)
print(json.dumps([whole, *(run(step) for step in range(1, whole[0] + 1))]))
"""


def test_an_interrupt_at_any_step_leaves_the_ledger_as_it_was(tmp_path):
    path = tmp_path / "ledger"
    append(ReconciliationLedger(path, "pilot"), 1)
    before = path.read_bytes()
    # In a process of its own: a stop just before the file is closed leaves the lock held.
    result = subprocess.run(
        [sys.executable, "-c", STOP_AT_EVERY_STEP, path], capture_output=True, text=True,
        check=False, env=minimal_env(), timeout=PROCESS_START_TIMEOUT,
    )
    assert result.returncode == 0, result.stderr
    whole, *stopped = json.loads(result.stdout)
    assert whole[2] is False
    assert [entry.payload["account"] for entry in read(tmp_path / "stop-0")] == [1, 2]
    assert len(stopped) == whole[0]
    assert all(raised for _, _, raised in stopped)
    assert sum(place == "_write_all" for _, place, _ in stopped) > 10
    kept = []
    for step, (_, place, _) in enumerate(stopped, start=1):
        copy = tmp_path / f"stop-{step}"
        if copy.read_bytes() != before:
            # Only while the finished append gives up its lock: a whole, synced entry.
            assert place in ("append", "_locked"), (step, place)
            assert [entry.payload["account"] for entry in read(copy)] == [1, 2]
            kept.append(step)
    assert kept == list(range(len(stopped) - len(kept) + 1, len(stopped) + 1))
    assert len(kept) <= 3


def append_with_faults(path, barrier, number):
    """Append 20 entries; before each, one append fails after a part of its line."""
    writer = ReconciliationLedger(path, "pilot")
    barrier.wait(timeout=20)
    for turn in range(20):
        with pytest.MonkeyPatch.context() as patch:
            fail_append(patch, "partial", OSError(errno.ENOSPC, "disk full"))
            with pytest.raises(OSError, match="disk full"):
                append(writer, -1)
        append(writer, number + turn)


def test_failed_appends_of_two_processes_take_nothing_from_each_other(tmp_path):
    path = tmp_path / "ledger"
    ctx = multiprocessing.get_context("spawn")
    barrier = ctx.Barrier(2)
    workers = [ctx.Process(target=append_with_faults, args=(path, barrier, n)) for n in (100, 200)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(timeout=PROCESS_START_TIMEOUT)
        if worker.is_alive():
            worker.kill()
            worker.join()
        assert worker.exitcode == 0
    accounts = [entry.payload["account"] for entry in read(path)]
    assert sorted(accounts) == [*range(100, 120), *range(200, 220)]
