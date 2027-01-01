"""The wake permission of a worker whose first turn has not started (#1128, F3).

managed-workers.md: the member and its epoch are saved before the wake permission is set, and a
worker whose first turn has not started gets the permission again on every resume, even when the
epoch is already saved. A worker whose first turn has started keeps a permission that the owner
changed.

The relay in front of the Server ends the Client at three points of a worker's start: after the
Server registered the member, after the member and its epoch are in the journal, and after the
permission is in the Client's own store. The owner's set_wake has no request of its own, so the
last two points are the first request that follows that state of the Client's files. Where the
permission is set before the save, the second and the third point are the same state. Where the
save comes first, the second point ends the Client between the save and the permission only when
a request of another task arrives in between; a saved member without the permission is staged
without that gap in the case of the set_wake that fails once.
"""

import asyncio
import json
import os
import signal
import sqlite3
import time
from contextlib import closing
from types import SimpleNamespace

import httpx
import pytest
from teamup_client._config import owner_key
from teamup_client.ipc import call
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

lab = _lab_fixture

ENROLL = ("POST", "/v1/account/members")
HOOK = {"pid": None, "after": None, "lab": None, "enrolled": None, "failed_once": None}
_forward = _Relay._forward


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


def saved(lab):
    """Whether the journal holds the member and its epoch."""
    try:
        return bool(_rows(journal_path(lab), "SELECT 1 FROM launches WHERE member IS NOT NULL AND epoch IS NOT NULL"))
    except sqlite3.Error:
        return False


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
    if HOOK["after"] is not None and HOOK["after"]():
        HOOK["after"] = None
        os.kill(HOOK["pid"], signal.SIGKILL)
        self.close_connection = True
        return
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
def test_a_client_that_ends_during_the_start_leaves_one_member_and_runs_the_first_turn(worker_desk, point):  # noqa: F811
    lab = worker_desk.lab
    home = lab.root / "dsh"
    (home / "hold").write_text("0")
    with client(lab, "before") as proc:
        HOOK["pid"] = proc.pid
        if point == "after register":
            # The Server has registered the member; the Client ends before it sees the answer.
            worker_desk.relay.edits[ENROLL] = lambda body: (os.kill(proc.pid, signal.SIGKILL), body)[1]
        else:
            HOOK["after"] = (lambda: saved(lab)) if point == "after saving" else (lambda: permitted(lab))
        lab.create("dsh")
        proc.wait(timeout=30)
        assert proc.poll() is not None, "the Client was not ended at its point"
    worker_desk.relay.edits.clear()
    HOOK["after"] = None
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
