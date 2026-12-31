"""Reading the inbox waits for the Server's writes only when a mention must be marked (#1026).

mcp-client-v1.md, "Settlement and heartbeat fields": without ``wake_settlement``, handing out
a mention changes its proof of non-use to unknown, once per event. That one mark is a write.
Every other read has nothing to write, so a slow write must not hold it up. No order here
depends on a pause: another write holds the turn until the test lets it go.
"""

import threading
import time
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from teamup_core import Collaboration
from test_private_room_races import _setup_account_and_member

from tests._env import allow

KINDS = ("message", "mention")


@pytest.fixture
def team(tmp_path):
    core = Collaboration(tmp_path / "inbox.sqlite3", {})
    _, _, _, sender = _setup_account_and_member(core, "sender", "Sender")
    _, _, reader_id, reader = _setup_account_and_member(core, "reader", "Reader")
    room = core.create_room(sender, "Test", "Rules", "Protocol")["room_id"]
    core.join_room(reader, room)
    for token in (sender, reader):
        core.read_board(token, room)
        core.confirm_board(token, room, 1)

    def send(key, *, mention):
        core.send_message(sender, room, key, key, mention_member_ids=[reader_id] if mention else None)

    def read(**options):
        return core.inbox(reader, 0, 50, KINDS, **options)

    def marks():
        """What a Client that supports settlement is told. Its reads change no mark."""
        events = core.inbox(reader, 0, 50, ("mention",), unprocessed=True, wake_settlement=True)
        return [event["wake_taken"] for event in events]

    yield SimpleNamespace(core=core, reader=reader, send=send, read=read, marks=marks)
    assert core.close(timeout=allow(15))


class Read:
    """An inbox read on its own thread. ``writes`` is set when it asks for the write turn."""

    def __init__(self, team, monkeypatch, **options):
        self.answer = self.error = None
        self.writes, self.ended = threading.Event(), threading.Event()
        self._thread = threading.Thread(target=self._run, args=(team, options), daemon=True)
        real = team.core._transaction

        def transaction(*, write=False):
            if write and threading.current_thread() is self._thread:
                self.writes.set()
            return real(write=write)

        monkeypatch.setattr(team.core, "_transaction", transaction)
        self._thread.start()

    def _run(self, team, options):
        try:
            self.answer = team.read(**options)
        except Exception as error:  # noqa: BLE001 - the test's thread reports it
            self.error = error
        finally:
            self.ended.set()

    def result(self):
        assert self.ended.wait(allow(15)), "the read never ended"
        if self.error is not None:
            raise self.error
        return self.answer


@contextmanager
def write_turn_held(core):
    """Another write has the turn for as long as the block runs."""
    has_turn, release = threading.Event(), threading.Event()

    def hold():
        with core._transaction(write=True):
            has_turn.set()
            release.wait(allow(60))

    thread = threading.Thread(target=hold, daemon=True)
    thread.start()
    try:
        assert has_turn.wait(allow(15)), "the write never got the turn"
        yield release
    finally:
        release.set()
        thread.join(allow(15))
        assert not thread.is_alive()


def handed_out(events):
    return [(event["kind"], event["message"]["text"]) for event in events]


@pytest.mark.parametrize("unprocessed", [False, True], ids=["ordinary", "unprocessed"])
@pytest.mark.parametrize("inbox", ["empty", "message", "marked mention", "handled mention"])
def test_a_read_with_nothing_to_mark_does_not_wait_for_another_write(
    team, monkeypatch, inbox, unprocessed
):
    if inbox != "empty":
        team.send("hello", mention=inbox != "message")
    if inbox == "marked mention":
        team.read()  # an older Client was shown it before, so its mark is stored
    if inbox == "handled mention":
        (event,) = team.read(wake_settlement=True)
        team.core.complete_event(team.reader, event["event_id"])
    expected = handed_out(team.read(wake_settlement=True, unprocessed=unprocessed))

    with write_turn_held(team.core):
        read = Read(team, monkeypatch, unprocessed=unprocessed)
        answered = read.ended.wait(allow(5))
    events = read.result()
    assert answered, "the read waited for a write that had nothing to do with it"
    assert not read.writes.is_set()
    assert handed_out(events) == expected


@pytest.mark.parametrize("unprocessed", [False, True], ids=["ordinary", "unprocessed"])
def test_a_client_that_settles_its_wakes_never_waits_for_another_write(
    team, monkeypatch, unprocessed
):
    team.send("hello", mention=True)
    with write_turn_held(team.core):
        read = Read(team, monkeypatch, unprocessed=unprocessed, wake_settlement=True)
        answered = read.ended.wait(allow(5))
    assert handed_out(read.result()) == [("mention", "hello")]
    assert answered
    assert team.marks() == [False], "reading with settlement keeps the proof"


@pytest.mark.parametrize("unprocessed", [False, True], ids=["ordinary", "unprocessed"])
def test_a_mention_is_marked_once_and_before_it_is_handed_out(team, monkeypatch, unprocessed):
    team.send("first", mention=True)
    team.read()
    team.send("second", mention=True)
    assert team.marks() == [None, False]

    with write_turn_held(team.core) as release:
        read = Read(team, monkeypatch, unprocessed=unprocessed)
        deadline = time.monotonic() + allow(15)
        while not (read.writes.is_set() or read.ended.is_set()):
            assert time.monotonic() < deadline, "the read neither asked for the turn nor ended"
            time.sleep(0.01)
        # The mark can't be stored while the other write has the turn.
        assert not read.ended.is_set(), "a mention was handed out before its mark was stored"
        assert team.marks() == [None, False]
        release.set()
        events = read.result()
    assert handed_out(events) == [("mention", "first"), ("mention", "second")]
    assert team.marks() == [None, None]

    again = Read(team, monkeypatch, unprocessed=unprocessed)
    assert handed_out(again.result()) == handed_out(events)
    assert not again.writes.is_set(), "the same mentions caused a second write"
