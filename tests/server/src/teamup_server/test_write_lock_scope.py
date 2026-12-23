"""Opening the database must not hold up another writer (#640)."""

import threading

from teamup_server.collaboration import Collaboration

WAIT = 10


class _Storage:
    """Counts the checks and can hold one thread inside its first."""

    def __init__(self, path):
        self.path = path
        self.checks = 0
        self.held_thread = None
        self.held = threading.Event()
        self.release = threading.Event()

    def verify(self):
        self.checks += 1
        if threading.current_thread() is self.held_thread and not self.held.is_set():
            self.held.set()
            assert self.release.wait(WAIT)

    def close(self):
        pass


def _core(tmp_path):
    storage = _Storage(tmp_path / "team.sqlite3")

    class Guard:
        def acquire(self, path, *, create):
            return storage

    return storage, Collaboration(storage.path, {}, storage_guard=Guard(), allow_create=True)


def _write(core, done):
    with core._transaction(write=True) as connection:
        connection.execute("CREATE TABLE IF NOT EXISTS probe (value)")
    done.set()


def test_a_writer_still_opening_does_not_block_another(tmp_path):
    storage, core = _core(tmp_path)
    opening, other = threading.Event(), threading.Event()
    slow = threading.Thread(target=_write, args=(core, opening))
    quick = threading.Thread(target=_write, args=(core, other))
    storage.held_thread = slow
    try:
        slow.start()
        assert storage.held.wait(WAIT)
        quick.start()
        assert other.wait(WAIT)
        assert not opening.is_set()
    finally:
        storage.release.set()
        slow.join(WAIT)
        if quick.ident:
            quick.join(WAIT)
    assert opening.is_set()
    assert core.close(timeout=WAIT)


def test_a_write_keeps_all_four_storage_checks(tmp_path):
    storage, core = _core(tmp_path)
    storage.checks = 0
    _write(core, threading.Event())
    # Before the open, before the first statement, before the write, before COMMIT.
    assert storage.checks == 4
    assert core.close(timeout=WAIT)


def test_a_writer_closes_before_the_next_one_starts(tmp_path, monkeypatch):
    """The last close checkpoints under an exclusive lock, so it must not overlap a write."""
    _, core = _core(tmp_path)
    connect, closed_in_turn = core._connect, []

    class Connection:
        def __init__(self, real):
            self._real = real

        def __getattr__(self, name):
            return getattr(self._real, name)

        def close(self):
            closed_in_turn.append(core._write_lock.locked())
            self._real.close()

    monkeypatch.setattr(core, "_connect", lambda: Connection(connect()))
    _write(core, threading.Event())
    # The second close is the harmless outer guard for a writer that never got its turn.
    assert closed_in_turn[0]
    assert core.close(timeout=WAIT)
