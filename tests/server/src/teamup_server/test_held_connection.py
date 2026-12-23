"""The Server's idle connection keeps the WAL between requests (#661)."""

import logging
import secrets
import sqlite3
import subprocess
import sys
import time
from contextlib import closing, nullcontext
from functools import partial
from pathlib import Path
from threading import Event, Thread, Timer

import pytest
import uvicorn
from fastapi.testclient import TestClient
from teamup_core import collaboration as core
from teamup_server import main as server_main
from teamup_server.collaboration import Collaboration, CollaborationError
from teamup_server.main import create_app
from teamup_server.private_paths import create_private_directory

from tests._env import minimal_env
from tests.server.src.teamup_server._live_server import SERVER_STARTUP_TIMEOUT

ROOT = Path(__file__).resolve().parents[4]
PASSWORD = "held-connection-password"


def wal(database):
    return database.with_name(f"{database.name}-wal")


def write(collaboration, value="x"):
    with collaboration._transaction(write=True) as connection:
        connection.execute("CREATE TABLE IF NOT EXISTS probe (value TEXT)")
        connection.execute("INSERT INTO probe VALUES (?)", (value,))


def in_main_file(database):
    """Rows that no longer need the WAL: ``immutable`` makes SQLite ignore it."""
    with closing(sqlite3.connect(f"{database.as_uri()}?immutable=1", uri=True)) as connection:
        return connection.execute("SELECT COUNT(*) FROM probe").fetchone()[0]


@pytest.fixture
def database(tmp_path):
    return create_private_directory(tmp_path / "private") / "teamup.sqlite3"


@pytest.fixture
def serving(database):
    collaboration = Collaboration(database, {})
    collaboration.hold_database_open()
    yield collaboration
    collaboration.close()


def test_the_wal_outlives_requests_only_while_the_server_serves(tmp_path):
    database = tmp_path / "server.db"
    keys = {"legacy": secrets.token_urlsafe(32)}
    app = create_app(database, keys)
    assert not wal(database).exists()
    with TestClient(app) as client:
        for _ in range(3):
            assert client.get("/v1/version").status_code == 200
            assert wal(database).exists()
    assert not wal(database).exists()
    # Windows refuses to rename an open file, so nothing still holds it.
    database.rename(tmp_path / "moved.db")


def test_other_users_of_the_database_hold_nothing(database):
    collaboration = Collaboration(database, {})
    write(collaboration)
    collaboration.maintain_rooms()
    assert not wal(database).exists()


def test_one_maintenance_pass_moves_every_committed_frame(serving, database, caplog):
    write(serving)
    serving._checkpoint()
    for _ in range(50):
        write(serving, "y" * 2000)
    assert in_main_file(database) == 1
    with caplog.at_level(logging.WARNING, logger=core.__name__):
        serving.maintain_rooms()
    assert in_main_file(database) == 51
    assert serving._checkpoint_shortfalls == 0
    assert "WAL checkpoint moved" not in caplog.text


def test_a_reader_that_delays_a_checkpoint_is_reported_and_retried(serving, database, caplog):
    write(serving)
    with closing(sqlite3.connect(database, isolation_level=None)) as reader:
        reader.execute("BEGIN")
        reader.execute("SELECT COUNT(*) FROM probe").fetchone()
        write(serving)
        with caplog.at_level(logging.WARNING, logger=core.__name__):
            serving._checkpoint()
        assert "WAL checkpoint moved" in caplog.text
        assert serving._checkpoint_shortfalls == 1
    # Nothing new was written, but the frames left behind are still due.
    serving._checkpoint()
    assert in_main_file(database) == 2
    assert serving._checkpoint_shortfalls == 1


def test_a_maintenance_backlog_gets_one_checkpoint_at_its_end(serving, database, monkeypatch):
    """The Server repeats a pass at once while a sweep has more work due."""
    backlog = [True, True, True, False]
    monkeypatch.setattr(serving, "sweep_liveness", lambda: backlog.pop(0))
    write(serving)
    serving._checkpoint()
    for expected in (1, 1, 1):
        write(serving)
        assert serving.maintain_rooms()
        assert in_main_file(database) == expected
    assert not serving.maintain_rooms()
    assert in_main_file(database) == 4


def test_a_backlog_that_lasts_still_gets_a_checkpoint_a_minute(serving, database, monkeypatch):
    monkeypatch.setattr(serving, "sweep_liveness", lambda: True)
    now = 1000.0  # A whole number, so that 59 + 1 seconds later is exactly 60.
    monkeypatch.setattr(core, "monotonic", lambda: now)
    write(serving)
    serving._checkpoint()
    write(serving)
    now += 59
    assert serving.maintain_rooms()
    assert in_main_file(database) == 1
    now += 1
    assert serving.maintain_rooms()
    assert in_main_file(database) == 2


def test_a_checkpoint_does_not_wait_for_a_writer(serving, database):
    write(serving)
    with serving._transaction(write=True) as connection:
        connection.execute("INSERT INTO probe VALUES ('uncommitted')")
        checkpoint = Thread(target=serving._checkpoint, daemon=True)
        checkpoint.start()
        checkpoint.join(10)
        assert not checkpoint.is_alive()
        assert in_main_file(database) == 1
    # The write that committed afterwards is due in its own right.
    serving._checkpoint()
    assert in_main_file(database) == 2


def test_the_wal_stays_bounded_without_a_maintenance_pass(serving, database):
    for _ in range(3000):
        write(serving, "z" * 2000)
    # SQLite's automatic checkpoint starts at 1,000 pages, about 4 MB.
    assert wal(database).stat().st_size < 8_000_000


def test_a_busy_database_leaves_the_server_serving(serving, database, monkeypatch):
    write(serving)
    monkeypatch.setattr(core.sqlite3, "connect", partial(sqlite3.connect, timeout=0.05))
    with closing(sqlite3.connect(database, isolation_level=None)) as other:
        other.execute("BEGIN IMMEDIATE")
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            write(serving)
        other.execute("ROLLBACK")
    write(serving)
    assert serving._held_connection is not None


def test_a_database_busy_at_startup_is_held_by_a_later_pass(database, monkeypatch):
    collaboration = Collaboration(database, {})
    monkeypatch.setattr(core.sqlite3, "connect", partial(sqlite3.connect, timeout=0.05))
    with closing(sqlite3.connect(database, isolation_level=None)) as other:
        other.execute("PRAGMA locking_mode = EXCLUSIVE")
        other.execute("BEGIN IMMEDIATE")
        collaboration.hold_database_open()
        assert collaboration._held_connection is None
        other.execute("ROLLBACK")
    collaboration.maintain_rooms()
    assert collaboration._held_connection is not None
    collaboration.close()
    assert not wal(database).exists()


class Storage:
    """A guard whose check can fail, and which records what it saw when released."""

    def __init__(self, path):
        self.path = path
        self.failing = False
        self.wal_when_released = None

    def acquire(self, path, *, create):
        return self

    def verify(self):
        if self.failing:
            raise RuntimeError("identity changed")

    def close(self):
        assert self.wal_when_released is None, "released twice"
        self.wal_when_released = wal(self.path).exists()


@pytest.fixture
def storage(database):
    return Storage(database)


def test_a_clean_stop_closes_the_connection_before_the_guard(storage, database):
    collaboration = Collaboration(database, {}, storage_guard=storage, allow_create=True)
    collaboration.hold_database_open()
    write(collaboration)
    assert wal(database).exists()
    assert collaboration.close(timeout=5)
    assert storage.wal_when_released is False


def test_a_storage_failure_closes_the_connection_and_stays_final(storage, database):
    collaboration = Collaboration(database, {}, storage_guard=storage, allow_create=True)
    collaboration.hold_database_open()
    write(collaboration)
    storage.failing = True
    with pytest.raises(RuntimeError, match="identity changed"):
        write(collaboration)
    assert storage.wal_when_released is False
    storage.failing = False
    with pytest.raises(CollaborationError, match="storage_closed"):
        write(collaboration)
    collaboration.maintain_rooms()
    assert collaboration._held_connection is None


def test_a_failed_check_at_startup_holds_nothing(storage, database):
    collaboration = Collaboration(database, {}, storage_guard=storage, allow_create=True)
    storage.failing = True
    with pytest.raises(RuntimeError, match="identity changed"):
        collaboration.hold_database_open()
    assert collaboration._held_connection is None
    assert storage.wal_when_released is False


def test_a_check_that_fails_after_the_first_read_closes_before_the_guard(
    storage, database, monkeypatch
):
    collaboration = Collaboration(database, {}, storage_guard=storage, allow_create=True)
    opened, open_connection = [], collaboration._connect

    def connect(**options):
        opened.append(open_connection(**options))
        storage.failing = True  # The checks around the open have passed.
        return opened[-1]

    monkeypatch.setattr(collaboration, "_connect", connect)
    with pytest.raises(RuntimeError, match="identity changed"):
        collaboration.hold_database_open()
    assert collaboration._held_connection is None
    assert storage.wal_when_released is False
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        opened[0].execute("SELECT 1")


def test_a_database_swapped_during_the_open_gets_no_checkpoint(storage, database, monkeypatch):
    collaboration = Collaboration(database, {}, storage_guard=storage, allow_create=True)
    collaboration.hold_database_open()
    write(collaboration)
    statements, open_database = [], sqlite3.connect

    def connect(*args, **options):
        connection = open_database(*args, **options)
        connection.set_trace_callback(statements.append)
        storage.failing = True  # The check before the open has passed.
        return connection

    monkeypatch.setattr(core.sqlite3, "connect", connect)
    with pytest.raises(RuntimeError, match="identity changed"):
        collaboration._checkpoint()
    assert storage.failing
    assert not any("wal_checkpoint" in statement for statement in statements)


def test_a_stop_waits_until_a_failed_storage_is_released(storage, database, monkeypatch):
    """A check that fails while ``close`` drains leaves the release to its own thread."""
    collaboration = Collaboration(database, {}, storage_guard=storage, allow_create=True)
    collaboration.hold_database_open()
    active, draining, releasing, release = Event(), Event(), Event(), Event()
    stopped, close_guard = [], storage.close

    def slow_close():
        releasing.set()
        assert release.wait(30)
        close_guard()

    monkeypatch.setattr(storage, "close", slow_close)

    def fail():
        with (
            pytest.raises(RuntimeError, match="identity changed"),
            collaboration._transaction(write=True),
        ):
            active.set()
            assert draining.wait(30)
            storage.failing = True

    def stop():
        stopped.append(collaboration.close(timeout=30))

    failing = Thread(target=fail, daemon=True)
    stops = [Thread(target=stop, daemon=True) for _ in range(2)]
    try:
        failing.start()
        assert active.wait(30)
        stops[0].start()
        deadline = time.monotonic() + 30
        while collaboration._storage_state != "closing":
            assert time.monotonic() < deadline
            time.sleep(0.001)
        draining.set()
        assert releasing.wait(30)
        stops[1].start()  # A stop that begins during the release waits as well.
        for thread in stops:
            thread.join(0.5)
        assert stopped == []
    finally:
        draining.set()
        release.set()
    for thread in (*stops, failing):
        thread.join(30)
    assert stopped == [True, True]
    assert storage.wal_when_released is False


@pytest.mark.parametrize("draining", [False, True])
def test_a_stop_that_times_out_during_a_release_can_be_repeated(
    storage, database, monkeypatch, draining
):
    """The other thread still releases the guard, so this timeout is not final."""
    collaboration = Collaboration(database, {}, storage_guard=storage, allow_create=True)
    collaboration.hold_database_open()
    active, fail, releasing, release = Event(), Event(), Event(), Event()
    stopped, close_guard = [], storage.close

    def slow_close():
        releasing.set()
        assert release.wait(30)
        close_guard()

    monkeypatch.setattr(storage, "close", slow_close)

    def failing_write():
        with (
            pytest.raises(RuntimeError, match="identity changed"),
            collaboration._transaction(write=True),
        ):
            active.set()
            assert fail.wait(30)
            storage.failing = True

    writer = Thread(target=failing_write, daemon=True)
    stop = Thread(target=lambda: stopped.append(collaboration.close(timeout=2)), daemon=True)
    try:
        writer.start()
        assert active.wait(30)
        if draining:
            stop.start()
            deadline = time.monotonic() + 30
            while collaboration._storage_state != "closing":
                assert time.monotonic() < deadline
                time.sleep(0.001)
        fail.set()
        assert releasing.wait(30)
        if not draining:
            stop.start()
        stop.join(30)
        assert stopped == [False]
    finally:
        fail.set()
        release.set()
    writer.join(30)
    assert collaboration.close(timeout=30)
    assert storage.wal_when_released is False


@pytest.mark.parametrize("draining", [False, True])
def test_a_stop_reports_a_release_that_failed_in_another_thread(
    storage, database, monkeypatch, draining
):
    collaboration = Collaboration(database, {}, storage_guard=storage, allow_create=True)
    collaboration.hold_database_open()
    active, fail, releasing, release = Event(), Event(), Event(), Event()
    stopped, failures = [], []

    def broken_close():
        releasing.set()
        assert release.wait(30)
        raise OSError("release failed")

    monkeypatch.setattr(storage, "close", broken_close)

    def failing_write():
        try:
            with collaboration._transaction(write=True):
                active.set()
                assert fail.wait(30)
                storage.failing = True
        except OSError as error:
            failures.append(str(error))

    writer = Thread(target=failing_write, daemon=True)
    stop = Thread(target=lambda: stopped.append(collaboration.close(timeout=30)), daemon=True)
    try:
        writer.start()
        assert active.wait(30)
        if draining:
            stop.start()
            deadline = time.monotonic() + 30
            while collaboration._storage_state != "closing":
                assert time.monotonic() < deadline
                time.sleep(0.001)
        fail.set()
        assert releasing.wait(30)
        if not draining:
            stop.start()
            stop.join(0.2)
            assert stopped == []
    finally:
        fail.set()
        release.set()
    stop.join(30)
    writer.join(30)
    assert failures == ["release failed"]
    assert stopped == [False]
    assert collaboration.close(timeout=5) is False


def broken_release():
    raise OSError("release failed")


def test_a_stop_reports_its_own_failed_release(storage, database, monkeypatch, caplog):
    collaboration = Collaboration(database, {}, storage_guard=storage, allow_create=True)
    collaboration.hold_database_open()
    monkeypatch.setattr(storage, "close", broken_release)
    assert collaboration.close(timeout=5) is False
    assert "release failed" in caplog.text
    assert collaboration.close(timeout=5) is False


def test_a_stop_without_a_guard_reports_a_connection_that_did_not_close(serving, caplog):
    held = serving._held_connection

    class Broken:
        close = staticmethod(broken_release)

    serving._held_connection = Broken()
    assert serving.close(timeout=5) is False
    assert "release failed" in caplog.text
    assert serving.close(timeout=5) is False
    held.close()


@pytest.mark.parametrize("fails", [False, True])
def test_a_second_stop_without_a_guard_waits_for_the_first(serving, fails):
    held, closing_now, finish = serving._held_connection, Event(), Event()

    class Slow:
        def close(self):
            closing_now.set()
            assert finish.wait(10)
            held.close()
            if fails:
                broken_release()

    serving._held_connection = Slow()
    results = {}
    first = Thread(target=lambda: results.update(first=serving.close(timeout=10)))
    second = Thread(target=lambda: results.update(second=serving.close(timeout=10)))
    first.start()
    try:
        assert closing_now.wait(10)
        second.start()
        second.join(0.2)
        assert second.is_alive()
        assert serving.close(timeout=0.01) is False
    finally:
        finish.set()
        first.join(10)
        if second.ident:
            second.join(10)
    assert results == {"first": not fails, "second": not fails}


def test_a_stop_without_a_guard_waits_for_a_running_write(serving, database):
    writing, finish, results = Event(), Event(), []

    def slow_write():
        with serving._transaction(write=True) as connection:
            connection.execute("CREATE TABLE probe (value TEXT)")
            connection.execute("INSERT INTO probe VALUES ('kept')")
            writing.set()
            assert finish.wait(10)

    writer = Thread(target=slow_write)
    stop = Thread(target=lambda: results.append(serving.close(timeout=10)))
    writer.start()
    try:
        assert writing.wait(10)
        stop.start()
        stop.join(0.2)
        assert stop.is_alive()
        with pytest.raises(CollaborationError, match="storage_closed"):
            write(serving)
    finally:
        finish.set()
        writer.join(10)
        if stop.ident:
            stop.join(10)
    assert results == [True]
    assert not wal(database).exists()
    assert in_main_file(database) == 1


@pytest.mark.parametrize("fails", [False, True])
def test_the_server_exits_with_5_when_an_idle_stop_cannot_release(
    storage, database, monkeypatch, fails
):
    if fails:
        monkeypatch.setattr(storage, "close", broken_release)
    monkeypatch.setattr(server_main, "_storage_guard", lambda setup: storage)
    storage_close = server_main._StorageClose()
    gateway = server_main._compose(
        database, {}, setup={"allow_create": True}, storage_close=storage_close
    )
    server = server_main._Server(
        uvicorn.Config(gateway.app, host="127.0.0.1", port=0, log_level="error"),
        gateway,
        storage_close=storage_close,
    )
    stop = Thread(target=stop_once_started, args=(server,), daemon=True)
    stop.start()
    with pytest.raises(SystemExit) if fails else nullcontext() as stopped:
        server.run()
    stop.join(30)
    assert server.started
    if fails:
        assert stopped.value.code == 5


def test_the_server_exits_with_5_when_a_release_never_returns(
    storage, database, monkeypatch
):
    blocked = Event()

    def never_returns():
        blocked.wait(60)

    monkeypatch.setattr(storage, "close", never_returns)
    monkeypatch.setattr(server_main, "_storage_guard", lambda setup: storage)
    monkeypatch.setattr(server_main, "_STORAGE_CLOSE_TIMEOUT_SECONDS", 1.0)
    monkeypatch.setattr(server_main, "_STORAGE_CLOSE_WAIT_SECONDS", 1.0)
    storage_close = server_main._StorageClose()
    gateway = server_main._compose(
        database, {}, setup={"allow_create": True}, storage_close=storage_close
    )
    server = server_main._Server(
        uvicorn.Config(gateway.app, host="127.0.0.1", port=0, log_level="error"),
        gateway,
        storage_close=storage_close,
    )
    stop = Thread(target=stop_once_started, args=(server,), daemon=True)
    stop.start()
    started = time.monotonic()
    try:
        with pytest.raises(SystemExit) as stopped:
            server.run()
        assert stopped.value.code == 5
        # A release that never returns must not hold the stop open.
        assert time.monotonic() - started < 30
    finally:
        blocked.set()
        stop.join(30)
    assert server.started


def test_storage_released_reports_a_running_and_a_finished_release(
    storage, database, monkeypatch
):
    collaboration = Collaboration(database, {}, storage_guard=storage, allow_create=True)
    collaboration.hold_database_open()
    assert collaboration.storage_released() is False
    releasing, finish = Event(), Event()

    def slow_release():
        releasing.set()
        finish.wait(10)

    monkeypatch.setattr(storage, "close", slow_release)
    results = []
    closer = Thread(target=lambda: results.append(collaboration.close(timeout=5)))
    closer.start()
    try:
        assert releasing.wait(10)
        assert collaboration.storage_released() is False
    finally:
        finish.set()
        closer.join(10)
    assert results == [True]
    assert collaboration.storage_released() is True


def test_storage_released_stays_false_after_a_failed_release(
    storage, database, monkeypatch
):
    collaboration = Collaboration(database, {}, storage_guard=storage, allow_create=True)
    collaboration.hold_database_open()
    monkeypatch.setattr(storage, "close", broken_release)
    assert collaboration.close(timeout=5) is False
    assert collaboration.storage_released() is False


def test_storage_released_is_false_after_a_drain_timeout(serving):
    writing, finish = Event(), Event()

    def slow_write():
        try:
            with serving._transaction(write=True) as connection:
                connection.execute("CREATE TABLE probe (value TEXT)")
                writing.set()
                finish.wait(10)
        except CollaborationError:
            # The stop already timed out, so the write is refused when it resumes.
            pass

    writer = Thread(target=slow_write)
    writer.start()
    try:
        assert writing.wait(10)
        assert serving.close(timeout=0.05) is False
        assert serving.storage_released() is False
    finally:
        finish.set()
        writer.join(10)


@pytest.mark.parametrize("fails", [False, True])
@pytest.mark.parametrize("command", ["accounts", "reconcile-restore", "rotate-sync-generation"])
def test_a_command_that_cannot_release_the_database_exits_with_5(
    database, tmp_path, monkeypatch, capsys, command, fails
):
    ledger = tmp_path / "ledger.jsonl"
    Collaboration(database, {}, reconciliation_ledger_path=ledger).close()
    ledger.touch()
    arguments = {
        "accounts": ["accounts", "--db", str(database), "list"],
        "reconcile-restore": [command, "--db", str(database), "--ledger", str(ledger)],
        "rotate-sync-generation": [command, "--db", str(database)],
    }[command]
    storage = Storage(database)
    if fails:
        monkeypatch.setattr(storage, "close", broken_release)
    monkeypatch.setattr(server_main, "_require_windows_database", lambda *_, **__: {})
    monkeypatch.setattr(server_main, "_storage_guard", lambda setup: storage)
    monkeypatch.setattr(sys, "argv", ["teamup-server", *arguments])
    with pytest.raises(SystemExit) if fails else nullcontext() as stopped:
        server_main.main()
    if fails:
        assert stopped.value.code == 5
    if command == "reconcile-restore":
        # The work was done before the release, and the summary still says so.
        assert capsys.readouterr().out.startswith("{")


def stop_once_started(server):
    deadline = time.monotonic() + 30
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.01)
    server.should_exit = True


def test_a_failed_open_without_a_guard_keeps_serving(serving, monkeypatch):
    """Without a guard there is nothing to release, so only that request fails."""
    error = sqlite3.OperationalError("unable to open database file")
    error.sqlite_errorcode = sqlite3.SQLITE_CANTOPEN

    def broken(*_, **__):
        raise error

    with monkeypatch.context() as patched:
        patched.setattr(core.sqlite3, "connect", broken)
        with pytest.raises(sqlite3.OperationalError, match="unable to open"):
            write(serving)
    write(serving)
    assert serving._held_connection is not None
    assert serving.close(timeout=5)
    assert serving._held_connection is None


@pytest.mark.parametrize("code", [sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED])
def test_a_busy_open_is_not_a_storage_failure(storage, database, monkeypatch, code):
    collaboration = Collaboration(database, {}, storage_guard=storage, allow_create=True)
    error = sqlite3.OperationalError("database is locked")
    error.sqlite_errorcode = code

    def busy(*_, **__):
        raise error

    with monkeypatch.context() as patched:
        patched.setattr(core.sqlite3, "connect", busy)
        collaboration.hold_database_open()
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            write(collaboration)
    assert storage.wal_when_released is None
    collaboration.maintain_rooms()
    assert collaboration._held_connection is not None
    assert collaboration.close(timeout=5)


def test_a_backlog_does_not_delay_the_held_connection(serving, monkeypatch):
    """A busy database at startup left the Server without its connection."""
    held, serving._held_connection = serving._held_connection, None
    held.close()
    serving._checkpointed_at = time.monotonic()
    monkeypatch.setattr(serving, "sweep_liveness", lambda: True)
    assert serving.maintain_rooms()
    assert serving._held_connection is not None


def test_a_snapshot_of_a_serving_database_has_every_write(serving, database):
    write(serving)
    snapshot = database.with_name("snapshot.sqlite3")
    created = subprocess.run(
        [sys.executable, str(ROOT / "scripts/ops/snapshot_sqlite.py"), str(database), str(snapshot)],
        check=False, capture_output=True, env=minimal_env(), text=True,
    )
    assert created.returncode == 0, created.stderr
    assert in_main_file(snapshot) == 1


CRASHING_SERVER = """
import sys
import time
from pathlib import Path
from threading import Thread
from teamup_core.collaboration import Collaboration

collaboration = Collaboration(Path(sys.argv[1]), {})
collaboration.hold_database_open()

def checkpoints():
    while True:
        collaboration._checkpoint()
        time.sleep(0.001)

with collaboration._transaction(write=True) as connection:
    connection.execute("CREATE TABLE probe (value TEXT)")
Thread(target=checkpoints, daemon=True).start()
for number in range(10**9):
    with collaboration._transaction(write=True) as connection:
        connection.execute("INSERT INTO probe VALUES (?)", (str(number) + "x" * 2000,))
    print(number, flush=True)
"""


def test_a_killed_server_keeps_every_acknowledged_write(database):
    """Checkpoints run back to back, so the kill lands during or right beside one."""
    process = subprocess.Popen(
        [sys.executable, "-c", CRASHING_SERVER, str(database)],
        env=minimal_env(), stdout=subprocess.PIPE, text=True,
    )
    # A blocked read cannot watch a deadline, but the kill ends it.
    deadline = Timer(SERVER_STARTUP_TIMEOUT, process.kill)
    deadline.start()
    try:
        acknowledged = -1
        while acknowledged < 50:
            line = process.stdout.readline()
            assert line, "the writer stopped by itself or ran out of time"
            acknowledged = int(line)
    finally:
        deadline.cancel()
        process.kill()
        rest = process.stdout.read().split("\n")
        process.wait()
    # The last piece may be a number the kill cut short.
    acknowledged = max([acknowledged, *map(int, filter(None, rest[:-1]))])
    collaboration = Collaboration(database, {})
    with collaboration._transaction() as connection:
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        kept = connection.execute("SELECT COUNT(*) FROM probe").fetchone()[0]
    assert kept > acknowledged
