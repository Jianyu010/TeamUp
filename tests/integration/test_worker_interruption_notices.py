"""Every interrupted answer is reported once, to the right lead (#970).

Contract: docs/modules/managed-workers.md, "What the lead sees". A Client that finds an
interrupted turn in its journal tells the lead in the room, under the key the answer would
have had: `worker-<task>` for a first turn, `wake-<event>` for a turn that answered a
mention. For an approved `--ask` request the lead is the requester, not the receiver. The
message goes out only while the policy, the member and the open task still allow it; the
same key covers a Client killed after the answer was sent. A turn is never run twice.

The tests reuse the isolated Client and Server of test_worker_client_loss (one owner, a
public room, the stand-in harness that holds a turn) and the real `--ask` approval flow of
test_worker_approval (two accounts, an elicitation round trip). POSIX only: the worker
supervisor has no Windows form.
"""

from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import sys
import time
from contextlib import contextmanager

import pytest
from test_loop import (
    process,
    tcp_is_ready,
    tool,
    wait_for_start,
)
from test_worker_approval import interactive, review, room_clients
from test_worker_client_loss import (
    _HOLD,
    alive,
    client,
    held,
    journal,
    mention,
    messages,
    turns,
    wait_until,
)
from test_worker_client_loss import lab as _lab_fixture

from tests._env import minimal_env, short_socket_dir
from tests._source import CLIENT_PYTHONPATH

lab = _lab_fixture  # the isolated Client and Server fixture this module runs on
INTERRUPTED = "was interrupted when its Client stopped. This answer will not come."


@pytest.fixture
def short_root():
    """A short-lived private directory for the two-account setup's Unix sockets."""
    with short_socket_dir() as root:
        yield root
pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX worker supervisor")


def notices(lab, worker=None):
    """The interruption messages in the room, optionally only one worker's."""
    return [
        m for m in messages(lab)
        if INTERRUPTED in m["text"] and (worker is None or m["sender_member_id"] == worker)
    ]


def restart_and_settle(lab, name, home, expected_turns, check):
    """Start a Client again; it restores the journal and reports what it found, then ``check``
    runs while that Client is up (the room is read through it)."""
    with client(lab, name):
        lab.create("dsh")  # a new task: refused by the quota, which proves the launch budget held
        log = lab.root / f"{name}.log"
        wait_until(lambda: '"duplicate_or_quota"' in log.read_text())
        assert turns(home) == expected_turns, "a turn ran again"
        assert not alive(home / "cli") and not alive(home / "child")
        check(log)


# --- 1 and 2: two interrupted follow-up answers on one task -----------------------------------------


def two_follow_ups(lab, *, seed_old_running_mark: bool):
    """Answer A on a task is interrupted, the Client restarts, then answer B on the same
    task is interrupted. Returns the task, the two mention events and the restart log."""
    home = lab.root / "dsh"
    (home / "hold").write_text("3")  # the first follow-up turn waits
    with client(lab, "before-a") as proc:
        task = lab.create("dsh")
        wait_until(lambda: any("FIRST" in m["text"] for m in messages(lab)))
        worker = messages(lab)[0]["sender_member_id"]
        mention(lab, worker, "follow-a")
        held(home)
        with journal(lab) as db:
            event_a, = db.execute(
                "SELECT event FROM replies WHERE task=? AND state='running'", (task["task_id"],)
            ).fetchone()
        proc.kill()
        assert proc.wait(timeout=2) == -signal.SIGKILL
    with client(lab, "after-a") as again:
        lab.create("dsh")
        wait_until(lambda: '"duplicate_or_quota"' in (lab.root / "after-a.log").read_text())
        wait_until(lambda: notices(lab, worker))
        assert [m["client_message_id"] for m in notices(lab, worker)] == [f"wake-{event_a}"]
        if seed_old_running_mark:
            # The rejected candidate left A's mark running after it reported A.
            with journal(lab) as db:
                db.execute("UPDATE replies SET state='running' WHERE event=?", (event_a,))
        for name in ("cli", "child", "cli.ready", "child.ready"):  # the marks of turn A
            (home / name).unlink(missing_ok=True)
        (home / "hold").write_text("4")  # the second follow-up turn waits
        mention(lab, worker, "follow-b")
        held(home)
        with journal(lab) as db:
            event_b, = db.execute(
                "SELECT event FROM replies WHERE task=? AND state='running' AND event<>?",
                (task["task_id"], event_a),
            ).fetchone()
        again.kill()
        assert again.wait(timeout=2) == -signal.SIGKILL
    return task, worker, event_a, event_b


@pytest.mark.parametrize("old_mark", [False, True], ids=["fresh-journal", "old-running-mark"])
def test_two_interrupted_follow_ups_are_each_reported_once_under_their_own_key(lab, old_mark):
    task, worker, event_a, event_b = two_follow_ups(lab, seed_old_running_mark=old_mark)

    def check(log):
        wait_until(lambda: f"wake-{event_b}" in [m["client_message_id"] for m in notices(lab, worker)])
        keys = [m["client_message_id"] for m in notices(lab, worker)]
        assert keys.count(f"wake-{event_a}") == 1, keys  # A is not reported a second time
        assert keys.count(f"wake-{event_b}") == 1, keys  # and B is reported exactly once
        assert len(keys) == 2, keys
        assert '"interrupted_told"' in log.read_text()
        row = lab.call("get_task", task_id=task["task_id"])
        assert row["status"] == "open"  # the task stays open for the lead
        with journal(lab) as db:
            assert db.execute("SELECT COUNT(*) FROM replies WHERE state='running'", ()).fetchone()[0] == 0

    restart_and_settle(lab, "after-b", lab.root / "dsh", expected_turns=4, check=check)


# --- 3 and 4: approved --ask requests, where the requester is not the receiver --------------------------

_PAUSE_BEFORE_CLEAR = """
import time
from pathlib import Path
root = Path(__file__).parent.parent
import teamup_client._workers as workers
real, real_tell = workers.Supervisor._clear_record, workers.Supervisor._tell_lead
state = {"telling": False}
async def tell(self, rows):
    state["telling"] = True
    try:
        return await real_tell(self, rows)
    finally:
        state["telling"] = False
def pause(self, task):
    if not state["telling"]:
        return real(self, task)  # an ordinary launch that was refused clears its record at once
    (root / "sent").write_text(str(task))
    deadline = time.monotonic() + 30
    while not (root / "continue").exists():
        if time.monotonic() > deadline:
            raise TimeoutError()
        time.sleep(.01)
    return real(self, task)
workers.Supervisor._clear_record = pause
workers.Supervisor._tell_lead = tell
"""


@contextmanager
def worker_client(dev, policy, log, *, pause_before_clear=False):
    """The receiver's Client with its worker supervisor, optionally paused between sending
    an interruption message and clearing the record."""
    source = CLIENT_PYTHONPATH
    if pause_before_clear:
        hook = log.parent / "hooks"
        hook.mkdir()
        (hook / "sitecustomize.py").write_text(_PAUSE_BEFORE_CLEAR)
        source = str(hook) + os.pathsep + source
    with log.open("wb") as output:
        child = subprocess.Popen(
            [sys.executable, "-m", "teamup_client.main", "serve", "--config", dev.config_path,
             "--worker-policy", policy],
            env=minimal_env({"PYTHONPATH": source}, home=dev.config_path.parent),
            start_new_session=True, stdout=output, stderr=output,
        )
        try:
            wait_for_start(lambda: '"ready"' in log.read_text(), child)
            yield child
        finally:
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait(timeout=5)


def hold_turns(root):
    """Make the stand-in harness hold its turns, so a Client can be killed mid-turn."""
    program = root / "harness"
    text = program.read_text()
    if "def emit" in text and "_HOLD" not in text:
        program.write_text(text.replace("def emit", _HOLD + "\ndef emit"))


async def approved_request(root, lead, room, request, target, key, home):
    """Request a worker, approve it through the real elicitation round trip, and let its
    first turn wait. Returns the task and the worker's member."""
    hold_turns(root)
    (home / "hold").write_text("2")  # the first turn waits
    task = await request(key)
    await asyncio.sleep(0.1)

    async def ask(context, params):
        from mcp.types import ElicitResult
        field = params.requestedSchema["properties"]["choice"]
        approve, = [choice for choice in field["enum"] if "task only" in choice.lower()]
        return ElicitResult(action="accept", content={"choice": approve})

    async with interactive(target, ask) as agent:
        assert await review(agent, room, task) == "reserved"  # approved for this task
    wait_until(lambda: all((home / (r + ".ready")).exists() for r in ("cli", "child")))
    return task




SECOND_THREAD = {"threadId": "second-requester"}


async def _as(session, tool_name, **params):
    """One tool call as the second requester: another Codex thread, so another member."""
    result = await session.call_tool(tool_name, {"room_id": session._room, **params}, meta=SECOND_THREAD)
    assert not result.isError, result.content
    return result.structuredContent


async def _register_in_room(session, room, receiver):
    """A second requester, a member on the receiver's Client under another thread."""
    session._room = room
    member = await _as(session, "register", name="Second requester", description="Asks for a review.")
    await _as(session, "join_room", client_request_id=str(time.time()))
    await _as(session, "ack_board", version=(await _as(session, "get_board"))["version"])
    session._receiver = receiver
    return member["member_id"]


async def _request_as(session, key):
    """Request a worker as the second requester."""
    return await _as(session, "request_worker", receiver_member_id=session._receiver, harness="dsh",
                     client_task_id=key, title="Check parser", description="test task marker")


async def _leave_room(peer, room):
    await tool(peer, "leave_room", room_id=room, client_request_id=str(time.time()))


def run(coro):
    return asyncio.run(coro)


def test_an_approved_ask_request_is_reported_to_its_requester_not_the_receiver(short_root):
    """Case 3: the requester is a member of another account than the receiver; the message
    goes to the requester, under the key the result would have had."""
    async def scenario():
        async with room_clients(short_root) as (lead, target, room, request, policy, _host):
            home = short_root / "dsh"
            with worker_client(target, policy, short_root / "ask-before.log") as proc:
                task = await approved_request(short_root, lead, room, request, target, "ask-1", home)
                proc.kill()
                assert proc.wait(timeout=2) == -signal.SIGKILL
            with worker_client(target, policy, short_root / "ask-after.log"):
                wait_until(lambda: "interrupted" in (short_root / "ask-after.log").read_text())
                await asyncio.sleep(0.5)
                everything = (await _host("read_messages", room_id=room, limit=100))["messages"]
            found = [m for m in everything if INTERRUPTED in m["text"]]
            assert len(found) == 1, found
            assert found[0]["client_message_id"] == f"worker-{task['task_id']}"
            requester = (await tool(lead, "binding_status"))["bound_member"]["member_id"]
            assert found[0]["mention_member_id"] == requester

    run(scenario())


def test_a_requester_who_left_the_room_gets_nothing_and_one_line_is_on_stderr(short_root):
    """Case 4: the approval no longer holds because the requester left the room. No message
    is sent, and exactly one redacted line on stderr names the task by number only.

    "Other interrupted tasks still get theirs" in the same situation needs a second
    requester, and the approval harness offers no identity for one on the receiver's Client
    (its MCP tool list has no register, and the source Client takes one agent); that half
    is open and said so on #970."""
    async def scenario():
        async with room_clients(short_root) as (lead, target, room, request, policy, host):
            home = short_root / "dsh"
            with worker_client(target, policy, short_root / "ask-before.log") as proc:
                task = await approved_request(short_root, lead, room, request, target, "ask-1", home)
                await _leave_room(lead, room)
                proc.kill()
                assert proc.wait(timeout=2) == -signal.SIGKILL
            log = short_root / "ask-after.log"
            with worker_client(target, policy, log):
                wait_until(lambda: "interrupted" in log.read_text())
                await asyncio.sleep(0.5)
                everything = (await host("read_messages", room_id=room, limit=100))["messages"]
            assert not [m for m in everything if INTERRUPTED in m["text"]], "a departed requester was addressed"
            lines = [line for line in log.read_text().splitlines() if "interrupted_not_sent" in line]
            assert len(lines) == 1, lines
            assert f'"task_number": {task["task_number"]}' in lines[0]
            assert str(short_root) not in lines[0] and task["task_id"] not in lines[0]

    run(scenario())


# --- the Lab lead's additions: the unclear old journal, and the race with a waiting retry --------


def interrupted_follow_up(lab, home, name="before"):
    """One interrupted follow-up turn: the task, the worker, the mention's event."""
    (home / "hold").write_text("3")
    with client(lab, name) as proc:
        task = lab.create("dsh")
        wait_until(lambda: any("FIRST" in m["text"] for m in messages(lab)))
        worker = messages(lab)[0]["sender_member_id"]
        mention(lab, worker, "follow-a")
        held(home)
        with journal(lab) as db:
            event, = db.execute("SELECT event FROM replies WHERE task=? AND state='running'", (task["task_id"],)).fetchone()
        proc.kill()
        assert proc.wait(timeout=2) == -signal.SIGKILL
    return task, worker, event


def test_an_unclear_old_journal_sends_no_guessed_message_and_retires_the_rows(lab):
    """Several old running rows, a recorded process and no link between them: only the
    rejected candidate could leave that. No guessed message goes to the lead; one redacted
    line on stderr names the task; the rows are retired."""
    home = lab.root / "dsh"
    task, _worker, event = interrupted_follow_up(lab, home)
    with journal(lab) as db:
        # The second stale mark of the rejected candidate, and no link to the process record.
        db.execute("INSERT INTO replies (task, event, state) VALUES (?, ?, 'running')", (task["task_id"], event + 1))
        columns = {row[1] for row in db.execute("PRAGMA table_info(launches)")}
        for link in (c for c in columns if c.startswith("reply")):
            db.execute(f"UPDATE launches SET {link}=NULL WHERE task=?", (task["task_id"],))

    def check(log):
        wait_until(lambda: "interrupted" in log.read_text())
        assert not [m for m in messages(lab) if INTERRUPTED in m["text"]], "a guessed message was sent"
        lines = [line for line in log.read_text().splitlines() if "interrupted" in line and f'"task_number": {task["task_number"]}' in line]
        assert len(lines) == 1, lines
        assert str(lab.root) not in lines[0] and task["task_id"] not in lines[0]
        with journal(lab) as db:
            left = db.execute("SELECT COUNT(*) FROM replies WHERE task=? AND state='running'", (task["task_id"],)).fetchone()[0]
        assert left == 0, "the old running rows were not retired"

    restart_and_settle(lab, "after", home, expected_turns=3, check=check)


def test_a_new_mention_waits_until_the_waiting_notice_is_settled(lab):
    """The notice cannot be sent when the Client restarts, so it waits to retry. Meanwhile the
    Server returns and a new mention for the same task arrives. The mention is not lost and
    its turn does not start before the notice has settled; then it runs, once."""
    home = lab.root / "dsh"
    _task, worker, event_a = interrupted_follow_up(lab, home)
    lab.server.terminate()
    lab.server.wait(timeout=5)
    with client(lab, "offline", offline=True):
        wait_until(lambda: '"interrupted_retry"' in (lab.root / "offline.log").read_text())
        with process("teamup_server.main", "server/src", ["--db", lab.db, "--port", lab.port],
                     lab.root / "again.log") as server:
            wait_for_start(lambda: tcp_is_ready(lab.port), server)
            wait_until(lambda: '"ready"' in (lab.root / "offline.log").read_text())
            mention(lab, worker, "follow-b")
            seen = []
            deadline = time.monotonic() + 60
            while time.monotonic() < deadline:
                keys = [m["client_message_id"] for m in notices(lab, worker)]
                # The first follow-up's answer never came, so the worker's first SECOND is follow-b's.
                answered = any("SECOND" in m["text"] and m["sender_member_id"] == worker for m in messages(lab))
                if keys and "notice" not in seen:
                    seen.append("notice")
                if answered and "answer" not in seen:
                    seen.append("answer")
                if len(seen) == 2:
                    break
                time.sleep(0.1)
            assert seen == ["notice", "answer"], seen  # the notice settles before the new turn runs
            assert [m["client_message_id"] for m in notices(lab, worker)] == [f"wake-{event_a}"]
            assert turns(home) == 4


# --- 5: killed after sending, before clearing -----------------------------------------------------------


def test_killed_after_sending_and_before_clearing_still_sends_exactly_one_message(lab):
    home = lab.root / "dsh"
    (home / "hold").write_text("2")
    with client(lab, "before") as proc:
        task = lab.create("dsh")
        held(home)
        worker, = lab.call("get_task", task_id=task["task_id"])["participant_member_ids"]
        proc.kill()
        assert proc.wait(timeout=2) == -signal.SIGKILL
    with client_pausing_before_clear(lab, "mid") as proc:
        # The hook pauses the Client right after it sent the message, before it cleared the
        # record; the room cannot be read through a paused Client, so the message is
        # counted after the next restart.
        wait_until(lambda: (lab.root / "sent").exists(), timeout=15)
        proc.kill()  # the message is on the Server; the record is not cleared
        assert proc.wait(timeout=2) == -signal.SIGKILL

    def check(log):
        wait_until(lambda: '"interrupted_' in log.read_text())  # it found the record again
        assert [m["client_message_id"] for m in notices(lab, worker)] == [f"worker-{task['task_id']}"], (
            "the message was sent twice or not at all"
        )

    restart_and_settle(lab, "after", home, expected_turns=2, check=check)


@contextmanager
def client_pausing_before_clear(lab, name):
    """A Client paused by a test hook between sending an interruption message and clearing
    the record that produced it."""
    log = lab.root / f"{name}.log"
    hook = lab.root / f"{name}-hooks"
    hook.mkdir()
    (hook / "sitecustomize.py").write_text(_PAUSE_BEFORE_CLEAR)
    with log.open("wb") as output:
        child = subprocess.Popen(
            [sys.executable, "-m", "teamup_client.main", "serve", "--config", lab.dev.config_path,
             "--worker-policy", lab.policy],
            env=minimal_env({"PYTHONPATH": str(hook) + os.pathsep + CLIENT_PYTHONPATH}, home=lab.dev.config_path.parent),
            start_new_session=True, stdout=output, stderr=output,
        )
        try:
            wait_for_start(lambda: '"ready"' in log.read_text(), child)
            yield child
        finally:
            (lab.root / "continue").touch()
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait(timeout=5)
