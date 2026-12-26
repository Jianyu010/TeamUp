"""restore-by-hand (#862): real files, a real failed recovery, and a stop anywhere."""

import errno
import json
import logging
import os
import random
import shutil
import socket
import sqlite3
import subprocess
import sys
from contextlib import (
    closing,
    contextmanager,
    redirect_stderr,
    redirect_stdout,
    suppress,
)
from dataclasses import asdict, replace
from io import StringIO
from itertools import count, product
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

import pytest

from scripts.ops.server_update import __main__ as command_line
from scripts.ops.server_update import compare_copies, manual_recovery
from scripts.ops.server_update import host as host_module
from scripts.ops.server_update import worker as worker_module
from scripts.ops.server_update.host import HostFailure, UpdateConfig
from scripts.ops.server_update.manual_recovery import ManualRecovery
from tests._env import PROCESS_START_TIMEOUT, minimal_env

SUFFIXES = ("", "-wal", "-shm", "-journal")
JOB = "6f1c7a52-5f0e-4b7e-9d55-1c1f0b8f6a01"
STOPS = {"wal": 210, "journal": 203}  # over all end states; each stop follows another change
LATE_STOPS = (250, 46)  # with a file of its own at the live path, and with a shared one
FOREIGN_JOURNAL = b"journal of another program"


@pytest.fixture(autouse=True)
def no_real_sync():
    """Hundreds of real syncs take most of the time and show nothing here."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(os, "fsync", lambda _: None)
        yield


WATCHED = set()  # the live files, while only the code under test runs


def _watch(event, arguments):
    """Python reports every deletion, move and opening here, whichever function makes it."""
    if not WATCHED:
        return
    if event == "os.remove":
        changed = arguments[0]
    elif event == "os.rename":
        changed = arguments[1]
    elif event == "os.truncate" or event == "open" and arguments[2] & (os.O_WRONLY | os.O_RDWR):
        changed = arguments[0]
    else:
        return
    if isinstance(changed, str | bytes | os.PathLike) and os.fsdecode(changed) in WATCHED:
        raise AssertionError(f"{event} deletes or overwrites the live file {changed}")


sys.addaudithook(_watch)


@contextmanager
def _watched(site):
    """No live file that can hold data may be deleted or replaced: only moved away, or linked."""
    WATCHED.update(f"{site.live}{suffix}" for suffix in ("", "-wal", "-journal"))
    try:
        yield
    finally:
        WATCHED.clear()


class Interrupted(BaseException):
    """The process dies here."""


class Site:
    """An installation whose candidate has written and failed."""

    def __init__(self, folder, mode="wal"):
        self.state = folder / "state"
        self.state.mkdir(mode=0o700)
        root = folder / "install"
        self.previous, self.candidate = (root / "releases" / name for name in ("prior", "next"))
        for release in (self.previous, self.candidate):
            release.mkdir(parents=True)
        self.current = root / "current"
        self.current.symlink_to(self.previous)
        self.live = folder / "live.db"
        self.directory = self.state / JOB
        self.displaced = self.directory / "displaced.sqlite3"
        self.guard = self.state / "recovery.pending"
        with closing(sqlite3.connect(self.live)) as connection, connection:
            if mode != "journal":
                connection.execute("PRAGMA journal_mode = WAL")
            connection.execute("CREATE TABLE records (value)")
            connection.execute("INSERT INTO records VALUES ('before')")
        self.config = UpdateConfig(
            socket=self.state / "worker.sock",
            state_dir=self.state,
            install_root=root,
            database=self.live,
            health_url="http://127.0.0.1:9/v1/version",
            python="/usr/bin/python3",
            uv="/usr/bin/uv",
            catalog=str(folder / "feed.json"),
            start_command=("/bin/false",),
            stop_command=("/bin/false",),
            notice_command=("/bin/false",),
        )
        worker = self.worker()
        self.job = {
            "job_id": JOB,
            "state": "restarting",
            "phase": "switching",
            "candidate": str(self.candidate.resolve()),
            "previous_release": str(self.previous.resolve()),
            "release": {"version": "1.2.3.dev4", "commit": "a" * 40, "sha256": "0" * 64},
            "previous_version": "1.2.3.dev3",
            "observed_version": "1.2.3.dev3",
            "failure": None,
            "ledger": {"path": None, "found": False},
        }
        self.job["snapshot_digest"] = worker.host.take_recovery_snapshot(self.job)
        worker.jobs.save(self.job)
        worker.host.switch(self.candidate.resolve())
        self.open, self.lines = [], []
        {
            "wal": self._crash_with_wal,
            "journal": self._crash_with_journal,
            "closed": self._close_cleanly,
            "unused": lambda: None,
        }[mode]()
        self.mode = mode

    def _keep_as_after_a_crash(self, connection):
        """Closing would merge the files, so take them while they are in use."""
        contents = {
            suffix: Path(f"{self.live}{suffix}").read_bytes()
            for suffix in SUFFIXES
            if Path(f"{self.live}{suffix}").exists()
        }
        written = self.live.stat()
        connection.close()
        for suffix, content in contents.items():
            Path(f"{self.live}{suffix}").write_bytes(content)
        os.utime(self.live, ns=(written.st_atime_ns, written.st_mtime_ns))

    def _crash_with_wal(self):
        connection = sqlite3.connect(self.live)
        connection.execute("PRAGMA journal_mode = WAL")
        connection.execute("PRAGMA wal_autocheckpoint = 0")
        connection.execute("INSERT INTO records VALUES ('candidate')")
        connection.commit()
        self._keep_as_after_a_crash(connection)

    def _close_cleanly(self):
        with closing(sqlite3.connect(self.live)) as connection, connection:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.execute("INSERT INTO records VALUES ('candidate')")

    def _crash_with_journal(self):
        """The main file has pages of an unfinished transaction; the journal undoes them."""
        connection = sqlite3.connect(self.live)
        connection.execute("INSERT INTO records VALUES ('candidate')")
        connection.commit()
        connection.execute("PRAGMA cache_size = 1")
        connection.execute("UPDATE records SET value = 'unfinished'")
        connection.executemany(
            "INSERT INTO records VALUES (?)", [("unfinished" * 100,) for _ in range(200)]
        )
        self._keep_as_after_a_crash(connection)

    def worker(self):
        worker = worker_module.Worker(self.config, architecture="arm64")
        self._fake(worker.host)
        return worker

    def _fake(self, host):
        def prepare(command, *, code, **_):
            # The real tool needs a process of its own; the command line test uses it.
            Path(command[command.index("--destination") + 1]).write_bytes(
                (self.directory / "quiesced.sqlite3").read_bytes()
            )

        host._run = prepare
        host.is_down = lambda: True

    def command(self):
        command = ManualRecovery(self.config, self.lines.append)
        self._fake(command.host)
        return command

    def recover(self, *, apply=True, **options):
        """Run it, and return what it printed."""
        self.lines.clear()
        self.command().run(apply=apply, **options)
        return "\n".join(self.lines)

    def close(self):
        for connection in self.open:
            connection.close()

    def write_late(self, *, hot):
        """Another program uses the live path after a stop, and may crash."""
        connection = sqlite3.connect(self.live)
        connection.execute("PRAGMA journal_mode = WAL")
        connection.execute("PRAGMA wal_autocheckpoint = 0")
        connection.execute("CREATE TABLE IF NOT EXISTS records (value)")
        connection.executemany("INSERT INTO records VALUES (?)", [("late",)] * 40)
        connection.commit()
        if hot:
            self._keep_as_after_a_crash(connection)
        else:
            connection.close()

    def write_as_another_program(self):
        if self.mode == "journal":
            Path(f"{self.live}-journal").write_bytes(FOREIGN_JOURNAL)
            return
        connection = sqlite3.connect(self.live)
        self.open.append(connection)
        connection.execute("PRAGMA wal_autocheckpoint = 0")
        connection.execute("INSERT INTO records VALUES ('outside')")
        connection.commit()

    def files(self):
        """Every database file and link, with its content and identity."""
        return self._read([*self.live.parent.glob("live.db*"), *self.directory.rglob("*")])

    def everything(self):
        """Also the guard, the jobs and whatever else a run may touch."""
        return self._read([*self.live.parent.glob("live.db*"), *self.state.rglob("*"), self.current])

    @staticmethod
    def _read(paths):
        return {
            path: (path.lstat().st_ino, os.readlink(path) if path.is_symlink() else path.read_bytes())
            for path in paths if path.is_symlink() or path.is_file()
        }

    def sets(self):
        """The sets that hold writes, without the snapshot and its copies."""
        sets = {"live": self.live, "displaced": self.displaced}
        for aside in self.directory.glob("set-aside-*"):
            sets[aside.name] = aside / "database.sqlite3"
        return {name: _records(path) for name, path in sets.items() if path.exists()}

    def saved(self):
        return self.worker().jobs.load()


def _records(database):
    """The rows, read from a copy so that the files stay as they are; None if unreadable."""
    with TemporaryDirectory(dir=database.parent) as folder:
        copy = Path(folder) / "copy.db"
        for suffix in SUFFIXES:
            if Path(f"{database}{suffix}").exists():
                Path(f"{copy}{suffix}").write_bytes(Path(f"{database}{suffix}").read_bytes())
        try:
            with closing(sqlite3.connect(copy)) as connection:
                return [v for (v,) in connection.execute("SELECT value FROM records")]
        except sqlite3.DatabaseError:
            return None


def _fail(error):
    def call(*_, **__):
        raise error

    return call


def _move_raises(monkeypatch, blocked, error):
    """Without another one, it is the move of the live main file, right before publishing."""
    real = os.rename

    def change(source, target, **options):
        if source == blocked:
            raise error
        return real(source, target, **options)

    monkeypatch.setattr(os, "rename", change)


def _publish_raises_after(monkeypatch, site):
    real = os.link

    def change(source, target, **options):
        real(source, target, **options)
        if Path(target) == site.live:
            raise Interrupted

    monkeypatch.setattr(os, "link", change)


END_STATES = (
    "refused", "two sidecars", "replaced", "failed look", "failed prepare", "failed link",
    "failed move", "failed replace", "published", "failed start",
)

WRITTEN_BY_ANOTHER = END_STATES[:3]


def _fail_the_recovery(site, monkeypatch, failed_look, state):
    """Let the worker's own recovery end in rollback_failed."""
    worker = site.worker()
    monkeypatch.setattr(worker.host, "stop", lambda: None)
    monkeypatch.setattr(worker.host, "version", lambda: None)
    with monkeypatch.context() as patch:
        if state in (*WRITTEN_BY_ANOTHER, "replaced cleanly"):
            with patch.context() as crash, pytest.raises(Interrupted):
                _move_raises(crash, site.live, Interrupted())
                worker.run_pending()
            if state.startswith("replaced"):
                other = site.live.with_name("other.db")
                with closing(sqlite3.connect(other)) as connection, connection:
                    if site.mode != "journal":
                        connection.execute("PRAGMA journal_mode = WAL")
                    connection.execute("CREATE TABLE records (value)")
                    connection.execute("INSERT INTO records VALUES ('other')")
                other.replace(site.live)
            if state != "replaced cleanly":
                site.write_as_another_program()
            if state == "two sidecars":
                other = "journal" if site.mode == "wal" else "wal"
                Path(f"{site.live}-{other}").write_bytes(FOREIGN_JOURNAL)
        elif state == "failed prepare":
            patch.setattr(worker.host, "_run", _fail(HostFailure("snapshot_failed")))
        elif state == "failed link":
            patch.setattr(os, "link", _fail(PermissionError("no hard links here")))
        elif state == "failed move":
            sidecar = Path(f"{site.live}-{site.mode}")
            _move_raises(patch, sidecar, OSError("injected"))
        elif state == "failed replace":
            _move_raises(patch, site.live, OSError("injected"))
        elif state == "published":
            patch.setattr(worker.host, "switch", _fail(OSError("injected")))
        elif state == "failed start":
            patch.setattr(worker.host, "start", _fail(HostFailure("service_start_failed")))
        if state == "failed look":
            failed_look(Path(f"{site.live}-{site.mode}"), "EIO")
        worker.run_pending()
    monkeypatch.undo()
    assert site.saved()["state"] == "rollback_failed"


def _stop_at(monkeypatch, step):
    """Die after the given change that the command makes; None only counts them."""
    count = [0]

    def patched(real):
        def change(*arguments, **options):
            result = real(*arguments, **options)
            count[0] += 1
            if count[0] == step:
                raise Interrupted
            return result

        return change

    for name in ("replace", "link", "unlink", "rename", "fsync"):
        monkeypatch.setattr(os, name, patched(getattr(os, name)))
    monkeypatch.setattr(worker_module.Jobs, "save", patched(worker_module.Jobs.save))
    return count


def _assert_recovered(site, state):
    assert _records(site.live) == ["before"]
    assert [path.name for path in site.live.parent.glob("live.db*")] == ["live.db"]
    assert _records(site.displaced) == ["before", "candidate"]
    record = (site.directory / "restored-file").read_text()
    assert record == f"{site.live.stat().st_ino}\n"  # without "displaced-nothing"
    others = {
        name: rows
        for name, rows in site.sets().items()
        if name not in ("live", "displaced")
    }
    if state in WRITTEN_BY_ANOTHER:
        assert list(others) == ["set-aside-1"]
        aside = site.directory / "set-aside-1" / "database.sqlite3"
        if site.mode == "journal":
            assert Path(f"{aside}-journal").read_bytes() == FOREIGN_JOURNAL
        else:
            assert others["set-aside-1"] == [
                "other" if state == "replaced" else "before", "outside",
            ]
        if state == "two sidecars":
            other = "journal" if site.mode == "wal" else "wal"
            assert Path(f"{aside}-{other}").read_bytes() == FOREIGN_JOURNAL
    else:
        assert not others
    assert site.current.resolve() == site.previous.resolve()
    assert not site.guard.exists()
    job = site.saved()
    assert (job["state"], job["phase"]) == ("rollback_failed", "recovery_ready")


@pytest.mark.parametrize("mode", ["wal", "journal"])
def test_a_stop_after_any_change_can_be_repeated(every_case, monkeypatch, failed_look, mode):
    stops = {}

    def check(folder, state):
        step, total = 0, 1
        while step <= total:
            (folder / str(step)).mkdir()
            site = Site(folder / str(step), mode)
            try:
                _fail_the_recovery(site, monkeypatch, failed_look, state)
                with monkeypatch.context() as patch:
                    count = _stop_at(patch, step)
                    if step == 0:  # no stop, only count
                        site.recover()
                        total = stops[state] = count[0]
                    else:
                        with pytest.raises(Interrupted):
                            site.recover()
                assert ["before", "candidate"] in site.sets().values()
                site.recover()
                _assert_recovered(site, state)
                assert "Not known to belong to a main" not in "\n".join(site.lines), "a needless hint"
                before = site.everything()
                assert "Not known to belong to a main" not in site.recover()
                assert site.everything() == before
            except BaseException as error:
                error.add_note(f"stop after change {step} of {total}")
                raise
            finally:
                site.close()
            step += 1

    every_case(check, count=len(END_STATES), state=END_STATES)
    assert sum(stops.values()) == STOPS[mode]


def test_what_a_program_writes_after_a_stop_is_kept_apart(every_case, monkeypatch, failed_look):
    """It writes 40 rows, and either closes cleanly or leaves a hot WAL."""
    checked, shared = [], []

    def check(folder, state, hot, mode):
        step, stopped = 1, True
        while stopped:
            (folder / str(step)).mkdir()
            site = Site(folder / str(step), mode)
            try:
                _fail_the_recovery(site, monkeypatch, failed_look, state)
                stopped = False
                with monkeypatch.context() as patch, suppress(Interrupted):
                    count = _stop_at(patch, step)
                    stopped = True
                    site.recover()
                    stopped = count[0] >= step
                if site.live.exists() and site.live.samefile(site.displaced):
                    shared.append((state, step))  # the contract says that this stays open
                else:
                    checked.append((state, step))
                    site.write_late(hot=hot)
                    site.recover()
                    sets = site.sets()
                    assert None not in sets.values(), sets
                    late = [name for name, rows in sets.items() if rows.count("late") == 40]
                    assert late, sets
                    assert sets.pop("displaced") == ["before", "candidate"]
                    assert sets.pop("live") == ["before", *["late"] * 40 * ("live" in late)]
                    if state == "replaced cleanly":
                        assert any(rows[:1] == ["other"] for rows in sets.values()), sets
                    elif state in WRITTEN_BY_ANOTHER:
                        base = "other" if state == "replaced" else "before"
                        assert any(rows[:2] == [base, "outside"] for rows in sets.values()), sets
                    assert site.current.resolve() == site.previous.resolve()
                    assert not site.guard.exists()
            except BaseException as error:
                error.add_note(f"stop after change {step}")
                raise
            finally:
                site.close()
            step += 1

    every_case(
        check, count=12, mode=("wal",), hot=(False, True),
        state=(*WRITTEN_BY_ANOTHER, "replaced cleanly", "failed replace", "published"),
    )
    assert (len(checked), len(shared)) == LATE_STOPS


def test_a_stop_after_a_candidate_that_closed_cleanly(every_case, monkeypatch, failed_look):
    """Its set has no sidecar, so another program's sidecar must not become part of it."""

    def check(folder, step):
        site = Site(folder, "closed")
        _fail_the_recovery(site, monkeypatch, failed_look, "replaced")
        with monkeypatch.context() as patch, pytest.raises(Interrupted):
            _stop_at(patch, step)
            site.recover()
        site.recover()
        _assert_recovered(site, "replaced")
        assert not Path(f"{site.displaced}-wal").exists()
        site.close()

    every_case(check, count=21, step=range(1, 22))


def test_a_look_at_the_state_changes_nothing(every_case, monkeypatch, failed_look):
    def check(folder, mode, state):
        site = Site(folder, mode)
        _fail_the_recovery(site, monkeypatch, failed_look, state)
        before = site.everything()
        with monkeypatch.context() as patch:
            for name in ("replace", "link", "unlink", "rename", "mkdir"):
                patch.setattr(os, name, _fail(AssertionError("changed")))
            output = site.recover(apply=False)
        assert site.everything() == before
        assert "Nothing was changed" in output
        displaced = state not in ("failed look", "failed prepare", "failed link", "failed move")
        holder = site.displaced if displaced else site.live
        assert f"writes, if it made any, are in: {holder}" in output
        assert _records(holder) == ["before", "candidate"]
        assert ("Another program wrote to" in output) == (state in WRITTEN_BY_ANOTHER)
        assert ("restored database is in place" in output) == (
            state in ("published", "failed start")
        )
        site.close()

    every_case(check, count=20, mode=("wal", "journal"), state=END_STATES)


def test_newer_writes_in_the_restored_database_are_kept(every_case, monkeypatch, failed_look):
    def check(folder, state, how):
        site = Site(folder)
        _fail_the_recovery(site, monkeypatch, failed_look, state)
        if how == "journal":  # the main file is still equal to the snapshot
            Path(f"{site.live}-journal").write_bytes(FOREIGN_JOURNAL)
        connection = sqlite3.connect(site.live)
        if how == "open":
            connection.execute("PRAGMA journal_mode = WAL")
            connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        if how != "journal":
            connection.execute("INSERT INTO records VALUES ('newer')")
            connection.commit()
        if how == "closed":
            connection.close()
        before = site.files()
        assert "was used. It stays as it is" in site.recover(apply=False)
        assert "It keeps its newer writes" in site.recover()
        assert site.files() == before
        assert _records(site.live) == ["before", *["newer"] * (how != "journal")]
        assert _records(site.displaced) == ["before", "candidate"]
        assert site.current.resolve() == site.previous.resolve()
        assert not site.guard.exists()
        assert site.saved()["phase"] == "recovery_ready"
        connection.close()

    every_case(check, count=6, state=("published", "failed start"), how=("open", "closed", "journal"))


def test_a_database_that_this_job_did_not_restore_is_refused(
    every_case, monkeypatch, failed_look
):
    """Either another file took its place, or an older worker left no record."""

    def check(folder, state, how):
        site = Site(folder)
        _fail_the_recovery(site, monkeypatch, failed_look, state)
        with closing(sqlite3.connect(site.live)) as connection, connection:
            connection.execute("INSERT INTO records VALUES ('newer')")
        if how == "replaced":
            other = site.live.with_name("other.db")
            other.write_bytes(site.live.read_bytes())
            other.replace(site.live)
        elif how == "no record":
            (site.directory / "restored-file").unlink()
        else:
            (site.directory / "restored-file").write_text(str(site.live.stat().st_ino))
        before, job = site.files(), site.saved()
        for apply in (False, True):
            with pytest.raises(ValueError, match="nor recorded as the file"):
                site.recover(apply=apply)
            assert f"writes, if it made any, are in: {site.displaced}" in "\n".join(site.lines)
            assert (site.files(), site.saved()) == (before, job)
        if how == "replaced":  # the operator gives it up, and moves it away whole
            mine = folder / "mine"
            mine.mkdir()
            for path in folder.glob("live.db*"):
                path.rename(mine / path.name)
            site.recover()
            assert _records(site.live) == ["before"]
            assert _records(mine / "live.db") == ["before", "newer"]
        else:
            for apply in (False, True):
                text = site.recover(apply=apply, keep_live=True)
                assert "kept because --keep-live-database asks for it" in text
                assert "No record shows that this job restored it" in text
                assert "restored database is in place" not in text
                assert ("It keeps its newer writes" in text) == apply
                assert site.files() == before
        assert _records(site.displaced) == ["before", "candidate"]
        assert site.current.resolve() == site.previous.resolve()
        assert (site.saved()["phase"], site.guard.exists()) == ("recovery_ready", False)

    every_case(
        check, count=6, state=("published", "failed start"),
        how=("replaced", "no record", "torn record"),
    )


def test_a_failed_look_is_refused_before_any_change(every_case, monkeypatch, failed_look):
    def check(folder, state, place, error):
        site = Site(folder)
        _fail_the_recovery(site, monkeypatch, failed_look, state)
        before = site.everything()
        blocked = {
            "prepared": site.directory / "restore.sqlite3",
            "guard": site.guard,
        } | {
            f"{name}{suffix}": Path(f"{database}{suffix}")
            for name, database in (("live", site.live), ("displaced", site.displaced))
            for suffix in ("", "-wal", "-journal")
        }
        failed_look(blocked[place], error)
        for apply in (False, True):
            with pytest.raises(OSError, match="injected"):
                site.recover(apply=apply)
        monkeypatch.undo()
        assert site.everything() == before
        site.close()

    every_case(
        check,
        count=48,
        state=("refused", "published"),
        place=(
            "live", "live-wal", "live-journal", "displaced", "displaced-wal",
            "displaced-journal", "prepared", "guard",
        ),
        error=("ELOOP", "EACCES", "EIO"),
    )


def test_a_program_that_writes_while_the_command_works(every_case, monkeypatch, failed_look):
    """It is noticed, nothing is lost, and the next run finishes."""

    def check(folder, moment):
        site = Site(folder)
        _fail_the_recovery(site, monkeypatch, failed_look, "replaced")
        command = site.command()
        written = []

        def write_once():
            if not written:
                written.append(True)
                site.close()
                site.write_late(hot=False)

        with monkeypatch.context() as patch:
            if moment == "copy":
                real_copy = manual_recovery._copy

                def copy(*arguments):
                    real_copy(*arguments)
                    write_once()

                patch.setattr(manual_recovery, "_copy", copy)
                message = "is writing to the live database"
            elif moment == "moved":
                real_rename = os.rename

                def rename(source, target):
                    real_rename(source, target)
                    if source == site.live:
                        write_once()

                patch.setattr(os, "rename", rename)
                message = "is writing to the live database"
            else:
                real_restore = command.host.restore_recovery_snapshot

                def restore(job):
                    real_restore(job)
                    write_once()

                patch.setattr(command.host, "restore_recovery_snapshot", restore)
                message = "changed during the restore"
            with pytest.raises(ValueError, match=message):
                command.run(apply=True)
        site.recover()
        databases = [
            site.live, site.displaced, *site.directory.glob("set-aside-*/database.sqlite3"),
        ]
        assert any((_records(path) or []).count("late") == 40 for path in databases)
        assert _records(site.live)[0] == "before"
        assert _records(site.displaced) == ["before", "candidate"]
        assert not site.guard.exists()

    every_case(check, count=3, moment=("copy", "moved", "restore"))


def test_a_set_aside_file_is_never_changed(tmp_path, monkeypatch, failed_look):
    """Its number is taken, and a stopped run left part of a copy."""
    site = Site(tmp_path)
    _fail_the_recovery(site, monkeypatch, failed_look, "refused")
    copied = Path(f"{site.live}-wal").read_bytes()[:100]
    for name, content in (
        ("set-aside-1/database.sqlite3", b"earlier"), ("aside.partial/database.sqlite3-wal", copied),
    ):
        (site.directory / name).parent.mkdir()
        (site.directory / name).write_bytes(content)
    site.recover()
    assert (site.directory / "set-aside-1" / "database.sqlite3").read_bytes() == b"earlier"
    assert _records(site.directory / "set-aside-2" / "database.sqlite3") == ["before", "outside"]
    assert not (site.directory / "aside.partial").exists()
    output = site.recover(apply=False)
    assert all(f"earlier run: {site.directory / f'set-aside-{n}'}" in output for n in (1, 2))
    site.close()


def test_no_live_name_leads_to_the_displaced_set(every_case, monkeypatch, failed_look):
    """A later writer cannot reach the candidate's set, with or without a foreign one."""

    def check(folder, state):
        site = Site(folder)
        _fail_the_recovery(site, monkeypatch, failed_look, state)
        kept = site.displaced.read_bytes()
        linked = os.link

        def link(source, target):
            if Path(target) == site.live:
                raise Interrupted
            linked(source, target)

        with monkeypatch.context() as patch, pytest.raises(Interrupted):
            patch.setattr(os, "link", link)
            site.recover()
        assert not site.live.exists()
        site.write_late(hot=False)
        assert site.displaced.read_bytes() == kept
        site.recover()
        assert _records(site.displaced) == ["before", "candidate"]
        site.close()

    every_case(check, count=2, state=("refused", "failed replace"))


def test_the_writes_of_a_candidate_that_closed_cleanly(every_case, monkeypatch, failed_look):
    """No sidecar shows whose set it is, so the main files decide."""

    def check(folder, state):
        site = Site(folder, "closed")
        _fail_the_recovery(site, monkeypatch, failed_look, state)
        if state == "published":
            site.write_as_another_program()
        before = site.files()
        if state == "published":
            assert _records(site.displaced) == ["before", "candidate"]
            assert "It keeps its newer writes" in site.recover()
            assert site.files() == before
        else:
            holder = site.displaced if state == "replaced" else site.live
            output = site.recover(apply=False)
            assert f"writes, if it made any, are in: {holder}" in output
            assert "candidate" in _records(holder)
            site.recover()
            assert _records(site.live) == ["before"]
            assert _records(site.displaced) == ["before", "candidate"]
        site.close()

    every_case(check, count=4, state=("failed link", "failed replace", "replaced", "published"))


def test_a_backup_of_the_restored_database_does_not_count_as_use(
    tmp_path, monkeypatch, failed_look
):
    site = Site(tmp_path)
    _fail_the_recovery(site, monkeypatch, failed_look, "published")
    left = [Path(f"{site.live}{suffix}") for suffix in ("-wal", "-shm")]
    for path in left:
        path.touch()
    site.recover()
    for path in left:  # its reader may still have them open
        assert path.read_bytes() == b""
        path.unlink()
    _assert_recovered(site, "published")


def test_what_the_command_refuses(every_case, monkeypatch, failed_look):
    def check(folder, reason):
        site = Site(folder)
        _fail_the_recovery(site, monkeypatch, failed_look, "failed link")
        job = site.saved()
        worker = site.worker()
        jobs = {
            "acknowledged": ({"operator_recovered": True}, "acknowledged"),
            "not failed": ({"state": "rolled_back"}, "not in rollback_failed"),
            "wrong digest": ({"snapshot_digest": "0" * 64}, "recorded digest"),
        }
        if reason in jobs:
            changes, message = jobs[reason]
            job.update(changes)
        elif reason == "not recorded":
            del job["restore_database"]
            worker.host.switch(site.previous.resolve())
            message = "not recorded"
        elif reason == "other release":
            other = site.previous.with_name("other")
            other.mkdir()
            worker.host.switch(other.resolve())
            message = "outside the failed deployment"
        elif reason == "other guard":
            site.guard.write_text("another job\n")
            message = "different deployment"
        worker.jobs.save(job)
        before = site.everything()
        for apply in (False, True):
            with pytest.raises(ValueError, match=message):
                site.recover(apply=apply)
        assert site.everything() == before

    every_case(
        check,
        count=6,
        reason=(
            "acknowledged", "not failed", "wrong digest", "not recorded",
            "other release", "other guard",
        ),
    )


def test_a_prepared_database_that_is_not_the_snapshot_is_replaced(
    every_case, monkeypatch, failed_look
):
    def check(folder, state):
        step, stopped = 1, True
        while stopped:
            (folder / str(step)).mkdir()
            site = Site(folder / str(step))
            _fail_the_recovery(site, monkeypatch, failed_look, state)
            prepared = site.directory / "restore.sqlite3"
            prepared.write_bytes(b"not the snapshot")
            with monkeypatch.context() as patch, suppress(Interrupted):
                count = _stop_at(patch, step)
                site.recover()
            stopped = count[0] >= step
            site.recover()
            _assert_recovered(site, state)
            assert not (site.directory / "restore.partial.sqlite3").exists()
            site.close()
            step += 1
        assert step > 8

    every_case(check, count=2, state=("refused", "failed link"))


def test_a_record_that_does_not_fit_is_refused(every_case, monkeypatch, failed_look):
    """The live database is the candidate's, but has the recorded number by chance."""

    def check(folder, state, phase, prepared):
        site = Site(folder)
        _fail_the_recovery(site, monkeypatch, failed_look, state)
        if not prepared:
            (site.directory / "restore.sqlite3").unlink()
        alone = (state, phase, prepared) == ("failed link", "recovering", False)
        message = "nor recorded as the file" if alone else "the restore was not finished"
        site.worker().jobs.save({**site.saved(), "phase": phase})
        if phase == "recovery_ready":
            site.worker().host.switch(site.previous.resolve())
        (site.directory / "restored-file").write_text(f"{site.live.stat().st_ino}\n")
        before = site.everything()
        for options in ({"apply": False}, {}, {"keep_live": True})[: 2 if alone else 3]:
            with pytest.raises(ValueError, match=message):
                site.recover(**options)
            assert site.everything() == before
        if not alone:  # the way on that the message names
            record = site.directory / "restored-file"
            record.rename(record.with_name("restored-file.old"))
            if phase == "recovery_ready":
                with pytest.raises(ValueError, match="nor recorded as the file"):
                    site.recover()
            else:
                site.recover()
                assert _records(site.live) == ["before"]
                assert _records(site.displaced) == ["before", "candidate"]
        site.close()

    # Without restore.sqlite3 and a displaced file, recovery_ready is the only evidence,
    # so that combination is a finished restore whose displaced file is gone.
    every_case(
        check, count=4, phase=("recovering", "recovery_ready"), prepared=(True,),
        state=("failed link", "failed replace"),
    )
    every_case(
        check, count=2, phase=("recovering",), prepared=(False,),
        state=("failed link", "failed replace"),
    )


def test_sidecars_without_a_main_file_are_not_the_candidates(
    tmp_path, monkeypatch, failed_look
):
    """Somebody removed the live main file, but not its sidecar."""
    _a_new_database_beside_displaced_sidecars(tmp_path / "wal", monkeypatch, failed_look)
    folder = tmp_path / "closed"
    folder.mkdir()
    site = Site(folder, "closed")
    _fail_the_recovery(site, monkeypatch, failed_look, "failed replace")
    site.live.unlink()
    Path(f"{site.live}-journal").write_bytes(FOREIGN_JOURNAL)
    site.recover()
    aside = site.directory / "set-aside-1" / "database.sqlite3-journal"
    assert aside.read_bytes() == FOREIGN_JOURNAL
    assert not Path(f"{site.displaced}-journal").exists()
    assert _records(site.live) == ["before"]
    assert _records(site.displaced) == ["before", "candidate"]


def test_a_main_file_apart_from_its_displaced_sidecars_is_named_with_a_check(
    every_case, monkeypatch, failed_look
):
    """A worker from before #844 stopped after it had displaced the first sidecar."""

    def check(folder, closed, tables):
        site = Site(folder / "a 'folder'")
        _fail_the_recovery(site, monkeypatch, failed_look, "failed link")
        with closing(sqlite3.connect(site.live)) as connection:
            connection.execute("PRAGMA wal_autocheckpoint = 0")
            if tables:
                connection.execute("CREATE TABLE more (value)")
                connection.execute("CREATE TABLE messages (created_at TEXT)")
                connection.execute("INSERT INTO messages VALUES ('2026-12-26T10:00:00Z')")
            connection.executemany("INSERT INTO records VALUES (?)", [("last",)] * 40)
            connection.commit()
            site._keep_as_after_a_crash(connection)
        rows = ["before", "candidate", *["last"] * 40]
        assert _records(site.live) == rows
        wal = Path(f"{site.displaced}-wal")
        os.replace(f"{site.live}-wal", wal)
        assert _records(site.live) == ["before"], "the rows must be only in the WAL"
        aside = site.directory / "set-aside-1" / "database.sqlite3"

        def look(output, main):
            assert "Another program" not in output and "is missing" not in output
            assert output.count(f"These files may belong together: {main}, {wal}\n") == 1
            assert "Delete none of them, and do not open one alone" in output
            assert "The check cannot prove that the files belong together" in output
            assert "rows that you know, and at the times of the last messages in each" in output
            command, = [line for line in output.splitlines() if line.startswith("(umask")]
            before = site.files()
            result = subprocess.run(["sh", "-c", command], check=True, capture_output=True, text=True)
            copies, *found = result.stdout.splitlines()
            more = [
                "messages, latest created_at: none alone, 2026-12-26T10:00:00Z together",
                "messages, rows: none alone, 1 together", "more, rows: none alone, 0 together",
            ]
            assert found == [
                "alone: ok", "together: ok", *more[:3 * tables],
                "records, rows: 1 alone, 42 together",
                "End of the differences. They do not prove that the files belong together.",
            ]
            assert _records(Path(copies) / "together.sqlite3") == rows
            assert Path(copies).stat().st_mode & 0o077 == 0
            shutil.rmtree(copies)
            assert site.files() == before, "the check changed the originals"

        look(site.recover(apply=False), site.live)
        output = site.recover()
        assert f"{aside}, {wal}" in output
        look(output[output.index(f"These files may belong together: {aside}"):], aside)
        if closed:  # the previous release has started and used the restored database
            with closing(sqlite3.connect(site.live)) as connection, connection:
                connection.execute("INSERT INTO records VALUES ('newer')")
        for apply in (False, True, True):
            look(site.recover(apply=apply), aside)

        def acknowledge(*options):
            output = StringIO()
            with (
                monkeypatch.context() as patch, redirect_stdout(output), redirect_stderr(output)
            ):
                patch.setattr(host_module.Host, "version", lambda _: site.job["previous_version"])
                patch.setattr(command_line.UpdateConfig, "read", lambda _: site.config)
                patch.setattr(command_line.os, "umask", lambda _: None)
                patch.setattr(sys, "argv", ["", "acknowledge-recovery", "--config", "x", *options])
                return command_line.main(), output.getvalue()

        before, job = site.files(), site.saved()  # the worker lock is new
        status, output = acknowledge()
        assert (status, "again with --files-checked" in output) == (1, True), output
        look(output, aside)
        assert (site.files(), site.saved()) == (before, job)
        if closed:
            wal.unlink()  # nothing is apart any more
        status, output = acknowledge(*[] if closed else ["--files-checked"])
        assert (status, output) == (0, "")
        assert site.saved()["operator_recovered"] is True

    def in_folder(folder, **case):
        (folder / "a 'folder'").mkdir()
        check(folder, **case)

    every_case(in_folder, count=4, closed=(False, True), tables=(False, True))


def test_the_check_says_when_a_copy_is_damaged(tmp_path):
    """The copies can be unreadable, or fail only the integrity check."""
    with closing(sqlite3.connect(tmp_path / "alone.sqlite3")) as connection, connection:
        connection.execute("CREATE TABLE records (value)")
        connection.executemany("INSERT INTO records VALUES (?)", [("x" * 500,)] * 100)
        connection.execute("CREATE TABLE indexed (value)")
        connection.execute("INSERT INTO indexed VALUES ('marker')")
        connection.execute("CREATE INDEX by_value ON indexed (value)")
    good = (tmp_path / "alone.sqlite3").read_bytes()
    at = good.rindex(b"marker")  # in the index, so that every row can still be counted
    for damaged in (b"no database" * 500, good[:at] + b"mARKER" + good[at + 6:]):
        (tmp_path / "together.sqlite3").write_bytes(damaged)
        script = Path(host_module.__file__).with_name("compare_copies.py")
        result = subprocess.run(
            [sys.executable, "-I", script, tmp_path], check=False, capture_output=True, text=True
        )
        assert (result.returncode, result.stderr) == (1, "")
        first, second, last = result.stdout.splitlines()
        assert first == "alone: ok"
        assert second.startswith("together: this copy is damaged or cannot be read (")
        assert last == "The files may not belong together. Keep every original file."


def test_the_check_says_when_a_copy_cannot_be_looked_at(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(
        compare_copies.Path, "is_file", _fail(PermissionError(13, "Permission denied", "/a/path"))
    )
    assert compare_copies.main(tmp_path) == 1
    assert capsys.readouterr().out.splitlines()[:2] == [
        f"{name}: this copy is damaged or cannot be read (Permission denied)."
        for name in ("alone", "together")
    ]


def test_a_skip_in_a_case_is_not_a_failure(every_case):
    with pytest.raises(pytest.skip.Exception):
        every_case(lambda folder, case: pytest.skip("not here"), count=1, case=(1,))


@pytest.mark.parametrize("end", ["skip", "xfail"])
def test_a_skip_does_not_hide_an_earlier_failure(every_case, end):
    def check(folder, case):
        assert case, "the first one"
        getattr(pytest, end)("not here")

    with pytest.raises(pytest.fail.Exception, match="1 of 1 cases failed: case=0"):
        every_case(check, count=2, case=(0, 1))


def test_the_check_needs_both_copies_and_reads_a_journal(tmp_path):
    """A copy that failed is not "ok", and nothing is created."""
    script = Path(host_module.__file__).with_name("compare_copies.py")

    def check():
        return subprocess.run(
            [sys.executable, "-I", script, tmp_path], check=False, capture_output=True, text=True
        )

    result = check()
    message = "this copy is damaged or cannot be read (it is missing or empty)."
    assert result.stdout.splitlines()[:2] == [f"alone: {message}", f"together: {message}"]
    assert (result.returncode, list(tmp_path.iterdir())) == (1, [])
    folder = tmp_path / "site"
    folder.mkdir()
    site = Site(folder, "journal")
    shutil.copyfile(site.live, tmp_path / "together.sqlite3")
    shutil.copyfile(f"{site.live}-journal", tmp_path / "together.sqlite3-journal")
    (tmp_path / "alone.sqlite3").touch()
    result = check()
    assert result.stdout.splitlines()[:2] == [f"alone: {message}", "together: ok"]
    assert (result.returncode, (tmp_path / "alone.sqlite3").stat().st_size) == (1, 0)
    assert _records(tmp_path / "together.sqlite3") == ["before", "candidate"]


def test_rows_that_are_only_in_a_sidecar_stop_the_acknowledgment(every_case, monkeypatch):
    """With real files: its main file is displaced (F6), or the owner put another one in place (#892)."""

    def check(folder, case):
        site = Site(folder)
        wal = Path(f"{site.live}-wal")
        assert _records(site.live) == ["before", "candidate"]
        if case == "by hand":
            site.directory.joinpath("kept").mkdir()
            main = site.directory / "kept" / "original.sqlite3"
            os.replace(site.live, main)
            os.replace(wal, f"{site.displaced}-wal")
            wal = Path(f"{site.displaced}-wal")
            shutil.copyfile(site.directory / "quiesced.sqlite3", site.live)
            site.worker().host.switch(site.previous.resolve())
            site.worker().jobs.save({**site.job, "state": "rollback_failed"})
        else:
            main = site.displaced
            os.rename(site.live, main)
            site.worker().jobs.save({
                **site.job, "state": "rollback_failed", "phase": "recovering",
                "restore_database": True,
            })
            plan = site.recover(apply=False)
            assert "writes, if" not in plan and "will then be in" not in plan
            assert f"belong together: {main}, {wal}\n" in plan
            wal = site.directory / "set-aside-1" / "database.sqlite3-wal"
            assert f"belong together: {main}, {wal}\n" in site.recover()
        worker, lines = site.worker(), []
        monkeypatch.setattr(worker.host, "version", lambda: site.job["previous_version"])
        before = site.everything()
        with pytest.raises(ValueError, match="again with --files-checked"):
            worker.acknowledge_recovery(report=lines.append)
        assert site.everything() == before
        line = lines.index(f"These files may belong together: {main}, {wal}")
        result = subprocess.run(["sh", "-c", lines[line + 2]], check=True, capture_output=True, text=True)
        assert "records, rows: 1 alone, 2 together" in result.stdout
        with pytest.raises(ValueError, match="again with --files-checked"):  # not for its copies
            worker.acknowledge_recovery(report=lines.append)
        assert not any("check." in text for text in lines if text.startswith(("These", "Without")))
        worker.acknowledge_recovery(files_checked=True)
        assert site.saved()["operator_recovered"] is True

    every_case(check, count=2, case=("displaced", "by hand"))


def _a_new_database_beside_displaced_sidecars(folder, monkeypatch, failed_look):
    """A stop after the sidecar was displaced alone; then a program makes a new live database."""
    folder.mkdir()
    site = Site(folder)
    _fail_the_recovery(site, monkeypatch, failed_look, "failed link")
    site.live.unlink()
    left, wal = Path(f"{site.live}-wal"), Path(f"{site.displaced}-wal")
    content, real = left.read_bytes(), os.rename

    def stop(source, target):
        real(source, target)
        if Path(target) == wal:
            raise Interrupted

    host = site.worker().host
    with monkeypatch.context() as patch, pytest.raises(Interrupted):
        patch.setattr(os, "rename", stop)
        host.restore_recovery_snapshot(site.saved())
    assert wal.read_bytes() == content and not left.exists()
    rows = [f"new {number}" for number in range(40)]
    with closing(sqlite3.connect(site.live)) as connection, connection:
        connection.execute("CREATE TABLE records (value TEXT)")
        connection.executemany("INSERT INTO records VALUES (?)", [(row,) for row in rows])
    before = site.everything()
    with pytest.raises(ValueError, match="changed during recovery"):
        host.restore_recovery_snapshot(site.saved())
    assert site.everything() == before
    plan = site.recover(apply=False)
    assert f"Not known to belong to a main database file beside them: {wal}" in plan
    assert "candidate's writes, if" not in plan and "writes will then be in" not in plan
    site.recover()
    assert _records(site.directory / "set-aside-1" / "database.sqlite3") == rows
    assert wal.read_bytes() == content and not site.displaced.exists()
    assert _records(site.live) == ["before"]


def test_keeping_the_live_database_is_only_for_a_restored_one(
    every_case, monkeypatch, failed_look
):
    def check(folder, state):
        site = Site(folder)
        _fail_the_recovery(site, monkeypatch, failed_look, state)
        before = site.everything()
        with pytest.raises(ValueError, match="This is another state"):
            site.recover(keep_live=True)
        assert site.everything() == before
        site.close()

    every_case(check, count=3, state=("refused", "failed look", "published"))


def test_the_space_is_checked_before_the_first_change(every_case, monkeypatch, failed_look):
    """The need is exact: one byte less is refused, and the peak stays below it."""

    def check(folder, mode, state):
        site = Site(folder, mode)
        _fail_the_recovery(site, monkeypatch, failed_look, state)
        snapshot = (site.directory / "quiesced.sqlite3").stat().st_size
        sidecars = sum(
            Path(f"{site.live}{s}").stat().st_size
            for s in ("-wal", "-journal")
            if Path(f"{site.live}{s}").exists()
        )
        need = manual_recovery._SPARE_BYTES + {
            "failed prepare": 2 * snapshot, "failed link": 0,
        }.get(state, sidecars)
        used = _allocated(site)
        free = [need - 1]
        monkeypatch.setattr(
            manual_recovery.shutil, "disk_usage", lambda _: SimpleNamespace(free=free[0])
        )
        before = site.everything()
        for apply in (False, True):
            with pytest.raises(ValueError, match="not enough free space.* needed, .* free"):
                site.recover(apply=apply)
            assert site.everything() == before
        free[0] = need
        assert "Needs up to 17 MB of free space" in site.recover(apply=False)
        peak = [0]

        def measured(real):
            def change(*arguments, **options):
                peak[0] = max(peak[0], _allocated(site) - used)
                return real(*arguments, **options)

            return change

        with monkeypatch.context() as patch:
            for name in ("replace", "link", "unlink", "rename", "fsync"):
                patch.setattr(os, name, measured(getattr(os, name)))
            site.recover()
        assert peak[0] <= need
        assert peak[0] >= {"failed prepare": snapshot, "failed link": 0}.get(state, sidecars)
        site.close()

    every_case(
        check, count=8, mode=("wal", "journal"),
        state=("refused", "replaced", "failed prepare", "failed link"),
    )


def _allocated(site):
    """The bytes of all files; one file under two names counts once."""
    files = {}
    for path in site.live.parent.rglob("*"):
        if path.is_file() and not path.is_symlink():
            files[path.stat().st_ino] = path.stat().st_size
    return sum(files.values())


def test_the_space_check_after_a_stop_counts_only_what_is_left_to_copy(
    every_case, monkeypatch, failed_look
):
    """Files that only move cost nothing, and an unfinished copy is removed first."""

    def check(folder, left):
        site = Site(folder)
        _fail_the_recovery(site, monkeypatch, failed_look, "refused")
        snapshot = (site.directory / "quiesced.sqlite3").stat().st_size
        sidecars = Path(f"{site.live}-wal").stat().st_size
        fresh, partial = (site.directory / name for name in ("restore.partial.sqlite3", "aside.partial"))
        named, need, credit = [], sidecars, 0
        if left == "moved main":
            real_rename = os.rename

            def rename(source, target):
                real_rename(source, target)
                raise Interrupted

            with monkeypatch.context() as patch, pytest.raises(Interrupted):
                patch.setattr(os, "rename", rename)
                site.recover()
            assert (partial / "database.sqlite3").exists() and Path(f"{site.live}-wal").exists()
            need = 0
        elif left == "no main":
            for path in (site.live, site.displaced, Path(f"{site.displaced}-wal")):
                path.unlink()
            need = 0
        elif left == "copies":
            partial.mkdir()
            (partial / "database.sqlite3-wal").write_bytes(Path(f"{site.live}-wal").read_bytes())
            named, credit = [partial], sidecars
        else:
            fresh.write_bytes(b"x" * snapshot)
            named, credit = [fresh], snapshot
            if left == "unverified":  # the new copy takes its place
                fresh.unlink()
                with Path(f"{site.live}-wal").open("ab") as file:
                    file.write(bytes(3 * snapshot))
                (site.directory / "restore.sqlite3").write_bytes(b"x" * snapshot)
                named, need, credit = [], sidecars + 3 * snapshot, 0
            if left == "nothing prepared":
                (site.directory / "restore.sqlite3").unlink()
                need = max(2 * snapshot, snapshot + sidecars)
        need += manual_recovery._SPARE_BYTES
        used, before = _allocated(site), site.everything()
        free, peak = [need - credit - 1], [0]
        monkeypatch.setattr(
            manual_recovery.shutil, "disk_usage", lambda _: SimpleNamespace(free=free[0])
        )
        with pytest.raises(ValueError, match="not enough free space"):
            site.recover()
        assert site.everything() == before
        free[0] += 1
        output = site.recover(apply=False)
        assert [line for line in site.lines if "Unfinished copy" in line] == [
            f"Unfinished copy of a stopped run; a restore removes it: {path}" for path in named
        ], output

        def measured(real):
            def change(*arguments, **options):
                peak[0] = max(peak[0], _allocated(site) - used)
                return real(*arguments, **options)

            return change

        with monkeypatch.context() as patch:
            for name in ("replace", "link", "unlink", "rename", "fsync"):
                patch.setattr(os, name, measured(getattr(os, name)))
            site.recover()
        assert peak[0] <= free[0]
        assert _records(site.live) == ["before"]
        assert not fresh.exists() and not partial.exists()
        site.close()

    every_case(
        check, count=6,
        left=("moved main", "no main", "copies", "unfinished", "unverified", "nothing prepared"),
    )


def test_a_disk_that_fills_up_is_not_left_full(tmp_path, monkeypatch, failed_look):
    """The write itself fails, after a part of the copy."""
    site = Site(tmp_path)
    _fail_the_recovery(site, monkeypatch, failed_look, "refused")
    before = site.files()

    def copy(source, target, _size):
        target.write(source.read(100))
        target.flush()
        raise OSError(errno.ENOSPC, "No space left on device")

    with monkeypatch.context() as patch, pytest.raises(OSError, match="No space left"):
        patch.setattr(manual_recovery.shutil, "copyfileobj", copy)
        site.recover()
    assert site.files() == before
    site.recover()
    _assert_recovered(site, "refused")
    site.close()


def test_a_damaged_job_is_refused(every_case, monkeypatch, failed_look):
    def check(folder, damage):
        site = Site(folder)
        _fail_the_recovery(site, monkeypatch, failed_look, "failed link")
        job = site.saved()
        if damage in job:
            del job[damage]
        elif damage == "outside path":
            job["job_id"] = ".."
        elif damage == "release text":
            job["release"] = "1.2.3"
        else:
            job = {"empty": {}, "list": [], "relative path": {**job, "candidate": "next"}}[damage]
        with closing(sqlite3.connect(site.state / "jobs.sqlite3")) as connection, connection:
            connection.execute("UPDATE jobs SET details = ?", (json.dumps(job),))
        before = site.everything()
        message = "no verified snapshot" if damage == "snapshot_digest" else "job is damaged"
        for apply in (False, True):
            with pytest.raises(ValueError, match=message):
                site.recover(apply=apply)
        assert site.everything() == before

    every_case(
        check,
        count=13,
        damage=(
            "job_id", "state", "phase", "previous_version", "candidate", "previous_release",
            "release", "snapshot_digest", "empty", "list", "outside path", "release text",
            "relative path",
        ),
    )


def test_missing_databases_are_named(tmp_path, monkeypatch, failed_look):
    site = Site(tmp_path)
    _fail_the_recovery(site, monkeypatch, failed_look, "failed link")
    for path in tmp_path.glob("live.db*"):
        path.unlink()
    assert "The candidate's database is missing" in site.recover(apply=False)
    site.recover()
    assert _records(site.live) == ["before"]
    assert "displaced database with the candidate's writes is missing" in site.recover()


def test_a_restore_that_had_nothing_to_displace_is_recognized(every_case, monkeypatch, failed_look):
    """The live database was missing. The run stopped after it had put the restored one in place."""

    def check(folder, used, by):
        site = Site(folder)
        _fail_the_recovery(site, monkeypatch, failed_look, "failed link")
        for path in folder.glob("live.db*"):
            path.unlink()
        with monkeypatch.context() as patch, pytest.raises(Interrupted):
            _publish_raises_after(patch, site)
            if by == "command":
                site.recover()
            else:
                site.worker().host.restore_recovery_snapshot(site.saved())
        assert site.saved()["phase"] == "recovering"
        if used:
            with closing(sqlite3.connect(site.live)) as connection, connection:
                connection.execute("INSERT INTO records VALUES ('newer')")
        before = site.files()
        before.pop(site.directory / "restore.sqlite3")  # the other name of the live file
        site.worker().host.restore_recovery_snapshot(site.saved())  # the worker sees it too
        assert site.files() == before
        text = site.recover(apply=False)
        assert ("was used. It stays as it is" in text) == used
        assert "No record shows" not in text
        site.recover()
        assert site.files() == before
        assert _records(site.live) == ["before", *["newer"] * used]

    every_case(check, count=4, used=(False, True), by=("command", "worker"))


def test_a_database_that_the_candidate_never_used_stays(tmp_path, monkeypatch):
    site = Site(tmp_path, "unused")
    worker = site.worker()
    worker.host.switch(site.previous.resolve())
    monkeypatch.setattr(worker.host, "version", lambda: None)
    worker.host.stop = _fail(HostFailure("service_stop_failed"))
    worker.run_pending()
    Path(site.directory / "quiesced.sqlite3").write_bytes(b"a restore would fail")
    live = (site.live.stat().st_ino, site.live.read_bytes())
    assert "stays as it is" in site.recover()
    assert (site.live.stat().st_ino, site.live.read_bytes()) == live
    assert _records(site.live) == ["before"]
    assert set(site.sets()) == {"live"}
    assert not site.guard.exists()


def test_a_service_that_starts_after_the_first_look_is_noticed(tmp_path, monkeypatch, failed_look):
    site = Site(tmp_path)
    _fail_the_recovery(site, monkeypatch, failed_look, "failed link")
    site.guard.unlink()
    command = site.command()
    answers = iter([True, False])
    command.host.is_down = lambda: next(answers)
    before = site.files()
    with pytest.raises(ValueError, match="listening"):
        command.run(apply=True)
    assert site.files() == before
    assert site.guard.exists()


def test_the_command_line(tmp_path, monkeypatch, failed_look):
    """The real restore tool, lock, port and output."""
    site = Site(tmp_path)
    _fail_the_recovery(site, monkeypatch, failed_look, "failed prepare")
    with closing(socket.socket()) as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        site.config = replace(site.config, health_url=f"http://127.0.0.1:{port}/v1/version")
        config = tmp_path / "worker.json"

        def run(*arguments, settings=site.config):
            values = {k: v for k, v in asdict(settings).items() if v is not None}
            config.write_text(json.dumps(values, default=str))
            return subprocess.run(
                [
                    sys.executable, "-m", "scripts.ops.server_update",
                    "restore-by-hand", "--config", config, *arguments,
                ],
                cwd=Path(host_module.__file__).parents[3], env=minimal_env(),
                capture_output=True, text=True, check=False, timeout=PROCESS_START_TIMEOUT,
            )

        before = site.files()
        listener.listen()
        refused = run("--apply")
        assert (refused.returncode, "is listening" in refused.stderr) == (1, True)
    with worker_module.worker_lock(site.state):
        refused = run("--apply")
    assert (refused.returncode, "another worker" in refused.stderr) == (1, True)
    missing = tmp_path / "typo"
    refused = run("--apply", settings=replace(site.config, state_dir=missing))
    assert (refused.returncode, "no deployment jobs" in refused.stderr) == (1, True)
    assert not missing.exists()
    (site.state / "worker.lock").unlink()
    names = set(site.state.rglob("*"))
    shown = run()
    assert (shown.returncode, "Nothing was changed" in shown.stdout) == (0, True)
    assert (site.files(), set(site.state.rglob("*"))) == (before, names)
    jobs = (site.state / "jobs.sqlite3").read_bytes()
    (site.state / "jobs.sqlite3").write_bytes(b"")
    refused = run()
    assert (refused.returncode, "no such table" in refused.stderr) == (1, True)
    assert (site.state / "jobs.sqlite3").read_bytes() == b""
    (site.state / "jobs.sqlite3").write_bytes(jobs)
    done = run("--apply")
    assert (done.returncode, "acknowledge-recovery" in done.stdout) == (0, True), done.stderr
    assert str(tmp_path) not in done.stderr
    _assert_recovered(site, "failed prepare")


def test_log_entries_name_no_path_and_no_content(tmp_path, monkeypatch, failed_look, caplog):
    caplog.set_level(logging.DEBUG)
    site = Site(tmp_path)
    _fail_the_recovery(site, monkeypatch, failed_look, "refused")
    caplog.clear()
    site.recover()
    assert "setting it aside" in caplog.text
    assert str(tmp_path) not in caplog.text
    assert "outside" not in caplog.text
    site.close()


def _main(name):
    """A main file in WAL mode, as far as its header goes."""
    header = b"SQLite format 3\0" + (4096).to_bytes(2, "big") + b"\2\2"
    return header.ljust(100, b"\0") + name


class Files:
    """Any combination of files in the live location and in the job directory."""

    def __init__(self, site):
        self.site = site
        self.snapshot = (site.directory / "quiesced.sqlite3").read_bytes()
        self.job = {**site.job, "state": "rollback_failed", "restore_database": True}

    def build(self, case):
        site = self.site
        for path in [*site.live.parent.glob("live.db*"), *site.directory.iterdir(), site.guard]:
            if path.is_dir():
                shutil.rmtree(path)
            elif path.name != "quiesced.sqlite3":
                path.unlink(missing_ok=True)
        if case["displaced"]:
            site.displaced.write_bytes(b"" if case["displaced"] == "empty" else _main(b"displaced"))
        if case["live"] == "displaced":
            os.link(site.displaced, site.live)
        elif case["live"]:
            site.live.write_bytes({"own": _main(b"live"), "restored": self.snapshot}[case["live"]])
        for database, where in ((site.live, "live"), (site.displaced, "displaced")):
            for suffix in ("wal", "journal"):
                if (size := case[f"{where} {suffix}"]) is not None:
                    Path(f"{database}-{suffix}").write_bytes(f"{where} {suffix}".encode() * size)
        if case["shm"]:
            Path(f"{site.live}-shm").write_bytes(b"shared memory")
        if case["prepared"]:
            content = self.snapshot if case["prepared"] == "good" else b"damaged"
            (site.directory / "restore.sqlite3").write_bytes(content)
        if case["partial"]:
            partial = site.directory / "aside.partial"
            partial.mkdir()
            if case["live wal"]:
                (partial / "database.sqlite3-wal").write_bytes(b"live wal")
            if case.get("changed copy"):  # the original has other content now, or is gone
                (partial / "database.sqlite3-wal").write_bytes(b"older wal")
            if case["partial"] == "moved":
                (partial / "database.sqlite3").write_bytes(_main(b"moved"))
        for number, kept in enumerate(case.get("asides", ()), 1):
            aside = site.directory / f"set-aside-{number}"
            aside.mkdir()
            if kept != "wal":
                (aside / "database.sqlite3").write_bytes(_main(b"earlier"))
            if kept != "main":
                (aside / "database.sqlite3-wal").write_bytes(b"earlier wal")
        if case.get("noted"):  # the recovery that moved these sets wrote down what stood together
            for main in [site.displaced, *site.directory.glob("set-aside-*/database.sqlite3")]:
                if main.exists():
                    beside = [s for s in ("-wal", "-journal") if Path(f"{main}{s}").exists()]
                    host_module.record_set(main, beside, main)
        if case["record"]:
            number = site.live.stat().st_ino if case["record"] != "other" else 1
            note = " displaced-nothing" if case["record"] == "alone" else ""
            (site.directory / "restored-file").write_text(f"{number}{note}\n")
        site.worker().host.switch(site.candidate.resolve())
        site.worker().jobs.save({**self.job, "phase": "recovering"})

    def sets(self):
        """Main file, WAL and journal of every set."""
        directory = self.site.directory
        mains = [self.site.live, self.site.displaced, directory / "aside.partial" / "database.sqlite3"]
        mains += [path / "database.sqlite3" for path in directory.glob("set-aside-*")]
        mains += [directory / "taken.partial" / "database.sqlite3"]
        found = {
            main: tuple(
                path.read_bytes() if path.exists() else None
                for path in (Path(f"{main}{suffix}") for suffix in ("", "-wal", "-journal"))
            )
            for main in mains
        }
        return {main: files for main, files in found.items() if files != (None, None, None)}

    def has_record(self):
        """Whether the live file is the one that a finished restore wrote down."""
        directory, live = self.site.directory, self.site.live
        try:
            number = int((directory / "restored-file").read_text().split()[0])
        except FileNotFoundError:
            return False
        shared = live.exists() and self.site.displaced.exists() and live.samefile(self.site.displaced)
        return (
            live.exists() and live.stat().st_ino == number and not shared
            and (not (prepared := directory / "restore.sqlite3").exists() or live.samefile(prepared))
        )

    def writes(self):
        return {content for files in self.sets().values() for content in files if content} - {
            self.snapshot
        }

    def check_sets(self, case):
        """Sidecars stand together, and next to a main file, only as they were found."""
        for main, (database, *sidecars) in self.sets().items():
            origins = {content.split()[0] for content in sidecars if content}
            assert len(origins) < 2, f"two sets are mixed in {main}"
            if main == self.site.live:
                assert not origins or case["record"] in ("matches", "alone"), "beside the restored one"
            elif origins and database is not None:
                # One main file belongs to both sets while it has two names. Sidecars
                # that were displaced alone get no main file: nothing shows which is theirs.
                shared = case["live"] == "displaced"
                fits = {
                    b"live": (_main(b"live"), _main(b"moved"), self.snapshot),
                    b"displaced": (_main(b"displaced"),),
                }
                assert shared or database in fits[origins.pop()], f"foreign sidecars in {main}"


def _run_to(monkeypatch, files, run, step):
    """Run it up to a change. No sidecar may stand at the live path when a file gets there."""
    live, changes = files.site.live, [0]

    def patched(real):
        def change(source, *target, **options):
            if target and Path(target[0]) == live:
                beside = [s for s in SUFFIXES[1:] if Path(f"{live}{s}").exists()]
                assert not beside, f"published next to {beside}"
            real(source, *target, **options)
            changes[0] += 1
            if changes[0] == step:
                raise Interrupted

        return change

    with monkeypatch.context() as patch:
        for name in ("replace", "link", "unlink", "rename"):
            patch.setattr(os, name, patched(getattr(os, name)))
        with _watched(files.site):
            run()
    return changes[0]


def test_no_combination_of_files_mixes_or_loses_a_set(every_case, monkeypatch):
    """Whatever is found, and wherever a run stops, for the command and for the worker."""
    others = [
        {"shm": shm, "prepared": prepared, "partial": partial, "record": record}
        for shm, prepared, partial, record in product(
            (False, True), (None, "good", "damaged"), (None, "copies", "moved"),
            (None, "matches", "alone", "other"),
        )
    ]
    names = ("live", "live wal", "live journal", "displaced", "displaced wal", "displaced journal")
    sizes = (None, 0, 1)
    found = [
        dict(zip(names, values, strict=True)) for values in product(
            (None, "own", "displaced", "restored"), sizes, sizes, (False, True), sizes, sizes,
        )
    ]
    ended = {}

    def possible(case):
        return not (
            case["live"] == "displaced" and not case["displaced"]
            or case["live"] is None and case["record"] in ("matches", "alone")
            or case["live"] is not None and case["partial"] == "moved"
        )

    def check(folder, by):
        site = Site(folder, "unused")
        files, results = Files(site), ended.setdefault(by, [])
        stopped = count()  # a stop after every change, for a third of the cases

        def run():
            if by == "command":
                site.recover()
            else:
                site.worker().host.restore_recovery_snapshot(files.job)

        def attempt(case, step):
            files.build(case)
            writes, before, everything = files.writes(), files.sets(), site.files()
            try:
                changes = _run_to(monkeypatch, files, run, step)
            except ValueError as error:
                assert files.sets() == before, "changed, and then refused"
                if by == "worker":  # nor is a restored database made for nothing
                    assert site.files() == everything, "prepared, and then refused"
                finished = case["live"] and case["record"] == "alone" and not (
                    case["displaced"] or case["prepared"] or case["live wal"] or case["live journal"]
                )
                assert by == "command" or not finished, "the worker refused its own restore"
                results.append(str(error))
                return 0
            except Interrupted:
                assert writes <= files.writes(), "lost"
                try:
                    _run_to(monkeypatch, files, run, None)
                except ValueError as error:
                    assert by == "worker", error
                    return 0
                changes = 0
            assert writes <= files.writes(), "lost"
            files.check_sets(case)
            # Without restore.sqlite3, the worker takes a second main file for the restored one.
            taken = by == "worker" and case["displaced"] and not case["prepared"]
            # A bare number can match by chance, so the worker needs more than that.
            kept = ("alone",) if by == "worker" else ("matches", "alone")
            assert site.live.read_bytes() == files.snapshot or taken or case["record"] in kept
            results.append("done")
            return changes

        # Where the record alone tells the restored file from another one, every record.
        alone = {"shm": False, "prepared": None, "partial": None}
        decided = [
            base | alone | {"record": record}
            for base in found if base["live"] == "own" and not base["displaced"]
            for record in ("matches", "alone", "other")
        ]
        sample = random.Random(866)
        for case in [base | sample.choice(others) for base in found] + decided:
            if by == "worker":
                case |= {"partial": None, "prepared": case["prepared"] and "good"}
            if not possible(case):
                case |= {"partial": None, "record": None}
            if not possible(case):
                continue
            try:
                changes = attempt(case, None)
                for step in range(1, changes + 1) if next(stopped) % 3 == 0 else ():
                    attempt(case, step)
            except BaseException as error:
                error.add_note(f"{case}")
                raise

    every_case(check, count=2, by=("command", "worker"))
    assert ended["command"].count("done") > 1000
    # Only a live database with the recorded number that is not the restored one is left alone.
    refusals = {error for error in ended["command"] if error != "done"}
    assert all("recorded" in error for error in refusals), refusals
    assert set(ended["worker"]) == {"done", "live database changed during recovery"}


def _write_at(monkeypatch, host, moment, write, prepared):
    """Another program writes after the given step; 0 only counts the steps."""
    steps, prepare = [0], host._run

    def patched(real):
        def change(*arguments, **options):
            result = real(*arguments, **options)
            steps[0] += 1
            if steps[0] == moment:
                prepared.append(real is prepare)
                with monkeypatch.context() as other:  # the program uses the real functions
                    for name, function in functions.items():
                        other.setattr(os, name, function)
                    watched = set(WATCHED)
                    WATCHED.clear()
                    write()
                    WATCHED.update(watched)
            return result

        return change

    functions = {name: getattr(os, name) for name in ("replace", "link", "unlink", "rename", "fsync")}
    for name, function in functions.items():
        monkeypatch.setattr(os, name, patched(function))
    monkeypatch.setattr(host, "_run", patched(prepare))
    monkeypatch.setattr(manual_recovery, "_copy", patched(manual_recovery._copy))
    return steps


def test_a_program_that_writes_and_crashes_between_two_steps(every_case, monkeypatch):
    """The restored database never gets its writes, and they are not lost.

    The preparation is one of the steps. When the program opened the restored
    database itself, after it was put in place, the rows are in it on purpose.
    """
    ends = {"finished": 0, "refused": 0}

    def check(folder, by, start, how):
        moment, total = 0, 1
        while moment <= total:
            (folder / str(moment)).mkdir()
            site = Site(folder / str(moment), "closed" if start == "closed" else "wal")
            site.job.update(state="rollback_failed", phase="recovering", restore_database=True)
            site.worker().jobs.save(site.job)
            if start == "foreign":  # a stopped restore, and then another program
                site.worker().host.prepare_restored_database(
                    site.job, site.directory / "restore.sqlite3"
                )
                os.rename(site.live, site.displaced)
                os.rename(f"{site.live}-wal", f"{site.displaced}-wal")
                site.write_late(hot=True)
            opened, prepared = [], []

            def write(site=site, opened=opened):
                opened.append(_is_restored(site))
                if how == "main":
                    other = site.live.with_name("other.db")
                    with closing(sqlite3.connect(other)) as connection, connection:
                        connection.execute("CREATE TABLE records (value)")
                        connection.executemany("INSERT INTO records VALUES (?)", [("other",)] * 40)
                    os.replace(other, site.live)
                else:
                    site.write_late(hot=True)

            if by == "worker":
                host = site.worker().host

                def run(host=host, site=site):
                    host.restore_recovery_snapshot(site.job)
            else:
                command = site.command()
                host = command.host

                def run(command=command):
                    command.run(apply=True)

            try:
                with monkeypatch.context() as patch:
                    steps = _write_at(patch, host, moment, write, prepared)
                    try:
                        with _watched(site):
                            run()
                    except ValueError:
                        ends["refused"] += 1
                    else:
                        ends["finished"] += 1
                if prepared == [True] and start != "foreign":  # seen after the preparation
                    assert not site.displaced.exists(), "changed, and then refused"
                if moment == 0:
                    total = steps[0]
                elif not opened[0]:
                    if _is_restored(site):
                        assert _records(site.live) == ["before"], "in the restored database"
                        assert not Path(f"{site.live}-wal").exists(), "beside the restored database"
                    with suppress(ValueError):  # and the operator runs the command after it
                        site.recover()
                    row = b"other" if how == "main" else b"late"
                    contents = [content for _, content in site.files().values()]
                    written = 80 if start == "foreign" and how == "wal" else 40
                    assert sum(content.count(row) for content in contents) >= written, "lost"
                    assert _records(site.live) == ["before"], "not restored"
            except BaseException as error:
                error.add_note(f"written after step {moment} of {total}")
                raise
            moment += 1

    every_case(
        check, count=12, by=("worker", "command"), start=("wal", "closed", "foreign"),
        how=("wal", "main"),
    )
    assert min(ends.values()) > 20, ends


def test_no_live_file_is_deleted_or_overwritten(every_case, monkeypatch, failed_look):
    """For every end of the worker's recovery. The tests with a stop or a writer watch too."""

    def check(folder, mode, state, by):
        site = Site(folder, mode)
        for change in (
            site.live.unlink, lambda: os.replace(site.displaced, site.live),
            lambda: shutil.copyfile(site.directory / "quiesced.sqlite3", site.live),
            lambda: os.truncate(site.live, 0),
        ):
            with _watched(site), pytest.raises(AssertionError, match="the live file"):
                change()
        if by == "worker":
            with _watched(site):
                site.worker().host.restore_recovery_snapshot(site.job)
                site.worker().host.restore_recovery_snapshot(site.job)
            return
        _fail_the_recovery(site, monkeypatch, failed_look, state)
        with _watched(site):
            site.recover()
        _assert_recovered(site, state)
        site.close()

    every_case(check, count=20, mode=("wal", "journal"), state=END_STATES, by=("command",))
    every_case(check, count=2, mode=("wal", "journal"), state=("",), by=("worker",))


def test_what_is_written_right_before_a_change_is_kept(every_case, monkeypatch):
    """After every look, and directly before the live file is moved or the restored one linked.

    ``stop`` interrupts the run of the command that follows.
    """

    def check(folder, by, what, stop):
        site = Site(folder)
        site.job.update(state="rollback_failed", phase="recovering", restore_database=True)
        site.worker().jobs.save(site.job)
        # A stopped restore: only the main file still has its live name.
        site.worker().host.prepare_restored_database(site.job, site.directory / "restore.sqlite3")
        wal = Path(f"{site.live}-wal")
        host_module.record_set(site.displaced, ["-wal"], site.live)
        os.link(site.live, site.displaced)
        os.rename(wal, f"{site.displaced}-wal")
        reader = sqlite3.connect(site.live)
        if what == "sidecar":
            reader.execute("PRAGMA schema_version").fetchall()
            reader.execute("SELECT value FROM records").fetchall()
            assert wal.stat().st_size == 0
        else:
            reader.close()
        other = folder / "other.db"
        with closing(sqlite3.connect(other)) as connection, connection:
            connection.execute("CREATE TABLE records (value)")
            connection.executemany("INSERT INTO records VALUES (?)", [("late",)] * 40)
        written = []

        def patched(real):
            def change(source, *target, **options):
                at = Path(target[0]) if what == "publish" and target else Path(source)
                right = what != "publish" or real is functions["link"]
                if not written and right and at == (wal if what == "sidecar" else site.live):
                    written.append(real)
                    if what == "sidecar":
                        reader.executemany("INSERT INTO records VALUES (?)", [("late",)] * 40)
                        reader.commit()
                    else:
                        functions["replace"](other, site.live)
                return real(source, *target, **options)

            return change

        functions = {name: getattr(os, name) for name in ("replace", "link", "unlink", "rename")}

        def kept():
            contents = [content for _, content in site.files().values()]
            assert sum(content.count(b"late") for content in contents) >= 40, "lost"

        with monkeypatch.context() as patch:
            for name, function in functions.items():
                patch.setattr(os, name, patched(function))
            with pytest.raises(ValueError, match="changed during recovery"):
                if by == "worker":
                    site.worker().host.restore_recovery_snapshot(site.job)
                else:
                    site.recover()
        assert written
        kept()
        taken = site.directory / "taken.partial"
        if what != "publish":  # and it stays so until a person decides
            before = site.files()
            with pytest.raises(ValueError, match="changed during recovery; see taken.partial"):
                site.worker().host.restore_recovery_snapshot(site.job)
            assert site.files() == before
            assert f"Kept by an earlier run: {taken}" in site.recover(apply=False)
            (site.directory / "restore.sqlite3").unlink()  # nor is a new one made for nothing
            before = site.files()
            with pytest.raises(ValueError, match="changed during recovery; see taken.partial"):
                site.worker().host.restore_recovery_snapshot(site.job)
            assert site.files() == before
        if stop:
            with monkeypatch.context() as patch, suppress(Interrupted):
                _stop_at(patch, stop)
                site.recover()
            kept()
        output = site.recover()
        kept()
        assert _records(site.live) == ["before"]
        assert not taken.exists() and not site.guard.exists()
        assert (site.directory / "set-aside-1").exists()
        if what != "publish" and not stop:
            assert f"and kept: {site.directory / 'set-aside-1'}" in output
        if what == "sidecar":
            left = site.directory / "set-aside-1" / "database.sqlite3-wal"
            assert f"beside them: {left}" in output and "Not finished: check" in output
        else:
            assert _records(site.displaced) == ["before", "candidate"]
        reader.close()

    every_case(
        check, count=66, by=("worker", "command"), what=("sidecar", "main", "publish"),
        stop=range(11),
    )


def test_another_main_file_while_a_set_is_moved_does_not_join_it(
    every_case, monkeypatch, failed_look
):
    """It takes the live name right before the main file moves, or while sidecars without one do."""

    def check(folder, how):
        site = Site(folder)
        _fail_the_recovery(site, monkeypatch, failed_look, "replaced")
        site.close()
        wal = Path(f"{site.live}-wal")
        wal.write_bytes(FOREIGN_JOURNAL)
        if how == "without a main file":
            site.live.unlink()
        other = folder / "other.db"
        with closing(sqlite3.connect(other)) as connection, connection:
            connection.execute("CREATE TABLE records (value)")
            connection.executemany("INSERT INTO records VALUES (?)", [("late",)] * 40)
        functions = {name: getattr(os, name) for name in ("rename", "replace")}

        def patched(real):
            def change(source, target):
                if source == (site.live if how == "swapped" else wal) and other.exists():
                    functions["replace"](other, site.live)
                real(source, target)

            return change

        with monkeypatch.context() as patch:
            for name, function in functions.items():
                patch.setattr(os, name, patched(function))
            with pytest.raises(ValueError, match="is writing to the live database"):
                site.recover()
        output = site.recover()
        assert _records(site.live) == ["before"]
        aside = site.directory / "set-aside-1" / "database.sqlite3-wal"
        assert aside.read_bytes() == FOREIGN_JOURNAL
        assert f"beside them: {aside}" in output, "taken for the sidecar of the other main file"
        assert ["late"] * 40 in site.sets().values()

    every_case(check, count=2, how=("swapped", "without a main file"))


def test_what_a_main_file_says_about_its_sidecar(every_case):
    """At the live place no record is needed, so only the files themselves can object."""

    def check(folder, main, sidecar):
        site = Site(folder, sidecar)
        site.worker().jobs.save({**site.job, "state": "rollback_failed", "phase": "recovering"})
        beside = Path(f"{site.live}-{sidecar}")
        assert beside.stat().st_size
        if main == "text":
            site.live.write_bytes(b"not a database" * 20)
        elif main != "own":
            other = folder / "other.db"
            with closing(sqlite3.connect(other)) as connection, connection:
                connection.execute(f"PRAGMA page_size = {8192 if main == 'page size' else 4096}")
                if main == "page size":
                    connection.execute("PRAGMA journal_mode = WAL")
                connection.execute("CREATE TABLE records (value)")
            os.replace(other, site.live)
        named = "Not known to belong" in site.recover(apply=False)
        # A journal can belong to a database in either mode.
        assert named == (main in ("text", "page size") or main != "own" and sidecar == "wal")

    every_case(
        check, count=8, main=("own", "text", "page size", "not in WAL mode"),
        sidecar=("wal", "journal"),
    )


def test_a_write_in_the_last_moment_is_noticed(tmp_path, monkeypatch):
    """After the last look, before the restored database gets the live name.

    A sidecar without its main file is the one thing that can still come to lie beside it.
    """
    site = Site(tmp_path)
    host, linked = site.worker().host, os.link

    def link(source, target):
        if Path(target) == site.live:
            monkeypatch.setattr(os, "link", linked)
            site.write_late(hot=True)
            site.live.unlink()
            Path(f"{site.live}-shm").unlink()
        linked(source, target)

    monkeypatch.setattr(os, "link", link)
    with pytest.raises(ValueError, match="changed during recovery"):
        host.restore_recovery_snapshot({**site.job, "restore_database": True})
    assert _records(site.displaced) == ["before", "candidate"]
    wal = Path(f"{site.live}-wal")
    content = wal.read_bytes()
    site.worker().jobs.save({
        **site.job, "state": "rollback_failed", "phase": "recovering", "restore_database": True,
    })
    for _ in range(2):
        output = site.recover()
        assert "Done." not in output
        assert f"Do not start the application service: it can use or delete {wal}," in output
        assert wal.read_bytes() == content
    kept = site.directory / "late"
    kept.mkdir()
    os.replace(wal, kept / "late.db-wal")
    output = site.recover()
    assert "Not finished: check" in output and "--files-checked" in output


def test_a_sidecar_that_appears_before_the_link_stops_it(tmp_path, monkeypatch):
    """The live main file has been moved away. Nothing is put beside the sidecar."""
    site = Site(tmp_path)
    host, unlink = site.worker().host, os.unlink
    wal = Path(f"{site.live}-wal")

    def write(path, **options):
        unlink(path, **options)
        if Path(path) == site.directory / "taken.partial" / "database.sqlite3":
            wal.write_bytes(b"late")

    with monkeypatch.context() as patch:
        patch.setattr(os, "unlink", write)
        with pytest.raises(ValueError, match="changed during recovery"):
            host.restore_recovery_snapshot({**site.job, "restore_database": True})
    assert wal.read_bytes() == b"late" and not site.live.exists()
    site.worker().jobs.save({
        **site.job, "state": "rollback_failed", "phase": "recovering", "restore_database": True,
    })
    site.recover()
    assert (site.directory / "set-aside-1" / "database.sqlite3-wal").read_bytes() == b"late"
    assert _records(site.live) == ["before"] and not wal.exists()
    assert _records(site.displaced) == ["before", "candidate"]


def test_a_file_that_takes_a_displaced_name_is_not_replaced(tmp_path, monkeypatch):
    site = Site(tmp_path)
    host, linked = site.worker().host, os.link
    taken = Path(f"{site.displaced}-wal")

    def link(source, target):
        linked(source, target)
        taken.write_bytes(b"put there")

    with monkeypatch.context() as patch:
        patch.setattr(os, "link", link)
        with pytest.raises(FileExistsError):
            host.restore_recovery_snapshot({**site.job, "restore_database": True})
    assert taken.read_bytes() == b"put there"
    assert _records(site.live) == ["before", "candidate"]


@pytest.mark.parametrize("by", ["worker", "command"])
def test_a_reader_during_the_preparation_does_not_stop_a_restore(every_case, by):
    """Real readers of a real database, before, during and after the copy."""

    def check(folder, reader, mode):
        site = Site(folder, mode)
        site.worker().jobs.save({
            **site.job, "state": "rollback_failed", "phase": "recovering", "restore_database": True,
        })
        other = site.worker() if by == "worker" else site.command()
        prepare, readers = other.host._run, []

        def run(*arguments, **options):
            prepare(*arguments, **options)
            if mode == "journal" and reader in ("backup command", "read only"):
                # Only a connection that may write can roll a hot journal back.
                with pytest.raises((subprocess.CalledProcessError, sqlite3.OperationalError)):
                    read()
            else:
                read()

        def read():
            if reader == "backup command":
                command = Path(host_module.__file__).parents[1] / "snapshot_sqlite.py"
                subprocess.run(
                    [sys.executable, command, site.live, site.state / "backup.sqlite3"], check=True,
                    timeout=PROCESS_START_TIMEOUT, env=minimal_env(),
                )
                return
            uri = site.live.as_uri() + ("?mode=ro" if reader == "read only" else "")
            connection = sqlite3.connect(uri, uri=True)
            rows = [value for (value,) in connection.execute("SELECT value FROM records")]
            assert rows == ["before", "candidate"]
            if reader == "open":
                readers.append(connection)
            else:
                connection.close()

        other.host._run = run
        try:
            if by == "worker":
                other.host.restore_recovery_snapshot(site.job)
            else:
                other.run(apply=True)
                assert site.lines[-1].startswith("Done.")
            assert _records(site.live) == ["before"]
            assert _records(site.displaced) == ["before", "candidate"]
            assert not Path(f"{site.live}-wal").exists()
        finally:
            for connection in readers:
                connection.close()

    every_case(
        check, count=12, reader=("backup command", "read only", "closed", "open"),
        mode=("wal", "closed", "journal"),
    )


def test_a_reader_that_closes_during_the_changes_does_not_stop_a_restore(every_case, monkeypatch):
    """Its empty files are gone when they are to be moved. A WAL with content must not be."""

    def check(folder, mode):
        site = Site(folder, mode)
        host, linked = site.worker().host, os.link
        wal = Path(f"{site.live}-wal")
        if mode == "closed":
            reader = sqlite3.connect(site.live)
            reader.execute("SELECT value FROM records").fetchall()
            assert wal.stat().st_size == 0

        def link(source, target):
            linked(source, target)
            if mode == "closed":
                reader.close()
                assert not wal.exists()
            else:
                wal.unlink()

        with monkeypatch.context() as patch:
            patch.setattr(os, "link", link)
            if mode == "closed":
                host.restore_recovery_snapshot(site.job)
                assert _records(site.live) == ["before"]
                assert _records(site.displaced) == ["before", "candidate"]
            else:
                with pytest.raises(FileNotFoundError):
                    host.restore_recovery_snapshot(site.job)
                assert site.live.samefile(site.displaced)

    every_case(check, count=2, mode=("closed", "wal"))


def test_files_that_never_settle_are_refused(tmp_path, monkeypatch):
    """The main file changes between all looks, without a sidecar."""
    site = Site(tmp_path, "closed")
    host, looks = site.worker().host, []
    monkeypatch.setattr(host_module, "sleep", looks.append)
    real = host.file_states

    def states(job):
        os.utime(site.live, ns=(1, len(looks) + 1))
        return real(job)

    monkeypatch.setattr(host, "file_states", states)
    prepare = host._run

    def run(*arguments, **options):
        prepare(*arguments, **options)
        looks.append(None)

    host._run = run
    with pytest.raises(ValueError, match="changed during recovery"):
        host.restore_recovery_snapshot(site.job)
    assert looks == [None, *[host_module.LOOK_AGAIN_SECONDS] * host_module.LOOKS]
    assert not site.displaced.exists()


def _is_restored(site):
    record = site.directory / "restored-file"
    return (
        record.exists() and site.live.exists()
        and site.live.stat().st_ino == int(record.read_text().split()[0])
    )


def test_a_main_file_that_is_not_the_sidecars_own_does_not_hide_them(every_case, monkeypatch):
    """With real files: beside the candidate's WAL lies an empty or another main file."""

    def check(folder, beside, place):
        site = Site(folder)
        wal, kept = Path(f"{site.live}-wal"), site.directory / "kept.db"
        content = {
            "empty": b"", "text": b"not a database" * 20,
            "snapshot": (site.directory / "quiesced.sqlite3").read_bytes(),
            "similar": site.live.read_bytes(),  # nothing in the file speaks against it
        }[beside]
        os.rename(site.live, kept)
        if beside == "text":  # a journal says less about its main file than a WAL
            wal.unlink()
            wal = Path(f"{site.live}-journal")
            wal.write_bytes(FOREIGN_JOURNAL)
        if place == "displaced":
            site.displaced.write_bytes(content)
            os.rename(wal, wal := Path(f"{site.displaced}{wal.name.removeprefix(site.live.name)}"))
            shutil.copyfile(site.directory / "quiesced.sqlite3", site.live)
        else:
            site.live.write_bytes(content)
        site.worker().host.switch(site.previous.resolve())
        site.worker().jobs.save({
            **site.job, "state": "rollback_failed", "phase": "recovering", "restore_database": True,
        })
        worker, lines = site.worker(), []
        monkeypatch.setattr(worker.host, "version", lambda: site.job["previous_version"])
        with pytest.raises(ValueError, match="again with --files-checked"):
            worker.acknowledge_recovery(report=lines.append)
        assert f"These files may belong together: {kept}, {wal}" in lines  # not only *.sqlite3
        kept.unlink()
        lines.clear()
        with pytest.raises(ValueError, match="again with --files-checked"):
            worker.acknowledge_recovery(report=lines.append)
        if beside == "empty" and place == "live":
            text = next(line for line in lines if line.startswith("No main file was found"))
            assert f"Looked at {site.live} and for files in {site.directory} that end in" in text

    every_case(
        check, count=8, beside=("empty", "text", "snapshot", "similar"), place=("live", "displaced"),
    )


def test_an_unfinished_copy_is_kept_when_its_original_is_not(every_case):
    """A stopped run copied it; then the live sidecar was written again, or removed."""

    def check(folder, original):
        site = Site(folder, "unused")
        files = Files(site)
        files.build({
            "live": "own", "live wal": 1 if original else None, "live journal": None,
            "displaced": True, "displaced wal": None, "displaced journal": None, "shm": False,
            "prepared": "good", "partial": "copies", "record": None,
        })
        copy = site.directory / "aside.partial" / "database.sqlite3-wal"
        copy.write_bytes({"same": b"live wal", "written again": b"Live WAL"}.get(original, b"older"))
        content = copy.read_bytes()
        named = f"Not known to belong to a main database file beside them: {copy}"
        assert (named in site.recover(apply=False)) == (original != "same")
        output = site.recover()
        kept = site.directory / "set-aside-1" / "database.sqlite3-wal"
        assert (kept.read_bytes(), copy.exists()) == (content, False)
        named = f"Not known to belong to a main database file beside them: {kept}"
        assert (named in output) == (original != "same")

    every_case(check, count=3, original=("same", "written again", None))


def test_a_sidecar_without_its_main_file_is_always_named(tmp_path, monkeypatch):
    """And no run says that the writes are in a place where nothing shows that they are.

    Found by the files alone, before and after every run, and after every stop. A
    recovery that begins with whole sets, as every ordinary one, never sees the hint.
    A main file beside a sidecar counts only if it is not empty and a record shows that
    they stood together.
    """
    names = ("live", "live wal", "live journal", "displaced", "displaced wal", "displaced journal")
    sizes = (None, 0, 1)
    found = [
        dict(zip(names, values, strict=True)) for values in product(
            (None, "own", "displaced", "restored"), sizes, sizes, (False, True, "empty"), sizes, sizes,
        )
    ]
    others = [
        {
            "shm": False, "noted": noted, "prepared": prepared, "partial": partial, "record": record,
            "changed copy": changed, "asides": asides,
        }
        for noted, prepared, partial, record, changed, asides in product(
            (True, True, False),
            (None, "good"), (None, "copies", "moved"), (None, "matches", "alone"), (False, True),
            ((), ("main",), ("wal",), ("both",), ("wal", "main")),
        )
        if partial == "copies" or not changed
    ]

    def possible(case):
        return not (
            case["live"] == "displaced" and not case["displaced"]
            or case["live"] is None and case["record"]
            or case["live"] in ("own", "displaced") and case["record"]
            or case["live"] is not None and case["partial"] == "moved"
        )

    counts = {"whole": 0, "apart": 0}

    def check(folder):
        site = Site(folder, "unused")
        files, noted = Files(site), [True]
        monkeypatch.setattr(
            host_module.Host, "version", lambda _: site.job["previous_version"]
        )

        def apart():
            """Sidecars with content and no main file of theirs, by place, and every other main file."""
            sets = files.sets()
            live = sets.get(site.live, (None, None, None))
            alone = {}
            copied = sets.get(site.directory / "aside.partial" / "database.sqlite3", (None,) * 3)
            for main, (database, wal, journal) in sets.items():
                if main == site.live and copied[0] is not None:  # copied beside the moved main file already
                    wal = None if wal == copied[1] else wal
                    journal = None if journal == copied[2] else journal
                if main.parent.name == "aside.partial":  # the originals are still there
                    wal = wal if not (live[1] or b"").startswith(wal or b"") else None
                    journal = None if journal == live[2] else journal
                paths = [
                    # What a run moves had stood beside its main file at the live place.
                    f"{main}{s}" for s, c in (("-wal", wal), ("-journal", journal))
                    if c and not (database and (noted[0] or c.startswith(b"live")))
                ]
                if paths:
                    alone[main] = paths
            restored = files.has_record() and site.live.exists()
            mains = {}
            for main, (database, *_) in sets.items():
                if database and not (main == site.live and restored):
                    mains.setdefault(main.stat().st_ino, set()).add(str(main))
            return alone, list(mains.values())

        def check_output(output, state):
            alone, mains = state
            lines = output.splitlines()
            pairs = {line.partition(": ")[2] for line in lines if line.startswith("These files may")}
            for paths in alone.values():
                text = ", ".join(paths)
                assert f"Not known to belong to a main database file beside them: {text}" in lines, "not named"
                for same in mains:
                    assert any(f"{main}, {text}" in pairs for main in same), "no check"
            said = [line for line in lines if "writes, if it" in line or "will then be in" in line]
            if alone:
                assert not said, "it is not known where the writes are"
            else:
                assert "Not known to belong to a main" not in output, "a hint for whole sets"

        def acknowledge():
            alone, _ = state = apart()
            lines = []
            try:
                site.worker().acknowledge_recovery(report=lines.append)
            except ValueError:
                assert alone, "an ordinary recovery needs the flag"
                check_output("\n".join(lines), state)
            else:
                assert not alone, "acknowledged without a word"

        def attempt(case, step):
            files.build(case)
            noted[0] = case["noted"]
            before = apart()
            counts["apart" if before[0] else "whole"] += 1
            try:
                check_output(site.recover(apply=False), before)
            except ValueError:
                check_output("\n".join(site.lines), before)
                return 0
            try:
                changes = _run_to(monkeypatch, files, site.recover, step)
            except Interrupted:
                stopped = apart()
                assert before[0] or not stopped[0], "a stop took a set apart"
                check_output(site.recover(apply=False), stopped)
                site.recover()
                changes = 0
            after = apart()
            assert before[0] or not after[0], "a set was taken apart"
            output = "\n".join(site.lines)
            if after[0]:  # of the places before and after, both are named
                for paths in after[0].values():
                    assert f"Not known to belong to a main database file beside them: {', '.join(paths)}" in output
            if "will then be in" in output:
                assert site.displaced.exists(), "it is not there"
            check_output(site.recover(apply=False), after)
            acknowledge()
            return changes

        sample = random.Random(892)
        cases = [base | sample.choice(others) for base in found]
        for number, case in enumerate(cases):
            if not possible(case):
                case |= {"partial": None, "record": None, "changed copy": False}
            if not possible(case):
                continue
            try:
                changes = attempt(case, None)
                for step in range(1, changes + 1) if number % 3 == 0 else ():
                    attempt(case, step)
            except BaseException as error:
                error.add_note(f"{case}")
                raise

    check(tmp_path)
    assert min(counts.values()) > 150, counts
