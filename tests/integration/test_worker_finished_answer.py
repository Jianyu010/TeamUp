"""A worker's finished answer is delivered, and a finished one is never reported as interrupted (#1003).

docs/modules/managed-workers.md, "A finished answer is delivered". Each case is one row of its
table, in its order; the last two are the checks that are easy to miss. The Client, the Server and
the journal are real. A relay in front of the Server loses connections, requests and replies, and
only the native CLI is a stand-in. The supervisor's 30 seconds take one, and the seven days pass
by moving the saved time back.
"""

import os
import sqlite3
import time
from contextlib import ExitStack, closing, contextmanager
from threading import Event
from types import SimpleNamespace

import pytest
from _worker_answers import (
    _lab,  # noqa: F401 - the fixture behind lab
    answer_lines,
    answer_text,
    assert_delivered_once,
    assert_given_up_once,
    assert_next_answer,
    assert_no_text_kept,
    assert_one_operation,
    assert_private,
    confirm,
    cut,
    drafts,
    finished,
    first,
    forward,
    held_in,
    hold_reply,
    key,
    kill,
    lab,  # noqa: F401 - the fixture
    later,
    lines_for,
    lose_reply,
    make_older,
    mark_log,
    messages_at,
    new_board,
    older_and_unwritable,
    older_client,
    pending_answer,
    plain_client,
    quiet,
    refuse,
    relay,  # noqa: F401 - the fixture
    release,
    request,
    save_a_lease_of_its_app,
    settled,
    spoken,
    swallow,
    tables,
    unsent,
    wait_for,
    worker_client,
    worker_token,
)
from teamup_core._room_changes import rotate_generation
from test_worker_client_loss import messages, turns, wait_until
from test_worker_notice_recovery import (
    ask,
    journal,
    launched,
    launched_state,
    marks,
    notices,
    sent,
)

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX worker supervisor")

WEEK = 8 * 86400  # The saved answer is made older than the seven days.


def answer(seen):
    return seen.answer


def rotate(db_path):
    """The Server's generation turns, as a restored Server has it."""
    with closing(sqlite3.connect(db_path, autocommit=True, timeout=5)) as db:
        rotate_generation(db)


def assert_redacted_line(lab, line, task):  # noqa: F811
    for secret in (str(lab.root), lab.dev.binding_key, launched(lab, task)["session"], "FIRST", "SECOND"):
        assert secret not in line, line


# --- 1 to 5: the Client, the connection or the Server is in the way -------------------------------


@pytest.mark.parametrize("turn", ["first", "later"])
def test_the_answer_the_server_never_received_is_delivered_once_after_a_restart(lab, relay, turn):  # noqa: F811
    """1. The Client is killed while it sends an answer the Server never received."""
    home = lab.root / "dsh"
    with worker_client(lab, "before") as proc:
        task, name, word = pending_answer(lab, turn)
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
        wait_until(lambda: list(marks(lab, task).values()) == ["sent"] * (turn == "later"))
        assert_no_text_kept(lab, task)
        assert_next_answer(lab, relay, task)


@pytest.mark.parametrize("turn", ["first", "later"])
def test_the_answer_the_server_had_received_is_not_sent_again(lab, relay, turn):  # noqa: F811
    """2. The same, but the Server had received it. The mention is still marked as running at that moment."""
    home = lab.root / "dsh"
    with worker_client(lab, "before") as proc:
        task, name, word = pending_answer(lab, turn)
        start = relay.now()
        relay.on(answer, hold_reply)
        release(lab)
        wait_until(lambda: relay.answers(start) and relay.answers(start)[0].status == 200, 30)
        kill(proc)
    assert launched(lab, task)["pid"] is None
    assert list(marks(lab, task).values()) == ["running"] * (turn == "later")
    before, ran = messages_at(relay, task), turns(home)
    assert [word in row["text"] for row in before if row["client_message_id"] == name] == [True]
    with worker_client(lab, "after", impatient=True):
        # The Server is asked about the answer and not sent it again, and the mention gets its final state.
        wait_until(lambda: "running" not in marks(lab, task).values(), 30)
        assert list(marks(lab, task).values()) == ["sent"] * (turn == "later")
        quiet()
        assert spoken(lab) == before and relay.others() == []
        assert_one_operation(relay.answers(start))
        assert turns(home) == ran
        assert_next_answer(lab, relay, task)
        assert_no_text_kept(lab, task)


def test_a_broken_connection_while_sending_is_recovered_without_a_restart(lab, relay):  # noqa: F811
    """3. The connection breaks during the send and the Client keeps running."""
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
        assert_no_text_kept(lab, task)
        assert_next_answer(lab, relay, task)


@pytest.mark.parametrize("what", ["server_away", "board_changed"])
def test_the_server_away_or_a_new_board_as_the_turn_ends_delivers_the_answer_once(lab, relay, what):  # noqa: F811
    """4. The Server is away, or the Board changes, just as the turn ends."""
    home = lab.root / "dsh"
    with worker_client(lab, "before", impatient=True):
        if what == "server_away":
            task = unsent(lab, relay)
            relay.up()
        else:
            task = finished(lab)
            versions = []
            relay.on(answer, first(lambda: versions.append(new_board(relay, task)), forward))
            release(lab)
            wait_until(lambda: versions, 30)
        assert_delivered_once(lab, relay, task)
        quiet()
        assert turns(home) == 2, "the turn ran more than once"
        assert_no_text_kept(lab, task)
        assert_next_answer(lab, relay, task)


def test_two_restarts_during_an_outage_then_recovery_deliver_the_answer_once(lab, relay):  # noqa: F811
    """5. Two restarts during an outage. A later mention waits and is then answered."""
    home = lab.root / "dsh"
    relay.on(answer, swallow)
    with worker_client(lab, "before") as proc:
        task = finished(lab)
        release(lab)
        wait_until(relay.answers, 30)
        kill(proc)
    relay.down()
    # The lead asks again while no Client can hear it.
    request(relay, "POST", f"/rooms/{task['room_id']}/messages",
            {"client_message_id": "two", "text": "follow-up marker",
             "mention_member_id": launched(lab, task)["member"]})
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
        assert_no_text_kept(lab, task)
        wait_until(lambda: len(marks(lab, task)) == 1 and "sent" in marks(lab, task).values(), 30)
        (event,) = marks(lab, task)
        assert "SECOND" in sent(lab, task)[f"wake-{event}"]["text"]
        assert turns(home) == 3, "the mention that waited was answered more than once"


# --- 6 and 7: the answer is not saved -------------------------------------------------------------


def test_killed_before_the_answer_is_saved_only_the_notice_goes_out(lab, relay):  # noqa: F811
    """6. The Client is killed before the answer is saved."""
    home = lab.root / "dsh"
    with worker_client(lab, "before") as proc:
        task = finished(lab)  # The CLI has its answer and has not given it to the Client.
        kill(proc)
    with worker_client(lab, "after", impatient=True):
        wait_until(lambda: notices(lab, task) == [key(task)], 30)
        quiet()
        assert len(spoken(lab)) == 1 and relay.answers() == []
        assert turns(home) == 2


def test_nothing_is_sent_before_the_journal_write_succeeds(lab, relay):  # noqa: F811
    """7. The journal cannot be written when the turn ends, and can be again later."""
    home = lab.root / "dsh"
    with worker_client(lab, "before", impatient=True):
        task = lab.create("dsh")
        wait_until(lambda: settled(lab, task), 30)
        event = later(lab, task, "one")
        with journal(lab) as db:
            db.execute("CREATE TRIGGER refuse BEFORE UPDATE ON launches WHEN OLD.pid IS NOT NULL "
                       "AND NEW.pid IS NULL BEGIN SELECT RAISE(ABORT, 'private-journal-value'); END")
        waiting = ask(lab, task, "two")
        start = relay.now()
        release(lab)
        quiet(3)  # More than two tries, one second apart.
        assert relay.said(start) == [], "something was sent before the journal was written"
        assert turns(home) == 3, "a later mention started before the answer was settled"
        with journal(lab) as db:
            db.execute("DROP TRIGGER refuse")
        assert_delivered_once(lab, relay, task, f"wake-{event}", "SECOND")
        wait_until(lambda: f"wake-{waiting}" in sent(lab, task), 30)
        assert "SECOND" in sent(lab, task)[f"wake-{waiting}"]["text"]
        assert turns(home) == 4
        assert_no_text_kept(lab, task)


# --- 8 to 10: the answer is given up --------------------------------------------------------------


@pytest.mark.parametrize("what", ["permission_taken_back", "task_closed", "lead_left"])
def test_nothing_is_sent_once_the_answer_may_no_longer_go_out(lab, relay, what):  # noqa: F811
    """8. Before the next attempt the permission is withdrawn, the task is closed or the lead leaves."""
    with worker_client(lab, "before", impatient=True):
        task = finished(lab)
        relay.on(answer, swallow)
        release(lab)
        wait_until(relay.answers, 30)
        text = answer_text(lab, task, "FIRST")
        wait_for(lambda: "journal" in held_in(lab, text), "the answer was not saved in the journal", 10)
        assert held_in(lab, text) == ["queue", "journal"]
        relay.down()  # Every attempt from now on gets no answer.
        quiet(1.5)
        mark = mark_log(lab, "before")
        if what == "permission_taken_back":
            lab.policy.unlink()
        elif what == "task_closed":
            request(relay, "POST", f"/rooms/{task['room_id']}/tasks/{task['task_id']}/finish")
        else:
            request(relay, "POST", f"/rooms/{task['room_id']}/leave")
        back = relay.now()
        relay.up()
        wait_for(lambda: held_in(lab, text) == [], "the text stays in a file", 30)
        quiet()
        assert relay.said(back) == [], "something was sent"
        # One line about the answer that is given up. A line about something else, such as the
        # launch's own `active`, is none of this case's business; the same news twice is a fault.
        lines = answer_lines(lab, task, "before", mark)
        assert len(lines) == 1, lines
        assert_redacted_line(lab, lines[0], task)


@pytest.mark.parametrize("outcome", ["never_reached", "reached", "confirmed"])
def test_killed_while_giving_the_answer_up_never_sends_it_afterwards(lab, relay, outcome):  # noqa: F811
    """9. The Client is killed while it gives an answer up, after the queue and before the journal write."""
    home = lab.root / "dsh"
    if outcome == "confirmed":
        relay.on(answer, hold_reply)
        with worker_client(lab, "before") as proc:
            task = finished(lab)
            release(lab)
            wait_until(lambda: relay.answers() and relay.answers()[0].status == 200, 30)
            confirm(lab, relay.answers()[0])  # The queue has the receipt; the journal has the text.
            kill(proc)
        text = answer_text(lab, task, "FIRST")
        assert held_in(lab, text) == ["journal"], f"the answer is in {held_in(lab, text)}"
        before, restarted = messages_at(relay, task), relay.now()
        with worker_client(lab, "after", impatient=True):
            wait_for(lambda: held_in(lab, text) == [], "the confirmed answer stays in the journal", 30)
            quiet()
            assert relay.said(restarted) == [], "a message went out for an answer the Client had confirmed"
            assert spoken(lab) == before and turns(home) == 2
            assert_next_answer(lab, relay, task)
        return
    relay.on(answer, cut if outcome == "never_reached" else lose_reply)
    with worker_client(lab, "before", impatient=True) as proc:
        task = finished(lab)
        release(lab)
        wait_until(relay.answers, 30)
        text = answer_text(lab, task, "FIRST")
        wait_for(lambda: "journal" in held_in(lab, text), "the answer was not saved in the journal", 10)
        with older_and_unwritable(lab, "FIRST", WEEK):
            wait_for(lambda: drafts(lab) == [], "the queue has not given the answer up", 30)
            kill(proc)
            assert held_in(lab, text) == ["journal"], "the journal write had already happened"
    before, restarted = messages_at(relay, task), relay.now()
    with worker_client(lab, "after", impatient=True):
        assert_given_up_once(lab, relay, task, f"answer-{task['task_id']}")
        quiet()
        assert held_in(lab, text) == []
        assert relay.answers(restarted) == [], "the answer was sent after the restart"
        assert spoken(lab) == before + [sent(lab, task)[f"answer-{task['task_id']}"]]
        assert turns(home) == 2
        assert_next_answer(lab, relay, task)


@pytest.mark.parametrize("why", ["refused_for_good", "cannot_repeat", "seven_days"])
def test_the_lead_is_told_once_when_the_answer_is_given_up(lab, relay, why):  # noqa: F811
    """10. The Server refuses for good, the queue cannot repeat the send, or seven days have passed."""
    home = lab.root / "dsh"
    if why == "refused_for_good":
        relay.on(answer, refuse("conflict"))
    elif why == "cannot_repeat":
        relay.on(answer, first(lambda: rotate(lab.db), cut))
    else:
        relay.on(answer, cut)
    with worker_client(lab, "before", impatient=True):
        task = finished(lab)
        text = answer_text(lab, task, "FIRST")
        release(lab)
        if why == "seven_days":
            wait_for(lambda: "journal" in held_in(lab, text), "the answer was not saved in the journal", 10)
            wait_until(relay.answers, 30)
            make_older(lab, "FIRST", WEEK)
        assert_given_up_once(lab, relay, task, f"answer-{task['task_id']}", absent=(key(task),))
        assert held_in(lab, text) == [] and turns(home) == 2
        # The message is in the room before the Client has its receipt. Without it, the next start asks again.
        wait_until(lambda: open_answers(lab) == [])
        everything = spoken(lab)
    again = relay.now()
    with worker_client(lab, "again", impatient=True):
        quiet()
        assert spoken(lab) == everything and relay.said(again) == []
        assert held_in(lab, text) == []
        assert_next_answer(lab, relay, task)


# --- 11 and 12: a start without the worker option -------------------------------------------------


def test_a_start_without_the_option_keeps_a_younger_answer_for_the_next_start(lab, relay):  # noqa: F811
    """11. The Client starts once without --worker-policy."""
    home = lab.root / "dsh"
    relay.on(answer, swallow)
    with worker_client(lab, "before") as proc:
        task = finished(lab)
        release(lab)
        wait_until(relay.answers, 30)
        kill(proc)
    text = answer_text(lab, task, "FIRST")
    wait_for(lambda: "journal" in held_in(lab, text), "the answer was not saved in the journal", 10)
    assert held_in(lab, text) == ["queue", "journal"]
    start = relay.now()
    with plain_client(lab, "plain"):
        quiet()
        assert relay.said(start) == [], "a Client without the option sent something"
    assert held_in(lab, text) == ["queue", "journal"], "the younger answer was deleted"
    with worker_client(lab, "after", impatient=True):
        assert_delivered_once(lab, relay, task)
        assert turns(home) == 2
        assert_no_text_kept(lab, task)
        assert_next_answer(lab, relay, task)


@pytest.mark.parametrize("then", ["open", "closed"])
def test_a_start_without_the_option_after_seven_days_leaves_the_message_due(lab, relay, then):  # noqa: F811
    """12. The Client starts without --worker-policy after the seven days, and later with the option."""
    home = lab.root / "dsh"
    relay.on(answer, swallow)
    with worker_client(lab, "before") as proc:
        task = finished(lab)
        release(lab)
        wait_until(relay.answers, 30)
        kill(proc)
    text = answer_text(lab, task, "FIRST")
    wait_for(lambda: "journal" in held_in(lab, text), "the answer was not saved in the journal", 10)
    assert held_in(lab, text) == ["queue", "journal"]
    make_older(lab, "FIRST", WEEK)
    start = relay.now()
    with plain_client(lab, "plain"):
        wait_for(lambda: held_in(lab, text) == [], "the old text stays in a file", 30)
        quiet()
        assert relay.said(start) == [], "a Client without the option sent something"
        lines = lines_for(lab, task, "plain")
        assert len(lines) == 1, lines
        assert_redacted_line(lab, lines[0], task)
    if then == "closed":
        request(relay, "POST", f"/rooms/{task['room_id']}/tasks/{task['task_id']}/finish")
    back = relay.now()
    with worker_client(lab, "after", impatient=True):
        if then == "open":
            assert_given_up_once(lab, relay, task, f"answer-{task['task_id']}", absent=(key(task),))
        else:
            quiet()
            assert relay.said(back) == [] and sent(lab, task) == {}
        assert held_in(lab, text) == [] and turns(home) == 2


# --- 13: a journal from v0.5.3 --------------------------------------------------------------------


@pytest.mark.parametrize("older", ["quiet", "later_turn"])
def test_a_journal_from_v0_5_3_is_updated_and_the_answer_arrives_once(lab, relay, older):  # noqa: F811
    """13. A journal from v0.5.3 is updated, a Client is killed while sending, v0.5.3 opens the
    files, and the new Client returns."""
    home = lab.root / "dsh"
    with older_client(lab, "released"):
        task = lab.create("dsh")
        # The old Client records `active` only after its first message is visible.
        wait_until(lambda: any("FIRST" in row["text"] for row in messages(lab))
                   and launched_state(lab, task) == "active", 60)
    before, text = tables(lab), answer_text(lab, task, "SECOND")
    with worker_client(lab, "before") as proc:
        event = later(lab, task, "one", timeout=60)
        start = relay.now()  # Only the new answer counts: v0.5.3's first one is already in the list.
        if older == "quiet":
            relay.on(answer, swallow)
            release(lab)
            wait_until(lambda: relay.answers(start), 30)
        else:
            # A later turn of v0.5.3 can only start while the answer holds no place in the queue:
            # an answer that is queued and unresolved answers command_pending to it. So no read
            # of the worker is answered here, and the Client is killed before anything is queued.
            relay.on(lambda seen: relay.by_worker(seen) and seen.method == "GET", cut, times=None)
            release(lab)
            wait_for(lambda: "journal" in held_in(lab, text), "the answer was not saved in the journal", 10)
            assert held_in(lab, text) == ["journal"] and drafts(lab) == []
        kill(proc)
    relay.clear()
    assert tables(lab) - before, "the new table is missing from the journal of v0.5.3"
    if older == "quiet":
        assert held_in(lab, text) == ["queue", "journal"]
    start = relay.now()
    with older_client(lab, "older"):
        quiet()
        assert relay.said(start) == [], "v0.5.3 sent the saved answer"
        if older == "later_turn":
            later(lab, task, "two", timeout=60)
            release(lab)
            wait_until(lambda: turns(home) == 4, 60)
    with worker_client(lab, "after", impatient=True):
        if older == "quiet":
            assert_delivered_once(lab, relay, task, f"wake-{event}", "SECOND")
            assert turns(home) == 3
            assert_no_text_kept(lab, task)
        else:
            assert_given_up_once(lab, relay, task, f"answer-{event}", absent=(f"wake-{event}",))
            assert turns(home) == 4


# --- The Client of the candidate before this one (#1151) ------------------------------------------

# It records notices and the identity of a launch in the same journal (#1143), which v0.5.3 does
# not, and it knows no saved answers. The owner goes back to it if this work is taken out again.
ROUND_9 = "266c98dada5f57a02543786401714f4be42fd4ef"


@pytest.mark.parametrize("turn, place, then", [
    ("first", "queue", "mention"), ("later", "queue", "mention"),
    ("first", "journal", "mention"), ("later", "journal", "quiet"),
])
def test_the_client_before_this_one_leaves_a_saved_answer_for_the_return(lab, relay, turn, place, then):  # noqa: F811
    """The older Client starts normally. It neither sends nor deletes the answer, tells the lead
    nothing, and never runs the turn again. An answer that is also in the queue holds the worker's
    later mentions back until the new Client returns. Without that, the older Client answers them,
    and the lead hears afterwards that the saved answer may be lost."""
    home = lab.root / "dsh"
    if turn == "later":  # The older Client has made the journal, and the new one updates it.
        with older_client(lab, "released", ROUND_9):
            task = lab.create("dsh")
            wait_until(lambda: settled(lab, task) and "FIRST" in str(sent(lab, task)), 60)
    with worker_client(lab, "before") as proc:
        if turn == "later":
            name, word = f"wake-{later(lab, task, 'one', timeout=60)}", "SECOND"
        else:
            task, name, word = pending_answer(lab, turn)
        text, start = answer_text(lab, task, word), relay.now()
        if place == "queue":
            relay.on(answer, swallow)
            release(lab)
            wait_until(lambda: relay.answers(start), 30)
        else:  # No read of the worker is answered, so the answer never gets as far as the queue.
            relay.on(lambda seen: relay.by_worker(seen) and seen.method == "GET", cut, times=None)
            release(lab)
            wait_for(lambda: held_in(lab, text) == ["journal"], "the answer was not saved in the journal", 10)
        kill(proc)
    relay.clear()
    places, ran = held_in(lab, text), turns(home)
    assert places == (["queue", "journal"] if place == "queue" else ["journal"])
    start, event = relay.now(), None
    with older_client(lab, "older", ROUND_9):
        quiet()
        assert relay.said(start) == [], "the older Client sent something about the saved answer"
        if then == "mention":
            event = ask(lab, task, "two")
            if place == "queue":
                wait_until(lambda: event in marks(lab, task), 30)
                quiet()
                assert marks(lab, task)[event] == "queued" and relay.said(start) == []
            else:
                wait_until(lambda: marks(lab, task).get(event) == "sent", 60)
        assert held_in(lab, text) == places, "the older Client changed the saved answer"
        assert turns(home) == ran + (place == "journal" and then == "mention")
    with worker_client(lab, "after", impatient=True):
        if place == "journal" and then == "mention":
            assert_given_up_once(lab, relay, task, name.replace("worker-", "answer-"), absent=(name,))
        else:
            wait_for(lambda: name in sent(lab, task), "the saved answer did not arrive", 45)
            assert word in sent(lab, task)[name]["text"]
        if event:
            wait_until(lambda: marks(lab, task)[event] == "sent", 60)
            assert "SECOND" in sent(lab, task)[f"wake-{event}"]["text"]
        quiet()
        rows = [row["text"] for row in sent(lab, task).values()]
        assert sum(text in row for row in rows) == (0 if place == "journal" and then == "mention" else
                                                     2 if event and word == "SECOND" else 1)
        assert notices(lab, task) == [] and turns(home) == ran + bool(event)
        assert held_in(lab, text) == []


# --- The two checks that are easy to miss ---------------------------------------------------------


def test_a_settled_answer_is_in_neither_file(lab, relay):  # noqa: F811
    """An answer that was delivered leaves its text in neither file, byte for byte, and in no log."""
    with worker_client(lab, "before", impatient=True):
        task = finished(lab)
        release(lab)
        assert_delivered_once(lab, relay, task)
        wait_until(lambda: settled(lab, task), 30)
        assert_no_text_kept(lab, task)
        event = later(lab, task, "one")
        release(lab)
        wait_until(lambda: f"wake-{event}" in sent(lab, task), 30)
        wait_until(lambda: settled(lab, task), 30)
        assert_no_text_kept(lab, task)
        assert_private(lab, task)


def test_a_journal_from_v0_5_3_gets_the_new_table_at_the_first_start_with_the_option(lab):  # noqa: F811
    """A journal that already exists gets the table, whatever its age, at the first start with
    --worker-policy."""
    home = lab.root / "dsh"
    with older_client(lab, "released"):
        task = lab.create("dsh")
        # The old Client records `active` only after its first message is visible.
        wait_until(lambda: any("FIRST" in row["text"] for row in messages(lab))
                   and launched_state(lab, task) == "active", 60)
    before, row = tables(lab), launched(lab, task)
    old = time.time() - 3 * 365 * 86400
    os.utime(f"{lab.dev.socket_path}.workers.sqlite3", (old, old))
    with worker_client(lab, "new"):
        wait_until(lambda: turns(home) == 2 and launched(lab, task)["pid"] is None, 30)
        assert tables(lab) - before, "the new table is missing from the journal of v0.5.3"
        assert before <= tables(lab), "a table of v0.5.3 is gone"
        assert {name: launched(lab, task)[name] for name in ("task", "session", "member", "state")} == {
            name: row[name] for name in ("task", "session", "member", "state")}


# --- A storage error while the Client cleans up old answers (#1079) ------------------------------


def problem_lines(lab, name):  # noqa: F811
    """The supervisor's lines of one Client's log that carry a reason; a healthy start writes none."""
    log = (lab.root / f"{name}.log").read_text(errors="replace")
    return [line for line in log.splitlines() if '"worker_supervisor"' in line and '"reason"' in line]


def test_a_storage_error_while_cleaning_up_does_not_stop_a_start_without_the_option(lab, relay):  # noqa: F811
    """The journal cannot be written while an old answer is cleaned up. The Client starts anyway,
    says so once, keeps the answer, and the next start cleans up."""
    home = lab.root / "dsh"
    relay.on(answer, swallow)
    with worker_client(lab, "before") as proc:
        task = finished(lab)
        release(lab)
        wait_until(relay.answers, 30)
        kill(proc)
    text = answer_text(lab, task, "FIRST")
    wait_for(lambda: "journal" in held_in(lab, text), "the answer was not saved in the journal", 10)
    assert held_in(lab, text) == ["queue", "journal"]
    make_older(lab, "FIRST", WEEK)
    with journal(lab) as db:
        db.execute("CREATE TRIGGER refuse_cleanup BEFORE UPDATE ON answers "
                   "BEGIN SELECT RAISE(ABORT, 'private-journal-value'); END")
    start = relay.now()
    with plain_client(lab, "plain"):
        wait_for(lambda: held_in(lab, text) == ["journal"], "the journal no longer holds the answer", 30)
        quiet()
        assert relay.said(start) == [], "a Client without the option sent something"
        lines = problem_lines(lab, "plain")
        assert len(lines) == 1, lines
        assert_redacted_line(lab, lines[0], task)
    with journal(lab) as db:
        db.execute("DROP TRIGGER refuse_cleanup")
    with worker_client(lab, "after", impatient=True):
        assert_given_up_once(lab, relay, task, f"answer-{task['task_id']}", absent=(key(task),))
        assert held_in(lab, text) == [] and turns(home) == 2


def test_a_storage_error_while_cleaning_up_does_not_stop_a_start_with_the_option(lab, relay):  # noqa: F811
    """The same with the worker option: the Client starts, nothing goes out, and the answer
    waits in the journal until a start can write it."""
    home = lab.root / "dsh"
    relay.on(answer, swallow)
    with worker_client(lab, "before") as proc:
        task = finished(lab)
        release(lab)
        wait_until(relay.answers, 30)
        kill(proc)
    text = answer_text(lab, task, "FIRST")
    wait_for(lambda: "journal" in held_in(lab, text), "the answer was not saved in the journal", 10)
    make_older(lab, "FIRST", WEEK)
    with journal(lab) as db:
        db.execute("CREATE TRIGGER refuse_cleanup BEFORE UPDATE ON answers "
                   "BEGIN SELECT RAISE(ABORT, 'private-journal-value'); END")
    start = relay.now()
    with worker_client(lab, "first", impatient=True):
        wait_for(lambda: held_in(lab, text) == ["journal"], "the journal no longer holds the answer", 30)
        quiet()
        assert relay.said(start) == [], "the answer went out although its cleanup failed"
        lines = problem_lines(lab, "first")
        assert lines, "no line names the problem"
        for line in lines:
            assert_redacted_line(lab, line, task)
    with journal(lab) as db:
        db.execute("DROP TRIGGER refuse_cleanup")
    with worker_client(lab, "after", impatient=True):
        assert_given_up_once(lab, relay, task, f"answer-{task['task_id']}", absent=(key(task),))
        assert held_in(lab, text) == [] and turns(home) == 2


def test_a_storage_error_after_the_queue_confirmed_the_answer_keeps_it_for_the_next_start(lab, relay):  # noqa: F811
    """The queue has the receipt and the journal has the text, and the journal cannot be written.
    The Client starts, the answer stays and is not marked as sent, and the next start settles it."""
    home = lab.root / "dsh"
    relay.on(answer, hold_reply)
    with worker_client(lab, "before") as proc:
        task = finished(lab)
        release(lab)
        wait_until(lambda: relay.answers() and relay.answers()[0].status == 200, 30)
        confirm(lab, relay.answers()[0])  # The queue has the receipt; the journal has the text.
        kill(proc)
    text = answer_text(lab, task, "FIRST")
    assert held_in(lab, text) == ["journal"], f"the answer is in {held_in(lab, text)}"
    before = messages_at(relay, task)
    with journal(lab) as db:
        db.execute("CREATE TRIGGER refuse_cleanup BEFORE DELETE ON answers "
                   "BEGIN SELECT RAISE(ABORT, 'private-journal-value'); END")
    start = relay.now()
    with plain_client(lab, "plain"):
        quiet()
        assert held_in(lab, text) == ["journal"], "the confirmed answer was deleted although the write failed"
        assert relay.said(start) == [], "a message went out for an answer the queue had confirmed"
        lines = problem_lines(lab, "plain")
        assert len(lines) == 1, lines
        assert_redacted_line(lab, lines[0], task)
    with journal(lab) as db:
        db.execute("DROP TRIGGER refuse_cleanup")
    restarted = relay.now()
    with worker_client(lab, "after", impatient=True):
        wait_for(lambda: held_in(lab, text) == [], "the confirmed answer stays in the journal", 30)
        quiet()
        assert relay.said(restarted) == [], "a message went out for an answer the Client had confirmed"
        assert spoken(lab) == before and turns(home) == 2


# --- The Client has not taken every worker back yet (#1108) ---------------------------------------


@pytest.fixture
def both(lab):  # noqa: F811
    """A permission for two workers. It is made before the relay moves the Server."""
    lab.dev.socket_path.unlink(missing_ok=True)
    with lab.dev.daemon():
        lab.policy.unlink()
        lab.authorize(["codex", "dsh"])


@contextmanager
def first_worker_held(relay, token):  # noqa: F811
    """The Server answers nothing that the first worker's session asks, so the restarted Client
    waits for it while it takes its workers back. Yields what lets everything through."""
    asked, let_go = Event(), Event()

    def hold(handler, seen):
        asked.set()
        let_go.wait(60)
        forward(handler, seen)

    rule = relay.on(lambda seen: seen.token == token, hold, None)
    try:
        yield SimpleNamespace(asked=asked, let_go=let_go.set)
    finally:
        rule[0] = lambda seen: False
        let_go.set()


def unsent_answer_of_the_second(lab, relay):  # noqa: F811
    """Two workers, and the Client ended while it sent the second one's answer.
    The second one has no app that is running, as a worker never has."""
    with worker_client(lab, "before") as proc:
        ahead = lab.create("codex")
        wait_until(lambda: settled(lab, ahead), 30)
        task, name, word = pending_answer(lab, "first")
        relay.on(answer, swallow)
        start = relay.now()
        release(lab)
        wait_until(lambda: relay.answers(start), 30)
        token = worker_token(lab, ahead)
        kill(proc)
    return task, name, word, token, start


def taking_back(lab, name):  # noqa: F811
    """Whether the Client is still in its first attempt to take its workers back."""
    log = (lab.root / f"{name}.log").read_text(errors="replace")
    return '"ready"' not in log and '"waiting"' not in log


@pytest.mark.parametrize("journal_opens", ["at once", "late"])
def test_a_saved_answer_is_sent_while_another_worker_is_still_being_taken_back(lab, both, relay, journal_opens):  # noqa: F811
    """The Client is not ready yet, and that is no refusal: the answer is neither dropped nor held
    up by the other worker."""
    task, name, word, token, start = unsent_answer_of_the_second(lab, relay)
    restarted, ran = relay.now(), turns(lab.root / "dsh")
    with first_worker_held(relay, token) as held, ExitStack() as lock:
        if journal_opens == "late":
            db = lock.enter_context(journal(lab))
            db.execute("BEGIN EXCLUSIVE")
        with worker_client(lab, "after", impatient=True, ready=False):
            if journal_opens == "late":
                wait_for(lambda: "journal_locked" in (lab.root / "after.log").read_text(),
                         "the Client did not find the journal locked", 20)
                assert relay.answers(restarted) == []
                db.execute("ROLLBACK")
            wait_for(lambda: relay.answers(restarted) or answer_lines(lab, task, "after", 0),
                     "nothing became of the saved answer", 20)
            assert relay.answers(restarted), "the saved answer was dropped although nothing had refused it"
            assert_delivered_once(lab, relay, task, name, word)
            assert held.asked.is_set() and taking_back(lab, "after"), "the other worker was not held up"
            held.let_go()
            wait_for(lambda: '"ready"' in (lab.root / "after.log").read_text(), "the Client never got ready", 30)
            quiet()
            assert_one_operation(relay.answers(start))
            assert len(relay.answers(restarted)) == 1 and turns(lab.root / "dsh") == ran
            assert_no_text_kept(lab, task)
            assert_next_answer(lab, relay, task)


@pytest.mark.parametrize("what", ["permission_taken_back", "task_closed"])
def test_a_real_refusal_ends_a_saved_answer_while_another_worker_is_taken_back(lab, both, relay, what):  # noqa: F811
    """Waiting for the Client itself must not turn into waiting for a permission that is gone."""
    task, _, _, token, _ = unsent_answer_of_the_second(lab, relay)
    text, own = answer_text(lab, task, "FIRST"), worker_token(lab, task)
    assert "journal" in held_in(lab, text)
    checked, go_on = Event(), Event()

    def withdrawn_first(handler, seen):
        checked.set()
        go_on.wait(60)
        forward(handler, seen)

    # The Client's checks for this answer wait until the permission is really gone.
    relay.on(lambda seen: seen.token == own and seen.reads(rf"/tasks/{task['task_id']}"), withdrawn_first)
    restarted = relay.now()
    with first_worker_held(relay, token), worker_client(lab, "after", impatient=True, ready=False):
        try:
            wait_for(checked.is_set, "the Client never checked the saved answer", 20)
            if what == "permission_taken_back":
                lab.policy.unlink()
                wait_for(lambda: '"revoked"' in (lab.root / "after.log").read_text(), "the Client kept the permission", 10)
            else:
                request(relay, "POST", f"/rooms/{task['room_id']}/tasks/{task['task_id']}/finish")
        finally:
            go_on.set()
        wait_for(lambda: held_in(lab, text) == [], "the text stays in a file", 30)
        quiet()
        assert relay.said(restarted) == [], "something was sent"
        lines = answer_lines(lab, task, "after", 0)
        assert len(lines) == 1, lines
        assert_redacted_line(lab, lines[0], task)


def test_the_message_about_a_lost_answer_is_sent_while_another_worker_is_taken_back(lab, both, relay):  # noqa: F811
    """The answer was given up by a start without the option, and its message is still due. It is
    neither dropped nor held up by the other worker."""
    task, _, _, token, _ = unsent_answer_of_the_second(lab, relay)
    text = answer_text(lab, task, "FIRST")
    make_older(lab, "FIRST", WEEK)
    with plain_client(lab, "plain"):
        wait_for(lambda: held_in(lab, text) == [], "the old text stays in a file", 30)
    restarted, name = relay.now(), f"answer-{task['task_id']}"
    with first_worker_held(relay, token) as held, worker_client(lab, "after", impatient=True, ready=False):
        wait_for(lambda: relay.said(restarted) or not open_answers(lab),
                 "nothing became of the message about the lost answer", 20)
        assert relay.said(restarted), "the message about the lost answer was dropped although nothing had refused it"
        assert_given_up_once(lab, relay, task, name, absent=(key(task),))
        assert held.asked.is_set() and taking_back(lab, "after"), "the other worker was not held up"
        held.let_go()
        wait_for(lambda: '"ready"' in (lab.root / "after.log").read_text(), "the Client never got ready", 30)
        quiet()
        assert_given_up_once(lab, relay, task, name, absent=(key(task),))
        assert relay.answers(restarted) == [], "the answer was sent after all"
        assert open_answers(lab) == []
        assert_next_answer(lab, relay, task)


def open_answers(lab):  # noqa: F811
    """What the journal still has to send: saved answers, and messages about lost ones."""
    with journal(lab) as db:
        return db.execute("SELECT task FROM answers").fetchall()


@pytest.mark.parametrize("saved_lease, read", [(False, 4), (True, 3)], ids=["first_start", "lease_from_before"])
def test_a_mention_during_the_restart_with_a_saved_answer_is_answered(lab, relay, saved_lease, read):  # noqa: F811
    """A mention arrives while the Client takes the worker back and looks after its saved answer.

    The Client reads the lead's binding several times meanwhile. The mention arrives at the read
    with the given number, and that read gets its answer only after the mention had time to go
    wrong: the worker's chat was still registered as an ordinary one of its app then, and the
    mention went to an app that isn't there.
    """
    home = lab.root / "dsh"
    relay.on(answer, swallow)
    with worker_client(lab, "before") as proc:
        task = finished(lab)
        release(lab)
        wait_until(relay.answers, 30)
        kill(proc)
    relay.down()
    request(relay, "POST", f"/rooms/{task['room_id']}/messages",
            {"client_message_id": "two", "text": "follow-up marker", "mention_member_id": launched(lab, task)["member"]})
    if saved_lease:
        save_a_lease_of_its_app(lab, task)
    own, reads, arrived, go_on = worker_token(lab, task), [], Event(), Event()

    def lead_binding(handler, seen):
        reads.append(seen)
        if len(reads) == read:
            arrived.set()
            go_on.wait(40)
        forward(handler, seen)

    def inbox(handler, seen):
        arrived.wait(40)
        forward(handler, seen)

    relay.on(lambda seen: seen.token == relay.leader and seen.path.startswith("/v1/members/me"), lead_binding, None)
    relay.on(lambda seen: seen.token == own and seen.path.startswith("/v1/inbox?"), inbox, None)
    relay.up()
    with worker_client(lab, "after", impatient=True, ready=False):
        try:
            wait_for(arrived.is_set, f"the Client never read the lead's binding {read} times", 30)
            quiet(3)
            assert taking_back(lab, "after"), "the worker was already back"
        finally:
            arrived.set()
            go_on.set()
        assert_delivered_once(lab, relay, task)
        wait_for(lambda: "sent" in marks(lab, task).values(), "the mention got no answer", 30)
        (event,) = marks(lab, task)
        assert "SECOND" in sent(lab, task)[f"wake-{event}"]["text"]
        assert turns(home) == 3
        assert_no_text_kept(lab, task)
