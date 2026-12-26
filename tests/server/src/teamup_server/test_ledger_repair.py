"""Show and remove an unterminated last line of the reconciliation ledger (#904).

Contract: docs/modules/server-backup.md, "Remove an unterminated last line".
"""

import hashlib
import re
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import httpx
import pytest
from teamup_core.reconciliation_ledger import (
    ReconciliationLedger,
    load_and_verify_ledger,
)
from teamup_server.collaboration import Collaboration
from teamup_server.private_paths import create_private_directory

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

    def __init__(self, folder):
        self.folder = folder
        self.database, self.ledger = folder / "server.db", folder / "ledger.jsonl"
        with closing(Collaboration(self.database, {})):
            pass
        with closing(sqlite3.connect(self.database)) as db:
            [(self.id,)] = db.execute("SELECT deployment_id FROM deployment_identity")
        self.writer = ReconciliationLedger(self.ledger, self.id)
        self.entries = [self.append(number) for number in (1, 2)]
        self.whole = self.ledger.read_bytes()

    def append(self, number):
        return self.writer.append("account_disabled", {"account": number}, NOW)

    def cut_short(self, size):
        """Leave the first ``size`` bytes of a third entry behind; return them."""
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

    def files(self):
        return {path.name: path.read_bytes() for path in self.folder.iterdir()}


@pytest.fixture
def stopped(tmp_path):
    return Deployment(tmp_path)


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
    assert "not a complete record" in result.stdout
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
    if sys.platform != "win32":
        assert saved.stat().st_mode & 0o777 == 0o600
    assert stopped.append(4).seq == 3

    again = repair(stopped.database, stopped.ledger, "--remove", sha(tail))
    assert again.returncode == 0, again.stderr
    assert "Nothing to do" in again.stdout
    assert len(load_and_verify_ledger(stopped.ledger, expected_deployment_id=stopped.id)) == 3


@pytest.mark.parametrize("remove", [False, True])
def test_a_whole_ledger_needs_nothing(stopped, remove):
    before = stopped.files()
    last = stopped.whole.splitlines(keepends=True)[-1]
    result = repair(stopped.database, stopped.ledger, *["--remove", sha(last)] * remove)
    assert result.returncode == 0, result.stderr
    assert "Nothing to do" in result.stdout
    assert stopped.files() == before


def test_a_record_that_lacks_only_its_newline_is_named(stopped):
    tail = stopped.cut_short(-1)
    result = repair(stopped.database, stopped.ledger)
    assert result.returncode == 0, result.stderr
    assert "complete, valid record: only its newline is missing" in result.stdout
    # If the database holds the decision, it was committed.
    stopped.note_applied(_digest_of(tail))
    before = stopped.files()
    result = repair(stopped.database, stopped.ledger, "--remove", sha(tail))
    assert result.returncode == 2
    assert "must not be removed" in result.stderr
    assert stopped.files() == before


def _digest_of(line):
    return re.search(rb'"digest":"([0-9a-f]{64})"', line)[1].decode()


@pytest.mark.parametrize(("damage", "says"), [
    ("another line shown", "Nothing was changed"),
    ("an earlier line", "digest mismatch"),
    ("a decision is missing", "lacks a decision"),
    ("another deployment", "deployment_id mismatch"),
    ("no ledger", "missing"),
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
    database, ledger, password = data / "server.db", ws.path("ledger.jsonl"), new_secret()
    with closing(Collaboration(database, {})) as core:
        sessions = {}
        for name in ("alice", "carol"):
            core.create_account(name, password)
            sessions[name] = core.login(name, password, purpose="enrollment")["access_token"]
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
