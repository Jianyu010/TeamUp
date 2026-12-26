"""A rollback replays the reconciliation ledger before the previous release starts."""

import hashlib
import json
import os
import random
import shlex
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import time
from contextlib import closing, suppress
from dataclasses import replace
from itertools import product
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from scripts.ops.server_update import __main__ as command_line
from scripts.ops.server_update import host as host_module
from scripts.ops.server_update import reconciliation
from scripts.ops.server_update import worker as worker_module
from scripts.ops.server_update.host import HostFailure, UpdateConfig
from scripts.ops.server_update.manual_recovery import ManualRecovery
from tests._env import PROCESS_START_TIMEOUT, minimal_env
from tests.scripts.ops.server_update.test_manual_recovery import (
    SUFFIXES,
    WATCHED,
    Interrupted,
    Site,
    _watched,
)
from tests.scripts.ops.server_update.test_manual_recovery import (
    no_real_sync as no_real_sync,  # noqa: PLC0414 - an autouse fixture
)

ROOT = Path(host_module.__file__).parents[3]
SOURCES = [
    str(ROOT / path)
    for path in ("client/shared/core/src", "client/shared/src", "server/src")
]
PASSWORDS = {"operator": "operator password 1", "removed": "removed password 1"}


def _as_another_program(run):
    """The real reconcile-restore writes to the live database itself, not the code under test."""

    def call(*arguments, **options):
        watched = set(WATCHED)
        WATCHED.clear()
        try:
            return run(*arguments, **options)
        finally:
            WATCHED.update(watched)

    return call


VERSIONS = {"prior": "1.2.3.dev3", "next": "1.2.3.dev4"}
STOP_SECONDS = 20  # the Server itself takes at most 5 for open requests
_INSTALLED = []


@pytest.fixture(autouse=True)
def no_server_is_left():
    """Whatever a test did, and wherever it failed."""
    yield
    for site in _INSTALLED:
        site.kill()
    _INSTALLED.clear()


class Installation:
    """Real Server processes, started and stopped by the worker's own commands."""

    def __init__(self, folder, *, ledger, prior=None):
        _INSTALLED.append(self)
        self.state = folder / "state"
        self.state.mkdir(mode=0o700)
        root = folder / "install"
        for name in ("prior", "next"):
            executable = root / "releases" / name / ".venv/bin/teamup-server"
            executable.parent.mkdir(parents=True)
            script = executable.with_name("script") / "teamup-server"
            script.parent.mkdir()
            script.write_text(
                f"import sys\nsys.path[:0] = {SOURCES!r}\n"
                # A checkout without tags, as in CI, has no version that a Server could report.
                "from importlib import metadata\nreal = metadata.version\n"
                f"metadata.version = lambda name: {VERSIONS[name]!r}"
                " if name == 'teamup-server' else real(name)\n"
                "from teamup_server.main import main\nmain()\n"
            )
            # A first line with #! cannot name an interpreter whose path has a space.
            executable.write_text(
                f'#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(script))} "$@"\n'
            )
            executable.chmod(0o755)
        self.current = root / "current"
        self.current.symlink_to(root / "releases" / "prior")
        self.next = root / "releases" / "next"
        self.live = folder / "live.db"
        self.ledger = folder / "with space" / "ledger.jsonl"
        self.ledger.parent.mkdir()
        if ledger:
            self.ledger.touch(mode=0o600)
        self.guard = self.state / "recovery.pending"
        self.pid = folder / "server.pid"
        self.log = folder / "server.log"
        with closing(socket.socket()) as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
        self.url = f"http://127.0.0.1:{port}"
        self.other = folder / "other.jsonl"
        self.processes = folder / "proc"
        self.processes.mkdir()
        self.crashes = False
        # The option may come from a variable, so that no definition shows it.
        paths = {"next": self.ledger if ledger else None}
        paths["prior"] = {"other": self.other, "none": None}.get(prior, paths["next"])
        options = {
            name: ["--reconciliation-ledger", str(path)] if path else []
            for name, path in paths.items()
        }
        arguments = ["--db", str(self.live), "--port", str(port)]
        # Like a unit with ExecCondition: nothing starts while the guard is there.
        start = folder / "start.py"
        start.write_text(
            "import subprocess, sys\nfrom pathlib import Path\n"
            f"if Path({str(self.pid)!r}).exists(): raise SystemExit(0)\n"  # like systemctl
            f"if Path({str(self.guard)!r}).exists(): raise SystemExit(0)\n"
            f"release = Path({str(self.current)!r}).resolve()\n"
            f"options = {options!r}[release.name]\n"
            f"argv = [{str(self.current / '.venv/bin/teamup-server')!r}, *{arguments!r}, *options]\n"
            f"log = open({str(self.log)!r}, 'ab')\n"
            "process = subprocess.Popen(argv, start_new_session=True, stdout=log, stderr=log)\n"
            f"Path({str(self.pid)!r}).write_text(str(process.pid))\n"
            # Only Linux has /proc, and only Linux is supported; elsewhere this stands for it.
            f"entry = Path({str(self.processes)!r}, str(process.pid))\nentry.mkdir()\n"
            # The entry point has replaced itself with the interpreter of its release.
            f"argv[:1] = [{sys.executable!r}, str(release / '.venv/bin/script/teamup-server')]\n"
            "(entry / 'cmdline').write_text(''.join(word + '\\0' for word in argv))\n"
        )
        stop = folder / "stop.py"
        stop.write_text(
            "import os, signal, time\nfrom pathlib import Path\n"
            f"pid = Path({str(self.pid)!r})\n"
            "if pid.exists():\n"
            "    number = int(pid.read_text())\n"
            "    asked = signal.SIGTERM\n"
            f"    deadline = time.monotonic() + {STOP_SECONDS}\n"
            "    while True:\n"  # stopped when the process is gone, whatever its port answers
            "        try:\n            os.kill(number, asked)\n"
            "        except ProcessLookupError:\n            break\n"
            "        asked = 0\n        time.sleep(0.05)\n"
            "        if time.monotonic() > deadline:\n"
            f"            raise SystemExit(f'Server {{number}} did not stop in {STOP_SECONDS} seconds')\n"
            f"    Path({str(self.processes)!r}, str(number), 'cmdline').unlink()\n"
            "    pid.unlink()\n"
        )
        self.config = UpdateConfig(
            socket=self.state / "worker.sock", state_dir=self.state, install_root=root,
            database=self.live, health_url=f"{self.url}/v1/version", python=sys.executable,
            uv="/usr/bin/true", catalog=str(folder / "feed.json"),
            start_command=(sys.executable, str(start)), stop_command=(sys.executable, str(stop)),
            notice_command=("/usr/bin/true",), health_timeout_seconds=20,
            command_timeout_seconds=60,
        )
        for name, password in PASSWORDS.items():
            self._administer(name, password)

    def _administer(self, name, password):
        code = (
            "import sys\nfrom teamup_core.collaboration import Collaboration\n"
            "core = Collaboration(sys.argv[1], {})\n"
            "core.create_account(sys.argv[2], sys.argv[3])\n"
            "if sys.argv[2] == 'operator':\n"
            "    core.grant_console_read('operator')\n"
            "    core.set_account_admin('operator', granted=True)\n"
            "core.close()\n"
        )
        subprocess.run(
            [sys.executable, "-c", code, self.live, name, password], check=True,
            env={**minimal_env(), "PYTHONPATH": os.pathsep.join(SOURCES)},
            timeout=PROCESS_START_TIMEOUT,
        )

    def start(self):
        subprocess.run(self.config.start_command, check=True, timeout=PROCESS_START_TIMEOUT)
        deadline = time.monotonic() + PROCESS_START_TIMEOUT
        while True:
            try:
                reply = httpx.get(self.config.health_url, trust_env=False)
                break
            except httpx.TransportError:
                assert time.monotonic() < deadline, f"no Server: {self.log.read_text()[-2000:]}"
                time.sleep(0.05)
        # Another answer does not get better with time.
        assert reply.json().get("version") in VERSIONS.values(), reply.text

    def stop(self):
        subprocess.run(self.config.stop_command, check=True, timeout=STOP_SECONDS + 10)

    def kill(self):
        """End what is left, without the test's own commands."""
        if self.pid.exists():
            with suppress(ProcessLookupError):
                os.killpg(int(self.pid.read_text()), signal.SIGKILL)
            self.pid.unlink()

    def login(self, name):
        reply = httpx.post(
            f"{self.url}/v1/auth/login", trust_env=False,
            json={"username": name, "password": PASSWORDS[name]},
        )
        return reply.status_code

    def disable_removed(self):
        with httpx.Client(base_url=self.url, trust_env=False) as client:
            token = client.post(
                "/v1/auth/login", json={
                    "username": "operator", "password": PASSWORDS["operator"], "purpose": "console",
                },
            ).json()
            [bearer] = [v for k, v in token.items() if k.endswith("token")]
            client.post(
                "/v1/console/accounts/removed/disable", headers={"Authorization": f"Bearer {bearer}"}
            ).raise_for_status()

    def worker(self, monkeypatch):
        """A worker whose next release is installed already, and always fails its check."""
        worker = worker_module.Worker(self.config, architecture="arm64")
        verify = worker.host.verify

        def check(wanted):
            verify(wanted)
            if wanted == VERSIONS["next"]:
                assert self.login("removed") == 200
                self.disable_removed()
                assert self.login("removed") == 401
                if self.crashes:
                    self.stop()
                raise HostFailure("health_failed")

        monkeypatch.setattr(worker.host, "stage", lambda _: self.next)
        monkeypatch.setattr(worker.host, "announce", lambda _: None)
        monkeypatch.setattr(worker.host, "finish", lambda *_: None)
        monkeypatch.setattr(worker.host, "verify", check)
        monkeypatch.setattr(worker, "_check_prior_version", lambda _: None)
        monkeypatch.setattr(worker_module, "wait_for_notice", lambda _: None)
        if not Path("/proc").exists():
            monkeypatch.setattr(reconciliation, "PROCESSES", self.processes)
        worker.jobs.save({
            "job_id": "6f1c7a52-5f0e-4b7e-9d55-1c1f0b8f6a01", "state": "queued", "failure": None,
            "release": {"version": VERSIONS["next"], "commit": "a" * 40, "sha256": "0" * 64},
            "previous_version": VERSIONS["prior"], "observed_version": VERSIONS["prior"],
        })
        return worker


def test_an_account_disabled_by_the_failed_candidate_stays_disabled(every_case, monkeypatch):
    """With real Servers. A ledger that is damaged leaves the rest to restore-by-hand."""

    def check(folder, case):
        site = Installation(folder, ledger=case != "no ledger")
        site.start()
        try:
            worker = site.worker(monkeypatch)
            assert site.login("removed") == 200
            if case == "damaged":
                stop = worker.host.stop

                def damage():
                    stop()
                    if site.ledger.read_text():
                        with site.ledger.open("a") as file:
                            file.write('{"torn')

                monkeypatch.setattr(worker.host, "stop", damage)
            worker.run_pending()
            job = worker.jobs.load()
            directory = site.state / job["job_id"]
            if case == "damaged":
                assert (job["state"], job["failure"]) == ("rollback_failed", "health_failed")
                assert site.guard.exists()
                assert worker.host.is_down()
                site.ledger.write_text(site.ledger.read_text().removesuffix('{"torn'))
                printed = []
                ManualRecovery(site.config, printed.append).run(apply=False)
                assert str(site.ledger) in "\n".join(printed)
                ManualRecovery(site.config, printed.append).run(apply=True)
                assert not site.guard.exists()
                site.start()
            else:
                assert (job["state"], job["failure"]) == ("rolled_back", "health_failed")
            assert site.current.resolve().name == "prior"
            assert site.login("operator") == 200
            if case == "no ledger":  # the snapshot is all there is, as before
                assert site.login("removed") == 200
                assert not (directory / reconciliation.RECORD).exists()
            else:
                assert site.login("removed") == 401
                record = json.loads((directory / reconciliation.RECORD).read_text())
                assert record["result"]["applied_account_disables"] == 1
                assert record["to_check"] == {}
        finally:
            site.stop()

    every_case(check, count=3, case=("ledger", "damaged", "no ledger"))


def test_what_the_candidate_ran_with_survives_its_stop(every_case, monkeypatch, caplog):
    """Real Servers whose start command hides the option, so that only the process shows it."""

    def check(folder, case):
        prior = "other" if case in ("other ledger", "wrong ledger first") else "none"
        site = Installation(folder, ledger=True, prior=prior)
        site.other.touch(mode=0o600)
        site.start()
        try:
            worker = site.worker(monkeypatch)
            site.crashes = case == "crashed before the recovery"
            stop, stops = worker.host.stop, []

            def interrupted():
                stop()
                stops.append(True)
                if len(stops) == 2 and case == "killed after the stop":
                    raise Interrupted
                if len(stops) == 2 and case == "stop reported as failed":
                    raise HostFailure("service_stop_failed")

            monkeypatch.setattr(worker.host, "stop", interrupted)
            caplog.clear()

            def by_hand(**options):
                printed = []
                try:
                    ManualRecovery(site.config, printed.append).run(apply=True, **options)
                except ValueError as error:
                    assert site.guard.exists()
                    return str(error)
                assert not site.guard.exists()
                return "\n".join(printed)

            if case == "killed after the stop":
                with pytest.raises(Interrupted):
                    worker.run_pending()
                worker = worker_module.Worker(site.config, architecture="arm64")
                monkeypatch.setattr(worker.host, "finish", lambda *_: None)
                worker.run_pending()
                assert worker.jobs.load()["state"] == "rolled_back"
            else:
                worker.run_pending()
                if case in ("seen", "crashed before the recovery"):
                    assert worker.jobs.load()["state"] == "rolled_back"
                else:
                    assert worker.jobs.load()["state"] == "rollback_failed"
                    if prior == "other":
                        refused = by_hand()
                        for text in (caplog.text, refused):
                            assert str(site.ledger) in text and str(site.other) in text
                            assert "--ledger" in text
                        if case == "wrong ledger first":
                            assert "Done" in by_hand(ledger=site.other)
                        assert "Done" in by_hand(ledger=site.ledger)
                    else:
                        assert "Done" in by_hand()
                    site.start()
            assert site.current.resolve().name == "prior"
            assert site.login("operator") == 200
            assert site.login("removed") == 401, "a removed account is let in"
        finally:
            site.stop()

    names = (
        "seen", "crashed before the recovery", "killed after the stop", "stop reported as failed",
        "other ledger", "wrong ledger first",
    )
    every_case(check, count=6, case=names)


def test_a_previous_release_that_was_started_is_not_the_candidate(tmp_path, monkeypatch):
    """Real Servers. The worker was killed right after the start; that release has no ledger."""
    site = Installation(tmp_path, ledger=True, prior="none")
    site.start()
    try:
        worker = site.worker(monkeypatch)
        start, starts = worker.host.start, []

        def killed():
            start()
            starts.append(True)
            if len(starts) == 2:
                raise Interrupted

        monkeypatch.setattr(worker.host, "start", killed)
        with pytest.raises(Interrupted):
            worker.run_pending()
        assert site.current.resolve().name == "prior"
        worker = worker_module.Worker(site.config, architecture="arm64")
        monkeypatch.setattr(worker.host, "finish", lambda *_: None)
        monkeypatch.setattr(worker.host, "stop", lambda: pytest.fail("stopped a healthy release"))
        worker.run_pending()
        assert worker.jobs.load()["state"] == "rolled_back"
        assert site.login("operator") == 200
        assert site.login("removed") == 401, "a removed account is let in"
    finally:
        site.stop()


def test_a_ledger_that_was_emptied_does_not_let_a_removed_account_in(every_case, monkeypatch):
    """Real Servers. Its original is put back, and restore-by-hand goes on with it."""

    def check(folder, when):
        site = Installation(folder, ledger=True)
        site.start()
        try:
            worker = site.worker(monkeypatch)
            stop, replay = worker.host.stop, reconciliation.replay
            content = []

            def empty():
                if site.ledger.stat().st_size:
                    content.append(site.ledger.read_bytes())
                    site.ledger.write_bytes(b"")

            def stopped():
                if when == "before the stop":
                    empty()
                stop()

            def replayed(*arguments):
                if when == "before the replay":
                    empty()
                return replay(*arguments)

            restore = worker.host.restore_recovery_snapshot

            def restored(job):
                if when == "after the stop":
                    empty()
                restore(job)

            monkeypatch.setattr(worker.host, "stop", stopped)
            monkeypatch.setattr(worker.host, "restore_recovery_snapshot", restored)
            with monkeypatch.context() as patch:
                patch.setattr(reconciliation, "replay", replayed)
                worker.run_pending()
            assert content
            assert worker.jobs.load()["state"] == "rollback_failed"
            assert site.guard.exists() and worker.host.is_down()
            for options in ({}, {"ledger": site.ledger}):
                with pytest.raises(ValueError, match="no longer begins with what it held"):
                    ManualRecovery(site.config, lambda _: None).run(apply=True, **options)
            assert site.guard.exists()
            site.ledger.write_bytes(content[0])
            ManualRecovery(site.config, lambda _: None).run(apply=True)
            site.start()
            assert site.login("operator") == 200
            assert site.login("removed") == 401, "a removed account is let in"
        finally:
            site.stop()

    every_case(
        check, count=3, when=("before the stop", "after the stop", "before the replay"),
    )


def test_a_reader_during_the_replay_does_not_stop_a_rollback(every_case, monkeypatch):
    """Real Servers, the real replay, and real readers of the live database."""

    def check(folder, reader):
        site = Installation(folder, ledger=True)
        site.start()
        readers = []
        try:
            worker = site.worker(monkeypatch)
            replay = reconciliation.replay

            def replayed(*arguments):
                summary = replay(*arguments)
                if reader == "backup command":
                    command = Path(host_module.__file__).parents[1] / "snapshot_sqlite.py"
                    subprocess.run(
                        [sys.executable, command, site.live, site.state / "backup.sqlite3"],
                        check=True, timeout=PROCESS_START_TIMEOUT, env=minimal_env(),
                    )
                else:
                    readers.append(sqlite3.connect(site.live))
                    readers[0].execute("SELECT count(*) FROM sqlite_master").fetchall()
                assert Path(f"{site.live}-shm").exists(), "it left nothing"
                return summary

            with monkeypatch.context() as patch:
                patch.setattr(reconciliation, "replay", replayed)
                worker.run_pending()
            assert worker.jobs.load()["state"] == "rolled_back"
            assert site.login("operator") == 200
            assert site.login("removed") == 401, "a removed account is let in"
        finally:
            for connection in readers:
                connection.close()
            site.stop()

    every_case(check, count=2, reader=("backup command", "open"))


def _held(content):
    content = content[: content.rfind(b"\n") + 1]
    return {"length": len(content), "sha256": hashlib.sha256(content).hexdigest()}


def _process(folder, number, argv, *, cwd=None):
    process = folder / str(number)
    process.mkdir(parents=True)
    (process / "cmdline").write_text("".join(f"{argument}\0" for argument in argv))
    if cwd is not None:
        (process / "cwd").symlink_to(cwd)


OPTION = "--reconciliation-ledger"


def test_only_a_server_of_this_database_counts(every_case, monkeypatch):
    """Real processes, and on Linux the real /proc; elsewhere their arguments in a tree."""

    def check(folder, case):
        live, ledger = folder / "live.db", folder / "a ledger.jsonl"
        live.touch()
        (folder / "link.db").symlink_to(live)
        script = folder / "bin" / "teamup-server"
        package = folder / "teamup_server"
        script.parent.mkdir()
        package.mkdir()
        (package / "__init__.py").touch()
        for program in (script, package / "main.py"):
            program.write_text("import time\nprint('up', flush=True)\ntime.sleep(600)\n")
        server = [sys.executable, script]
        module = [sys.executable, "-m", "teamup_server.main"]
        shell = ["/bin/sh", "-c", "echo up; sleep 600; :", "sudo"]
        with_ledger = ["--db", live, OPTION, ledger]
        cases = {
            "separate": ([*server, *with_ledger], {ledger}),
            "joined": ([*server, f"--db={live}", f"{OPTION}={ledger}"], {ledger}),
            "short": ([*server, "--db", live, "--reconc", ledger], {ledger}),
            "last": ([*server, OPTION, "/other", *with_ledger], {ledger}),
            "module": ([*module, *with_ledger], {ledger}),
            "interpreter options": ([sys.executable, "-X", "utf8", "-u", script, *with_ledger], {ledger}),
            "relative": ([*server, "--db", "live.db", OPTION, ledger.name], {ledger}),
            "link": ([*server, "--db", folder / "link.db", OPTION, ledger], {ledger}),
            "none": ([*server, "--liveness", "--db", live], {None}),
            "other database": ([*server, "--db", folder / "smoke.db", OPTION, ledger], set()),
            "notice": ([*server, "maintenance-notice", "--db", live], set()),
            "accounts": ([*module, "accounts", "disable", "--db", live], set()),
            "reconcile": ([*server, "reconcile-restore", "--db", live, "--ledger", ledger], set()),
            "wrapper": ([*shell, script, *with_ledger], set()),
            "other script": ([sys.executable, "-c", script.read_text(), script, *with_ledger], set()),
            "broken": ([*server, "--db"], set()),
        }
        argv, expected = cases[case]
        process = subprocess.Popen(
            argv, cwd=folder, stdout=subprocess.PIPE, start_new_session=True,
            env={**minimal_env(), "PYTHONPATH": str(folder)},
        )
        try:
            assert process.stdout.readline() == b"up\n"
            if not Path("/proc").exists():
                monkeypatch.setattr(reconciliation, "PROCESSES", folder / "proc")
                _process(folder / "proc", process.pid, argv, cwd=folder)
                (folder / "proc" / "13").mkdir()  # it has ended
                (folder / "proc" / "self").mkdir()
            found = reconciliation.running_ledgers(live)
        finally:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()
            process.stdout.close()
        assert set(found) == {p and Path(os.path.realpath(p)) for p in expected}
        assert all(owners == {os.geteuid()} for owners in found.values())

    names = (
        "separate", "joined", "short", "last", "module", "interpreter options", "relative",
        "link", "none", "other database", "notice", "accounts", "reconcile", "wrapper",
        "other script", "broken",
    )
    every_case(check, count=16, case=names)


def test_a_process_that_cannot_be_read_is_reported(tmp_path, monkeypatch, caplog):
    """Another user's directory. It does not hide a Server that can be read."""
    live = tmp_path / "live.db"
    live.touch()
    tree = tmp_path / "proc"
    monkeypatch.setattr(reconciliation, "PROCESSES", tree)
    _process(tree, 1, ["teamup-server", "--db", "live.db", OPTION, "/ledger"], cwd=tmp_path)

    def refuse(_):
        raise PermissionError

    monkeypatch.setattr(os, "readlink", refuse)
    assert reconciliation.running_ledgers(live) == {}
    assert "1 processes of other users could not be read" in caplog.text
    caplog.clear()
    _process(tree, 2, ["teamup-server", "--db", live])
    assert set(reconciliation.running_ledgers(live)) == {None}
    assert not caplog.text


def _shown(command, *, user="", state="loaded"):
    """What systemctl show prints for one unit, as systemd formats it."""
    start = "".join(
        f"ExecStart={{ path={path} ; argv[]={argv} ; ignore_errors=no ; start_time=[n/a] ;"
        " stop_time=[n/a] ; pid=0 ; code=(null) ; status=0/0 }\n"
        for path, argv in command
    )
    return f"{start}User={user}\nLoadState={state}\n"


def test_the_effective_command_of_the_unit_is_read(every_case):
    """Paths may have spaces. What is not certain is not known, and never "no ledger"."""

    def check(folder, case):
        live, ledger = folder / "live data" / "live.db", folder / "my ledgers" / "ledger one.jsonl"
        live.parent.mkdir()
        live.touch()
        program = folder / "my install" / "teamup-server"
        base = f"{program} --db {live} --port 8765"
        python = "/usr/bin/python3"
        one, unknown = {ledger}, None
        cases = {
            "base unit": ([(program, base)], {None}),
            "drop-in": ([(program, f"{base} {OPTION} {ledger}")], one),
            "ledger first": ([(program, f"{program} {OPTION} {ledger} --db {live} --liveness")], one),
            "joined": ([(program, f"{program} {OPTION}={ledger} --db={live}")], one),
            "module": ([(python, f"{python} -m teamup_server.main --db {live} {OPTION} {ledger}")], one),
            "script": ([(python, f"{python} {program} --db {live} {OPTION} {ledger}")], one),
            "variable": ([(program, f"{base} {OPTION} ${{LEDGER}}")], unknown),
            "more options": ([(program, f"{base} $OPTIONS")], unknown),
            "quoted": ([(program, f'{base} {OPTION} "{ledger}"')], unknown),
            "wrapper": ([("/bin/sh", f"/bin/sh -c exec {program} --db {live}")], unknown),
            "subcommand": ([(program, f"{program} accounts --db {live}")], unknown),
            "two commands": ([(program, base), (program, base)], unknown),
            "no command": ([], unknown),
            "other database": ([(program, f"{program} --db {folder / 'other.db'}")], unknown),
            "relative": ([(program, f"{base} {OPTION} ledger.jsonl")], unknown),
            "not loaded": ([(program, base)], unknown),
        }
        command, expected = cases[case]
        output = _shown(command, user="svc", state="not-found" if case == "not loaded" else "loaded")
        service = reconciliation.read_definition(output, live, user_unit=False)
        if expected is None:
            assert service is None
        else:
            assert {service.ledger} == {p and Path(os.path.realpath(p)) for p in expected}
            assert service.user == "svc"
        root = reconciliation.read_definition(_shown(command), live, user_unit=False)
        assert root is None or root.user == "root"

    names = (
        "base unit", "drop-in", "ledger first", "joined", "module", "script", "variable",
        "more options", "quoted", "wrapper", "subcommand", "two commands", "no command",
        "other database", "relative", "not loaded",
    )
    every_case(check, count=16, case=names)


def test_the_unit_is_asked_for_without_more_rights(every_case):
    def check(folder, case):
        control = "/usr/bin/systemctl"
        properties = ["-p", "LoadState", "-p", "ExecStart", "-p", "User", "--", "x.service"]
        commands = {
            "sudo": (["/usr/bin/sudo", "-n", control, "start", "x.service"], []),
            "user": ([control, "--user", "start", "x.service"], ["--user"]),
            "restart": ([control, "restart", "--no-block", "x.service"], []),
            "other user": (["/usr/bin/sudo", "-u", "x", control, "start", "x.service"], None),
            "root's manager": (["/usr/bin/sudo", control, "--user", "start", "x.service"], None),
            "other host": ([control, "--host=h", "start", "x.service"], None),
            "two units": ([control, "start", "x.service", "y.service"], None),
            "script": (["/usr/local/bin/start-server"], None),
        }
        command, scope = commands[case]
        assert reconciliation.definition_command(tuple(command)) == (
            None if scope is None else [control, *scope, "show", "--no-pager", *properties]
        )

    names = (
        "sudo", "user", "restart", "other user", "root's manager", "other host", "two units",
        "script",
    )
    every_case(check, count=8, case=names)


def test_an_update_does_not_start_when_its_rollback_could_not_be_safe(every_case, monkeypatch, caplog):
    """The Server is not stopped. Without a ledger, nothing more is asked for."""

    def check(folder, case):
        site = Site(folder, "unused")
        monkeypatch.setattr(reconciliation, "PROCESSES", folder / "proc")
        own = reconciliation.user_name(os.geteuid())
        ledger = Path(os.path.realpath(folder)) / "a ledger.jsonl"
        ledger.touch()
        executable = site.previous / ".venv/bin/teamup-server"
        executable.parent.mkdir(parents=True)
        executable.touch(mode=0o755)
        argv = ["teamup-server", "--db", site.live]
        with_ledger = [*argv, OPTION, ledger]
        # case: running Servers, the unit (or a failure), the configuration, the result
        process, unit, record, unknown, unusable = (
            "running Server", "service definition", "worker configuration",
            "ledger_unknown", "ledger_unusable",
        )
        cases = {
            "process only": ([with_ledger], None, None, process),
            "process and unit": ([with_ledger], (ledger, own), None, process),
            "unit only": ([], (ledger, own), None, unit),
            "configured": ([], None, str(ledger), record),
            "configured, no systemctl": ([], "missing", str(ledger), record),
            "no ledger": ([argv], None, None, process),
            "no ledger, unit": ([], (None, "somebody"), None, unit),
            "no ledger, configured": ([], "fails", "none", record),
            "nothing known": ([], None, None, unknown),
            "systemctl fails": ([], "fails", None, unknown),
            "systemctl is missing": ([], "missing", None, unknown),
            "two ledgers": ([with_ledger, argv], None, None, unknown),
            "drop-in without restart": ([argv], (ledger, own), None, unknown),
            "drop-in removed": ([with_ledger], (None, own), None, unknown),
            "configuration is old": ([with_ledger], None, "none", unknown),
            "unit of another user": ([], (ledger, "somebody"), None, unusable),
            "another user": ([with_ledger], None, None, unusable),
            "no executable": ([with_ledger], None, None, unusable),
            "directory": ([with_ledger], None, None, unusable),
            "missing": ([with_ledger], None, None, unusable),
            "unreadable": ([with_ledger], None, None, unusable),
        }
        servers, definition, configured, expected = cases[case]
        for number, server in enumerate(servers, 1):
            _process(folder / "proc", number, server)
        control = folder / "systemctl"
        if definition is not None and definition != "missing":
            text = "exit 1"
            if definition != "fails":
                path, user = definition
                option = f" {OPTION} {path}" if path else ""
                command = f"/srv/teamup-server --db {site.live}{option}"
                text = f"cat <<'E'\n{_shown([('/srv/teamup-server', command)], user=user)}E"
            control.write_text(f"#!/bin/sh\n{text}\n")
            control.chmod(0o755)
        if definition is not None:
            command = (str(control), "start", "x.service")
            site.config = replace(site.config, start_command=command)
        site.config = replace(site.config, reconciliation_ledger=configured)
        if case in ("no executable", "no ledger"):
            executable.unlink()
        elif case == "unreadable":
            ledger.chmod(0)
        elif case in ("directory", "missing"):
            ledger.unlink()
            if case == "directory":
                ledger.mkdir()
        job = {"previous_release": str(site.previous)}
        with monkeypatch.context() as patch:
            if case in ("another user", "no ledger"):  # it matters only with a ledger
                real = reconciliation.running_ledgers
                patch.setattr(
                    reconciliation, "running_ledgers",
                    lambda database: {path: {4000000001} for path in real(database)},
                )
            worker = site.worker()
            del worker.host._run  # the test's own; this one runs the systemctl above
            host = worker.host
            if not expected.startswith("ledger_"):
                without = "no ledger" in case
                assert host.find_ledger(job) == {
                    "path": None if without else str(ledger), "found": not without,
                    "source": expected,
                    **({} if without else {"held": _held(ledger.read_bytes())}),
                }
                return
            worker.host.stop = worker.host.stage = lambda *_: pytest.fail("went on")
            patch.setattr(worker, "_check_prior_version", lambda _: None)
            worker.host.switch(site.previous.resolve())
            worker.jobs.save({**site.job, "state": "queued"})
            caplog.clear()
            worker.run_pending()
        saved = worker.jobs.load()
        assert (saved["state"], saved["failure"]) == ("failed", expected)
        assert not site.guard.exists()
        named = {
            "nothing known": ["reconciliation_ledger in the worker configuration", '"none"'],
            "drop-in without restart": [f"definition: {ledger}", "Server: no ledger", "restart"],
            "drop-in removed": [f"Server: {ledger}", "definition: no ledger", "restart"],
            "unit of another user": ["runs as somebody", f"worker as {own}", "User="],
            "another user": ["runs as 4000000001", f"worker as {own}", "User="],
            "missing": [f"{ledger} does not exist", "empty file"],
        }.get(case, [])
        assert [text for text in named if text not in caplog.text] == []

    names = (
        "process only", "process and unit", "unit only", "configured", "configured, no systemctl",
        "no ledger", "no ledger, unit", "no ledger, configured", "nothing known",
        "systemctl fails", "systemctl is missing", "two ledgers", "drop-in without restart",
        "drop-in removed", "configuration is old", "unit of another user", "another user",
        "no executable", "directory", "missing", *(["unreadable"] if os.geteuid() else []),
    )
    every_case(check, count=len(names), case=names)


def test_a_new_ledger_can_start_as_an_empty_file(tmp_path):
    """What the refusal for a missing file advises, with the real command and Server."""
    site = Installation(tmp_path, ledger=True)
    site.ledger.touch(mode=0o600)
    command = [str(site.next / ".venv/bin/teamup-server"), "reconcile-restore", "--db", site.live,
               "--ledger", site.ledger]
    result = subprocess.run(command, check=True, capture_output=True, text=True)
    assert json.loads(result.stdout)["reconciled_seq"] == 0
    site.start()
    try:
        site.disable_removed()
        assert site.ledger.stat().st_size > 0
    finally:
        site.stop()


def test_the_worker_configuration_and_the_ledger(every_case):
    def check(folder, case):
        settings = {**json.loads((ROOT / "deploy/server-update/example.json").read_text())}
        values = {
            "path": ("reconciliation_ledger", "/a ledger", True),
            "none": ("reconciliation_ledger", "none", True),
            "relative": ("reconciliation_ledger", "ledger", False),
            "number": ("reconciliation_ledger", 1, False),
            "smoke": ("smoke_args", ["--liveness"], True),
            "smoke with ledger": ("smoke_args", [OPTION, "/ledger"], False),
            "smoke with short": ("smoke_args", ["--reconc=/ledger"], False),
        }
        key, value, valid = values[case]
        file = folder / "worker.json"
        file.write_text(json.dumps({**settings, key: value}))
        if valid:
            UpdateConfig.read(file)
        else:
            with pytest.raises(ValueError, match="ledger"):
                UpdateConfig.read(file)

    names = ("path", "none", "relative", "number", "smoke", "smoke with ledger", "smoke with short")
    every_case(check, count=7, case=names)


LEDGER = b"+ledger\n"
GROWN = b"+ledger\n+more\n"
OTHER = b"+other\n"
NEWER = b"+newer"


def _missing(database, decisions):
    """The decisions of a ledger that a database does not hold; both are "+name" words."""
    return [word for word in decisions.split(b"+")[1:] if b"+" + word not in database]


class Replay:
    """A snapshot, a restore and a replay in files of a few bytes, with every state between."""

    def __init__(self, folder):
        self.site = Site(folder, "unused")
        self.ledger = folder / "ledger.jsonl"
        self.ledger.write_bytes(LEDGER)
        self.other = folder / "other.jsonl"
        self.other.write_bytes(OTHER)
        self.processes = folder / "proc"
        self.snapshot = (self.site.directory / "quiesced.sqlite3").read_bytes()
        self.fresh = self.site.directory / "restore.partial.sqlite3"
        self.prepared = self.site.directory / "restore.sqlite3"
        self.record = self.site.directory / reconciliation.RECORD
        self.fails = None
        self.stop = lambda: None

    def fake(self, host):
        def run(command, *, code, **_):
            if "reconcile-restore" not in map(str, command):
                target = Path(command[command.index("--destination") + 1])
                # The real tool refuses these too.
                assert not [s for s in SUFFIXES if Path(f"{target}{s}").exists()]
                target.write_bytes(self.snapshot)
                self.stop()
                return None
            assert command[0] == Path(self.site.job["previous_release"]) / ".venv/bin/teamup-server"
            database = Path(command[command.index("--db") + 1])
            wal = Path(f"{database}-wal")
            own = not wal.exists()
            if own:
                wal.write_bytes(b"")
            self.stop()
            if self.fails == "refused":
                raise HostFailure(code)
            if self.fails == "no result":
                wal.unlink()
                return SimpleNamespace(stdout="{}")
            if self.fails == "left open":
                wal.write_bytes(b"not in the database")
                return SimpleNamespace(stdout='{"reconciled_seq": 1}')
            missing = _missing(database.read_bytes(), command[-1].read_bytes())
            found = [{"member_id": "m"}] if missing else []  # like the real command
            with database.open("ab") as file:
                file.write(b"".join(b"+" + word for word in missing))
            self.stop()  # after its transaction, before its result
            if own:
                wal.unlink()
            return SimpleNamespace(stdout=json.dumps({
                "reconciled_seq": 1, "members_to_check": found, "trust_to_check": found,
                "rooms_to_check": [], "applied": 1,
            }))

        host._run = _as_another_program(run)
        def stop():
            shutil.rmtree(self.processes, ignore_errors=True)
            self.stop()

        host.is_down = lambda: True
        host.stop = stop
        return host

    def worker(self):
        worker = self.site.worker()
        self.fake(worker.host)
        return worker

    def recover(self, *, apply=True, **options):
        lines = []
        command = ManualRecovery(self.site.config, lines.append)
        self.fake(command.host)
        command.run(apply=apply, **options)
        return "\n".join(lines)

    def build(self, case):
        site = self.site
        for path in [*site.live.parent.glob("live.db*"), *site.directory.iterdir(), site.guard]:
            if path.is_dir():
                shutil.rmtree(path)
            elif path.name != "quiesced.sqlite3":
                path.unlink(missing_ok=True)
        shutil.rmtree(self.processes, ignore_errors=True)
        ledger = case.get("ledger", "same")
        self.ledger.write_bytes(LEDGER)
        read = reconciliation.identity(self.other if ledger == "wrong before" else self.ledger)
        done = OTHER if ledger == "wrong before" else LEDGER
        if ledger == "grown":
            self.ledger.write_bytes(GROWN)
        contents = {
            "own": b"candidate", "snapshot": self.snapshot, "replayed": self.snapshot + done,
            "used": self.snapshot + NEWER, "replayed, used": self.snapshot + done + NEWER,
        }
        if case["displaced"]:
            site.displaced.write_bytes(b"displaced")
        if case["live"] == "displaced":
            os.link(site.displaced, site.live)
        elif case["live"]:
            site.live.write_bytes(contents[case["live"]])
        files = {"live": site.live, "prepared": self.prepared, "fresh": self.fresh}
        for name in ("prepared", "fresh"):
            if case[name]:
                files[name].write_bytes(contents[case[name]])
        if case["fresh"]:
            Path(f"{self.fresh}-wal").write_bytes(b"of a stopped replay")
        if case["wal"]:
            Path(f"{site.live}-wal").write_bytes(b"live wal")
        if case["record"]:
            file = files[case["record"]]
            self.record.write_text(json.dumps({
                "file": file.stat().st_ino, "sha256": host_module.file_digest(file)
                if NEWER not in file.read_bytes() else "0" * 64,
                "ledger": read, "in_place": False, "replaces": None,
                "to_check": {"members_to_check": ["m"]}, "earlier_result_lost": False,
            }))
        if case["restored"]:
            note = "" if case["displaced"] else " displaced-nothing"
            (site.directory / "restored-file").write_text(f"{site.live.stat().st_ino}{note}\n")
        release = site.previous if case["phase"] == "recovery_ready" else site.candidate
        site.worker().host.switch(release.resolve())
        known = {"path": str(self.ledger), "found": True}
        none = {"path": None, "found": False}
        other = {"path": str(self.other), "found": True}
        jobs = {
            "running": {"ledger": none}, "seen": {"ledger": none, "ledgers_seen": [known]},
            "two": {"ledger": other, "ledgers_seen": [known]},
            "no longer": {"ledger": known, "ledgers_seen": [none]},
        }
        if ledger == "running":
            _process(self.processes, 7, ["teamup-server", "--db", site.live, OPTION, self.ledger])
        job = {
            **site.job, "state": "rollback_failed", "restore_database": True,
            "phase": case["phase"], **jobs.get(ledger, {"ledger": known}),
        }
        site.worker().jobs.save(job)
        if case.get("guard"):
            site.worker().host.arm_recovery_guard(job)

    def writes(self):
        """Every content that only one file has, and that no snapshot can replace."""
        paths = [*self.site.live.parent.glob("live.db*"), *self.site.directory.rglob("*")]
        contents = {
            path.read_bytes().replace(GROWN, b"").replace(LEDGER, b"").replace(b"+more\n", b"")
            .replace(OTHER, b"") for path in paths
            if path.is_file() and not path.name.startswith(("restore", "reconcil"))
        }
        return contents - {b"", self.snapshot}


def _possible(case):
    """States that a restore can leave: a record names a file with the ledger's decisions."""
    named = case["record"] and case[case["record"]]
    return not (
        (case["live"] == "displaced" and not case["displaced"])
        or (case["restored"] and case["live"] in (None, "own", "displaced"))
        or (case["record"] and (named is None or "replayed" not in named))
        # A replay is recorded before its file gets another name.
        or ("replayed" in (case["live"] or "") and case["record"] != "live")
        or (case["prepared"] == "replayed" and (case["record"] != "prepared" or case["fresh"]))
        # A file is in place only after its number was written down, or by an older worker.
        or (case["live"] in ("replayed", "replayed, used") and not case["restored"])
        or (case["live"] in ("replayed", "replayed, used") and case["prepared"])
        or (case["phase"] == "recovery_ready" and case["live"] in (None, "own", "displaced"))
        or (case["wal"] and case["live"] in ("snapshot", "replayed"))
        or (case["ledger"] in ("grown", "wrong before") and not case["record"])
        # The worker released the guard only after the replay, or it is an older worker's.
        or (case["guard"] and case["phase"] == "recovering")
        # The candidate runs until the recovery begins.
        or (
            case["ledger"] == "running" and (
                case["live"] != "own" or case["displaced"] or case["prepared"] or case["fresh"]
            )
        )
    )


def test_no_state_starts_the_previous_release_without_the_ledger(every_case, monkeypatch):
    """Every state before, during and after a replay, and a stop after every change.

    With the ledger as it was read, grown since, or another one, and with a second
    ledger that the job records or that only the running candidate shows.
    """
    names = (
        "live", "wal", "displaced", "prepared", "fresh", "record", "restored", "phase",
        "ledger", "guard",
    )
    cases = [
        case for values in product(
            (None, "own", "displaced", "snapshot", "replayed", "used", "replayed, used"),
            (False, True), (False, True), (None, "snapshot", "replayed"),
            (None, "snapshot", "replayed"), (None, "live", "prepared", "fresh"), (False, True),
            ("recovering", "recovery_ready"),
            ("same", "grown", "wrong before", "seen", "running", "two", "no longer"),
            (False, True),
        ) if _possible(case := dict(zip(names, values, strict=True)))
    ]
    ended = {}

    def check(folder, by):
        site = Replay(folder)
        results = ended.setdefault(by, {})
        monkeypatch.setattr(reconciliation, "PROCESSES", site.processes)

        def run():
            if by == "command":
                site.recover()
            else:
                worker = site.worker()
                job = worker.jobs.load()
                worker.host.start = lambda: None
                worker.host.verify = lambda _: None
                worker.jobs.save({**job, "state": "restarting"})
                worker.run_pending()
                saved = worker.jobs.load()
                if saved["state"] != "rolled_back":
                    assert site.site.guard.exists(), "a start is possible"
                    raise ValueError("refused")

        def attempt(case, step):
            count = [0]

            def stop():
                count[0] += 1
                if count[0] == step:
                    raise Interrupted

            def patched(real):
                def change(source, *target, **options):
                    if target and Path(target[0]) == site.site.live:
                        content = Path(source).read_bytes()
                        assert not _missing(content, site.ledger.read_bytes()), "put in place early"
                        assert not [s for s in SUFFIXES[1:] if Path(f"{target[0]}{s}").exists()]
                    real(source, *target, **options)
                    stop()

                return change

            with monkeypatch.context() as patch:
                for name in ("replace", "link", "unlink", "rename"):
                    patch.setattr(os, name, patched(getattr(os, name)))
                site.stop = stop
                try:
                    with _watched(site.site):
                        run()
                finally:
                    site.stop = lambda: None
            return count[0]

        def finished(case):
            live = site.site.live.read_bytes()
            # With a prepared file too, the live one was not renamed from it; it is displaced.
            if case["restored"] and "used" in case["live"] and not case["prepared"]:
                assert NEWER in live, "what the previous release wrote is no longer live"
            assert case["ledger"] not in ("two", "no longer"), "it is not known which one counts"
            decisions = site.ledger.read_bytes()
            if by == "worker" and case["phase"] == "recovery_ready" and not case["guard"]:
                decisions = LEDGER  # the previous release may have started, and added the rest
            assert not _missing(live, decisions), "the previous release starts without decisions"
            record = json.loads(site.record.read_text())
            assert record["file"] == site.site.live.stat().st_ino
            assert record["to_check"].get("members_to_check") or record["earlier_result_lost"]
            kept = case["live"] in ("used", "replayed", "replayed, used")
            assert kept or not site.fresh.exists()
            assert not site.site.guard.exists()

        # The same share for every state of the ledger, however many combinations it has.
        chance = random.Random(894)
        sample = []
        for state in sorted({case["ledger"] for case in cases}):
            those = [case for case in cases if case["ledger"] == state]
            sample += chance.sample(those, min(110, len(those)))
        for number, case in enumerate(sample):
            if by == "command" and case["ledger"] == "running":
                continue  # the command refuses while a Server runs
            try:
                site.build(case)
                writes = site.writes()
                try:
                    changes = attempt(case, None)
                except ValueError:
                    assert site.writes() == writes, "lost"
                    results.setdefault(case["ledger"], set()).add("refused")
                    continue
                assert writes <= site.writes(), "lost"
                finished(case)
                results.setdefault(case["ledger"], set()).add("done")
                for step in range(1, changes + 1) if number % 3 == 0 else ():
                    site.build(case)
                    with pytest.raises(Interrupted):
                        attempt(case, step)
                    assert writes <= site.writes(), "lost"
                    attempt(case, None)
                    assert writes <= site.writes(), "lost"
                    finished(case)
            except BaseException as error:
                error.add_note(f"{case}")
                raise

    every_case(check, count=2, by=("command", "worker"))
    refused = {"two": {"refused"}, "no longer": {"refused"}}
    both, done = {"done", "refused"}, {"done"}
    assert ended["worker"] == refused | {
        "same": both, "grown": both, "wrong before": both, "seen": both, "running": done,
    }
    for state in ("same", "grown", "wrong before", "seen"):
        assert "done" in ended["command"][state]
    assert ended["command"]["two"] == ended["command"]["no longer"] == {"refused"}


def test_what_changes_during_a_rollback_never_starts_a_release_without_decisions(
    every_case, monkeypatch
):
    """Another program writes the live database, or the ledger loses something, at every step."""
    ends = []

    def check(folder, event, wal):
        site = Replay(folder)
        monkeypatch.setattr(reconciliation, "PROCESSES", site.processes)
        moment, total = 0, 1
        while moment <= total:
            site.build(_state(wal=wal, phase="switching"))
            job = site.site.saved()
            job["ledger"] = reconciliation.describe(site.ledger.resolve())
            count, done = [0], []

            def happen(site=site, done=done):
                live = site.site.live
                if event != "writes":
                    changed = {"emptied": b"", "cut": LEDGER[:-1], "changed": b"-ledger"}
                    if event == "gone":
                        site.ledger.unlink()
                    else:
                        site.ledger.write_bytes(changed[event])
                    done.append(site.site.guard.exists())
                elif live.exists() and not live.read_bytes().startswith(site.snapshot):
                    Path(f"{live}-wal").write_bytes(b"late")
                    done.append(site.site.guard.exists())

            def step(count=count, moment=moment, happen=happen):
                count[0] += 1
                if count[0] == moment:
                    happen()

            def patched(real, step=step):
                def change(*arguments, **options):
                    real(*arguments, **options)
                    step()

                return change

            worker = site.worker()
            worker.host.start = worker.host.finish = lambda *_: None
            worker.host.verify = lambda _: None
            worker.jobs.save({**job, "state": "restarting"})
            with monkeypatch.context() as patch:
                for name in ("replace", "link", "unlink", "rename"):
                    patch.setattr(os, name, patched(getattr(os, name)))
                site.stop = step
                worker.run_pending()
                site.stop = lambda: None
            state, live = worker.jobs.load()["state"], site.site.live
            note = f"{event} after step {moment} of {total}"
            if state == "rolled_back":
                assert not _missing(live.read_bytes(), LEDGER), note
                assert not Path(f"{live}-wal").exists(), note
            else:
                assert (state, site.site.guard.exists()) == ("rollback_failed", True), note
                assert not (live.exists() and Path(f"{live}-wal").exists()
                            and live.read_bytes().startswith(site.snapshot)), note
            if moment == 0:
                assert state == "rolled_back"
                total = count[0]
            elif done:
                ends.append((event, state))
            moment += 1

    events = ("writes", "emptied", "cut", "changed", "gone")
    every_case(check, count=10, event=events, wal=(True, False))
    for event in events:
        assert ends.count((event, "rollback_failed")) > 4, ends


def test_a_write_during_the_preparation_is_refused_before_any_change(every_case):
    """While the snapshot is copied, or while the ledger is replayed in the copy."""

    def check(folder, by, during):
        site = Replay(folder)
        site.build(_state(wal=False))
        wal = Path(f"{site.site.live}-wal")

        def write():
            if Path(f"{site.fresh}-wal").exists() == (during == "replay"):
                wal.write_bytes(b"late")

        site.stop = write
        with pytest.raises(ValueError, match="changed during recovery|is writing to the live"):
            if by == "command":
                site.recover()
            else:
                site.worker().host.restore_recovery_snapshot(site.site.saved())
        assert (site.site.live.read_bytes(), wal.read_bytes()) == (b"candidate", b"late")
        assert not site.site.displaced.exists()

    every_case(check, count=4, by=("command", "worker"), during=("copy", "replay"))


def test_a_host_command_that_does_not_end_is_given_up(every_case, monkeypatch, caplog):
    """The worker may not kill sudo, which runs as root, and must not wait for it either."""

    def check(folder, case):
        site = Site(folder, "unused")
        host = host_module.Host(replace(site.config, command_timeout_seconds=1))
        monkeypatch.setattr(host_module, "_KILL_SECONDS", 1)
        # With "pipe", a child of the command keeps the output open after the kill.
        code = "import subprocess, sys, time\n" + (
            "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(8)'])\n"
            if case == "pipe" else ""
        ) + "time.sleep(8)\n"
        with monkeypatch.context() as patch:
            if case == "sudo":
                def refuse(_):
                    raise PermissionError

                patch.setattr(subprocess.Popen, "kill", refuse)
            caplog.clear()
            begin = time.monotonic()
            with pytest.raises(HostFailure, match="service_stop_failed") as failure:
                host._run([sys.executable, "-c", code], code="service_stop_failed", output=True)
        assert time.monotonic() - begin < 6
        assert isinstance(failure.value.__cause__, subprocess.TimeoutExpired)
        assert "service_stop_failed did not end within 1 seconds" in caplog.text
        assert ("belongs to another user" in caplog.text) == (case == "sudo")

    every_case(check, count=3, case=("killed", "sudo", "pipe"))


def test_a_service_command_that_fails_at_once_is_a_failure(every_case, caplog):
    """It ends within the limit, but with an error code."""

    def check(folder, action, status):
        site = Site(folder, "unused")
        command = (sys.executable, "-c", f"raise SystemExit({status})")
        host = host_module.Host(replace(site.config, stop_command=command, start_command=command))
        caplog.clear()
        if status:
            with pytest.raises(HostFailure, match=f"service_{action}_failed") as failure:
                getattr(host, action)()
            assert failure.value.__cause__.returncode == status
            assert f"service_{action}_failed failed: CalledProcessError" in caplog.text
        else:
            getattr(host, action)()

    every_case(check, count=4, action=("stop", "start"), status=(0, 3))


def test_a_service_command_that_timed_out_is_named_in_the_result(every_case, monkeypatch, caplog):
    """Real Servers. The command is given up, but it can still take effect after the job."""

    def check(folder, action, timed_out):
        site = Installation(folder, ledger=True)
        site.start()
        try:
            worker = site.worker(monkeypatch)
            real, calls = getattr(worker.host, action), []

            def control():
                real()
                calls.append(True)
                if len(calls) == 1:
                    cause = subprocess.TimeoutExpired("x", 1) if timed_out else None
                    raise HostFailure(f"service_{action}_failed") from cause

            monkeypatch.setattr(worker.host, action, control)
            caplog.clear()
            worker.run_pending()
            job = worker.jobs.load()
            assert job["state"] == "rolled_back"
            assert job.get("timed_out") == ([action] if timed_out else None)
            named = f"timed out ({action}) and can still take effect. Check that the Server is still running"
            assert (named in caplog.text) == timed_out
            assert ("still take effect" in caplog.text) == timed_out
        finally:
            site.stop()

    every_case(check, count=4, action=("stop", "start"), timed_out=(True, False))


def test_which_release_a_process_belongs_to(every_case, monkeypatch):
    def check(folder, case):
        program, version, candidate, counted = {
            "previous by path": ("prior", None, False, False),
            "previous by path, not current": ("prior", "1.2.3.dev4", True, False),
            "candidate by path": ("next", "1.2.3.dev3", False, True),
            "previous by version": ("current", "1.2.3.dev3", False, False),
            "candidate by version": ("current", "1.2.3.dev4", False, True),
            "candidate, wrong version": ("current", "1.2.3.dev3", True, True),
            "unknown": ("current", None, False, True),
        }[case]
        site = Replay(folder)
        monkeypatch.setattr(reconciliation, "PROCESSES", site.processes)
        site.site.config = replace(site.site.config, health_timeout_seconds=1)
        root = site.site.config.install_root
        release = root / ("current" if program == "current" else f"releases/{program}")
        argv = [release / ".venv/bin/python", root / "current/.venv/bin/teamup-server"]
        _process(site.processes, 7, [*argv, "--db", site.site.live, OPTION, site.ledger])
        host = site.worker().host
        answers = iter([None])  # it was started a moment ago
        host.version = lambda: next(answers, version)
        job = {**site.site.job, "ledger": {"path": None, "found": False}}
        found = host.ledgers_in_use(job, candidate=candidate)
        assert found == ({site.ledger.resolve()} if counted else set())
        # An older worker did not record what the previous release runs with.
        del job["ledger"]
        assert host.ledgers_in_use(job, candidate=candidate) == {site.ledger.resolve()}

    names = (
        "previous by path", "previous by path, not current", "candidate by path",
        "previous by version", "candidate by version", "candidate, wrong version", "unknown",
    )
    every_case(check, count=7, case=names)


def test_a_copy_of_a_lost_ledger_can_be_named(tmp_path):
    site = Replay(tmp_path)
    site.build(_state(wal=False))
    job = {**site.site.saved(), "ledger": reconciliation.describe(site.ledger.resolve())}
    site.site.worker().jobs.save(job)
    copy = tmp_path / "copy.jsonl"
    shutil.copyfile(site.ledger, copy)
    site.ledger.write_bytes(b"")
    for apply in (False, True):
        with pytest.raises(ValueError, match="no longer begins"):
            site.recover(apply=apply)
    site.recover(ledger=copy)
    assert LEDGER in site.site.live.read_bytes()


def test_decisions_of_the_candidate_are_part_of_what_the_ledger_held(every_case, monkeypatch):
    """The ledger was empty before the update, and is empty again after the stop."""

    def check(folder, by, decided):
        site = Replay(folder)
        monkeypatch.setattr(reconciliation, "PROCESSES", site.processes)
        site.build(_state(wal=False, phase="switching"))
        site.ledger.write_bytes(b"")
        empty = reconciliation.describe(site.ledger.resolve())
        none = {"path": None, "found": False}
        known = {"ledger": empty} if by == "recorded" else {"ledger": none, "ledgers_seen": [empty]}
        worker = site.worker()
        if decided == "before the stop":
            site.ledger.write_bytes(LEDGER)
        stop = worker.host.stop

        def stopped():
            site.ledger.write_bytes(LEDGER)  # at the latest now
            stop()

        restore = worker.host.restore_recovery_snapshot

        def restored(job):
            site.ledger.write_bytes(b"")
            restore(job)

        worker.host.stop, worker.host.restore_recovery_snapshot = stopped, restored
        worker.host.start = lambda: pytest.fail("started")
        worker.jobs.save({**worker.jobs.load(), **known, "state": "restarting"})
        worker.run_pending()
        assert worker.jobs.load()["state"] == "rollback_failed"
        assert site.site.guard.exists()

    every_case(
        check, count=4, by=("recorded", "seen"), decided=("before the stop", "while it stops"),
    )


def test_a_ledger_emptied_before_a_replay_in_a_used_database_is_noticed(tmp_path, monkeypatch):
    site = Replay(tmp_path)
    site.build(_state(live="used", displaced=True, restored=True, wal=False))
    job = {**site.site.saved(), "ledger": reconciliation.describe(site.ledger.resolve())}
    site.site.worker().jobs.save(job)
    real = host_module.Host.reconcile_in_place

    def emptied(*arguments):
        site.ledger.write_bytes(b"")
        real(*arguments)

    monkeypatch.setattr(host_module.Host, "reconcile_in_place", emptied)
    with pytest.raises(ValueError, match="no longer begins"):
        site.recover()
    assert site.site.guard.exists()
    assert not site.record.exists()


def _state(**changes):
    return {
        "live": "own", "wal": True, "displaced": False, "prepared": None, "fresh": None,
        "record": None, "restored": False, "phase": "recovering", **changes,
    }


def test_what_has_to_be_checked_is_passed_on_whatever_its_name(tmp_path):
    site = Replay(tmp_path)
    site.build(_state())
    plan = site.recover(apply=False)
    assert f"replay the reconciliation ledger {site.ledger}" in plan
    assert not site.record.exists()
    for output in (site.recover(), site.recover(apply=False)):
        assert "members_to_check (1 entries)" in output and "trust_to_check (1 entries)" in output
        assert "rooms_to_check" not in output and str(site.record) in output
        assert "member_id" not in output, "it must not print content"
    assert set(json.loads(site.record.read_text())["to_check"]) == {"members_to_check", "trust_to_check"}


def test_a_failed_replay_changes_no_live_file(every_case):
    def check(folder, by, fails):
        site = Replay(folder)
        site.build(_state(fresh="replayed", record="fresh"))
        site.fails = fails
        live = {p: p.read_bytes() for p in folder.glob("live.db*")}
        if by == "command":
            with pytest.raises((HostFailure, ValueError), match="reconcil"):
                site.recover()
        else:
            worker = site.worker()
            worker.host.start = lambda: pytest.fail("started")
            worker.jobs.save({**worker.jobs.load(), "state": "restarting"})
            worker.run_pending()
            assert worker.jobs.load()["state"] == "rollback_failed"
        assert site.site.guard.exists()
        assert {p: p.read_bytes() for p in folder.glob("live.db*")} == live
        assert not list(site.site.directory.glob("restore*")), "it keeps the disk full"
        assert not site.record.exists(), "it names a file that is gone"
        site.fails = None
        site.recover()
        assert LEDGER in site.site.live.read_bytes()

    failures = ("refused", "no result", "left open")
    every_case(check, count=6, by=("command", "worker"), fails=failures)


def test_a_refusal_at_the_last_step_arms_the_guard_again(tmp_path):
    """The database is in place, and the record that belongs to it cannot be read."""
    site = Replay(tmp_path)
    site.build(_state(live="replayed", record="live", restored=True, displaced=True, wal=False,
                      phase="recovery_ready"))
    site.record.write_text("{")
    worker = site.worker()
    worker.host.start = lambda: pytest.fail("started")
    worker.jobs.save({**worker.jobs.load(), "state": "restarting"})
    worker.run_pending()
    assert worker.jobs.load()["state"] == "rollback_failed"
    assert site.site.guard.exists()


def test_an_unreplayed_snapshot_with_a_wal_counts_as_used(every_case):
    """An older worker started the previous release, whose writes are still in the WAL."""

    def check(folder, by):
        site = Replay(folder)
        site.build(_state(live="snapshot", restored=True, wal=True))
        wal = Path(f"{site.site.live}-wal")
        number = site.site.live.stat().st_ino
        if by == "command":
            site.recover()
            assert LEDGER in site.site.live.read_bytes()
        else:
            with pytest.raises(ValueError, match="used without the ledger"):
                site.worker().host.restore_recovery_snapshot(site.site.saved())
            assert site.site.live.read_bytes() == site.snapshot
        assert (site.site.live.stat().st_ino, wal.read_bytes()) == (number, b"live wal")

    every_case(check, count=2, by=("command", "worker"))


def test_a_ledger_that_grows_during_the_recovery_is_not_missed(every_case, monkeypatch):
    """Another program adds a decision; the last look comes before the guard is released."""

    def check(folder, by, when):
        site = Replay(folder)
        site.build(_state(wal=False))
        real = worker_module.Jobs.save
        grown = []

        def grow():
            if not grown:
                grown.append(True)
                site.ledger.write_bytes(GROWN)

        def save(jobs, job):
            real(jobs, job)
            if when == "after" and job["phase"] == "recovery_ready":
                grow()

        def recover():
            if by == "command":
                site.recover()
                return
            worker = site.worker()
            worker.host.start = lambda: None
            worker.host.verify = lambda _: None
            worker.jobs.save({**worker.jobs.load(), "state": "restarting"})
            worker.run_pending()
            if worker.jobs.load()["state"] != "rolled_back":
                raise ValueError("ledger changed")

        with monkeypatch.context() as patch:
            patch.setattr(worker_module.Jobs, "save", save)
            if when == "during":
                site.stop = lambda: grow() if Path(f"{site.fresh}-wal").exists() else None
            with pytest.raises(ValueError, match="ledger changed"):
                recover()
        assert grown and site.site.guard.exists()
        site.stop = lambda: None
        site.site.worker().jobs.save({**site.site.saved(), "state": "rollback_failed"})
        recover()
        assert site.site.live.read_bytes() == site.snapshot + GROWN

    every_case(check, count=4, by=("command", "worker"), when=("during", "after"))


def test_newer_writes_stay_when_another_ledger_is_named(tmp_path):
    """A replay in a used database does not make it a copy that can be replaced."""
    site = Replay(tmp_path)
    site.build(_state(live="used", displaced=True, restored=True, wal=False))
    site.recover(ledger=site.other)
    number = site.site.live.stat().st_ino
    assert site.site.live.read_bytes() == site.snapshot + NEWER + OTHER
    assert f"ledger {site.other.resolve()} was replayed" in site.recover(apply=False)
    output = site.recover(ledger=site.ledger)
    assert f"ledger {site.ledger.resolve()} was replayed" in output
    assert site.site.live.stat().st_ino == number
    assert site.site.live.read_bytes() == site.snapshot + NEWER + OTHER + LEDGER


def test_decisions_of_the_started_previous_release_are_its_own(tmp_path):
    """The worker was killed after the start; the release has decided something since."""
    site = Replay(tmp_path)
    site.build(_state(live="replayed, used", record="live", restored=True, displaced=True,
                      wal=False, phase="recovery_ready", ledger="grown"))
    before = site.site.live.read_bytes()
    worker = site.worker()
    worker.host.stop = lambda: pytest.fail("stopped a healthy release")
    worker.host.start = lambda: None
    worker.host.verify = lambda _: None
    worker.jobs.save({**worker.jobs.load(), "state": "restarting"})
    worker.run_pending()
    assert worker.jobs.load()["state"] == "rolled_back"
    assert site.site.live.read_bytes() == before


def test_a_record_counts_only_for_the_file_it_names(tmp_path):
    """Another file took the place of the reconciled one."""
    site = Replay(tmp_path)
    site.build(_state(live="replayed", record="live", restored=True, displaced=True, wal=False,
                      phase="recovery_ready"))
    host, job = site.worker().host, site.site.saved()
    assert host.is_reconciled(job, site.ledger)
    copy = tmp_path / "copy"
    shutil.copyfile(site.site.live, copy)
    os.replace(copy, site.site.live)
    assert not host.is_reconciled(job, site.ledger)
    site.build(_state(prepared="replayed", record="prepared", wal=False))
    assert host.is_prepared(job, site.ledger)
    shutil.copyfile(site.prepared, copy)
    os.replace(copy, site.prepared)
    assert not host.is_prepared(job, site.ledger)


def test_a_prepared_database_that_changed_is_made_again(every_case):
    def check(folder, by):
        site = Replay(folder)
        site.build(_state(prepared="replayed", record="prepared", wal=False))
        with site.prepared.open("ab") as file:
            file.write(b"damage")
        if by == "command":
            site.recover()
        else:
            site.worker().host.restore_recovery_snapshot(site.site.saved())
        assert site.site.live.read_bytes() == site.snapshot + LEDGER

    every_case(check, count=2, by=("command", "worker"))


def test_which_ledger_a_recovery_uses(every_case, monkeypatch):
    """Recorded before the stop, seen in the candidate, or unknown, and then never guessed."""

    def check(folder, case, phase):
        site = Replay(folder)
        site.build(_state(
            phase=phase, live="own" if phase == "recovering" else "snapshot", wal=False,
            displaced=phase != "recovering",
        ))
        monkeypatch.setattr(reconciliation, "PROCESSES", folder / "proc")
        configured = {"configured": str(site.ledger), "configured none": "none"}.get(case)
        site.site.config = replace(site.site.config, reconciliation_ledger=configured)
        worker = site.worker()
        started = []
        worker.host.start = lambda: started.append(True)
        worker.host.verify = lambda _: None
        job = {**worker.jobs.load(), "state": "restarting"}
        ledger = Path(os.path.realpath(site.ledger))
        site.ledger = ledger
        none = {"path": None, "found": False}
        known = {
            "recorded": {"path": str(ledger), "found": True}, "seen": None, "unknown": None,
            "configured": None, "configured none": None,
            "none": none, "seen none": None, "new in the candidate": none,
            "two": {"path": str(folder / "other"), "found": True},
            "gone": {"path": str(folder / "gone"), "found": True},
            "no decision": {"path": str(folder / "gone"), "found": False},
        }[case]
        job.pop("ledger")
        if known is not None:
            job["ledger"] = known
        argv = [site.site.candidate / ".venv/bin/teamup-server", "--db", site.site.live]
        if case in ("seen", "new in the candidate", "two"):
            _process(folder / "proc", 5, [*argv, "--reconciliation-ledger", ledger])
        elif case == "seen none":
            _process(folder / "proc", 5, argv)
        if case == "gone":
            site.ledger, site.fails = folder / "gone", "refused"
        worker.jobs.save(job)
        worker.run_pending()
        state = worker.jobs.load()["state"]
        if case in ("unknown", "two", "gone"):
            assert (state, started, site.site.guard.exists()) == ("rollback_failed", [], True)
            assert LEDGER not in site.site.live.read_bytes()
        else:
            assert (state, started, site.site.guard.exists()) == ("rolled_back", [True], False)
            replayed = case in ("recorded", "seen", "new in the candidate", "configured")
            assert (LEDGER in site.site.live.read_bytes()) == replayed

    names = (
        "recorded", "seen", "new in the candidate", "none", "seen none", "no decision",
        "unknown", "two", "gone", "configured", "configured none",
    )
    every_case(check, count=22, case=names, phase=("recovering", "recovery_ready"))


def test_a_database_that_was_not_restored_is_not_replayed(tmp_path, monkeypatch):
    """The candidate never went live, so the live database holds every decision."""
    site = Replay(tmp_path)
    site.build(_state(wal=False))
    worker = site.worker()
    worker.host.switch(site.site.previous.resolve())
    worker.host.start = lambda: None
    worker.host.verify = lambda _: None
    worker.host._run = lambda *_, **__: pytest.fail("ran a command")
    monkeypatch.setattr(reconciliation, "PROCESSES", tmp_path / "proc")
    worker.jobs.save({
        **worker.jobs.load(), "state": "restarting", "phase": "stopping", "restore_database": False,
    })
    worker.run_pending()
    assert worker.jobs.load()["state"] == "rolled_back"
    assert site.site.live.read_bytes() == b"candidate"


def test_the_command_asks_for_a_ledger_that_is_not_recorded(tmp_path, monkeypatch, capsys):
    """A job of an older worker, on the real command line."""
    site = Replay(tmp_path)
    monkeypatch.setattr(command_line.UpdateConfig, "read", lambda _: site.site.config)
    monkeypatch.setattr(command_line.os, "umask", lambda _: None)
    real = command_line.ManualRecovery

    def recovery(config):
        command = real(config)
        site.fake(command.host)
        return command

    monkeypatch.setattr(command_line, "ManualRecovery", recovery)

    def run(*options):
        monkeypatch.setattr(sys, "argv", ["", "restore-by-hand", "--config", "x", *options])
        status = command_line.main()
        return status, "".join(capsys.readouterr())

    def old_job(**changes):
        site.build(_state(**changes))
        jobs = site.site.worker().jobs
        job = jobs.load()
        del job["ledger"]
        jobs.save(job)
        return job

    job = old_job()
    status, output = run("--apply")
    assert (status, "Add --ledger with the path" in output) == (1, True)
    assert site.site.saved() == job and site.site.live.read_bytes() == b"candidate"
    status, output = run("--apply", "--ledger", str(tmp_path / "typo"))
    assert (status, "--ledger does not exist" in output) == (1, True)
    with pytest.raises(SystemExit):
        run("--apply", "--ledger", "relative")
    status, output = run("--apply", "--ledger", str(site.ledger))
    assert status == 0, output
    assert LEDGER in site.site.live.read_bytes()
    status, output = run("--apply", "--no-ledger")
    assert (status, "ran with the reconciliation ledger" in output) == (1, True)
    old_job()
    assert run("--apply", "--no-ledger")[0] == 0
    assert site.site.live.read_bytes() == site.snapshot
    # The previous release was used without the ledger's decisions; its writes stay.
    old_job(live="used", wal=False, displaced=True, restored=True)
    assert run("--apply", "--ledger", str(site.ledger))[0] == 0
    assert site.site.live.read_bytes() == site.snapshot + NEWER + LEDGER
