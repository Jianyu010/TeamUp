"""A worker's finished answer survives, an unfinished one is reported (#1003).

docs/modules/managed-workers.md, "A finished answer is delivered, an unfinished one is reported".
The numbers are the rows of its table. Requests are counted at the relay, apart from the messages
in the room. How a recovery that ends without delivery looks is in test_worker_answer_endings.py.
"""

import os
import time

import pytest
from _worker_answers import (
    _lab,  # noqa: F401 - the fixture behind lab
    as_worker,
    assert_delivered_once,
    assert_ended,
    assert_next_answer,
    assert_no_text_kept,
    assert_private,
    confirm,
    copy,
    cut,
    drafts,
    endings,
    finished,
    first,
    forget_receipts,
    forward,
    hold_reply,
    key,
    kill,
    lab,  # noqa: F401 - the fixture
    last_words,
    later,
    lose_reply,
    messages_at,
    new_board,
    older_client,
    operation,
    refuse,
    relay,  # noqa: F401 - the fixture
    release,
    request,
    settled,
    spoken,
    swallow,
    two,  # noqa: F401 - the fixture
    unreadable,
    unsent,
    worker_token,
)
from test_worker_client_loss import (
    assert_groups_stopped,
    held,
    turns,
    wait_until,
)
from test_worker_notice_recovery import (
    ask,
    hold_next,
    launched,
    marks,
    notices,
    said,
    sent,
)
from test_worker_notice_recovery import client as worker_client

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX worker supervisor")


def answer(seen):
    return seen.answer


def quiet(seconds=3):
    """Long enough for a second try: the supervisor's long waits take one second here."""
    time.sleep(seconds)


def assert_one_operation(posts):
    """Every request was the stored one, unchanged."""
    assert posts, "the answer was never sent"
    assert len({seen.raw for seen in posts}) == 1, "a repeated request differs from the first one"


def assert_place_used(lab, task, name):  # noqa: F811
    """No refund: the only place stays taken."""
    extra = lab.create("dsh")
    wait_until(lambda: ("duplicate_or_quota", extra["task_number"], None) in said(lab, name))
    assert launched(lab, task)["task"] == task["task_id"]


# --- 01 to 04, 54, 55 and 57: no answer was saved ------------------------------------------------


def before_a_process(relay):  # noqa: F811
    """The worker's last look at its task before a CLI starts never comes back."""
    relay.on(lambda seen: relay.by_worker(seen) and seen.reads(r"/tasks/[0-9a-f-]{36}"), swallow)


def test_killed_before_the_process_starts_the_lead_gets_one_notice(lab, relay):  # noqa: F811
    """01, the first turn. The same at a later turn is 54."""
    home = lab.root / "dsh"
    before_a_process(relay)
    with worker_client(lab, "before") as proc:
        task = lab.create("dsh")
        wait_until(lambda: not relay.rules, 30)
        assert launched(lab, task)["member"] and turns(home) == 1  # Only the identity probe ran.
        kill(proc)
    with worker_client(lab, "after", impatient=True):
        wait_until(lambda: notices(lab, task) == [key(task)], 30)
        assert sent(lab, task)[key(task)]["mention_member_id"] == lab.leader
        quiet()
        assert len(spoken(lab)) == 1 and relay.answers() == []
        assert turns(home) == 1
        assert_place_used(lab, task, "after")


def test_killed_before_the_process_of_a_later_turn_the_lead_gets_one_notice(lab, relay):  # noqa: F811
    """54."""
    home = lab.root / "dsh"
    with worker_client(lab, "before") as proc:
        task = lab.create("dsh")
        wait_until(lambda: settled(lab, task), 30)
        before_a_process(relay)
        event = ask(lab, task, "one")
        wait_until(lambda: not relay.rules, 30)
        assert marks(lab, task) == {event: "running"} and launched(lab, task)["pid"] is None
        kill(proc)
    with worker_client(lab, "after", impatient=True):
        wait_until(lambda: notices(lab, task) == [f"wake-{event}"], 30)
        assert sent(lab, task)[f"wake-{event}"]["mention_member_id"] == lab.leader
        assert turns(home) == 2
        assert_next_answer(lab, relay, task)
        assert notices(lab, task) == [f"wake-{event}"]
        assert_place_used(lab, task, "after")


def test_a_mark_that_an_older_client_left_is_retired_in_silence(lab, relay):  # noqa: F811
    """55. The turn has no record of the newer Client, so nobody can say what became of it."""
    home = lab.root / "dsh"
    with worker_client(lab, "newer"):
        task = lab.create("dsh")
        wait_until(lambda: settled(lab, task), 30)
    before_a_process(relay)
    with older_client(lab, "older") as proc:
        event = ask(lab, task, "one")
        wait_until(lambda: not relay.rules, 30)
        assert marks(lab, task) == {event: "running"}
        kill(proc)
    start = relay.now()
    with worker_client(lab, "after", impatient=True):
        wait_until(lambda: marks(lab, task) == {event: "blocked"})
        quiet()
        assert relay.said(start) == []
        assert last_words(lab, task) == ["running_without_process"]
        assert endings(lab, task) == []
        assert turns(home) == 2
        assert_next_answer(lab, relay, task)


@pytest.mark.parametrize("member", ["no_member", "member"])
def test_a_first_launch_that_an_older_client_only_reserved_is_retired_in_silence(lab, relay, member):  # noqa: F811
    """57. Without a record nobody can say what became of it. Its place stays used."""
    home = lab.root / "dsh"
    if member == "member":
        before_a_process(relay)
    else:
        # The lead's look at the new task, right before the first CLI starts.
        relay.on(lambda seen: seen.token == relay.leader and seen.reads(r"/tasks/[0-9a-f-]{36}"), swallow)
    with older_client(lab, "older") as proc:
        # The lead creates it from elsewhere, so only the supervisor reads it through the relay.
        room = lab.call("get_board")["room_id"]
        task = request(relay, "POST", f"/rooms/{room}/tasks", {
            "client_task_id": "from-elsewhere", "title": "[spawn:dsh] Review", "description": "test task marker"})
        wait_until(lambda: not relay.rules, 30)
        left = launched(lab, task)
        assert left["state"] == "starting" and left.get("pid") is None
        assert (left["member"] is not None) == (member == "member")
        kill(proc)
    ran, start = turns(home), relay.now()
    with worker_client(lab, "after", impatient=True):
        wait_until(lambda: "running_without_process" in last_words(lab, task))
        quiet()
        assert relay.said(start) == [] and spoken(lab) == []
        assert endings(lab, task) == []
        assert turns(home) == ran
        assert_place_used(lab, task, "after")
    with worker_client(lab, "again", impatient=True):
        quiet()
        assert last_words(lab, task) == ["running_without_process"], "the same launch was reported again"
        assert relay.said(start) == [] and turns(home) == ran


def test_killed_before_a_member_exists_nobody_speaks_for_the_worker(lab, relay):  # noqa: F811
    """02. The room hears nothing, so the owner has to."""
    home = lab.root / "dsh"
    (home / "hold").write_text("1")
    with worker_client(lab, "before") as proc:
        task = lab.create("dsh")
        held(home)
        kill(proc)
    with worker_client(lab, "after", impatient=True):
        wait_until(lambda: "interrupted_without_member" in last_words(lab, task))
        quiet()
        assert_ended(lab, task, kind="interruption_notice", delivery="never_sent", reason="no_member",
                     line="interrupted_without_member")
        assert relay.said() == [] and spoken(lab) == [] and turns(home) == 1


def test_killed_before_the_answer_is_finished_only_the_notice_goes_out(lab, relay):  # noqa: F811
    """03."""
    home = lab.root / "dsh"
    (home / "hold").write_text("2")
    with worker_client(lab, "before") as proc:
        task = lab.create("dsh")
        held(home)
        deadline = time.monotonic() + 2
        kill(proc)
        assert_groups_stopped([home], deadline)
    with worker_client(lab, "after", impatient=True):
        wait_until(lambda: notices(lab, task) == [key(task)], 30)
        quiet()
        assert len(spoken(lab)) == 1 and relay.answers() == []
        assert turns(home) == 2


@pytest.mark.parametrize("delivery", ["never_sent", "refused", "unknown"])
def test_a_notice_whose_key_is_taken_is_not_sent(lab, relay, delivery):  # noqa: F811
    """04. Something else already went out under the key of the interrupted turn. This Client knows
    that itself, or only the Server does, at the first try or after one that nobody answered."""
    home = lab.root / "dsh"
    with worker_client(lab, "before") as proc:
        task = lab.create("dsh")
        wait_until(lambda: settled(lab, task), 30)
        hold_next(home)
        event = ask(lab, task, "one")
        held(home)
        if delivery == "never_sent":
            as_worker(lab, task, f"wake-{event}", "Something else", wake_event_id=event)
        kill(proc)

    def take():
        request(relay, "POST", f"/rooms/{task['room_id']}/messages",
                {"client_message_id": f"wake-{event}", "text": "Something else"}, worker_token(lab, task))

    if delivery == "refused":
        take()
    elif delivery == "unknown":
        relay.on(lambda seen: seen.message and relay.by_worker(seen), first(take, cut))
    start = relay.now()
    with worker_client(lab, "after", impatient=True):
        wait_until(lambda: "interrupted_conflict" in last_words(lab, task), 30)
        quiet()
        reason = "key_mismatch" if delivery == "never_sent" else "server_conflict"
        assert_ended(lab, task, kind="interruption_notice", delivery=delivery, reason=reason, event=event,
                     line="interrupted_conflict")
        posts = relay.said(start)
        assert len(posts) == {"never_sent": 0, "refused": 1, "unknown": 2}[delivery]
        assert len({seen.raw for seen in posts}) <= 1, "a repeated notice differs from the first one"
        assert sent(lab, task)[f"wake-{event}"]["text"] == "Something else"
        assert len(spoken(lab)) == 3  # The first answer, the question and the other message.
        assert turns(home) == 3


# --- 05 to 09 and 56: the Client or the connection breaks while a finished answer is sent ---------


@pytest.mark.parametrize("turn", ["first", "later"])
def test_the_answer_the_server_never_received_is_delivered_once_after_a_restart(lab, relay, turn):  # noqa: F811
    """05 and 08."""
    home = lab.root / "dsh"
    with worker_client(lab, "before") as proc:
        if turn == "first":
            task = finished(lab)
            name, word = key(task), "FIRST"
        else:
            task = lab.create("dsh")
            wait_until(lambda: settled(lab, task), 30)
            name, word = f"wake-{later(lab, task, 'one')}", "SECOND"
        start = relay.now()
        relay.on(answer, swallow)
        release(lab)
        wait_until(lambda: relay.answers(start), 30)
        kill(proc)
    ran, restarted = turns(home), relay.now()
    with worker_client(lab, "after", impatient=True):
        assert_delivered_once(lab, relay, task, name, word)
        assert_one_operation(relay.answers(start))
        assert len(relay.answers(restarted)) == 1 and turns(home) == ran
        assert_next_answer(lab, relay, task)


@pytest.mark.parametrize("turn", ["first", "later"])
def test_an_answer_that_only_the_queue_knows_is_recovered(lab, relay, turn):  # noqa: F811
    """56. Killed after the queue stored the answer and before the journal did: the journal is put
    back to the moment before. While the queue's row can't be read, nobody may decide anything."""
    home, saved = lab.root / "dsh", str(lab.dev.socket_path) + ".workers.sqlite3"
    with worker_client(lab, "before") as proc:
        if turn == "first":
            task = finished(lab)
            name, word = key(task), "FIRST"
        else:
            task = lab.create("dsh")
            wait_until(lambda: settled(lab, task), 30)
            name, word = f"wake-{later(lab, task, 'one')}", "SECOND"
        start = relay.now()
        copy(saved, lab.root / "journal")
        relay.on(answer, swallow)
        release(lab)
        wait_until(lambda: relay.answers(start), 30)
        kill(proc)
    copy(lab.root / "journal", saved)
    ((stored, _),) = drafts(lab)
    ran, restarted = turns(home), relay.now()
    with unreadable(lab, stored), worker_client(lab, "unreadable", impatient=True):
        quiet(5)
        assert relay.said(restarted) == [], "something went out on a guess"
        assert last_words(lab, task) == [] and not settled(lab, task), "the turn was given up"
        assert turns(home) == ran
    assert [identifier for identifier, _ in drafts(lab)] == [stored]
    with worker_client(lab, "after", impatient=True):
        assert_delivered_once(lab, relay, task, name, word)
        assert_one_operation(relay.answers(start))
        assert len(relay.answers(restarted)) == 1 and turns(home) == ran
        assert last_words(lab, task) == [] and endings(lab, task) == []
        assert_next_answer(lab, relay, task)


def test_the_answer_the_server_had_received_is_not_sent_again(lab, relay):  # noqa: F811
    """06 and 08. The Client was killed before it heard that the answer had arrived."""
    home = lab.root / "dsh"
    relay.on(answer, hold_reply)
    with worker_client(lab, "before") as proc:
        task = finished(lab)
        release(lab)
        wait_until(lambda: relay.answers() and relay.answers()[0].status == 200, 30)
        kill(proc)
    before = messages_at(relay, task)
    assert len(before) == 1
    with worker_client(lab, "after", impatient=True):
        wait_until(lambda: settled(lab, task), 60)
        quiet()
        assert spoken(lab) == before and relay.others() == []
        assert_one_operation(relay.answers())
        assert turns(home) == 2
        assert_next_answer(lab, relay, task)


def test_a_broken_connection_while_sending_is_recovered_without_a_restart(lab, relay):  # noqa: F811
    """07 and 08."""
    home = lab.root / "dsh"
    relay.on(answer, swallow)
    with worker_client(lab, "before", impatient=True) as proc:
        task = finished(lab)
        release(lab)
        wait_until(relay.answers, 30)
        relay.break_off()
        assert_delivered_once(lab, relay, task)
        assert_one_operation(relay.answers())
        assert proc.poll() is None and turns(home) == 2
        assert_next_answer(lab, relay, task)


def test_two_restarts_during_an_outage_then_recovery_deliver_the_answer_once(lab, relay):  # noqa: F811
    """09 and 08."""
    home = lab.root / "dsh"
    relay.on(answer, swallow)
    with worker_client(lab, "before") as proc:
        task = finished(lab)
        release(lab)
        wait_until(relay.answers, 30)
        kill(proc)
    relay.down()
    for name in ("offline-1", "offline-2"):
        with worker_client(lab, name, impatient=True, ready=False) as proc:
            quiet(1.5)
            kill(proc)
    assert len(drafts(lab)) == 1, "a restart during the outage lost the answer"
    relay.up()
    back = relay.now()
    with worker_client(lab, "after", impatient=True):
        assert_delivered_once(lab, relay, task)
        assert_one_operation(relay.answers())
        assert len(relay.answers(back)) == 1 and turns(home) == 2
        assert_next_answer(lab, relay, task)


# --- 10 and 44: the answer provably never left ----------------------------------------------------


def test_an_unsent_answer_goes_out_once_after_both_checks(lab, relay):  # noqa: F811
    """10 and 08. The reconnect alone is no reason to send."""
    home = lab.root / "dsh"
    with worker_client(lab, "before", impatient=True):
        task = unsent(lab, relay)
        back = relay.now()
        relay.up()
        assert_delivered_once(lab, relay, task)
        assert len(relay.answers()) == 1
        assert relay.checked(task, back, relay.seen.index(relay.answers()[0])), "sent without a look at the turn"
        assert turns(home) == 2
        assert_next_answer(lab, relay, task)


@pytest.mark.parametrize("read, error", [("/sync/capabilities", ("unavailable", 503)),
                                         ("/membership-state", ("forbidden", 403))], ids=["outage", "refusal"])
def test_a_failed_check_before_sending_keeps_the_answer_and_its_place(lab, relay, read, error):  # noqa: F811
    """44."""
    home = lab.root / "dsh"
    with worker_client(lab, "before", impatient=True):
        task = unsent(lab, relay)
        stored = drafts(lab)
        relay.on(lambda seen: relay.by_worker(seen) and seen.reads(read), refuse(*error), times=None)
        back = relay.now()
        relay.up()

        def refused():
            return [seen for seen in relay.seen[back:] if relay.by_worker(seen) and seen.reads(read)]

        wait_until(lambda: len(refused()) >= 2, 45)
        quiet()
        assert relay.answers() == [] and relay.others() == []
        assert drafts(lab) == stored, "the answer is gone or was marked as sent"
        assert launched(lab, task)["state"] == "starting"
        relay.clear()
        assert_delivered_once(lab, relay, task)
        assert len(relay.answers()) == 1 and turns(home) == 2


# --- 26 to 28: the receipt is already here --------------------------------------------------------


@pytest.mark.parametrize("then", ["live", "reconnect"])
def test_a_receipt_that_arrived_first_ends_the_sending(lab, relay, then):  # noqa: F811
    """26 and 27, both with 08."""
    home = lab.root / "dsh"

    def confirmed(handler, seen):
        lose_reply(handler, seen)
        confirm(lab, seen)
        if then == "reconnect":
            relay.down(keep=handler)

    relay.on(answer, confirmed)
    with worker_client(lab, "before", impatient=True):
        task = finished(lab)
        release(lab)
        wait_until(relay.answers, 30)
        if then == "reconnect":
            wait_until(lambda: relay.http is None)
            quiet(1)
            relay.up()
        wait_until(lambda: settled(lab, task), 60)
        quiet()
        assert len(relay.answers()) == 1
        assert_delivered_once(lab, relay, task)
        assert turns(home) == 2
        assert_next_answer(lab, relay, task)


def test_a_confirmed_answer_is_settled_after_a_restart_without_a_request(lab, relay):  # noqa: F811
    """28 and 08. The Server no longer has its receipt, so a repeat could not be recognized."""
    home = lab.root / "dsh"
    relay.on(answer, hold_reply)
    with worker_client(lab, "before") as proc:
        task = finished(lab)
        release(lab)
        wait_until(lambda: relay.answers() and relay.answers()[0].status == 200, 30)
        kill(proc)
    confirm(lab, relay.answers()[0])
    assert not settled(lab, task)
    forget_receipts(lab)
    with worker_client(lab, "after", impatient=True):
        wait_until(lambda: settled(lab, task), 30)
        quiet()
        assert len(relay.answers()) == 1 and relay.others() == []
        assert len(spoken(lab)) == 1 and turns(home) == 2
        assert_next_answer(lab, relay, task)


# --- 29 to 31, 33 and 45: the Board is in the way -------------------------------------------------


@pytest.mark.parametrize("code", ["board_read_required", "board_ack_required", "stale_board_version"])
def test_a_first_refusal_because_of_the_board_is_repaired_once(lab, relay, code):  # noqa: F811
    """29 and 30, and what 34 leaves out: a first conflict whose reason is the old Board. The Board
    changes just before the first request arrives."""
    home, versions = lab.root / "dsh", []
    refusal = refuse("conflict", reason=code) if code == "stale_board_version" else refuse(code)
    with worker_client(lab, "before", impatient=True):
        task = finished(lab)
        relay.on(answer, first(lambda: versions.append(new_board(relay, task)), refusal))
        release(lab)
        assert_delivered_once(lab, relay, task)
        quiet()
        refused, resent = relay.answers()
        assert resent.operation != refused.operation and resent.board == versions[0]
        assert (resent.key, resent.text) == (refused.key, refused.text)
        start, end = relay.seen.index(refused), relay.seen.index(resent)
        assert any(relay.by_worker(seen) and seen.reads("/board") for seen in relay.seen[start:end])
        assert relay.confirmed_boards(start) == relay.confirmed_boards(start)[:1] == versions
        assert relay.checked(task, start, end), "sent again without a look at the turn"
        assert turns(home) == 2 and drafts(lab) == []


def test_an_unsent_answer_never_goes_out_for_an_old_board(lab, relay):  # noqa: F811
    """31."""
    home = lab.root / "dsh"
    with worker_client(lab, "before", impatient=True):
        task = unsent(lab, relay)
        ((stored, _),) = drafts(lab)
        version = new_board(relay, task)
        back = relay.now()
        relay.on(answer, first(lambda: kept.extend(drafts(lab)), forward))
        kept = []
        relay.up()
        assert_delivered_once(lab, relay, task)
        (only,) = relay.answers()
        assert only.board == version and only.operation != stored
        assert [name for name, _ in kept] == [only.operation], "the old draft was lost or kept twice"
        assert relay.confirmed_boards(back) == [version]
        assert drafts(lab) == [] and turns(home) == 2


def test_an_answer_that_arrived_before_the_board_changed_is_confirmed(lab, relay):  # noqa: F811
    """33 and 08."""
    home, versions, kept = lab.root / "dsh", [], []

    def committed(handler, seen):
        lose_reply(handler, seen)
        versions.append(new_board(relay, task))

    with worker_client(lab, "before", impatient=True):
        task = finished(lab)
        relay.on(answer, committed)
        relay.on(answer, first(lambda: kept.append(drafts(lab)), forward), times=None)
        release(lab)
        wait_until(lambda: settled(lab, task), 60)
        quiet()
        posts = relay.answers()
        assert_one_operation(posts)
        assert len(posts) > 1 and posts[-1].status == 200
        assert all([name for name, _ in rows] == [posts[0].operation] for rows in kept), "the draft was not kept"
        # The Board could only be confirmed because the answer had given up its place.
        assert relay.confirmed_boards(relay.seen.index(posts[0])) == versions
        assert relay.others() == [] and len(spoken(lab)) == 1
        assert turns(home) == 2
        assert_next_answer(lab, relay, task)


@pytest.mark.parametrize("proof", ["proof", "no_proof"])
def test_only_the_servers_proof_allows_a_new_request_after_an_uncertain_one(lab, relay, proof):  # noqa: F811
    """45. Without the exact reason nothing replaces the first request and nobody is told."""
    home, versions = lab.root / "dsh", []

    def without_reason(handler, seen):
        body = handler.fetch(seen)
        body.get("error", {}).pop("reason", None)
        handler.give(seen, seen.status, body)

    with worker_client(lab, "before", impatient=True):
        task = finished(lab)
        relay.on(answer, first(lambda: versions.append(new_board(relay, task)), cut))
        if proof == "no_proof":
            relay.on(answer, without_reason, times=None)
        release(lab)
        wait_until(lambda: any((seen.error or {}).get("code") == "conflict" for seen in relay.answers()), 60)
        lost = relay.answers()[0]
        if proof == "no_proof":
            quiet(5)
            assert_one_operation(relay.answers())
            assert relay.others() == [] and spoken(lab) == []
            assert [name for name, _ in drafts(lab)] == [lost.operation]
            return
        assert_delivered_once(lab, relay, task)
        *repeated, last = relay.answers()
        assert_one_operation(repeated)
        assert repeated[-1].error == {**repeated[-1].error, "code": "conflict", "reason": "stale_board_version"}
        assert last.operation != lost.operation and last.board == versions[0]
        assert (last.key, last.text) == (lost.key, lost.text)
        assert set(relay.confirmed_boards(relay.seen.index(lost))) == set(versions)
        proven = relay.seen.index(repeated[-1])
        assert relay.seen.index(next(seen for seen in relay.seen if seen.kind == "acknowledge_board"
                                     and seen.board == versions[0])) < proven
        assert relay.checked(task, proven, relay.seen.index(last)), "sent again without a look at the turn"
        assert drafts(lab) == [] and turns(home) == 2


# --- 40 and 42 -----------------------------------------------------------------------------------


def test_an_older_client_leaves_an_uncertain_answer_alone(lab, relay):  # noqa: F811
    """40. It can't decide about it, and it doesn't pretend to."""
    relay.on(answer, swallow)
    with worker_client(lab, "before") as proc:
        task = finished(lab)
        release(lab)
        wait_until(relay.answers, 30)
        kill(proc)
    stored = drafts(lab)
    assert [name for name, _ in stored] == [relay.answers()[0].operation]
    start = relay.now()
    with older_client(lab, "older"):
        quiet()
        relay.break_off()
        quiet()
        assert relay.said(start) == [] and spoken(lab) == []
        assert drafts(lab) == stored
        assert operation(lab, stored[0][0])["receipt"] is None
        about = [row for row in said(lab, "older") if row[1] == task["task_number"]]
        assert about == [], "the older Client claims to know something"


def test_no_recovery_surface_shows_an_answer_or_a_session(lab, two, relay):  # noqa: F811
    """42. One answer that is delivered late and one that is refused for good."""
    with worker_client(lab, "before") as proc:
        delivered = finished(lab)
        relay.on(answer, swallow)
        release(lab)
        wait_until(relay.answers, 30)
        kill(proc)
    with worker_client(lab, "after", impatient=True):
        assert_delivered_once(lab, relay, delivered)
        refused = finished(lab, "codex")
        relay.on(answer, refuse("conflict"))
        release(lab, "codex")
        wait_until(lambda: relay.others(), 45)
        assert_private(lab, delivered, refused)
    with worker_client(lab, "again", impatient=True):
        assert_private(lab, delivered, refused)
    assert_no_text_kept(lab)

