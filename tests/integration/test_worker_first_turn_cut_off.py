"""A worker whose first turn was cut off by the end of its Client (#1095).

docs/modules/managed-workers.md, "When the Client ends". Nobody can know whether its first answer
was sent, so the worker isn't restored and its turn isn't repeated. It has ended: the lead hears
that once, and no mention waits for it. The Clients, the Server and their files are real, and
v0.5.3 is the released one. Only the worker's CLI and the DSH app of the other chat are stand-ins.
"""

import os
import time
from contextlib import contextmanager

import pytest
from _worker_answers import (
    _marker,
    _serve,
    hold_reply,
    key,
    kill,
    lab,  # noqa: F401 - the fixture
    plain_client,
    relay,  # noqa: F401 - the fixture
    request,
    wait_for,
    worker_client,
)
from test_worker_client_loss import assert_groups_stopped, held, mention, turns
from test_worker_client_loss import lab as _lab  # noqa: F401 - the fixture behind lab
from test_worker_early_mentions import stored
from test_worker_locked_journal import other, reach_other_chat  # noqa: F401 - a fixture
from test_worker_notice_recovery import (
    answered,
    assert_redacted,
    launched,
    launched_state,
    marks,
    said,
    sent,
)

from tests._old_release import V0_5_3, client_paths, unpack

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX worker supervisor")

# The Server has the first answer, and v0.5.3 does not go on to its last journal entry. That moment
# is real but very short, so the receipt reaches the supervisor late here.
_LATE_RECEIPT = """
import asyncio
from pathlib import Path
from teamup_client import ipc
real = ipc.call
async def call(socket, key, method, params, *rest, **more):
    reply = await real(socket, key, method, params, *rest, **more)
    if method == "send_message" and "FIRST" in params["text"] and Path({late!r}).exists():
        await asyncio.sleep(120)
    return reply
ipc.call = call
"""

WHEN = ["after the first answer", "during the first turn"]
END = ["stop", "kill"]


@contextmanager
def released_client(lab, name):  # noqa: F811
    """v0.5.3, whose supervisor gets the receipt of a first answer late while ``late`` exists."""
    release, hook = lab.root / "release", lab.root / "late-receipt"
    if not release.exists():
        release.mkdir()
        unpack(V0_5_3, release)
        hook.mkdir()
        (hook / "sitecustomize.py").write_text(_LATE_RECEIPT.format(late=str(lab.root / "late")))
    source = ":".join(map(str, [hook, *client_paths(release)]))
    with _serve(lab, name, ["--worker-policy", lab.policy], source, _marker('"ready"')) as proc:
        yield proc


def begin(lab, when):  # noqa: F811
    """Bring a new worker of the running Client to that moment of its first turn."""
    home = lab.root / "dsh"
    if when == "during the first turn":
        (home / "hold").write_text("2")
        task = lab.create("dsh")
        held(home)
    else:
        (lab.root / "late").touch()
        task = lab.create("dsh")
        wait_for(lambda: launched_state(lab, task) and key(task) in sent(lab, task), "no first answer", 30)
    assert launched_state(lab, task) == "starting", "the first turn is over"
    return task


def cut_off(lab, when, end, client=released_client):  # noqa: F811
    """A worker whose Client ended in its first turn, and a mention it already had by then."""
    with client(lab, "before") as proc:
        task = begin(lab, when)
        early = ask(lab, task, "early")
        if end == "kill":
            kill(proc)
    return task, early


def ask(lab, task, name):  # noqa: F811
    return mention(lab, launched(lab, task)["member"], name)["message_id"]


def ask_while_stopped(lab, task, name):  # noqa: F811
    """The mention is stored by a Client without workers and waits for the next one."""
    with plain_client(lab, "without-workers"):
        message = ask(lab, task, name)
        wait_for(lambda: message in stored(lab), "the mention did not arrive")
    return message


def told(lab, task):  # noqa: F811
    """What the worker's member wrote, without its first answer."""
    return [row for row in sent(lab, task).values() if "FIRST" not in row["text"]]


def assert_told_once(lab, task):  # noqa: F811
    """One message that is true whether or not the first answer was sent, under a key of its own."""
    wait_for(lambda: told(lab, task), "the lead is not told that the worker has ended", 15)
    message, = told(lab, task)
    assert message["mention_member_id"] == lab.leader
    assert message["client_message_id"] != key(task), "the first answer may have used this key"
    for part in (f"task #{task['task_number']}", "when its Client stopped", "new task"):
        assert part in message["text"], message["text"]
    for private in (lab.root, launched(lab, task)["session"], task["task_id"]):
        assert str(private) not in message["text"]


def assert_refused(lab, task, *mentions):  # noqa: F811
    """These mentions are over, and no work for the worker is left in the journal."""
    wait_for(lambda: all(stored(lab).get(message) == "failed" for message in mentions),
             "a mention still waits for a worker that has ended", 15)
    wait_for(lambda: not {"queued", "running"} & set(marks(lab, task).values()),
             "the journal still has work for a worker that has ended", 5)


# --- After an update from v0.5.3 ------------------------------------------------------------------


@pytest.mark.parametrize("end", END)
@pytest.mark.parametrize("when", WHEN)
def test_the_lead_hears_once_that_the_worker_has_ended(lab, when, end):  # noqa: F811
    home = lab.root / "dsh"
    task, _ = cut_off(lab, when, end)
    first = {name for name, row in sent_while_stopped(lab, task).items() if "FIRST" in row["text"]}
    assert first == ({key(task)} if when == WHEN[0] else set())
    for start in ("after", "again"):
        with worker_client(lab, start, impatient=True):
            assert_told_once(lab, task)
            time.sleep(2)  # A retry comes after a second here.
            assert_told_once(lab, task)
            assert lab.call("get_task", task_id=task["task_id"])["status"] == "open"
            assert_redacted(lab, start, launched(lab, task)["session"])
    assert turns(home) == 2, "the first turn was repeated"


def sent_while_stopped(lab, task):  # noqa: F811
    with plain_client(lab, "without-workers"):
        return sent(lab, task)


@pytest.mark.parametrize("end", END)
@pytest.mark.parametrize("when", WHEN)
def test_no_mention_waits_for_the_worker(lab, when, end):  # noqa: F811
    """Neither one from before the update nor a later one, also after another start."""
    home = lab.root / "dsh"
    task, early = cut_off(lab, when, end)
    stopped = ask_while_stopped(lab, task, "stopped")
    with worker_client(lab, "after", impatient=True):
        assert_refused(lab, task, stopped)
        assert stored(lab)[early] not in (None, "waiting", "submitting", "recovering")
        assert_refused(lab, task, ask(lab, task, "later"))
    with worker_client(lab, "again", impatient=True):
        assert_refused(lab, task, ask(lab, task, "last"))
        time.sleep(2)
        assert_told_once(lab, task)  # The mentions bring no message of their own.
    assert turns(home) == 2, "a mention started a turn"


def test_another_worker_and_another_chat_go_on(lab, other):  # noqa: F811
    codex = lab.root / "codex"
    with lab.dev.daemon():
        lab.policy.unlink()
        lab.authorize(["dsh", "codex"])
    with released_client(lab, "before") as proc:
        works = answered(lab, codex, "codex")
        ended = begin(lab, WHEN[1])
        kill(proc)
    with worker_client(lab, "after", impatient=True):
        mention(lab, launched(lab, works)["member"], "go on")
        wait_for(lambda: any("SECOND" in row["text"] for row in told(lab, works)), "the other worker is gone", 30)
        assert turns(codex) == 3
        reach_other_chat(lab, other)
        assert_told_once(lab, ended)
        assert len(told(lab, works)) == 1


def test_a_client_that_ends_before_it_records_the_message_does_not_repeat_it(lab, relay):  # noqa: F811
    """The Server has the message, and the Client is killed before it hears so."""
    task, _ = cut_off(lab, WHEN[0], "stop")
    start = relay.now()
    relay.on(lambda seen: relay.by_worker(seen) and seen.message, hold_reply)
    with worker_client(lab, "after", impatient=True) as proc:
        wait_for(lambda: any(seen.status for seen in relay.others(start)), "the lead is not told", 15)
        kill(proc)
    relay.clear()
    stopped = ask_while_stopped(lab, task, "stopped")
    with worker_client(lab, "again", impatient=True):
        assert_refused(lab, task, stopped)
        time.sleep(2)
        assert_told_once(lab, task)


def test_nothing_is_said_about_a_task_that_is_closed(lab, relay):  # noqa: F811
    """The usual checks apply to the message. The mention is over all the same."""
    task, _ = cut_off(lab, WHEN[0], "stop")
    stopped = ask_while_stopped(lab, task, "stopped")
    request(relay, "POST", f"/rooms/{task['room_id']}/tasks/{task['task_id']}/finish")
    with worker_client(lab, "after", impatient=True):
        assert_refused(lab, task, stopped)
        time.sleep(2)
        assert told(lab, task) == []


# --- Without an update ----------------------------------------------------------------------------


@pytest.mark.parametrize("end", END)
def test_the_same_holds_for_this_version(lab, end):  # noqa: F811
    """The lead gets one message in total, and the mentions end here too."""
    home = lab.root / "dsh"
    task, early = cut_off(lab, WHEN[1], end, client=worker_client)
    stopped = ask_while_stopped(lab, task, "stopped")
    with worker_client(lab, "after", impatient=True):
        wait_for(lambda: told(lab, task), "the lead is not told", 15)
        assert_refused(lab, task, stopped, ask(lab, task, "later"))
        assert stored(lab)[early] not in (None, "waiting", "submitting", "recovering")
    with worker_client(lab, "again", impatient=True):
        assert_refused(lab, task, ask(lab, task, "last"))
        time.sleep(2)
        message, = told(lab, task)
        assert message["mention_member_id"] == lab.leader and f"task #{task['task_number']}" in message["text"]
    assert turns(home) == 2, "the first turn was repeated"


def test_a_permission_taken_back_in_the_first_turn_ends_the_worker_silently(lab):  # noqa: F811
    """The permission ended this turn, not the Client, so nobody may say that its Client stopped. The
    same permission comes back later. The worker doesn't, and no mention waits for it."""
    home = lab.root / "dsh"
    with worker_client(lab, "before") as proc:
        task = begin(lab, WHEN[1])
        early = ask(lab, task, "early")
        saved = lab.policy.rename(lab.root / "taken-back")
        wait_for(lambda: "revoked" in [state for state, _, _ in said(lab, "before")], "nothing was taken back", 15)
        assert_groups_stopped([home], time.monotonic() + 2)
        meanwhile = ask(lab, task, "meanwhile")
        assert proc.poll() is None, "the Client ended too"
    stopped = ask_while_stopped(lab, task, "stopped")
    saved.rename(lab.policy)
    with worker_client(lab, "after", impatient=True):
        assert_refused(lab, task, meanwhile, stopped, ask(lab, task, "later"))
        assert stored(lab)[early] not in (None, "waiting", "submitting", "recovering")
    with worker_client(lab, "again", impatient=True):
        assert_refused(lab, task, ask(lab, task, "last"))
        time.sleep(2)  # A retry comes after a second here.
        assert told(lab, task) == [], "the permission's end is reported as the Client's"
        assert lab.call("get_task", task_id=task["task_id"])["status"] == "open"
    assert turns(home) == 2, "the first turn was repeated"
