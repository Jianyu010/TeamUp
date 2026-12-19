"""File-level concurrency, durability and recovery for the deployment ledger."""

import errno
import multiprocessing
import os
import stat
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from teamup_core.reconciliation_ledger import (
    ReconciliationLedger,
    ReconciliationLedgerError,
    load_and_verify_ledger,
)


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
    if partial:
        with pytest.raises(ReconciliationLedgerError):
            ReconciliationLedger(path, "pilot")
        with pytest.raises(ReconciliationLedgerError):
            append(writer, 2)
        assert path.stat().st_size == 5
    else:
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
