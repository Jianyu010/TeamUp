"""Show, finish and remove an unterminated last line of the reconciliation ledger (#904).

Contract: docs/modules/server-backup.md, "Repair an unterminated last line".
"""

import errno
import hashlib
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import httpx
import pytest
from teamup_core.reconciliation_ledger import (
    ReconciliationLedger,
    finish_unterminated_line,
    load_and_verify_ledger,
)
from teamup_server import ledger_repair
from teamup_server.collaboration import (
    Collaboration,
    CollaborationError,
    ledger_state_offline,
)
from teamup_server.private_paths import (
    FIRST_SETUP_MARKER,
    PrivatePathError,
    create_private_directory,
    require_private,
)

from tests._env import PROCESS_START_TIMEOUT
from tests.scenarios import _stack
from tests.scenarios._stack import Api, Server, Workspace, new_secret, wait_for

NOW = "2026-12-26T00:00:00Z"


@pytest.fixture
def ws():
    workspace = Workspace()
    yield workspace
    workspace.close()


class Deployment:
    """A stopped Server's database and its ledger with two entries."""

    def __init__(self, folder, served):
        self.folder = folder
        self.database, self.ledger = folder / "server.db", folder / "ledger.jsonl"
        shutil.copyfile(served, self.database)
        with closing(sqlite3.connect(self.database)) as db:
            [(self.id,)] = db.execute("SELECT deployment_id FROM deployment_identity")
        self.writer = ReconciliationLedger(self.ledger, self.id)
        self.entries = [self.append(number) for number in (1, 2)]
        self.whole = self.ledger.read_bytes()

    def append(self, number):
        return self.writer.append("account_disabled", {"account": number}, NOW)

    def cut_short(self, size):
        """Leave the first ``size`` bytes of a third entry behind; return them."""
        self.ledger.write_bytes(self.whole)
        self.append(3)
        tail = self.ledger.read_bytes()[len(self.whole):][:size]
        self.ledger.write_bytes(self.whole + tail)
        return tail

    def note_applied(self, digest):
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("PRAGMA foreign_keys = OFF")
            db.execute(
                "INSERT INTO room_visible_to_decisions (digest, room_id, kind, ledger_seq) "
                "VALUES (?, 'r', 'visible_to_revoked', 1)", (digest,),
            )

    def late_wal(self):
        """The WAL of a process that committed to the database and was killed."""
        copy = self.folder / "copy.db"
        shutil.copyfile(self.database, copy)
        with closing(sqlite3.connect(copy)) as db:
            with db:
                db.execute("CREATE TABLE late (x)")
            late = Path(f"{copy}-wal").read_bytes()
        assert late
        return late

    def files(self):
        """Every file; the database by its digest, so that a failure stays readable."""
        return {
            path.name: sha(data) if path.name.startswith("server.db") else data
            for path in self.folder.iterdir()
            for data in [path.read_bytes()]
        }


@pytest.fixture(scope="module")
def served_database():
    """The database that a real Server made in a provisioned folder and left on its stop.

    On Windows ``provision`` leaves a marker that permits one new database, and the Server
    consumes it before it makes that database. So no deployment with a database has one.
    """
    workspace = Workspace()
    try:
        folder = workspace.path("served")
        argv, env = _stack.command("server")
        subprocess.run(
            [*argv, "provision", "--path", str(folder)], env=_stack.clean_env() | env,
            check=True, capture_output=True, timeout=PROCESS_START_TIMEOUT,
        )
        assert (folder / FIRST_SETUP_MARKER).exists()
        Server(workspace, {}, db=folder / "server.db").start().stop()
        if sys.platform == "win32":
            assert not (folder / FIRST_SETUP_MARKER).exists()
        # Windows ends the Server without a clean stop, which leaves its WAL. Close the
        # database as a clean stop does; the killed Server has its own test below.
        with closing(sqlite3.connect(folder / "server.db")) as db:
            db.execute("SELECT count(*) FROM deployment_identity").fetchone()
        assert not (folder / "server.db-wal").exists()
        yield folder / "server.db"
    finally:
        workspace.close()


@pytest.fixture
def stopped(tmp_path, served_database):
    return Deployment(create_private_directory(tmp_path / "deployment"), served_database)


def repair(database, ledger, *options):
    argv, env = _stack.command("server")
    result = subprocess.run(
        [*argv, "repair-ledger", "--db", str(database), "--ledger", str(ledger), *options],
        env=_stack.clean_env() | env, capture_output=True, text=True, check=False,
        timeout=PROCESS_START_TIMEOUT,
    )
    assert "Traceback" not in result.stderr
    return result


def sha(data):
    return hashlib.sha256(data).hexdigest()


def test_the_line_is_shown_and_nothing_is_changed(stopped):
    tail = stopped.cut_short(40)
    before = stopped.files()
    result = repair(stopped.database, stopped.ledger)
    assert result.returncode == 0, result.stderr
    assert f"40 bytes from byte {len(stopped.whole)}, SHA-256 {sha(tail)}" in result.stdout
    assert repr(tail) in result.stdout
    assert "only a part of a record" in result.stdout
    assert "Nothing was changed" in result.stdout
    assert stopped.files() == before


def test_the_line_is_saved_and_removed(stopped):
    tail = stopped.cut_short(40)
    taken = stopped.folder / f"ledger.jsonl.removed-{len(stopped.whole)}-{sha(tail)[:12]}"
    taken.write_bytes(b"of an earlier run")
    result = repair(stopped.database, stopped.ledger, "--remove", sha(tail).upper())
    assert result.returncode == 0, result.stderr
    assert stopped.ledger.read_bytes() == stopped.whole
    assert taken.read_bytes() == b"of an earlier run"
    saved = taken.with_name(taken.name + ".1")
    assert saved.read_bytes() == tail
    assert str(saved.resolve()) in result.stdout
    require_private(saved, directory=False)
    if sys.platform != "win32":
        assert saved.stat().st_mode & 0o777 == 0o600
    assert stopped.append(4).seq == 3

    again = repair(stopped.database, stopped.ledger, "--remove", sha(tail))
    assert again.returncode == 0, again.stderr
    assert "Nothing to do" in again.stdout
    assert len(load_and_verify_ledger(stopped.ledger, expected_deployment_id=stopped.id)) == 3


def test_nothing_is_removed_when_the_saved_line_would_not_be_private(stopped, monkeypatch):
    tail, checked = stopped.cut_short(40), []

    def refuse(folder):
        checked.append(folder)
        raise PrivatePathError("private_path_acl_unsafe")

    monkeypatch.setattr(ledger_repair, "require_windows_private", refuse, raising=False)
    before = stopped.files()
    paths = ["--db", str(stopped.database), "--ledger", str(stopped.ledger)]
    with pytest.raises(ValueError, match="private_path_acl_unsafe.*Nothing was changed"):
        ledger_repair.run(
            ledger_repair.parser().parse_args([*paths, "--remove", sha(tail)]), None
        )
    assert checked == [stopped.folder.resolve()]
    assert stopped.files() == before
    ledger_repair.run(ledger_repair.parser().parse_args(paths), None)  # Showing saves nothing.


@pytest.mark.skipif(sys.platform != "win32", reason="Windows access rules")
def test_a_shared_windows_folder_is_refused_for_the_saved_line(stopped):
    tail = stopped.cut_short(40)
    shared = create_private_directory(stopped.folder / "shared")
    subprocess.run(
        ["icacls", str(shared), "/grant", "Administrators:(OI)(CI)F"],
        check=True, capture_output=True, env=_stack.clean_env(),
    )
    ledger = Path(shutil.copyfile(stopped.ledger, shared / "ledger.jsonl"))
    refused = repair(stopped.database, ledger, "--remove", sha(tail))
    assert refused.returncode == 2
    assert "private_path_acl_unsafe" in refused.stderr
    assert [path.name for path in shared.iterdir()] == ["ledger.jsonl"]
    assert ledger.read_bytes() == stopped.whole + tail
    shown = repair(stopped.database, ledger)
    assert shown.returncode == 0, shown.stderr


def test_a_wal_that_appears_before_the_lock_is_left_alone(stopped, monkeypatch):
    # A process that commits and is killed after the WAL was inspected, before the lock.
    main, wal, late = stopped.database, stopped.folder / "server.db-wal", stopped.late_wal()
    before, connect = main.read_bytes(), sqlite3.connect

    def commit_first(*args, **kwargs):
        if not wal.exists():
            wal.write_bytes(late)
        return connect(*args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", commit_first)
    with ledger_state_offline(main) as (deployment, _):
        assert deployment == stopped.id
    assert (main.read_bytes(), wal.read_bytes()) == (before, late)


def refuse_to_look_at_the_wal(patch, error):
    """From the next SQLite connection on; also when the file goes after ``exists``."""
    connect, exists, look = sqlite3.connect, Path.exists, Path.stat

    def stat(path, **kwargs):
        if path.name.endswith("-wal"):
            raise error("the WAL")
        return look(path, **kwargs)

    def connecting(*args, **kwargs):
        patch.setattr(Path, "stat", stat)
        patch.setattr(
            Path, "exists", lambda path: path.name.endswith("-wal") or exists(path)
        )
        return connect(*args, **kwargs)

    patch.setattr(sqlite3, "connect", connecting)


@pytest.mark.parametrize("error", [FileNotFoundError, PermissionError])
def test_a_busy_database_is_named_when_its_wal_cannot_be_looked_at(stopped, monkeypatch, error):
    with closing(sqlite3.connect(stopped.database, isolation_level=None)) as other:
        other.execute("BEGIN IMMEDIATE")
        with monkeypatch.context() as patch:
            refuse_to_look_at_the_wal(patch, error)
            with pytest.raises(CollaborationError) as refused, ledger_state_offline(stopped.database):
                pass
    assert refused.value.code == "database_busy"


def test_a_wal_that_cannot_be_looked_at_under_the_lock_stays(stopped, monkeypatch):
    main, wal, late = stopped.database, stopped.folder / "server.db-wal", stopped.late_wal()
    wal.write_bytes(late)
    before = main.read_bytes()
    with monkeypatch.context() as patch:
        refuse_to_look_at_the_wal(patch, PermissionError)
        with ledger_state_offline(main) as (deployment, _):
            assert deployment == stopped.id
    assert (main.read_bytes(), wal.read_bytes()) == (before, late)


def test_an_unreadable_database_gets_no_new_files(stopped):
    stopped.cut_short(40)
    os.truncate(stopped.database, 5000)
    before = stopped.files()
    result = repair(stopped.database, stopped.ledger)
    assert result.returncode == 2
    assert "database_unreadable" in result.stderr
    assert stopped.files() == before


@pytest.mark.parametrize("remove", [False, True])
def test_a_whole_ledger_needs_nothing(stopped, remove):
    before = stopped.files()
    last = stopped.whole.splitlines(keepends=True)[-1]
    result = repair(stopped.database, stopped.ledger, *["--remove", sha(last)] * remove)
    assert result.returncode == 0, result.stderr
    assert "Nothing to do" in result.stdout
    assert stopped.files() == before


@pytest.mark.parametrize("applied", [False, True])
def test_a_complete_record_is_finished_and_never_removed(stopped, applied):
    tail = stopped.cut_short(-1)
    if applied:
        stopped.note_applied(re.search(rb'"digest":"([0-9a-f]{64})"', tail)[1].decode())
    before = stopped.files()
    shown = repair(stopped.database, stopped.ledger)
    assert shown.returncode == 0, shown.stderr
    assert "complete, valid record: only its newline is missing" in shown.stdout
    assert f"--finish {sha(tail)}" in shown.stdout
    assert "--remove" not in shown.stdout
    assert "never committed" not in shown.stdout
    refused = repair(stopped.database, stopped.ledger, "--remove", sha(tail))
    assert refused.returncode == 2
    assert "finish it instead" in refused.stderr
    assert stopped.files() == before

    finished = repair(stopped.database, stopped.ledger, "--finish", sha(tail))
    assert finished.returncode == 0, finished.stderr
    assert stopped.files() == before | {"ledger.jsonl": stopped.whole + tail + b"\n"}
    assert stopped.append(4).seq == 4
    again = repair(stopped.database, stopped.ledger, "--finish", sha(tail))
    assert "Nothing to do" in again.stdout


@pytest.mark.parametrize("change", [
    (b'"kind":"account_disabled"', b'"kind":"visible_to_something_new"'),
    (b'"schema":1', b'"schema":2'),
], ids=["kind", "schema"])
def test_an_entry_of_a_newer_version_is_left_to_that_version(stopped, change):
    tail = stopped.cut_short(-1).replace(*change)
    stopped.ledger.write_bytes(stopped.whole + tail)
    before = stopped.files()
    shown = repair(stopped.database, stopped.ledger)
    assert shown.returncode == 0, shown.stderr
    assert "written by a newer version" in shown.stdout
    for wrong in ("never committed", "--remove", "--finish"):
        assert wrong not in shown.stdout
    for option in ("--remove", "--finish"):
        refused = repair(stopped.database, stopped.ledger, option, sha(tail))
        assert refused.returncode == 2
        assert "written by a newer version" in refused.stderr
    assert stopped.files() == before


def test_a_part_of_a_record_cannot_be_finished(stopped):
    tail = stopped.cut_short(40)
    before = stopped.files()
    refused = repair(stopped.database, stopped.ledger, "--finish", sha(tail))
    assert refused.returncode == 2
    assert "only a part of a record" in refused.stderr
    assert stopped.files() == before


def test_a_newline_that_is_not_synced_is_taken_back(stopped, monkeypatch):
    tail = stopped.cut_short(-1)
    before, sync, failed = stopped.files(), os.fsync, []

    def fail_once(fd):
        if not failed:
            failed.append(os.fstat(fd).st_size)
            raise OSError(errno.EIO, "sync failed")
        sync(fd)

    monkeypatch.setattr(os, "fsync", fail_once)
    with pytest.raises(OSError, match="sync failed"):
        finish_unterminated_line(
            stopped.ledger, expected_deployment_id=stopped.id, applied=set(), sha256=sha(tail)
        )
    assert failed == [len(stopped.whole + tail) + 1]
    assert stopped.files() == before


@pytest.mark.parametrize("ledger", ["database", "link to the database", "folder", "pipe"])
def test_a_ledger_that_is_not_one_is_refused_at_once(stopped, ledger):
    path = stopped.folder / "other"
    if ledger == "database":
        path = stopped.database
    elif ledger == "link to the database":
        os.link(stopped.database, path)
    elif ledger == "folder" or not hasattr(os, "mkfifo"):
        path.mkdir()
    else:
        os.mkfifo(path)
    result = repair(stopped.database, path)
    assert result.returncode == 2
    assert "--ledger" in result.stderr


@pytest.mark.parametrize(("damage", "says"), [
    ("another line shown", "Nothing was changed"),
    ("an earlier line", "digest mismatch"),
    ("a decision is missing", "lacks a decision"),
    ("another deployment", "deployment_id mismatch"),
    ("a complete but damaged record", "digest mismatch"),
    ("an object that is no entry", "unsupported schema"),
    ("a number", "invalid record"),
    ("a list", "invalid record"),
    ("no ledger", "must point to the existing ledger"),
])
def test_any_other_state_is_refused_and_left_alone(stopped, damage, says):
    tail = stopped.cut_short(40)
    digest = sha(tail)
    if damage == "another line shown":
        digest = sha(b"another")
    elif damage == "an earlier line":
        raw = stopped.ledger.read_bytes()
        stopped.ledger.write_bytes(raw.replace(b'"account":1', b'"account":9'))
    elif damage == "a decision is missing":
        stopped.note_applied("0" * 64)
    elif damage == "another deployment":
        raw = stopped.ledger.read_bytes()
        stopped.ledger.write_bytes(raw.replace(stopped.id.encode(), b"x" * len(stopped.id)))
    elif damage in ("a number", "a list"):  # No part of a record is valid JSON.
        tail = {"a number": b"123", "a list": b"[1,2]"}[damage]
        stopped.ledger.write_bytes(stopped.whole + tail)
        digest = sha(tail)
    elif damage == "a complete but damaged record":
        tail = stopped.cut_short(-1).replace(b'"account":3', b'"account":9')
        digest = sha(tail)
        stopped.ledger.write_bytes(stopped.whole + tail)
    elif damage == "an object that is no entry":
        digest = sha(b"{}")
        stopped.ledger.write_bytes(stopped.whole + b"{}")
    else:
        stopped.ledger.unlink()
    before = stopped.files()
    result = repair(stopped.database, stopped.ledger, "--remove", digest)
    assert result.returncode == 2
    assert says in result.stderr
    assert stopped.files() == before


# The Server as it is, except that it writes 40 bytes of a ledger line and then stands still.
STANDING_SERVER = """
import os, sys, time
from pathlib import Path
from types import SimpleNamespace
from teamup_core import reconciliation_ledger
from teamup_server.main import main

reached, write = Path(sys.argv.pop(1)), os.write


def partial(fd, data):
    write(fd, data[:40])
    reached.touch()
    time.sleep(600)


reconciliation_ledger.os = SimpleNamespace(**{**vars(os), "write": partial})
raise SystemExit(main())
"""


def test_a_server_killed_during_an_append_starts_again_after_the_repair(ws, monkeypatch):
    data = create_private_directory(ws.path("server"))
    database, ledger, password = data / "server.db", data / "ledger.jsonl", new_secret()
    with closing(Collaboration(database, {})) as core:
        sessions = {}
        for name in ("alice", "carol"):
            core.create_account(name, password)
            sessions[name] = core.login(name, password, purpose="enrollment")["access_token"]
    ledger.touch()
    server = Server(
        ws, {}, db=database, server_args=("--reconciliation-ledger", str(ledger))
    )
    reached, command = ws.path("reached"), _stack.command

    def standing(tool, bin_dir=None):
        return [sys.executable, "-c", STANDING_SERVER, str(reached)], command(tool, bin_dir)[1]

    with monkeypatch.context() as patch:
        patch.setattr(_stack, "command", standing)
        server.start()
    with closing(Api(server.url)) as api, ThreadPoolExecutor() as pool:
        alice, carol = (
            api.enroll(sessions[name], name.title(), harness=f"h-{name}", session=f"s-{name}")
            for name in sessions
        )
        room = api.create_room(alice, "Plan")
        api.read_and_ack_board(alice, room)
        api.join(carol, room)
        with closing(sqlite3.connect(database)) as db:
            [(membership,)] = db.execute(
                "SELECT membership_id FROM room_members WHERE room_id = ? AND member_id = ?",
                (room, carol.member_id),
            )
        idle = repair(database, ledger)
        removal = pool.submit(
            api.raw, "POST", f"/v1/rooms/{room}/members/{carol.member_id}/remove", alice.token,
            json={"membership_id": membership},
        )
        try:
            wait_for(reached.exists, server.proc, 20, "the append")
            busy = repair(database, ledger)
        finally:
            server.proc.kill()
        with pytest.raises(httpx.TransportError):
            removal.result(timeout=20)
    for refused in (idle, busy):
        assert refused.returncode == 2
        assert "Stop it first" in refused.stderr
    assert ledger.stat().st_size == 40

    # The killed Server's WAL stays as it is, too.
    names = ("server.db", "server.db-wal")
    before = [(data / name).read_bytes() for name in names]
    assert before[1]
    shown = repair(database, ledger)
    assert [(data / name).read_bytes() for name in names] == before
    with pytest.raises(AssertionError, match="teamup-server repair-ledger"):
        server.start()
    assert shown.returncode == 0, shown.stderr
    digest = re.search(r"--remove ([0-9a-f]{64})", shown.stdout)[1]
    removed = repair(database, ledger, "--remove", digest)
    assert removed.returncode == 0, removed.stderr
    assert ledger.read_bytes() == b""
    server.start()
    server.stop()
