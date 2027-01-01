"""A real Client can die without a finally block. Only temporary native stand-ins run."""

import asyncio
import json
import os
import secrets
import signal
import sqlite3
import subprocess
import sys
import time
from contextlib import closing, contextmanager
from types import SimpleNamespace

import pytest
from teamup_client.ipc import call
from test_loop import (
    Developer,
    available_port,
    client_is_ready,
    private_data_dir,
    process,
    seed_accounts,
    tcp_is_ready,
    wait_for_start,
)
from test_managed_workers import harnesses

from tests._env import assert_isolated_drivers, minimal_env, short_socket_dir
from tests._source import CLIENT_PYTHONPATH

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX worker supervisor")

# The normal stand-in has already logged this prompt. Each process owns an
# independent lock. Cleanup asks survivors to exit, never signals a saved PID.
_HOLD = """
import fcntl, time
if (home / "hold").read_text() == str(len(path.read_text().splitlines()) - 1):
    keeper = os.getppid()
    inherited = []
    for fd in range(3, 256):
        try:
            os.fstat(fd)
        except OSError:
            continue
        inherited.append(fd)
    (home / "extra-fds").write_text(json.dumps(inherited))
    role = "cli" if os.fork() else "child"
    with (home / role).open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        lock.write(json.dumps([os.getpid(), os.getpgrp(), keeper]))
        lock.flush()
        (home / (role + ".ready")).touch()
        deadline = time.monotonic() + 60
        while home.exists() and not (home / "stop").exists() and time.monotonic() < deadline:
            if role == "cli" and (home / "exit").exists():
                break
            time.sleep(.01)
    os._exit(0)
"""


def alive(path):
    import fcntl

    if not path.exists():
        return False
    with path.open() as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
    return False


def wait_until(predicate, timeout=15):
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "timed out waiting for worker observation"
        time.sleep(0.01)


def turns(home):
    path = home / "turns"
    return len(path.read_text().splitlines()) - 1 if path.exists() else 0


@contextmanager
def client(lab, name, *, offline=False, checkpoint=False):
    log = lab.root / (name + ".log")
    source = CLIENT_PYTHONPATH
    if checkpoint:
        hook = lab.root / "hooks"
        hook.mkdir()
        (hook / "sitecustomize.py").write_text(_CHECKPOINT)
        source = str(hook) + os.pathsep + source
    with log.open("wb") as output:
        child = subprocess.Popen(
            [sys.executable, "-m", "teamup_client.main", "serve", "--config", lab.dev.config_path,
             "--worker-policy", lab.policy],
            env=minimal_env({"PYTHONPATH": source}, home=lab.dev.config_path.parent),
            start_new_session=True, stdout=output, stderr=output,
        )
        try:
            marker = '"waiting"' if offline else '"ready"'
            wait_for_start(lambda: client_is_ready(lab.dev.socket_path) and marker in log.read_text(), child)
            yield child
        finally:
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait(timeout=5)


@pytest.fixture
def lab():
    with short_socket_dir() as root:
        port = available_port()
        dev = Developer(root, "alice", port)
        db = private_data_dir(root) / "server.db"
        seed_accounts(db, dev)
        config = json.loads(dev.config_path.read_text())
        config["bindings"][0]["harness"] = "codex"
        config["installs"] = [{"harness_instance_id": "workers", "binding_key": secrets.token_urlsafe(32)}]
        assert_isolated_drivers(config)
        dev.config_path.write_text(json.dumps(config))
        kinds = harnesses(root)
        program = root / "harness"
        program.write_text(program.read_text().replace("def emit", _HOLD + "\ndef emit"))
        policy = root / "policy.json"
        workspace = root / "workspace"
        workspace.mkdir()

        def lead(method, **params):
            return asyncio.run(call(dev.socket_path, dev.binding_key, method, params))

        def room_call(method, **params):
            return lead(method, room_id=room, **params)

        def create(kind):
            return room_call("create_task", title=f"[spawn:{kind}] Review", description="test task marker",
                             client_task_id=secrets.token_hex(8))

        def authorize(allowed):
            subprocess.run(
                [sys.executable, "-m", "teamup_client.main", "workers", "authorize",
                 "--config", dev.config_path, "--install", "workers", "--lead", "desktop", "test-agent",
                 "--room", room, "--workspace", workspace, "--quota", str(len(allowed)),
                 "--homes", root, "--allow", *allowed, "--output", policy],
                env=minimal_env({"PYTHONPATH": CLIENT_PYTHONPATH, "PATH": str(root / "bin")},
                                home=dev.config_path.parent),
                stdout=subprocess.DEVNULL, timeout=30, check=True,
            )

        with process("teamup_server.main", "server/src", ["--db", db, "--port", port],
                     root / "server.log") as server:
            wait_for_start(lambda: tcp_is_ready(port), server)
            with dev.daemon():
                member = lead("register", name="Build Lead", description="Review worker handoffs.")
                room = lead("create_room", name="Workers", visibility="public", rules="Review only.")["room_id"]
                room_call("ack_board", version=room_call("get_board")["version"])
                authorize(["dsh"])
            homes = [root / kind for kind in kinds]
            try:
                yield SimpleNamespace(root=root, dev=dev, policy=policy, create=create, call=room_call,
                                      leader=member["member_id"], authorize=authorize, server=server, db=db, port=port)
            finally:
                for home in homes:
                    (home / "stop").touch()
                wait_until(lambda: not any(alive(h / role) for h in homes for role in ("cli", "child")), 3)


def held(home):
    wait_until(lambda: all((home / (role + ".ready")).exists() for role in ("cli", "child")))
    cli, group, keeper = json.loads((home / "cli").read_text())
    assert cli == group == json.loads((home / "child").read_text())[1]
    assert alive(home / "cli") and alive(home / "child")
    return keeper


def kill_client(proc, homes, *, group=False):
    assert proc.poll() is None and os.getpgid(proc.pid) == proc.pid != os.getpgrp()
    deadline = time.monotonic() + 2
    if group:
        os.killpg(proc.pid, signal.SIGKILL)
    else:
        proc.kill()
    assert proc.wait(timeout=2) == -signal.SIGKILL
    assert_groups_stopped(homes, deadline)


def assert_groups_stopped(homes, deadline):
    while True:
        survivors = [(h.name, role) for h in homes for role in ("cli", "child") if alive(h / role)]
        if not survivors:
            return
        assert time.monotonic() < deadline, f"still running after two seconds: {survivors}"
        time.sleep(0.01)


@pytest.mark.parametrize("mode", ["client", "group", "several", "child"])
def test_client_loss_stops_every_turn_without_restart(lab, mode):
    kinds = ["dsh", "codex"] if mode == "several" else ["dsh"]
    if mode == "several":
        with lab.dev.daemon():
            lab.policy.unlink()
            lab.authorize(kinds)
    homes = [lab.root / kind for kind in kinds]
    with client(lab, "receiver") as proc:
        for kind, home in zip(kinds, homes, strict=True):
            (home / "hold").write_text("2")
            lab.create(kind)
        for home in homes:
            held(home)
        if mode == "child":
            # Freeze the Client so its ordinary cleanup cannot win this race.
            os.kill(proc.pid, signal.SIGSTOP)
            (homes[0] / "exit").touch()
            wait_until(lambda: not alive(homes[0] / "cli"))
        kill_client(proc, homes, group=mode == "group")
        assert all(turns(home) == 2 for home in homes)


def messages(lab):
    return lab.call("read_messages", limit=100)["messages"]


def mention(lab, worker, key):
    return lab.call("send_message", client_message_id=key, text="follow-up marker",
                    mention_member_id=worker)


def assert_redacted(log, lab, home):
    lines = [line for line in log.read_text().splitlines() if "interrupt" in line.lower()]
    assert lines, "missing interruption diagnostic"
    for line in lines:
        assert str(lab.root) not in line and lab.dev.binding_key not in line
        assert str(json.loads((home / "cli").read_text())[0]) not in line


@pytest.mark.parametrize("phase", ["probe", "first", "followup", "answered"])
def test_restart_preserves_budget_and_does_not_replay(lab, phase):
    home = lab.root / "dsh"
    expected = {"probe": 1, "first": 2, "followup": 3, "answered": 2}[phase]
    (home / "hold").write_text("0" if phase == "answered" else str(expected))
    with client(lab, "before") as proc:
        task = lab.create("dsh")
        if phase in ("followup", "answered"):
            wait_until(lambda: any("FIRST" in m["text"] for m in messages(lab)))
            original, = messages(lab)
            if phase == "followup":
                mention(lab, original["sender_member_id"], "follow")
        if phase != "answered":
            held(home)
        if phase == "followup":
            with journal(lab) as db:
                event, = db.execute("SELECT event FROM replies WHERE task=? AND state='running'",
                                    (task["task_id"],)).fetchone()
        proc.kill()
        assert proc.wait(timeout=2) == -signal.SIGKILL
    with client(lab, "after"):
        lab.create("dsh")
        log = lab.root / "after.log"
        wait_until(lambda: '"duplicate_or_quota"' in log.read_text())
        # The new task and the interrupted turn are handled side by side, in any order.
        outcome = {"probe": '"interrupted_without_member"', "answered": ""}.get(phase, '"interrupted_told"')
        wait_until(lambda: outcome in log.read_text())
        assert turns(home) == expected
        row = lab.call("get_task", task_id=task["task_id"])
        assert row["status"] == "open"
        if phase == "probe":
            assert not messages(lab)
            assert_redacted(log, lab, home)
        elif phase == "answered":
            # A notice would go out before the next answer.
            mention(lab, original["sender_member_id"], "next")
            wait_until(lambda: any("SECOND" in m["text"] for m in messages(lab)))
            first, question, answer = messages(lab)
            assert first == original and question["sender_member_id"] == lab.leader
            assert "SECOND" in answer["text"] and turns(home) == expected + 1
        else:
            worker, = row["participant_member_ids"]
            results = [m for m in messages(lab) if m["sender_member_id"] == worker and "FIRST" not in m["text"]]
            assert len(results) == 1, "expected one interruption message"
            result, = results
            assert result["text"] == (
                f"TeamUp · the worker for task #{task['task_number']} was interrupted when its Client "
                "stopped. This answer will not come."
            )
            if phase == "first":
                assert result["mention_member_id"] == lab.leader
                assert result["client_message_id"] == f"worker-{task['task_id']}"
            else:
                assert result["client_message_id"] == f"wake-{event}"
                mention(lab, worker, "next")
                wait_until(lambda: any("SECOND" in m["text"] for m in messages(lab)))
                assert turns(home) == expected + 1
        assert not alive(home / "cli") and not alive(home / "child")


def test_keeper_loss_after_cli_start_fails_the_turn(lab):
    home = lab.root / "dsh"
    (home / "hold").write_text("2")
    with client(lab, "keeper") as proc:
        lab.create("dsh")
        keeper = held(home)
        verify_keeper(lab, proc, keeper)
        assert alive(home / "cli")
        deadline = time.monotonic() + 2
        os.kill(keeper, signal.SIGKILL)
        assert_groups_stopped([home], deadline)
        wait_until(lambda: '"blocked"' in (lab.root / "keeper.log").read_text())
        assert proc.poll() is None and turns(home) == 2 and not messages(lab)


def test_restart_retries_interruption_when_server_returns(lab):
    home = lab.root / "dsh"
    (home / "hold").write_text("2")
    with client(lab, "before") as proc:
        task = lab.create("dsh")
        held(home)
        proc.kill()
        proc.wait(timeout=2)
    lab.server.terminate()
    lab.server.wait(timeout=5)
    with client(lab, "offline", offline=True), process(
        "teamup_server.main", "server/src", ["--db", lab.db, "--port", lab.port], lab.root / "again.log",
    ) as server:
        wait_for_start(lambda: tcp_is_ready(lab.port), server)
        wait_until(lambda: '"ready"' in (lab.root / "offline.log").read_text())
        wait_until(lambda: messages(lab), 40)  # the supervisor retries after 30 seconds
        result, = messages(lab)
        assert result["client_message_id"] == f"worker-{task['task_id']}"
        assert "was interrupted" in result["text"]
        assert turns(home) == 2


def test_second_client_cannot_stop_a_supervised_worker(lab):
    home = lab.root / "dsh"
    (home / "hold").write_text("2")
    with client(lab, "owner") as proc:
        lab.create("dsh")
        held(home)
        other = subprocess.run(
            [sys.executable, "-m", "teamup_client.main", "serve", "--config", lab.dev.config_path,
             "--worker-policy", lab.policy],
            env=minimal_env({"PYTHONPATH": CLIENT_PYTHONPATH}, home=lab.dev.config_path.parent),
            capture_output=True, text=True, timeout=10, check=False,
        )
        assert other.returncode != 0 and "already in use" in other.stderr
        assert proc.poll() is None and alive(home / "cli") and alive(home / "child")
        assert turns(home) == 2


def test_older_journal_still_accepts_new_work(lab):
    # The two original tables, before any process identity was recorded.
    path = lab.dev.socket_path.with_name(lab.dev.socket_path.name + ".workers.sqlite3")
    path.touch(mode=0o600)
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""
            CREATE TABLE launches (
                task TEXT PRIMARY KEY, grant_id TEXT NOT NULL, number INTEGER,
                kind TEXT, session TEXT UNIQUE, member TEXT, epoch INTEGER, state TEXT
            );
            CREATE TABLE replies (task TEXT, event INTEGER, state TEXT, PRIMARY KEY(task, event));
            INSERT INTO launches(task, grant_id, number, kind, state)
            VALUES ('past', 'old-policy', 19, 'dsh', 'starting');
        """)
    home = lab.root / "dsh"
    (home / "hold").write_text("0")
    with client(lab, "upgrade"):
        task = lab.create("dsh")
        wait_until(lambda: messages(lab))
        result, = messages(lab)
        assert result["client_message_id"] == f"worker-{task['task_id']}"
        assert "FIRST" in result["text"] and turns(home) == 2


# An SQLite trigger in the disposable journal stops the real Client inside the
# write. No synchronization flags or test callbacks are needed in production.
_CHECKPOINT = """
import json, sqlite3, time
from pathlib import Path
root = Path(__file__).parent.parent
connect = sqlite3.connect
def pause(pid, group, started):
    (root / "identity").write_text(json.dumps([pid, group, str(started)]))
    (root / "writing").touch()
    deadline = time.monotonic() + 10
    while not (root / "continue").exists():
        if time.monotonic() > deadline:
            raise TimeoutError()
        time.sleep(.01)
def instrument(path, *args, **kwargs):
    db = connect(path, *args, **kwargs)
    if str(path).partition("?")[0].endswith(".workers.sqlite3"):  # A path, or a URI with its mode.
        db.create_function("pause_identity", 3, pause)
    return db
sqlite3.connect = instrument
"""


def journal(lab):
    return closing(sqlite3.connect(str(lab.dev.socket_path) + ".workers.sqlite3", autocommit=True))


def process_field(lab, pid, field):
    result = subprocess.run(
        ["/bin/ps", "-p", str(pid), "-o", field + "="],
        env=minimal_env(home=lab.root), capture_output=True, text=True, check=False,
    )
    assert result.returncode in (0, 1) and not result.stderr
    return result.stdout.strip()


def verify_keeper(lab, proc, keeper):
    assert keeper != proc.pid, "CLI still belongs directly to the Client"
    assert keeper > 1 and proc.poll() is None
    assert process_field(lab, keeper, "ppid") == str(proc.pid)
    assert "teamup_harnesses.keeper" in process_field(lab, keeper, "command")


def assert_gate_waits(lab, home, pid):
    """The CLI replaces the gate in the same process, so the command tells which of them runs."""
    assert "--gate" in process_field(lab, pid, "command"), "the CLI runs before the journal write"
    assert turns(home) == 0 and not (home / "started").exists(), "the CLI ran before the journal write"


@pytest.mark.parametrize("case", ["client", "keeper", "write_error", "go"])
def test_no_cli_before_identity_commit(lab, case):
    home = lab.root / "dsh"
    # The prompt comes late while the Client is busy, so the CLI marks its start before it reads.
    program = lab.root / "harness"
    source = program.read_text()
    assert source.count("prompt = sys.stdin.read()") == 1
    program.write_text(source.replace(
        "prompt = sys.stdin.read()", '(home / "started").touch()\nprompt = sys.stdin.read()'))
    (home / "hold").write_text("1")
    with client(lab, "gate", checkpoint=True) as proc:
        with journal(lab) as db:
            assert {"pid", "pgid", "started"} <= {row[1] for row in db.execute("PRAGMA table_info(launches)")}
            failure = "SELECT RAISE(ABORT, 'private-write-failure');" if case == "write_error" else ""
            db.executescript(f"""
                CREATE TRIGGER hold_gate BEFORE UPDATE OF pid ON launches WHEN NEW.pid IS NOT NULL
                BEGIN
                    SELECT pause_identity(NEW.pid, NEW.pgid, NEW.started);
                    {failure}
                END;
            """)
        task = lab.create("dsh")
        try:
            wait_until(lambda: (lab.root / "writing").exists())
            pid, group, started = json.loads((lab.root / "identity").read_text())
            assert pid == group == os.getpgid(pid) and started not in ("", "None")
            time.sleep(0.3)  # An early CLI gets time to show.
            assert_gate_waits(lab, home, pid)
            keeper = int(process_field(lab, pid, "ppid"))
            verify_keeper(lab, proc, keeper)
            initial = process_field(lab, pid, "lstart")
            assert initial
            deadline = time.monotonic() + 2
            if case == "client":
                proc.kill()
                proc.wait(timeout=2)
            elif case == "keeper":
                os.kill(keeper, signal.SIGKILL)
            (lab.root / "continue").touch()
            if case == "go":
                assert held(home) == keeper
                assert json.loads((home / "cli").read_text())[:2] == [pid, group]
                assert process_field(lab, pid, "lstart") == initial
                assert json.loads((home / "extra-fds").read_text()) == []
                with journal(lab) as db:
                    row = db.execute("SELECT pid, pgid, started FROM launches WHERE task=?",
                                     (task["task_id"],)).fetchone()
                    assert (row[0], row[1], str(row[2])) == (pid, group, started)
                return
            wait_until(lambda: process_field(lab, pid, "stat")[:1] in ("", "Z"),
                       deadline - time.monotonic())
            assert turns(home) == 0 and not (home / "started").exists(), "the CLI ran without a journal record"
            if case == "write_error":
                log = lab.root / "gate.log"
                wait_until(lambda: "blocked" in log.read_text() or "failed" in log.read_text())
                lines = [line for line in log.read_text().splitlines()
                         if "journal" in line.lower() or "record" in line.lower()]
                assert lines, "no diagnostic identifies the failed journal write"
                assert "private-write-failure" not in log.read_text() and str(lab.root) not in log.read_text()
                for line in lines:
                    assert str(pid) not in line and lab.dev.binding_key not in line
                assert proc.poll() is None
        finally:
            (lab.root / "continue").touch()
            with journal(lab) as db:
                db.execute("DROP TRIGGER IF EXISTS hold_gate")
    with client(lab, "again"):
        lab.create("dsh")
        wait_until(lambda: '"duplicate_or_quota"' in (lab.root / "again.log").read_text())
        assert turns(home) == 0


@pytest.mark.parametrize("case", ["starting", "old_policy", "reused_pid", "nonleader"])
def test_restart_stops_only_proven_groups(lab, case):
    home = lab.root / "dsh"
    (home / "hold").write_text("2")
    # A different live group with the right leader but the wrong birth time.
    other = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True,
        env=minimal_env(home=lab.root), stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        with client(lab, "old") as proc:
            task = lab.create("dsh")
            keeper = held(home)
            verify_keeper(lab, proc, keeper)
            with journal(lab) as db:
                pid, group, started, state = db.execute(
                    "SELECT pid, pgid, started, state FROM launches WHERE task=?", (task["task_id"],),
                ).fetchone()
                assert state != "active" and started is not None
                assert [pid, group] == json.loads((home / "cli").read_text())[:2]
                # Legacy readers use these projections and ignore the extra identity.
                assert not db.execute(
                    "SELECT task, number, kind, session, member, epoch FROM launches WHERE state='active'"
                ).fetchall()
            # Lose both supervisors before either can clean up. The old CLI
            # must still be there when the new Client opens the journal.
            os.kill(keeper, signal.SIGSTOP)
            try:
                proc.kill()
                proc.wait(timeout=2)
            finally:
                os.kill(keeper, signal.SIGKILL)
        assert alive(home / "cli") and alive(home / "child")
        with journal(lab) as db:
            if case == "old_policy":
                # An entry of unknown origin: another grant, and no installation once the
                # journal records one. It stays silent today and with a correct fix, and
                # its proven group is still stopped.
                columns = {row[1] for row in db.execute("PRAGMA table_info(launches)")}
                db.execute("UPDATE launches SET grant_id='old-policy' WHERE task=?", (task["task_id"],))
                if {"install_id", "room_id", "lead_id"} <= columns:
                    db.execute("UPDATE launches SET install_id=NULL, room_id=NULL, lead_id=NULL "
                               "WHERE task=?", (task["task_id"],))
            if case == "nonleader":
                from teamup_harnesses.keeper import start_time

                child, pgid, _ = json.loads((home / "child").read_text())
                birth = start_time(child)
                assert birth and child != pgid and os.getpgid(child) == pgid
                db.execute("UPDATE launches SET pid=?, pgid=?, started=? WHERE task=?",
                           (child, pgid, birth, task["task_id"]))
            if case == "reused_pid":
                assert other.poll() is None
                db.execute("UPDATE launches SET pid=?, pgid=? WHERE task=?",
                           (other.pid, other.pid, task["task_id"]))
        with client(lab, "recovery"):
            assert other.poll() is None, "stopped a different process with a reused number"
            assert turns(home) == 2
            if case in ("reused_pid", "nonleader"):
                assert alive(home / "cli") and alive(home / "child")
                log = (lab.root / "recovery.log").read_text()
                assert str(other.pid) not in log and str(lab.root) not in log
                assert any("worker_supervisor" in line and '"ready"' not in line for line in log.splitlines())
            else:
                assert not alive(home / "cli") and not alive(home / "child")
                if case == "old_policy":
                    assert not messages(lab)
    finally:
        if other.poll() is None:
            other.kill()
        other.wait(timeout=5)


def test_workspace_modules_are_ignored_and_cli_receives_native_context(lab):
    workspace = lab.root / "workspace"
    shadow = workspace / "teamup_harnesses"
    shadow.mkdir()
    marker = lab.root / "workspace-imported"
    for module in (shadow / "__init__.py", shadow / "keeper.py", workspace / "signal.py"):
        module.write_text(f"from pathlib import Path\nPath({str(marker)!r}).touch()\n")
    home = lab.root / "dsh"
    (home / "hold").write_text("0")
    program = lab.root / "harness"
    # Keep the original stdin, argument, session and JSON stdout checks. Only
    # the stand-in CLI may use the workspace as its working directory.
    program.write_text(program.read_text() + """
(home / "context").write_text(json.dumps({
    "cwd": Path.cwd().samefile(home.parent / "workspace"),
    "dsh": Path(os.environ["DSH_HOME"]) == home / ".dsh",
    "lang": os.environ["LANG"],
    "proxy": os.environ["NO_PROXY"] == os.environ["no_proxy"] == "127.0.0.1,localhost,::1",
    "path": os.environ["PATH"].split(os.pathsep),
    "isolated": not (os.environ.keys() & {"PYTHONHOME", "PYTHONPATH", "TEAMUP_SOCKET", "TEAMUP_BINDING_KEY"}),
}))
""")
    with client(lab, "isolation"):
        task = lab.create("dsh")
        wait_until(lambda: marker.exists() or messages(lab) or '"blocked"' in (lab.root / "isolation.log").read_text())
        assert not marker.exists(), "imported a module from the worker workspace"
        assert json.loads((home / "context").read_text()) == {
            "cwd": True, "dsh": True, "lang": "en_US.UTF-8", "proxy": True, "isolated": True,
            "path": [str(lab.root / "bin"), *os.defpath.split(os.pathsep), "/usr/local/bin", "/opt/homebrew/bin"],
        }
        message, = messages(lab)
        assert message["client_message_id"] == f"worker-{task['task_id']}"
        assert "FIRST" in message["text"] and turns(home) == 2


# The process limit applies only inside this temporary Python process. The
# stand-in records its own start, excluding output drain and shutdown time.
_NATIVE_PROBE = r"""
import asyncio, os, resource, sys, time
from pathlib import Path
from teamup_harnesses import workers

mode = sys.argv[1]
home = Path.cwd()
if mode == "high_limit":
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    limit = 1048576 if hard == resource.RLIM_INFINITY else min(hard, 1048576)
    if soft < limit:
        resource.setrlimit(resource.RLIMIT_NOFILE, (limit, hard))
    assert os.sysconf("SC_OPEN_MAX") >= limit

cli = '''
import os, signal, subprocess, sys, time
from pathlib import Path
Path("started").write_text(str(time.monotonic()))
mode = sys.stdin.read()
if mode == "pause":
    parent = os.getpid()
    if os.fork() == 0:
        # A signal to go on that comes before the stop has no effect.
        state = ["/bin/ps", "-o", "stat=", "-p", str(parent)]
        while os.getppid() == parent and b"T" not in subprocess.check_output(state):
            time.sleep(.01)
        time.sleep(.4)  # how long the pause lasts
        if os.getppid() == parent:
            os.kill(parent, signal.SIGCONT)
        os._exit(0)
    os.kill(parent, signal.SIGSTOP)
    os.wait()
    Path("continued").touch()
print('{"type":"session","sessionId":"original"}')
print('{"type":"final","text":"answer"}')
'''
workers._command = lambda *_: [sys.executable, "-c", cli]
begin = time.monotonic()
records = []

async def run():
    if mode == "missing_start":
        # Run the production keeper with only its OS start-time lookup unavailable.
        loop = asyncio.get_running_loop()
        spawn = loop.subprocess_exec
        async def launch(factory, program, *args, **kwargs):
            index = args.index("teamup_harnesses.keeper")
            assert args[index - 1] == "-m"
            script = ("from pathlib import Path; from teamup_harnesses import keeper; "
                      f"keeper.start_time = lambda pid: Path({str(home / 'lookup')!r}).touch(); "
                      "keeper.main()")
            return await spawn(factory, program, *args[:index-1], "-c", script, *args[index+1:], **kwargs)
        loop.subprocess_exec = launch
    return await workers.run_turn(
        "dsh", Path(sys.executable), home, home, mode, "original",
        record=lambda *identity: records.append(identity) is None,
    )

try:
    answer = asyncio.run(run())
except (ValueError, OSError):
    if mode != "missing_start":
        raise
    assert (home / "lookup").exists(), "the keeper never attempted the start-time lookup"
    assert not records and not (home / "started").exists()
    sys.exit(0)
assert mode != "missing_start", "started the CLI without a start time"
assert answer == ("original", "answer")
if mode == "pause":
    assert (home / "continued").exists()
else:
    elapsed = float((home / "started").read_text()) - begin
    assert 0 <= elapsed <= 2, elapsed
"""


@pytest.mark.skipif(os.name != "posix", reason="POSIX worker supervisor")
@pytest.mark.parametrize("mode", ["pause", "high_limit", "missing_start"])
def test_native_turn_start_and_pause(tmp_path, mode):
    subprocess.run(
        [sys.executable, "-c", _NATIVE_PROBE, mode], cwd=tmp_path, timeout=20, check=True,
        env=minimal_env({"PYTHONPATH": CLIENT_PYTHONPATH}, home=tmp_path),
    )


@pytest.mark.parametrize("stop", ["policy", "client"])
def test_interruption_notice_depends_on_what_stopped(lab, stop):
    home = lab.root / "dsh"
    (home / "hold").write_text("2")
    with client(lab, "before") as proc:
        task = lab.create("dsh")
        held(home)
        if stop == "policy":
            # Reuse the same grant at restart. A different policy would itself
            # suppress the message and mask a stale record.
            saved = lab.policy.rename(lab.root / "paused-policy")
            wait_until(lambda: '"revoked"' in (lab.root / "before.log").read_text())
            assert_groups_stopped([home], time.monotonic() + 2)
            assert proc.poll() is None
        else:
            proc.terminate()
            assert proc.wait(timeout=5) == 0
            assert_groups_stopped([home], time.monotonic() + 2)
    if stop == "policy":
        saved.rename(lab.policy)
    with client(lab, "after"):
        lab.create("dsh")
        wait_until(lambda: '"duplicate_or_quota"' in (lab.root / "after.log").read_text())
        if stop == "policy":
            assert not messages(lab), "policy cancellation reported as Client loss"
        else:
            wait_until(lambda: messages(lab))
            result, = messages(lab)
            assert result["client_message_id"] == f"worker-{task['task_id']}"
            assert result["mention_member_id"] == lab.leader
            assert "was interrupted when its Client stopped" in result["text"]
        assert turns(home) == 2


def test_keeper_that_never_reports_is_ended(tmp_path, monkeypatch):
    from teamup_harnesses import workers

    async def run():
        loop = asyncio.get_running_loop()
        spawn = loop.subprocess_exec
        keepers = []
        records = []

        async def silent_keeper(factory, program, *args, **kwargs):
            assert "teamup_harnesses.keeper" in args
            # Hold the real report descriptor open. The sleep is a final
            # backstop, longer than the supervisor's ten-second deadline.
            child, protocol = await spawn(factory, sys.executable, "-c", "import time; time.sleep(18)", **kwargs)
            keepers.append(child)
            return child, protocol

        monkeypatch.setattr(loop, "subprocess_exec", silent_keeper)
        started = time.monotonic()
        turn = asyncio.create_task(workers.run_turn(
            "dsh", tmp_path / "unused", tmp_path, tmp_path, "probe", "original",
            record=lambda *identity: records.append(identity) is None,
        ))
        try:
            done, _ = await asyncio.wait({turn}, timeout=13)
            assert done, "still waiting for the keeper after its ten-second report deadline"
            with pytest.raises((ValueError, TimeoutError)):
                await turn
            assert 9.5 <= time.monotonic() - started <= 13
            assert len(keepers) == 1 and not records
            async with asyncio.timeout(1):
                while keepers[0].get_returncode() is None:
                    await asyncio.sleep(.01)
        finally:
            for child in keepers:
                if child.get_returncode() is None:
                    child.kill()
            await asyncio.gather(turn, return_exceptions=True)

    asyncio.run(run())
