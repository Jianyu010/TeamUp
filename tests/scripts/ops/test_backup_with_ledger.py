"""A scheduled backup alone brings back the decisions of a real Server (#897).

Contract: docs/modules/server-backup.md, "Backing up the reconciliation ledger". The
receiver, the capture and the restore command run as they are; only SSH and sudo are
replaced by a direct call.
"""

import json
import os
import sqlite3
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest
from teamup_server.collaboration import Collaboration

from scripts.ops import pull_backup
from tests._env import minimal_env
from tests.scenarios._stack import Api, Server, Workspace, allow, new_secret, wait_for

OPS = Path(__file__).resolve().parents[3] / "scripts/ops"
TEAMUP_SERVER = Path(sys.executable).with_name("teamup-server")
# The capture as it is, except that it waits between the snapshot and all that follows.
PAUSED_CAPTURE = """
import sys, time
from pathlib import Path
sys.path.insert(0, sys.argv.pop(1))
pause = Path(sys.argv.pop(1))
import capture_backup
take = capture_backup.snapshot_database
def snapshot_database(*args, **options):
    take(*args, **options)
    (pause / "snapshot-taken").touch()
    while not (pause / "go").exists():
        time.sleep(0.01)
capture_backup.snapshot_database = snapshot_database
raise SystemExit(capture_backup.main())
"""


@pytest.fixture
def ws():
    workspace = Workspace()
    yield workspace
    workspace.close()


def private(path):
    path.mkdir(mode=0o700)
    return path


def ledger_options(ledger):
    return ("--reconciliation-ledger", str(ledger))


def pull_through(monkeypatch, root, database, pause, options):
    """Run the real receiver; its SSH call runs the capture on this host."""
    scratch = private(root.parent / "scratch")

    def start(_ssh, **streams):
        capture = [
            sys.executable, "-c", PAUSED_CAPTURE, str(OPS), str(pause),
            "--source", str(database), "--scratch", str(scratch), *options,
        ]
        return subprocess.Popen(capture, env=minimal_env(), **streams)

    monkeypatch.setattr(pull_backup, "subprocess", SimpleNamespace(
        Popen=start, PIPE=subprocess.PIPE, DEVNULL=subprocess.DEVNULL,
        TimeoutExpired=subprocess.TimeoutExpired,
    ))
    return pull_backup.main([
        "pull", "--root", str(root), "--ssh-config", "/unused", "--host", "unused",
        "--source", "primary",
    ])


def test_an_account_removed_after_the_snapshot_stays_out_when_only_the_backup_is_left(
    ws, monkeypatch, capfd
):
    live = private(ws.path("live"))
    database, ledger = live / "server.db", live / "reconciliation.jsonl"
    password = new_secret()
    with closing(Collaboration(database, {})) as core:
        sessions = {}
        for name in ("alice", "carol", "dave", "erin"):
            core.create_account(name, password)
            sessions[name] = core.login(name, password, purpose="enrollment")["access_token"]
    server = Server(ws, {}, db=database, server_args=ledger_options(ledger)).start()
    root, pause = private(ws.path("backups")), private(ws.path("pause"))
    done = threading.Event()
    churned = []

    with closing(Api(server.url)) as api:
        def human(api, path, username):
            answer = api.raw(
                "POST", f"/v1/account/rooms/{room}/{path}", sessions["alice"],
                json={"username": username},
            )
            assert answer.status_code == 200, answer.text

        lead, carol, dave = (
            api.enroll(sessions[name], name.title(), harness=f"h-{name}", session=f"s-{name}")
            for name in ("alice", "carol", "dave")
        )
        room = api.create_room(lead, "Secret plan", visible_to=["carol", "dave"])
        api.read_and_ack_board(lead, room)
        for member in (carol, dave):
            api.join(member, room)
            api.read_and_ack_board(member, room)

        with closing(sqlite3.connect(database)) as db:
            [(membership,)] = db.execute(
                "SELECT membership_id FROM room_members WHERE room_id = ? AND member_id = ?",
                (room, dave.member_id),
            )

        def churn():
            with closing(Api(server.url)) as mine:
                while not done.is_set():
                    human(mine, "visible-to", "erin")
                    human(mine, "visible-to/revoke", "erin")
                    churned.append(1)

        def decide_after_the_snapshot():
            try:
                wait_for((pause / "snapshot-taken").exists, server.proc, 30, "snapshot")
                api.call(
                    "POST", f"/v1/rooms/{room}/members/{dave.member_id}/remove", lead.token,
                    json={"membership_id": membership},
                )
            finally:
                (pause / "go").touch()

        options = ["--ledger", str(ledger), "--teamup-server", str(TEAMUP_SERVER)]
        if "--ledger" not in (OPS / "capture_backup.py").read_text():
            options = []  # A capture from before #897: show what its backup is worth.
        with ThreadPoolExecutor() as pool:
            writers = [pool.submit(work) for work in (churn, decide_after_the_snapshot)]
            try:
                result = pull_through(monkeypatch, root, database, pause, options)
            finally:
                done.set()
            for writer in writers:
                writer.result()
    assert result == 0, capfd.readouterr().err
    assert churned
    server.stop()

    # Without the setting and the Server, its release still tells that a ledger is missing.
    scratch = private(ws.path("alone"))
    alone = subprocess.run(
        [sys.executable, str(OPS / "capture_backup.py"), "--source", str(database),
         "--scratch", str(scratch), *options[2:]],
        env=minimal_env(), capture_output=True, timeout=allow(60), check=False,
    )
    if options:
        assert alone.stderr.endswith(b"\nTEAMUP_BACKUP_LEDGER needed\n"), alone.stderr

    # A ledger that the release itself calls damaged; its words are what the capture reads.
    if options:
        damaged = ws.path("damaged.jsonl")
        damaged.write_bytes(ledger.read_bytes().replace(b'"recorded_at":"2', b'"recorded_at":"1', 1))
        assert damaged.read_bytes() != ledger.read_bytes()
        alone = subprocess.run(
            [sys.executable, str(OPS / "capture_backup.py"), "--source", str(database),
             "--scratch", str(scratch), "--ledger", str(damaged), *options[2:]],
            env=minimal_env(), capture_output=True, timeout=allow(60), check=False,
        )
        assert b"\nTEAMUP_BACKUP_LEDGER refused " in alone.stderr, alone.stderr

    # The disk is lost: only the receiver's files are left.
    for path in live.iterdir():
        path.unlink()
    [generation] = root.iterdir()
    record = json.loads((generation / "manifest.json").read_text())["sources"]["primary"]
    restored = private(ws.path("restored"))
    database, ledger = restored / "server.db", restored / "reconciliation.jsonl"
    command = [
        sys.executable, str(OPS / "restore_backup.py"),
        "--snapshot", str(generation / record["file"]), "--sha256", record["sha256"],
        "--destination", str(database),
    ]
    if "ledger" in record:
        command += [
            "--ledger", str(generation / record["ledger"]["file"]),
            "--ledger-sha256", record["ledger"]["sha256"],
            "--ledger-destination", str(ledger),
        ]
    run(command)
    arguments = ()  # With no ledger the Server refuses the option for this database.
    if ledger.exists():
        run([str(TEAMUP_SERVER), "reconcile-restore", "--db", str(database), "--ledger", str(ledger)])
        arguments = ledger_options(ledger)
    server = Server(ws, {}, db=database, server_args=arguments).start()

    with closing(Api(server.url)) as api:
        path = f"/v1/rooms/{room}/messages"
        assert api.raw("GET", path, carol.token).status_code == 200
        assert api.raw("GET", path, dave.token).status_code == 404, "the removed account is in again"
    server.stop()


def run(command):
    done = subprocess.run(
        command, env=minimal_env(), capture_output=True, text=True, timeout=allow(60), check=False
    )
    assert done.returncode == 0, done.stderr
    assert not [name for name in os.listdir(Path(command[-1]).parent) if name.startswith(".teamup")]
