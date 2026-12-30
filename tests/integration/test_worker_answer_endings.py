"""How the recovery of a worker's finished answer ends without a delivery (#1003).

docs/modules/managed-workers.md, "When recovery ends without a room message" and "Recovery endings
in owner status". The numbers are the rows of the table there. Each case counts the requests at the
relay from the moment the reason exists, then looks at the one entry and the one line for the owner.
"""

import asyncio
import json
import os
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest
from _worker_answers import (
    _lab,  # noqa: F401 - the fixture behind lab
    as_worker,
    assert_ended,
    assert_next_answer,
    assert_no_text_kept,
    cut,
    drafts,
    finished,
    first,
    key,
    kill,
    lab,  # noqa: F401 - the fixture
    lines,
    messages_at,
    operation,
    plain_client,
    refuse,
    relay,  # noqa: F401 - the fixture
    release,
    request,
    settled,
    spoken,
    status,
    swallow,
    worker_token,
)
from teamup_client.ipc import call
from test_worker_client_loss import journal, mention, turns, wait_until
from test_worker_notice_recovery import client as worker_client
from test_worker_notice_recovery import launched, sent

from tests._env import minimal_env
from tests._source import CLIENT_PYTHONPATH

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX worker supervisor")


def answer(seen):
    return seen.answer


def uncertain(lab, relay):  # noqa: F811
    """A finished answer that was sent and never confirmed, and then the Client was killed."""
    relay.on(answer, swallow)
    with worker_client(lab, "before") as proc:
        task = finished(lab)
        release(lab)
        wait_until(relay.answers, 30)
        kill(proc)
    assert len(drafts(lab)) == 1
    return task


def owner(lab, *args):  # noqa: F811
    """A command of the Client's owner."""
    subprocess.run(
        [sys.executable, "-m", "teamup_client.main", *args[:1], "--config", lab.dev.config_path, *args[1:]],
        env=minimal_env({"PYTHONPATH": CLIENT_PYTHONPATH}, home=lab.dev.config_path.parent),
        stdout=subprocess.DEVNULL, timeout=30, check=True,
    )


def assert_silent(lab, relay, task, since):  # noqa: F811
    """No answer and no notice, by any route, also after the connection was there once more."""
    time.sleep(2)
    relay.break_off()
    time.sleep(2)
    assert relay.said(since) == [], "the worker still sends"
    assert turns(lab.root / "dsh") == 2
    assert not [row for row in messages_at(relay, task) if row["sender_member_id"] != lab.leader]


# --- 17 and 20 to 24: the room or the Server is no longer the one the answer was written for -------


def close_room(lab, relay, task):  # noqa: F811
    request(relay, "POST", f"/rooms/{task['room_id']}/archive")


def restore_server(lab, relay, task):  # noqa: F811
    """What a restore does to its data: a new generation, and no receipt from before."""
    from teamup_server.collaboration import Collaboration

    relay.backend.stop()
    Collaboration(lab.db, {}).rotate_server_generation()
    relay.backend.start()


def replace_membership(lab, relay, task):  # noqa: F811
    room, member, token = f"/rooms/{task['room_id']}", launched(lab, task)["member"], worker_token(lab, task)
    request(relay, "POST", room + "/leave", token=token)
    request(relay, "POST", room + "/join", {}, token)
    board = request(relay, "GET", room + "/board", token=token)
    request(relay, "POST", room + "/board/ack", {"version": board["version"]}, token)
    assert member in json.dumps(request(relay, "GET", room + "/members"))


def retire_member(lab, relay, task):  # noqa: F811
    request(relay, "POST", "/members/me/retire", token=worker_token(lab, task))


def drop_capability(lab, relay, task):  # noqa: F811
    def without_messages(handler, seen):
        body = handler.fetch(seen)
        assert "send_message" in body["commands"]
        body["commands"].remove("send_message")
        handler.give(seen, seen.status, body)

    relay.on(lambda seen: seen.reads("/sync/capabilities"), without_messages, times=None)


@pytest.mark.parametrize("change, reason", [
    (close_room, "access_lost"),
    (restore_server, "server_restored"),
    (replace_membership, "membership_changed"),
    (retire_member, "access_lost"),
    (drop_capability, "capability_lost"),
], ids=["room_closed", "server_restored", "membership_replaced", "access_revoked", "capability_removed"])
def test_an_uncertain_answer_ends_when_its_room_or_server_changed(lab, relay, change, reason):  # noqa: F811
    """17, 20, 21, 22 and 24, each while the Client was away."""
    task = uncertain(lab, relay)
    change(lab, relay, task)
    start = relay.now()
    with worker_client(lab, "after", impatient=True, ready=None):
        assert_silent(lab, relay, task, start)
        assert_ended(lab, task, delivery="unknown", reason=reason)
        assert_no_text_kept(lab)
        assert relay.said(start) == []


def test_an_uncertain_answer_ends_when_the_owner_rejects_the_session(lab, relay):  # noqa: F811
    """22 with a running Client: the access ends under the open recovery."""
    relay.on(answer, cut, times=None)
    with worker_client(lab, "before"):
        task = finished(lab)
        release(lab)
        wait_until(relay.answers, 30)
        owner(lab, "sessions", "reject", "workers", launched(lab, task)["session"])
        relay.clear()
        start = relay.now()
        assert_silent(lab, relay, task, start)
        assert_ended(lab, task, delivery="unknown", reason="access_lost")
        assert_no_text_kept(lab)


def test_a_draft_ends_when_the_worker_leaves(lab, relay):  # noqa: F811
    """23. The Board refused the answer. The worker leaves before that is repaired."""
    with worker_client(lab, "before", impatient=True):
        task = finished(lab)
        relay.on(answer, refuse("board_ack_required"))
        # The repair can't read the Board as long as this holds.
        relay.on(lambda seen: relay.by_worker(seen) and seen.reads("/board"), refuse("unavailable", 503), times=None)
        release(lab)
        wait_until(relay.answers, 30)
        owner(lab, "sessions", "leave", "workers", launched(lab, task)["session"], task["room_id"])
        relay.clear()
        start = relay.now()
        assert_silent(lab, relay, task, start)
        assert_ended(lab, task, delivery="refused", reason="left_room")
        assert_no_text_kept(lab)


# --- 25: something else has the key ---------------------------------------------------------------


def test_an_answer_whose_key_is_taken_here_changes_nothing(lab, relay):  # noqa: F811
    """25."""
    with worker_client(lab, "before", impatient=True):
        task = finished(lab)
        as_worker(lab, task, key(task), "Something else")
        (other,) = relay.said()
        original, room = operation(lab, other.operation), spoken(lab)
        start = relay.now()
        release(lab)
        assert_ended(lab, task, delivery="refused", reason="key_mismatch")
        time.sleep(3)
        assert relay.said(start) == [], "a taken key is no proof, and nobody may be told that it is"
        assert operation(lab, other.operation) == original and spoken(lab) == room
        assert_no_text_kept(lab)


# --- 34 to 37: the Server refuses -----------------------------------------------------------------


def failure_notice(lab, relay, task):  # noqa: F811
    """The one message that tells the lead of a refused answer."""
    def found():
        return [row for row in sent(lab, task).values() if row["client_message_id"] != key(task)]

    wait_until(found, 45)
    time.sleep(3)
    (row,) = found()
    assert row["mention_member_id"] == lab.leader and f"#{task['task_number']}" in row["text"]
    assert "FIRST" not in row["text"] and launched(lab, task)["session"] not in row["text"]
    assert "interrupted" not in row["text"], "there was an answer, so nothing was interrupted"
    assert {seen.key for seen in relay.others()} == {row["client_message_id"]}
    return row


def test_a_conflict_at_the_server_is_told_once_under_another_key(lab, relay):  # noqa: F811
    """34. Another message has the key, so nobody may claim that the answer arrived. The conflict
    names no reason. One about an old Board is repaired like 29 and 30."""
    with worker_client(lab, "before", impatient=True):
        task = finished(lab)
        request(relay, "POST", f"/rooms/{task['room_id']}/messages",
                {"client_message_id": key(task), "text": "Something else"}, worker_token(lab, task))
        release(lab)
        failure_notice(lab, relay, task)
        (post,) = relay.answers()
        assert post.error["code"] == "conflict" and "reason" not in post.error
        assert len(relay.others()) == 1
        assert sent(lab, task)[key(task)]["text"] == "Something else"
        assert_ended(lab, task, delivery="refused", reason="server_conflict", notice="sent")
        assert_no_text_kept(lab)
        assert_next_answer(lab, relay, task)


def test_a_refused_answer_is_told_once_even_if_the_notice_is_repeated(lab, relay):  # noqa: F811
    """35. The reply to the notice gets lost."""
    def lost(handler, seen):
        handler.fetch(seen)

    with worker_client(lab, "before", impatient=True):
        task = finished(lab)
        relay.on(answer, refuse("invalid_request", 422))
        relay.on(lambda seen: relay.by_worker(seen) and seen.message and not seen.answer, lost)
        release(lab)
        failure_notice(lab, relay, task)
        assert_ended(lab, task, delivery="refused", reason="invalid_request", notice="sent")
        assert len(relay.answers()) == 1
        assert len(relay.others()) > 1 and len({seen.raw for seen in relay.others()}) == 1
        assert key(task) not in sent(lab, task)
        assert_no_text_kept(lab)
        assert_next_answer(lab, relay, task)


def test_a_refusal_after_an_uncertain_send_claims_no_failure(lab, relay):  # noqa: F811
    """36."""
    with worker_client(lab, "before", impatient=True):
        task = finished(lab)
        relay.on(answer, cut)
        relay.on(answer, refuse("invalid_request", 422))
        release(lab)
        wait_until(lambda: len(relay.answers()) == 2, 60)
        time.sleep(3)
        assert len({seen.raw for seen in relay.answers()}) == 1 and len(relay.answers()) == 2
        assert relay.others() == [] and spoken(lab) == []
        assert_ended(lab, task, delivery="unknown", reason="invalid_request")
        assert_no_text_kept(lab)
        assert_next_answer(lab, relay, task)


def test_without_permission_a_refused_answer_is_only_told_to_the_owner(lab, relay):  # noqa: F811
    """37. The owner takes the permission back just before the refusal arrives."""
    with worker_client(lab, "before", impatient=True):
        task = finished(lab)
        relay.on(answer, first(lambda: lab.policy.rename(lab.root / "taken-back"), refuse("conflict")))
        release(lab)
        wait_until(relay.answers, 30)
        assert_ended(lab, task, delivery="refused", reason="server_conflict", notice="not_sent")
        time.sleep(3)
        assert len(relay.answers()) == 1 and relay.others() == [] and spoken(lab) == []
        assert_no_text_kept(lab)


# --- 48 and 50 to 52: the list itself --------------------------------------------------------------


def refused(lab, relay, kind="dsh"):  # noqa: F811
    """The shortest ending: the Server refuses the first answer for good."""
    task = finished(lab, kind)
    relay.on(answer, refuse("conflict"))
    release(lab, kind)
    entry = assert_ended(lab, task, delivery="refused", reason="server_conflict", notice="sent")
    return task, entry


def test_the_same_task_number_in_two_rooms_gives_two_entries(lab, relay):  # noqa: F811
    """48. Each room has its own permission, and both share the journal of the profile."""
    with worker_client(lab, "one", impatient=True):
        here, first_entry = refused(lab, relay)
    with lab.dev.daemon():
        def lead(method, **params):
            return asyncio.run(call(lab.dev.socket_path, lab.dev.binding_key, method, params))

        room = lead("create_room", name="Second", visibility="public", rules="Review only.")["room_id"]
        lead("ack_board", room_id=room, version=lead("get_board", room_id=room)["version"])
        policy = lab.root / "second-policy.json"
        subprocess.run(
            [sys.executable, "-m", "teamup_client.main", "workers", "authorize", "--config", lab.dev.config_path,
             "--install", "workers", "--lead", "desktop", "test-agent", "--room", room, "--workspace",
             lab.root / "workspace", "--homes", lab.root, "--allow", "codex", "--output", policy],
            env=minimal_env({"PYTHONPATH": CLIENT_PYTHONPATH, "PATH": str(lab.root / "bin")},
                            home=lab.dev.config_path.parent), stdout=subprocess.DEVNULL, timeout=30, check=True)

    def call_there(method, **params):
        return lead(method, room_id=room, **params)

    def create_there(kind):
        return call_there("create_task", title=f"[spawn:{kind}] Review", description="test task marker",
                          client_task_id="second-room")

    other = SimpleNamespace(**{**vars(lab), "policy": policy, "call": call_there, "create": create_there})
    with worker_client(other, "two", impatient=True):
        there = finished(other, "codex")
        assert there["task_number"] == here["task_number"] and there["room_id"] != here["room_id"]
        relay.on(answer, refuse("conflict"))
        release(other, "codex")

        def entries():
            return status(lab)["endings"]

        wait_until(lambda: len(entries()) == 2 and entries()[0]["notice"] == "sent", 45)
        new, old = entries()
        assert old == first_entry
        assert (new["room_id"], new["task_id"]) == (there["room_id"], there["task_id"])
        assert (old["room_id"], old["task_id"]) == (here["room_id"], here["task_id"])
        assert new["turn"] != old["turn"] and status(lab)["endings_total"] == 2
        assert len(lines(lab)) == 2


def test_an_ending_survives_a_restart_and_is_reported_once(lab, relay):  # noqa: F811
    """50."""
    with worker_client(lab, "before", impatient=True):
        task, entry = refused(lab, relay)
    start = relay.now()
    with worker_client(lab, "after", impatient=True):
        time.sleep(3)
        answer_now = status(lab)
        assert answer_now["endings"] == [entry] and answer_now["endings_total"] == 1
        assert len(lines(lab, task)) == 1
        assert relay.said(start) == []


def test_only_the_newest_hundred_endings_are_shown_and_all_are_counted(lab, relay):  # noqa: F811
    """51."""
    with worker_client(lab, "before", impatient=True):
        task = lab.create("dsh")
        wait_until(lambda: settled(lab, task), 30)
        relay.on(answer, refuse("conflict"), times=None)
        member = launched(lab, task)["member"]
        for number in range(101):
            mention(lab, member, f"mention-{number}")
        with journal(lab) as db:
            def handled():
                return db.execute("SELECT count(*) FROM replies WHERE state NOT IN ('queued', 'running')").fetchone()[0]

            wait_until(lambda: handled() == 101, 300)
            events = [event for (event,) in db.execute("SELECT event FROM replies ORDER BY event")]
        wait_until(lambda: status(lab)["endings_total"] == 101, 30)
        shown = status(lab)["endings"]
        assert [entry["event"] for entry in shown] == events[:0:-1], "not the newest hundred, newest first"
        times = [entry["ended_at"] for entry in shown]
        assert times == sorted(times, reverse=True)


def test_the_owner_sees_the_endings_without_the_worker_option(lab, relay):  # noqa: F811
    """52."""
    with plain_client(lab, "empty"):
        assert {name: status(lab)[name] for name in ("endings", "endings_total")} == {
            "endings": [], "endings_total": 0}
    with worker_client(lab, "before", impatient=True):
        _, entry = refused(lab, relay)
    with plain_client(lab, "plain"):
        answer_now = status(lab)
        assert answer_now["endings"] == [entry] and answer_now["endings_total"] == 1

