"""The wake permission of a worker whose first turn has not started (#1128, F3).

managed-workers.md: the member and its epoch are saved before the wake permission is set, and a
worker whose first turn has not started gets the permission again on every resume, even when the
epoch is already saved. A worker whose first turn has started keeps a permission that the owner
changed.

The three stops end the Client's own process at a chosen step of a worker's start: right after
the Server answered the registration, right after the journal saved the member and its epoch, and
right after the owner's set_wake returned. Where the permission is set before the save, the second
stop ends the Client after both steps and the third between them. Where the save comes first, the
second ends it between the save and the permission. The case of the set_wake that fails once
stages a saved member without the permission while the Client keeps running.
"""

import asyncio
import json
import os
import signal
import sqlite3
import subprocess
import sys
import time
from contextlib import closing, contextmanager
from types import SimpleNamespace

import httpx
import pytest
from teamup_client._config import owner_key
from teamup_client.ipc import call
from test_loop import client_is_ready, wait_for_start
from test_member_origin_approval import _Relay, posix_workers, worker_desk  # noqa: F401 - the fixture
from test_worker_client_loss import (
    client,
    held,
    kill_client,
    messages,
    turns,
    wait_until,
)
from test_worker_client_loss import lab as _lab_fixture

from tests._env import minimal_env
from tests._source import CLIENT_PYTHONPATH

lab = _lab_fixture

ENROLL = ("POST", "/v1/account/members")
HOOK = {"lab": None, "enrolled": None, "failed_once": None}
_forward = _Relay._forward

_STOPS = '''
import importlib.abc
import importlib.util
import os
import signal
import sys
from contextlib import asynccontextmanager
from pathlib import Path

STOP = (Path(__file__).parent / "stop").read_text().strip()


class Journal:
    """The supervisor's journal; it ends the process right after the member was saved."""

    def __init__(self, db):
        self._db = db

    def __getattr__(self, name):
        return getattr(self._db, name)

    def execute(self, sql, *args):
        cursor = self._db.execute(sql, *args)
        if STOP == "after saving" and sql.startswith("UPDATE launches SET member="):
            os.kill(os.getpid(), signal.SIGKILL)
        return cursor


def patch(module):
    supervisor = module.Supervisor
    child, owner, running = supervisor._child, supervisor._owner, supervisor.running

    @asynccontextmanager
    async def _running(self, wake_allowed):
        async with running(self, wake_allowed):
            self.db = Journal(self.db)
            yield

    async def _child(self, worker, method, **params):
        result = await child(self, worker, method, **params)
        if STOP == "after register" and method == "register":
            os.kill(os.getpid(), signal.SIGKILL)
        return result

    async def _owner(self, method, **params):
        result = await owner(self, method, **params)
        if STOP == "after set_wake" and method == "set_wake":
            os.kill(os.getpid(), signal.SIGKILL)
        return result

    supervisor.running, supervisor._child, supervisor._owner = _running, _child, _owner


class Finder(importlib.abc.MetaPathFinder):
    """Patch the supervisor right after its module was imported."""

    def find_spec(self, fullname, path=None, target=None):
        if fullname != "teamup_client._workers":
            return None
        sys.meta_path.remove(self)
        spec = importlib.util.find_spec(fullname)
        loader = spec.loader

        class Loader(importlib.abc.Loader):
            def create_module(self, spec):
                return loader.create_module(spec)

            def exec_module(self, module):
                loader.exec_module(module)
                patch(module)

        spec.loader = Loader()
        return spec


sys.meta_path.insert(0, Finder())
'''


@contextmanager
def client_that_ends_at(lab, name, stop):
    """A Client whose process ends by itself at a chosen step of the worker's start."""
    hook = lab.root / "stops"
    hook.mkdir()
    (hook / "sitecustomize.py").write_text(_STOPS)
    (hook / "stop").write_text(stop)
    log = lab.root / (name + ".log")
    source = str(hook) + os.pathsep + CLIENT_PYTHONPATH
    with log.open("wb") as output:
        child = subprocess.Popen(
            [sys.executable, "-m", "teamup_client.main", "serve", "--config", lab.dev.config_path,
             "--worker-policy", lab.policy],
            env=minimal_env({"PYTHONPATH": source}, home=lab.dev.config_path.parent),
            start_new_session=True, stdout=output, stderr=output,
        )
        try:
            wait_for_start(lambda: client_is_ready(lab.dev.socket_path) and '"ready"' in log.read_text(), child)
            yield child
        finally:
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait(timeout=5)


def _rows(path, statement, parameters=()):
    with closing(sqlite3.connect(str(path))) as db:
        return db.execute(statement, parameters).fetchall()


def journal_path(lab):
    return str(lab.dev.socket_path) + ".workers.sqlite3"


def notices_path(lab):
    return str(lab.dev.socket_path) + ".notices.sqlite3"


def launch(lab):
    """(session, member, epoch, room, state) of the one launch, as the Client's journal has it."""
    found = _rows(journal_path(lab), "SELECT session, member, epoch, room_id, state FROM launches")
    assert len(found) == 1, found
    return found[0]


def members_of(lab, session):
    """The members the Server has bound to the worker's session."""
    token = json.loads(lab.dev.config_path.read_text())["account_token"]
    answer = httpx.get(f"http://127.0.0.1:{lab.port}/v1/account/members", headers={"Authorization": f"Bearer {token}"},
                       trust_env=False, timeout=30)
    assert answer.status_code == 200, answer.text
    return [member for member in answer.json()["members"]
            if member.get("bound_harness") == "workers" and member.get("bound_session_key") == session]


def permitted(lab):
    """Whether the Client's own store holds the worker's permission: the lead is its sender."""
    try:
        return bool(_rows(notices_path(lab), "SELECT 1 FROM member_wake_permissions WHERE instr(senders, ?) > 0",
                          (lab.leader,)))
    except sqlite3.Error:
        return False


def permission(lab):
    """The rooms and the senders the Client's own store gives the worker's member."""
    found = _rows(notices_path(lab), "SELECT rooms, senders FROM member_wake_permissions")
    assert len(found) == 1, found
    return json.loads(found[0][0]), json.loads(found[0][1])


def owner_call(lab, method, **params):
    """The owner's own call on the running Client."""
    config = json.loads(lab.dev.config_path.read_text())
    return asyncio.run(call(lab.dev.socket_path, owner_key(SimpleNamespace(**config)), method, params))


def refuse_the_permission(lab):
    """Make every write of the worker's wake permission fail, until allow_the_permission."""
    with closing(sqlite3.connect(notices_path(lab))) as db:
        db.executescript(f"""
            CREATE TABLE IF NOT EXISTS fail_once (seen INTEGER);
            CREATE TRIGGER IF NOT EXISTS fail_first_permission BEFORE INSERT ON member_wake_permissions
            WHEN EXISTS (SELECT 1 FROM fail_once) AND instr(NEW.senders, '{lab.leader}') > 0
            BEGIN
                SELECT RAISE(ABORT, 'the wake permission fails once');
            END;
            INSERT INTO fail_once VALUES (1);
        """)


def allow_the_permission(lab):
    with closing(sqlite3.connect(notices_path(lab))) as db:
        db.execute("DROP TRIGGER IF EXISTS fail_first_permission")
        db.commit()


def _hooked(self):
    if HOOK["lab"] is not None and (self.command, self.path.partition("?")[0]) == ENROLL:
        # The Server registers the worker now: from here on its permission fails.
        lab, HOOK["lab"], HOOK["enrolled"] = HOOK["lab"], None, time.monotonic()
        refuse_the_permission(lab)
    return _forward(self)


# The class binds its methods to the function at creation, so each one is replaced.
for _name in ("do_GET", "do_POST", "do_PATCH", "do_PUT", "do_DELETE"):
    setattr(_Relay, _name, _hooked)


def assert_one_member_with_the_permission_and_a_first_turn(lab):
    home = lab.root / "dsh"
    wait_until(lambda: any("FIRST" in m["text"] for m in messages(lab)))
    wait_until(lambda: launch(lab)[4] == "active")  # the launch is settled after its turn
    session, member, epoch, room, state = launch(lab)
    assert len(members_of(lab, session)) == 1, "the worker has not exactly one member"
    assert permission(lab) == ([room], [lab.leader]), "the wake permission is not there"
    assert turns(home) == 2, "the first turn did not run"
    assert epoch is not None and state == "active", "the journal does not hold the started worker"


@posix_workers
@pytest.mark.parametrize("point", ["after register", "after saving", "after set_wake"])
def test_a_client_that_ends_during_the_start_leaves_one_member_and_runs_the_first_turn(lab, point):
    home = lab.root / "dsh"
    (home / "hold").write_text("0")
    with client_that_ends_at(lab, "before", point) as proc:
        lab.create("dsh")
        assert proc.wait(timeout=30) == -signal.SIGKILL, "the Client was not ended at its point"
        # Where the Client ended: the Server has the member in every case.
        session, member, epoch, room, state = launch(lab)
        assert len(members_of(lab, session)) == 1, "the Server did not register the member"
        if point == "after register":
            assert member is None and not permitted(lab), "the Client ended after more than the register"
        elif point == "after saving":
            assert member is not None and epoch is not None, "the Client ended before the save"
        else:
            assert permitted(lab), "the Client ended before set_wake"
    with client(lab, "after"):
        assert_one_member_with_the_permission_and_a_first_turn(lab)


@posix_workers
def test_a_set_wake_that_fails_once_ends_with_one_member_and_runs_the_first_turn(worker_desk):  # noqa: F811
    """The Client keeps running. The first write of the worker's permission fails; the supervisor
    asks again, and the worker starts with exactly one member."""
    lab = worker_desk.lab
    home = lab.root / "dsh"
    (home / "hold").write_text("0")
    with client(lab, "before"):
        HOOK["lab"], HOOK["enrolled"] = lab, None
        lab.create("dsh")
        wait_until(lambda: HOOK["enrolled"] is not None, 30)
        # The first attempt follows the registration at once, and the supervisor waits two seconds
        # before it asks again: the refusal ends between the two.
        while time.monotonic() - HOOK["enrolled"] < 1.5:
            time.sleep(0.05)
        HOOK["failed_once"] = not permitted(lab)
        allow_the_permission(lab)
        assert HOOK["failed_once"], "the staging did not fail the first set_wake"
        assert_one_member_with_the_permission_and_a_first_turn(lab)


@posix_workers
@pytest.mark.parametrize("turn", ["has ended", "is running"])
def test_a_worker_whose_first_turn_started_keeps_a_permission_the_owner_changed(worker_desk, turn):  # noqa: F811
    """The guard: the owner takes the worker's wake permission away after the first turn started,
    and the next Client does not give it back."""
    lab = worker_desk.lab
    home = lab.root / "dsh"
    (home / "hold").write_text("0" if turn == "has ended" else "2")
    with client(lab, "before") as proc:
        lab.create("dsh")
        if turn == "has ended":
            wait_until(lambda: any("FIRST" in m["text"] for m in messages(lab)))
        else:
            held(home)
        session, member, epoch, room, state = launch(lab)
        assert permission(lab) == ([room], [lab.leader]), "the worker started without its permission"
        owner_call(lab, "set_wake", harness_instance_id="workers", session_key=session, rooms=[], senders=[])
        assert permission(lab) == ([], []), "the owner's change did not arrive"
        kill_client(proc, [home])
    with client(lab, "after"):
        assert permission(lab) == ([], []), "the next Client gave the permission back"
        assert launch(lab)[1] == member, "the journal names another member"
