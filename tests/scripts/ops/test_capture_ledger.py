"""The capture's copy of the reconciliation ledger (#897).

Contract: docs/modules/server-backup.md, "Backing up the reconciliation ledger".
"""

import fcntl
import hashlib
import os
import sqlite3
import subprocess
import sys
import threading
from contextlib import closing
from pathlib import Path
from time import monotonic

import pytest

from tests._env import PROCESS_START_TIMEOUT, minimal_env

OPS = Path(__file__).resolve().parents[3] / "scripts/ops"
ENTRIES = b'{"seq":1}\n{"seq":2}\n'


@pytest.fixture
def capture_backup(monkeypatch):
    monkeypatch.syspath_prepend(str(OPS))  # Its standalone import of snapshot_sqlite.
    import capture_backup

    return capture_backup


@pytest.fixture
def database(tmp_path):
    path = tmp_path / "server.db"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE sample(value)")
    return path


@pytest.fixture
def release(tmp_path):
    """Stands in for the installed command: it says what it got, and accepts or refuses."""
    def make(status=0, wait=0):
        path, script = tmp_path / "teamup-server", tmp_path / "release.py"
        # A shebang cannot name an interpreter whose path has a space in it.
        path.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n')
        script.write_text(
            "import os, sys, time\nfrom pathlib import Path\n"
            f"time.sleep({wait})\n"
            f"Path({str(tmp_path / 'called')!r}).write_text(' '.join(sys.argv[1:]))\n"
            f"assert Path(sys.argv[-1]).stat().st_mode & 0o777 == 0o600\n"
            f"print('private detail', file=sys.stderr)\nos.kill(os.getpid(), -{status}) if {status} < 0 else sys.exit({status})\n"
        )
        path.chmod(0o700)
        return path

    return make


def capture(database, *options, scratch=None):
    scratch = scratch or database.parent / "scratch"
    scratch.mkdir(exist_ok=True)
    result = subprocess.run(
        [sys.executable, str(OPS / "capture_backup.py"), "--source", str(database),
         "--scratch", str(scratch), *map(str, options)],
        capture_output=True, check=False, env=minimal_env(), timeout=PROCESS_START_TIMEOUT,
    )
    assert result.returncode == 0, result.stderr
    assert list(scratch.iterdir()) == []
    first, *ledger = result.stderr.decode().splitlines()
    words = ledger[0].split() if ledger else []
    size = int(words[3]) if len(words) == 4 else 0
    end = len(result.stdout) - size
    snapshot, copy = result.stdout[:end], result.stdout[end:]
    assert first == f"TEAMUP_BACKUP_SHA256 {hashlib.sha256(snapshot).hexdigest()}"
    assert snapshot.startswith(b"SQLite format 3\0")
    if len(words) == 4:
        assert words[2] == hashlib.sha256(copy).hexdigest()
    return words[1] if words else None, copy


def test_the_pair_is_tested_by_the_installed_release_and_sent(database, tmp_path, release):
    ledger = tmp_path / "ledger.jsonl"
    ledger.write_bytes(ENTRIES)
    before = database.read_bytes()

    sent = capture(database, "--ledger", ledger, "--teamup-server", release())

    assert sent == ("ok", ENTRIES)
    called = (tmp_path / "called").read_text()
    assert called.startswith("reconcile-restore --db ")
    assert str(database) not in called and str(ledger) not in called
    assert (database.read_bytes(), ledger.read_bytes()) == (before, ENTRIES)


def test_an_empty_ledger_is_a_ledger(database, tmp_path, release):
    ledger = tmp_path / "ledger.jsonl"
    ledger.touch()
    sent = capture(database, "--ledger", ledger, "--teamup-server", release())
    assert sent == ("ok", b"")


def test_a_pair_that_the_release_refuses_is_sent_with_that_verdict(database, tmp_path, release):
    ledger = tmp_path / "ledger.jsonl"
    ledger.write_bytes(ENTRIES)
    sent = capture(database, "--ledger", ledger, "--teamup-server", release(status=2))
    assert sent == ("refused", ENTRIES)


# What the restore test can come to, and what the receiver is told with and without a ledger.
VERDICTS = {
    "accepted": ("ok", "unknown"),
    "refused": ("refused", "needed"),
    "crashed": ("untested", "untested"),
    "killed": ("untested", "untested"),
    "cannot run": ("untested", "untested"),
    "relative": ("untested", "untested"),
    "too slow": ("untested", "untested"),
    "no command": ("untested", "unknown"),
}


@pytest.mark.parametrize("known", [True, False], ids=["ledger", "no-answer"])
@pytest.mark.parametrize("verdict", VERDICTS)
def test_every_verdict_reaches_the_receiver(database, tmp_path, release, verdict, known):
    options = {
        "accepted": lambda: ["--teamup-server", release()],
        "refused": lambda: ["--teamup-server", release(status=2)],
        "crashed": lambda: ["--teamup-server", release(status=1)],
        "killed": lambda: ["--teamup-server", release(status=-9)],
        "cannot run": lambda: ["--teamup-server", tmp_path / "absent"],
        "relative": lambda: ["--teamup-server", "teamup-server"],
        "too slow": lambda: ["--teamup-server", release(wait=60), "--timeout-seconds", 2],
        "no command": list,
    }[verdict]()
    if known:
        ledger = tmp_path / "ledger.jsonl"
        ledger.write_bytes(ENTRIES)
        options += ["--ledger", ledger]
    expected = VERDICTS[verdict][0 if known else 1]
    assert capture(database, *options) == (expected, ENTRIES if known else b"")


@pytest.mark.parametrize("known", [True, False], ids=["ledger", "no-answer"])
def test_a_full_scratch_disk_still_sends_the_database(
    small_disk, database, tmp_path, release, known
):
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("INSERT INTO sample VALUES (zeroblob(1500000))")
    options = ["--teamup-server", release()]
    if known:
        ledger = tmp_path / "ledger.jsonl"
        ledger.write_bytes(b"l" * 999 + b"\n" + b"l" * 1_500_000)
        options += ["--ledger", ledger]
    disk = os.statvfs(small_disk)
    free = disk.f_bavail * disk.f_frsize
    with (small_disk / "ballast").open("wb") as file:
        file.write(b"b" * (free - database.stat().st_size - 300_000))
        os.fsync(file.fileno())
    state, copy = capture(database, *options, scratch=small_disk / "scratch")
    assert (state, copy) == ("not_copied" if known else "unknown", b"")


@pytest.mark.parametrize("tail", [b'{"seq":3', b"x" * (1024 * 1024 + 5)], ids=["short", "long"])
def test_only_whole_lines_of_a_damaged_ledger_are_sent(database, tmp_path, release, tail):
    ledger = tmp_path / "ledger.jsonl"
    ledger.write_bytes(ENTRIES + tail)
    sent = capture(database, "--ledger", ledger, "--teamup-server", release())
    assert sent == ("incomplete", ENTRIES)


def test_the_database_is_sent_when_the_ledger_cannot_be_read(database, tmp_path):
    ledger = tmp_path / "ledger.jsonl"
    assert capture(database, "--ledger", ledger) == ("missing", b"")
    os.mkfifo(ledger)
    assert capture(database, "--ledger", ledger) == ("unreadable", b"")
    ledger.unlink()
    ledger.mkdir()
    assert capture(database, "--ledger", ledger) == ("unreadable", b"")


def test_a_database_that_nobody_knows_about_is_never_said_to_have_no_ledger(database, release):
    assert capture(database) == ("unknown", b"")
    assert capture(database, "--teamup-server", release()) == ("unknown", b"")
    assert capture(database, "--teamup-server", release(status=2)) == ("needed", b"")


def test_a_server_seen_without_a_ledger_sends_what_was_always_sent(
    capture_backup, database, host, monkeypatch, capfdbinary
):
    host(1, "/r/teamup-server", "--db", database)
    scratch = database.parent / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(
        sys, "argv", ["capture", "--source", str(database), "--scratch", str(scratch)]
    )
    assert capture_backup.main() == 0
    sent, receipt = capfdbinary.readouterr()
    assert receipt.decode() == f"TEAMUP_BACKUP_SHA256 {hashlib.sha256(sent).hexdigest()}\n"


def test_the_setting_none_is_an_answer(database):
    assert capture(database, "--ledger", "none") == ("none", b"")


def test_the_copy_waits_for_a_writer_and_takes_its_whole_entry(capture_backup, tmp_path):
    ledger, copy = tmp_path / "ledger.jsonl", tmp_path / "copy.jsonl"
    with ledger.open("wb", buffering=0) as writer:
        fcntl.flock(writer, fcntl.LOCK_EX)
        writer.write(ENTRIES[:15])
        results = []
        reader = threading.Thread(target=lambda: results.append(
            capture_backup.copy_ledger(ledger, copy, monotonic() + 30)
        ))
        reader.start()
        reader.join(0.3)
        assert reader.is_alive() and not copy.exists()
        writer.write(ENTRIES[15:])
    reader.join(30)
    assert results == [None]
    assert copy.read_bytes() == ENTRIES


def test_a_ledger_that_stays_locked_or_finds_no_room_is_reported(
    capture_backup, tmp_path, monkeypatch
):
    ledger, copy = tmp_path / "ledger.jsonl", tmp_path / "copy.jsonl"
    ledger.write_bytes(ENTRIES)
    with ledger.open("rb") as writer:
        fcntl.flock(writer, fcntl.LOCK_EX)
        assert capture_backup.copy_ledger(ledger, copy, monotonic() + 0.1) == "unreadable"
    monkeypatch.setattr(
        Path, "touch", lambda *args, **kwargs: (_ for _ in ()).throw(OSError("no space"))
    )
    assert capture_backup.copy_ledger(ledger, copy, monotonic() + 30) == "not_copied"
    assert not copy.exists()


@pytest.fixture
def host(capture_backup, tmp_path, monkeypatch):
    """A made-up /proc, since a real one exists on Linux only."""
    processes = tmp_path / "proc"
    processes.mkdir()
    monkeypatch.setattr(capture_backup, "PROCESSES", processes)

    def start(number, *argv, cwd=tmp_path, path=None, exe=None):
        process = processes / str(number)
        process.mkdir()
        (process / "cmdline").write_bytes(b"".join(os.fsencode(str(a)) + b"\0" for a in argv))
        (process / "cwd").symlink_to(cwd)
        if path is not None:
            (process / "environ").write_bytes(b"A=1\0PATH=" + os.fsencode(path) + b"\0")
        if exe is not None:
            (process / "exe").symlink_to(exe)

    return start


def test_the_ledger_is_learned_from_the_running_server(capture_backup, database, tmp_path, host):
    other = tmp_path / "other.db"
    other.touch()
    link = tmp_path / "link.db"
    link.symlink_to(database)
    host(1, "/r/python3.12", "-X", "dev", "-I", "/r/teamup-server", "--db", "server.db",
         "--reconciliation-ledger=old", "--reconciliation-ledger", "ledger.jsonl")
    host(2, "/r/teamup-server", "--db", link)
    host(10, "/r/python", "-Im", "teamup_server.main", "--db", database)
    host(3, "/r/python", "-m", "teamup_server.main", f"--db={database}")
    # None of these serves the database.
    host(4, "/r/teamup-server", "--db", other, "--reconciliation-ledger", "wrong")
    host(5, "/r/teamup-server", "accounts", "--db", database)
    host(6, "sudo", "/r/teamup-server", "--db", database, "--reconciliation-ledger", "wrong")
    host(7, "/r/python", "-m", "other", "/r/teamup-server", "--db", database)
    host(8, "/r/teamup-server", "--db", tmp_path / "gone.db")
    host(9)
    host(11, "/r/python", "-c", "from teamup_server.main import main", "--db", database)

    found = sorted(capture_backup.running_servers(database), key=lambda item: item[1])
    assert found == [
        (None, ["/r/python", "-Im", "teamup_server.main"]),
        (None, ["/r/python", "-m", "teamup_server.main"]),
        (tmp_path / "ledger.jsonl", ["/r/python3.12", "-X", "dev", "-I", "/r/teamup-server"]),
        (None, ["/r/teamup-server"]),
    ]


def test_a_process_of_another_user_is_neither_believed_nor_run(
    capture_backup, database, host, monkeypatch
):
    host(1, "/evil/teamup-server", "--db", database, "--reconciliation-ledger", "/etc/shadow")
    assert len(capture_backup.running_servers(database)) == 1
    user = os.geteuid()
    monkeypatch.setattr(capture_backup.os, "geteuid", lambda: user + 1)
    assert capture_backup.running_servers(database) == []


def test_the_setting_and_the_running_servers_must_agree(capture_backup, tmp_path):
    choose = capture_backup.choose_ledger
    one, two = tmp_path / "one", tmp_path / "two"
    link = tmp_path / "link"
    link.symlink_to(one)
    assert choose(None, []) == (None, "unknown")
    assert choose("none", []) == (None, None)
    assert choose(None, [None]) == (None, None)
    assert choose(None, [one, link]) == (one, None)
    assert choose("none", [None]) == (None, None)
    assert choose(str(one), []) == (one, None)
    assert choose(str(link), [one]) == (one, None)
    # The copy is the one in use, if that is certain; the difference is reported.
    assert choose(str(one), [two]) == (two, "differs")
    assert choose("none", [two]) == (two, "differs")
    assert choose(str(one), [None]) == (one, "differs")
    assert choose(None, [one, None]) == (one, "differs")
    assert choose(None, [one, two]) == (None, "differs")


@pytest.fixture
def venv(tmp_path):
    """Two environments of one interpreter, as venvs are: links to the same program."""
    base = tmp_path / "base"
    base.write_text("#!/bin/sh\n")
    base.chmod(0o755)
    for name in ("venv", "other"):
        (tmp_path / name / "bin").mkdir(parents=True, mode=0o755)
        (tmp_path / name / "bin/python3").symlink_to(base)
        (tmp_path / name / "bin/teamup-server").write_text("")
    return tmp_path / "venv/bin", base


MODULE = ("-m", "teamup_server.main")


def commands(capture_backup, database):
    return [command for _, command in capture_backup.running_servers(database)]


def test_a_command_found_through_its_own_path_is_resolved(
    capture_backup, database, host, venv, tmp_path, monkeypatch
):
    bin_, base = venv
    monkeypatch.setenv("PATH", str(tmp_path / "other/bin"))  # Ours is never asked.
    host(1, "python3", *MODULE, "--db", database, path=f"/absent:{bin_}:/usr/bin", exe=base)
    assert commands(capture_backup, database) == [[str(bin_ / "python3"), *MODULE]]


def test_a_relative_command_is_resolved_from_the_directory_of_the_process(
    capture_backup, database, host, venv, tmp_path
):
    bin_, base = venv
    host(1, "venv/bin/python3", "venv/bin/teamup-server", "--db", database, exe=base)
    assert commands(capture_backup, database) == [
        [str(bin_ / "python3"), str(bin_ / "teamup-server")]
    ]


@pytest.mark.parametrize("doubt", [
    "no PATH", "not in PATH", "another program", "program gone", "shared folder",
    "shared script", "script gone",
])
def test_a_command_that_is_not_certain_is_not_run_but_its_ledger_is_known(
    capture_backup, database, host, venv, tmp_path, doubt
):
    bin_, base = venv
    options = {"path": str(bin_), "exe": base}
    command = ["python3", *MODULE]
    if doubt == "no PATH":
        del options["path"]
    elif doubt == "not in PATH":
        options["path"] = "/absent"
    elif doubt == "another program":
        options["exe"] = "/bin/sh"
    elif doubt == "program gone":
        options["exe"] = tmp_path / "gone"
    elif doubt == "shared folder":
        bin_.chmod(0o777)
    elif doubt == "shared script":
        command = [str(bin_ / "python3"), "venv/bin/teamup-server"]
        bin_.chmod(0o777)
    else:
        command = [str(bin_ / "python3"), "gone/teamup-server"]
    ledger = tmp_path / "ledger.jsonl"
    host(1, *command, "--db", database, "--reconciliation-ledger", ledger, **options)
    assert capture_backup.running_servers(database) == [(ledger, None)]
