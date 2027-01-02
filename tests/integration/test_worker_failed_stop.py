"""A group that is left from an earlier Client and can't be stopped (#1143, F44).

docs/modules/managed-workers.md, "When the Client ends". While a group that is proven to be the
Client's own can't be stopped, its process record, its reply link and its running mark all stay,
the worker takes no new turn and the lead hears nothing. The next start tries again, and the start
that settles the record sends the one notice. A group that is gone is settled in the same start.
Neither the end of the Client nor a withdrawn policy clears such a record.

The Client, the Server, the journal and the process groups are real. Only the native CLI is a
stand-in, and a hook in the Client makes the one stop fail. The case of an older record, without the
installation, the room and the lead, is in test_worker_notice_recovery.py.
"""

import os
import time

import pytest
import test_worker_notice_recovery as recovery
from test_worker_client_loss import lab as _lab_fixture
from test_worker_notice_recovery import (
    IDENTITY,
    LINK,
    alive,
    answered,
    ask,
    assert_no_notice_while,
    assert_nothing_ran_again,
    assert_redacted,
    client,
    held,
    hold_next,
    launched,
    launched_state,
    lose_client_and_keeper,
    marks,
    notices,
    said,
    sent,
    turns,
    wait_until,
)

lab = _lab_fixture
pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX worker supervisor")

# The stop goes through and is reported as failed: the system says that the group is gone, or only
# the process proof shows it afterwards.
_STOPPED_BUT = """
import os, signal, time
_real = os.killpg
def killpg(pgid, sig):
    _real(pgid, sig)
    if sig == signal.SIGKILL and pgid == {{pgid}}:
        time.sleep(1)
        raise {error}
os.killpg = killpg
"""


def leave_a_group(lab, turn):
    """A turn of a Client that is gone: its CLI still runs, and its record is complete."""
    dsh = lab.root / "dsh"
    with client(lab, "before") as proc:
        if turn == "first":
            (dsh / "hold").write_text("2")
            task, event = lab.create("dsh"), None
        else:
            task = answered(lab, dsh, "dsh")
            hold_next(dsh)
            event = ask(lab, task, "one")
        keeper = held(dsh)
        lose_client_and_keeper(proc, keeper)
    assert alive(dsh / "cli") and alive(dsh / "child")
    record = launched(lab, task)
    assert all(record[field] for field in (*IDENTITY, "install_id", "room_id", "lead_id", "member"))
    return task, event, record


def assert_kept(lab, task, event, record):
    now = launched(lab, task)
    for field in (*IDENTITY, LINK, "state"):
        assert now[field] == record[field], f"the record lost its {field}"
    if event is not None:
        assert marks(lab, task)[event] == "running"


def lines(lab, name, task, state):
    return said(lab, name).count((state, task["task_number"], None))


def assert_failed_start(lab, name, task, event, record, seconds=3):
    """One start whose stop fails: nothing is lost, and nobody hears of it."""
    wait_until(lambda: lines(lab, name, task, "leftover_stop_failed"))
    assert_no_notice_while(lab, seconds, task)
    assert_kept(lab, task, event, record)
    assert lines(lab, name, task, "leftover_stop_failed") == 1
    assert_redacted(lab, name, record["pid"])


def assert_one_notice(lab, task, event):
    key = f"wake-{event}" if event else f"worker-{task['task_id']}"
    wait_until(lambda: notices(lab, task))
    wait_until(lambda: launched(lab, task)["pid"] is None)
    time.sleep(1)
    assert notices(lab, task) == [key]
    assert launched(lab, task)[LINK] is None and "running" not in marks(lab, task).values()


def assert_gone(dsh):
    wait_until(lambda: not alive(dsh / "cli") and not alive(dsh / "child"), 5)


@pytest.mark.parametrize("turn", ["first", "later"])
def test_a_complete_record_is_kept_until_its_group_is_stopped(lab, turn):
    dsh = lab.root / "dsh"
    task, event, record = leave_a_group(lab, turn)
    ran = turns(dsh)
    for name in ("after", "after-2"):
        with client(lab, name, refuse_stop=record["pgid"]):
            assert_failed_start(lab, name, task, event, record)
            assert alive(dsh / "cli") and alive(dsh / "child")
        # The ordinary end of the Client clears nothing either.
        assert_kept(lab, task, event, record)
    with client(lab, "again"):
        wait_until(lambda: lines(lab, "again", task, "leftover_stopped"))
        assert_gone(dsh)
        assert_one_notice(lab, task, event)
        assert_nothing_ran_again(lab, "again", {dsh: ran})
    with client(lab, "last"):
        assert_nothing_ran_again(lab, "last", {dsh: ran})
        assert len(notices(lab, task)) == 1


def test_a_worker_takes_no_new_turn_while_its_old_group_may_run(lab):
    dsh = lab.root / "dsh"
    task, event, record = leave_a_group(lab, "later")
    with client(lab, "after", refuse_stop=record["pgid"]):
        wait_until(lambda: lines(lab, "after", task, "leftover_stop_failed"))
        recovery.mention(lab, record["member"], "two")
        assert_failed_start(lab, "after", task, event, record, seconds=5)
        assert turns(dsh) == 3, "a turn started next to the old group"
    with client(lab, "again"):
        assert_gone(dsh)
        assert_one_notice(lab, task, event)
        following = ask(lab, task, "three")
        wait_until(lambda: f"wake-{following}" in sent(lab, task), 30)
        assert launched_state(lab, task) == "active"


@pytest.mark.parametrize("turn", ["first", "later"])
def test_a_group_that_ended_between_two_starts_is_settled_with_one_notice(lab, turn):
    dsh = lab.root / "dsh"
    task, event, record = leave_a_group(lab, turn)
    ran = turns(dsh)
    with client(lab, "after", refuse_stop=record["pgid"]):
        assert_failed_start(lab, "after", task, event, record)
    (dsh / "stop").touch()
    assert_gone(dsh)
    with client(lab, "again"):
        wait_until(lambda: lines(lab, "again", task, "leftover_unproven"))
        assert_one_notice(lab, task, event)
        assert_nothing_ran_again(lab, "again", {dsh: ran})


@pytest.mark.parametrize("error", ["ProcessLookupError(3, 'No such process')",
                                   "PermissionError(1, 'Operation not permitted')"],
                         ids=["the system says so", "the proof no longer holds"])
def test_a_group_that_is_gone_after_the_failed_stop_is_settled_in_the_same_start(lab, monkeypatch, error):
    dsh = lab.root / "dsh"
    task, event, record = leave_a_group(lab, "later")
    monkeypatch.setattr(recovery, "_REFUSE_STOP", _STOPPED_BUT.format(error=error))
    with client(lab, "after", refuse_stop=record["pgid"]):
        assert_gone(dsh)
        assert_one_notice(lab, task, event)
        following = ask(lab, task, "two")
        wait_until(lambda: f"wake-{following}" in sent(lab, task))
        assert turns(dsh) == 4


@pytest.mark.parametrize("turn", ["first", "later", "later, and a question waits"])
def test_a_withdrawn_policy_does_not_clear_the_record(lab, turn):
    dsh = lab.root / "dsh"
    task, event, record = leave_a_group(lab, turn)
    policy = lab.policy.read_bytes()
    with client(lab, "after", refuse_stop=record["pgid"]):
        wait_until(lambda: lines(lab, "after", task, "leftover_stop_failed"))
        if turn.endswith("waits"):
            recovery.mention(lab, record["member"], "two")
            time.sleep(1)
        lab.policy.unlink()
        wait_until(lambda: any(row[0] == "revoked" for row in said(lab, "after")))
        time.sleep(1)
        assert_kept(lab, task, event, record)
    assert_kept(lab, task, event, record)
    # The same permission is back: the next start still knows the group and stops it.
    lab.policy.touch(mode=0o600)
    lab.policy.write_bytes(policy)
    with client(lab, "again"):
        wait_until(lambda: lines(lab, "again", task, "leftover_stopped"))
        assert_gone(dsh)
        assert_one_notice(lab, task, event)
