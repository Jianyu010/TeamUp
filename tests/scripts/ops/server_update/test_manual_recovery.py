"""restore-by-hand (#862): real files, a real failed recovery, and a stop anywhere."""

import json
import logging
import os
import socket
import sqlite3
import subprocess
import sys
from contextlib import closing
from dataclasses import asdict, replace
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from scripts.ops.server_update import host as host_module
from scripts.ops.server_update import worker as worker_module
from scripts.ops.server_update.host import HostFailure, UpdateConfig
from scripts.ops.server_update.manual_recovery import ManualRecovery
from tests._env import PROCESS_START_TIMEOUT, minimal_env

SUFFIXES = ("", "-wal", "-shm", "-journal")
JOB = "6f1c7a52-5f0e-4b7e-9d55-1c1f0b8f6a01"
STOPS = 272  # over all end states; each stop follows another change
FOREIGN_JOURNAL = b"journal of another program"


@pytest.fixture(autouse=True)
def no_real_sync():
    """Hundreds of real syncs take most of the time and show nothing here."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(os, "fsync", lambda _: None)
        yield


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
        }
        self.job["snapshot_digest"] = worker.host.take_recovery_snapshot(self.job)
        worker.jobs.save(self.job)
        worker.host.switch(self.candidate.resolve())
        self.open, self.lines = [], []
        {
            "wal": self._crash_with_wal,
            "journal": self._crash_with_journal,
            "closed": self._close_cleanly,
        }[mode]()
        self.mode = mode

    def _keep_as_after_a_crash(self, connection):
        """Closing would merge the files, so take them while they are in use."""
        contents = {
            suffix: Path(f"{self.live}{suffix}").read_bytes()
            for suffix in SUFFIXES
            if Path(f"{self.live}{suffix}").exists()
        }
        connection.close()
        for suffix, content in contents.items():
            Path(f"{self.live}{suffix}").write_bytes(content)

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

        def prepare(_command, *, code, **_):
            # The real tool needs a process of its own; the command line test uses it.
            (self.directory / "restore.sqlite3").write_bytes(
                (self.directory / "quiesced.sqlite3").read_bytes()
            )

        worker.host._run = prepare
        worker.host.is_down = lambda: True
        return worker

    def recover(self, *, apply=True):
        ManualRecovery(self.worker(), self.lines.append).run(apply=apply)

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
        paths = [*self.live.parent.glob("live.db*"), *self.directory.iterdir()]
        return {path: (path.lstat().st_ino, path.read_bytes()) for path in paths}

    def sets(self):
        """The sets that hold writes, without the snapshot and its copies."""
        mains = [self.live, self.displaced, *self.directory.glob("set-aside-*.sqlite3")]
        return {path.name: _records(path) for path in mains if path.exists()}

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


def _publish_raises(monkeypatch, site, error):
    real = os.replace

    def change(source, target, **options):
        if Path(target) == site.live:
            raise error
        return real(source, target, **options)

    monkeypatch.setattr(os, "replace", change)


END_STATES = (
    "refused", "two sidecars", "replaced", "failed look", "failed prepare", "failed link",
    "failed replace", "published", "failed start",
)

WRITTEN_BY_ANOTHER = END_STATES[:3]


def _fail_the_recovery(site, monkeypatch, failed_look, state):
    """Let the worker's own recovery end in rollback_failed."""
    worker = site.worker()
    monkeypatch.setattr(worker.host, "stop", lambda: None)
    monkeypatch.setattr(worker.host, "version", lambda: None)
    with monkeypatch.context() as patch:
        if state in WRITTEN_BY_ANOTHER:
            with patch.context() as crash, pytest.raises(Interrupted):
                _publish_raises(crash, site, Interrupted())
                worker.run_pending()
            if state == "replaced":
                other = site.live.with_name("other.db")
                with closing(sqlite3.connect(other)) as connection, connection:
                    connection.execute("CREATE TABLE records (value)")
                    connection.execute("INSERT INTO records VALUES ('other')")
                    if site.mode == "wal":
                        connection.execute("PRAGMA journal_mode = WAL")
                other.replace(site.live)
            site.write_as_another_program()
            if state == "two sidecars":
                other = "journal" if site.mode == "wal" else "wal"
                Path(f"{site.live}-{other}").write_bytes(FOREIGN_JOURNAL)
        elif state == "failed prepare":
            patch.setattr(worker.host, "_run", _fail(HostFailure("snapshot_failed")))
        elif state == "failed link":
            patch.setattr(os, "link", _fail(PermissionError("no hard links here")))
        elif state == "failed replace":
            _publish_raises(patch, site, OSError("injected"))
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
    others = {
        name: rows
        for name, rows in site.sets().items()
        if name not in (site.live.name, site.displaced.name)
    }
    if state in WRITTEN_BY_ANOTHER:
        assert list(others) == ["set-aside-1.sqlite3"]
        aside = site.directory / "set-aside-1.sqlite3"
        if site.mode == "journal":
            assert Path(f"{aside}-journal").read_bytes() == FOREIGN_JOURNAL
        else:
            assert others[aside.name] == [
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




def test_a_stop_after_any_change_can_be_repeated(
    every_case, monkeypatch, failed_look
):
    stops = {}

    def check(folder, mode, state):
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
                        total = stops[mode, state] = count[0]
                    else:
                        with pytest.raises(Interrupted):
                            site.recover()
                assert ["before", "candidate"] in site.sets().values()
                site.recover()
                _assert_recovered(site, state)
                before = site.files()
                site.recover()
                assert site.files() == before
            except BaseException as error:
                error.add_note(f"stop after change {step} of {total}")
                raise
            finally:
                for connection in site.open:
                    connection.close()
            step += 1

    every_case(check, count=18, mode=("wal", "journal"), state=END_STATES)
    assert sum(stops.values()) == STOPS


def test_a_look_at_the_state_changes_nothing(every_case, monkeypatch, failed_look):
    def check(folder, mode, state):
        site = Site(folder, mode)
        _fail_the_recovery(site, monkeypatch, failed_look, state)
        before, job, guard = site.files(), site.saved(), site.guard.exists()
        with monkeypatch.context() as patch:
            for name in ("replace", "link", "unlink", "rename"):
                patch.setattr(os, name, _fail(AssertionError("changed")))
            site.recover(apply=False)
        assert (site.files(), site.saved(), site.guard.exists()) == (before, job, guard)
        output = "\n".join(site.lines)
        assert "Nothing was changed" in output
        displaced = state not in ("failed look", "failed prepare", "failed link")
        holder = site.displaced if displaced else site.live
        assert f"writes are in: {holder}" in output
        assert _records(holder) == ["before", "candidate"]
        assert ("Another program wrote to" in output) == (state in WRITTEN_BY_ANOTHER)
        assert ("restored database is in place" in output) == (
            state in ("published", "failed start")
        )
        for connection in site.open:
            connection.close()

    every_case(check, count=18, mode=("wal", "journal"), state=END_STATES)


def test_newer_writes_in_the_restored_database_are_kept(every_case, monkeypatch, failed_look):
    def check(folder, state, how):
        site = Site(folder)
        _fail_the_recovery(site, monkeypatch, failed_look, state)
        connection = sqlite3.connect(site.live)
        if how == "open":
            connection.execute("PRAGMA journal_mode = WAL")
            connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        connection.execute("INSERT INTO records VALUES ('newer')")
        connection.commit()
        if how == "closed":
            connection.close()
        before, job = site.files(), site.saved()
        for apply in (False, True):
            with pytest.raises(ValueError, match="used after the restore"):
                site.recover(apply=apply)
            assert (site.files(), site.saved()) == (before, job)
        assert _records(site.live) == ["before", "newer"]
        connection.close()

    every_case(check, count=4, state=("published", "failed start"), how=("open", "closed"))


def test_a_failed_look_is_refused_before_any_change(every_case, monkeypatch, failed_look):
    def check(folder, state, place, error):
        site = Site(folder)
        _fail_the_recovery(site, monkeypatch, failed_look, state)
        before, job = site.files(), site.saved()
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
        assert (site.files(), site.saved()) == (before, job)
        for connection in site.open:
            connection.close()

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


def test_a_second_foreign_set_gets_an_unused_name(every_case, monkeypatch, failed_look):
    """The command stops, and yet another program writes before it runs again."""

    def check(folder, second_name_used):
        site = Site(folder)
        _fail_the_recovery(site, monkeypatch, failed_look, "refused")
        with monkeypatch.context() as patch, pytest.raises(Interrupted):
            _publish_raises(patch, site, Interrupted())
            site.recover()
        first = site.directory / "set-aside-1.sqlite3-wal"
        kept = first.read_bytes()
        Path(f"{site.live}-wal").write_bytes(b"second writer")
        in_use = site.directory / "set-aside-2.sqlite3-journal"
        if second_name_used:
            in_use.write_bytes(b"in use")
        site.recover()
        assert first.read_bytes() == kept
        if second_name_used:
            assert in_use.read_bytes() == b"in use"
        aside = site.directory / f"set-aside-{3 if second_name_used else 2}.sqlite3"
        assert aside.is_file()
        assert Path(f"{aside}-wal").read_bytes() == b"second writer"
        assert _records(site.live) == ["before"]
        assert _records(site.displaced) == ["before", "candidate"]
        for connection in site.open:
            connection.close()

    every_case(check, count=2, second_name_used=(False, True))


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
            with pytest.raises(ValueError, match="used after the restore"):
                site.recover()
            assert site.files() == before
        else:
            site.recover(apply=False)
            holder = site.displaced if state == "replaced" else site.live
            assert f"writes are in: {holder}" in "\n".join(site.lines)
            assert "candidate" in _records(holder)
            site.recover()
            assert _records(site.live) == ["before"]
            assert _records(site.displaced) == ["before", "candidate"]
        for connection in site.open:
            connection.close()

    every_case(check, count=4, state=("failed link", "failed replace", "replaced", "published"))


def test_a_backup_of_the_restored_database_does_not_count_as_use(
    tmp_path, monkeypatch, failed_look
):
    site = Site(tmp_path)
    _fail_the_recovery(site, monkeypatch, failed_look, "published")
    for suffix in ("-wal", "-shm"):
        Path(f"{site.live}{suffix}").touch()
    site.recover()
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
        elif reason == "wrong prepared copy":
            with (site.directory / "restore.sqlite3").open("ab") as file:
                file.write(b"more")
            message = "not the verified snapshot"
        worker.jobs.save(job)
        before = site.files()
        for apply in (False, True):
            with pytest.raises(ValueError, match=message):
                site.recover(apply=apply)
        assert (site.files(), site.saved()) == (before, job)

    every_case(
        check,
        count=7,
        reason=(
            "acknowledged", "not failed", "wrong digest", "not recorded",
            "other release", "other guard", "wrong prepared copy",
        ),
    )


def test_a_database_that_the_candidate_never_used_stays(tmp_path, monkeypatch):
    site = Site(tmp_path)
    worker = site.worker()
    worker.host.switch(site.previous.resolve())
    monkeypatch.setattr(worker.host, "version", lambda: None)
    worker.host.stop = _fail(HostFailure("service_stop_failed"))
    worker.run_pending()
    before = site.files()
    site.recover()
    assert site.files() == before
    assert not site.guard.exists()
    assert "stays as it is" in "\n".join(site.lines)


def test_a_service_that_starts_after_the_first_look_is_noticed(tmp_path, monkeypatch, failed_look):
    site = Site(tmp_path)
    _fail_the_recovery(site, monkeypatch, failed_look, "failed link")
    worker = site.worker()
    answers = iter([True, False])
    worker.host.is_down = lambda: next(answers)
    before = site.files()
    with pytest.raises(ValueError, match="listening"):
        ManualRecovery(worker, site.lines.append).run(apply=True)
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
    shown = run()
    assert (shown.returncode, "Nothing was changed" in shown.stdout) == (0, True)
    assert site.files() == before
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
    for connection in site.open:
        connection.close()
