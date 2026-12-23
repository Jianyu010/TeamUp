"""Heartbeats that arrive together share a transaction, and nothing else."""

import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta
from uuid import NAMESPACE_URL, uuid5

import pytest
from teamup_core._heartbeat_groups import (
    HEARTBEAT_GROUP_LIMIT,
    HeartbeatGroups,
    HeartbeatRequest,
)
from teamup_server.collaboration import Collaboration, CollaborationError
from test_contract import credential

WAIT = 10


class Ids:
    """Name every ID after its write, as a replayed command would."""

    def __init__(self):
        self.operation = 0
        self.made = []

    def __call__(self, purpose):
        if purpose == "change_group:0":
            self.operation += 1
        value = uuid5(NAMESPACE_URL, f"{self.operation}/{purpose}")
        self.made.append((purpose, value))
        return value


class Vacancies:
    """Each peer is alone in a room whose leader has left."""

    def __init__(self, path, peers):
        self.path, self.ids = path, Ids()
        self.now = datetime(2026, 12, 23, tzinfo=UTC)
        self.db = Collaboration(path, {}, clock=self._clock, id_factory=self.ids)
        self.db.create_account("alice", "a sufficiently long password")
        login = self.db.login("alice", "a sufficiently long password")["access_token"]

        def enroll(name):
            self.db.enroll(
                login, harness_instance_id=name, session_key=name,
                member_token=credential(name), name=name, description="Test member.",
            )
            return credential(name)

        leader = enroll("leader")
        self.peers = [enroll(f"peer{i}") for i in range(peers)]
        self.rooms = []
        for peer in self.peers:
            room = self.db.create_room(leader, "room", None, None)["room_id"]
            self.db.join_room(peer, room)
            self.db.leave_room(leader, room)
            self.rooms.append(room)
        self.ids.made.clear()

    def _clock(self):
        # Every reading differs, so one heartbeat can't be given another's.
        self.now += timedelta(microseconds=1)
        return self.now

    def leads(self, index):
        return self.db.view_board(self.peers[index], self.rooms[index])["can_edit"]

    def observed(self):
        with closing(sqlite3.connect(self.path)) as connection:
            return dict(connection.execute(
                "SELECT member_id, observed_at FROM leadership_heartbeats"
            ))


def together(db, tokens):
    """Send heartbeats, in this order, while another write holds the database."""

    def send(token):
        try:
            return db.record_leadership_heartbeat(token)
        except Exception as error:  # noqa: BLE001 - the outcome is what is tested
            return error

    with ThreadPoolExecutor(len(tokens)) as pool:
        with db._write_lock:
            sent = []
            for waiting, token in enumerate(tokens):
                sent.append(pool.submit(send, token))
                deadline = time.monotonic() + WAIT
                while not db._heartbeats._saving or len(db._heartbeats._waiting) < waiting:
                    assert time.monotonic() < deadline
                    time.sleep(0.001)
        return [item.result(WAIT) for item in sent]


def transactions(db, action):
    before = db._transactions_total
    result = action()
    return db._transactions_total - before, result


def test_waiting_heartbeats_share_one_transaction_up_to_the_limit(tmp_path):
    team = Vacancies(tmp_path / "team.sqlite3", 1)
    token, = team.peers
    count, results = transactions(
        team.db, lambda: together(team.db, [token] * HEARTBEAT_GROUP_LIMIT)
    )
    assert count == 1
    member = team.db.get_member(token)["member_id"]
    assert results == [{"member_id": member, "binding_epoch": 1}] * HEARTBEAT_GROUP_LIMIT
    count, results = transactions(
        team.db, lambda: together(team.db, [token] * (HEARTBEAT_GROUP_LIMIT + 1))
    )
    assert count == 2
    assert len(results) == HEARTBEAT_GROUP_LIMIT + 1


def test_grouped_heartbeats_make_the_ids_and_changes_they_make_alone(tmp_path):
    alone = Vacancies(tmp_path / "alone.sqlite3", 2)
    for peer in alone.peers:
        alone.db.record_leadership_heartbeat(peer)
    grouped = Vacancies(tmp_path / "grouped.sqlite3", 2)
    count, _ = transactions(grouped.db, lambda: together(grouped.db, grouped.peers))
    assert count == 1
    assert grouped.leads(0) and grouped.leads(1)
    # One change group each, with the ID it would have had alone.
    assert [purpose for purpose, _ in grouped.ids.made] == ["change_group:0"] * 2
    assert len({value for _, value in grouped.ids.made}) == 2
    assert grouped.ids.made == alone.ids.made
    assert grouped.observed() == alone.observed()

    def changes(team):
        with closing(sqlite3.connect(team.path)) as connection:
            return connection.execute("SELECT * FROM room_changes ORDER BY 1, 2").fetchall()

    assert changes(grouped) == changes(alone)


def test_a_failed_heartbeat_undoes_and_announces_only_itself(tmp_path, monkeypatch):
    team = Vacancies(tmp_path / "team.sqlite3", 3)
    announced = []
    monkeypatch.setattr(team.db, "_notify", lambda members: announced.append(set(members)))
    fill = team.db._fill_vacancies
    ids = [team.db.get_member(peer)["member_id"] for peer in team.peers]

    def fail_second(connection, member_id, now, notified):
        fill(connection, member_id, now, notified)
        if member_id == ids[1]:
            assert notified
            raise CollaborationError("conflict")

    monkeypatch.setattr(team.db, "_fill_vacancies", fail_second)
    count, (first, second, third) = transactions(
        team.db, lambda: together(team.db, team.peers)
    )
    assert count == 1
    assert (first["member_id"], third["member_id"]) == (ids[0], ids[2])
    assert isinstance(second, CollaborationError)
    assert [team.leads(i) for i in range(3)] == [True, False, True]
    assert set(team.observed()) == {ids[0], ids[2]}
    assert ids[1] not in set().union(*announced)
    assert {ids[0], ids[2]} <= set().union(*announced)


def test_each_heartbeat_is_authorized_in_the_transaction(tmp_path):
    team = Vacancies(tmp_path / "team.sqlite3", 2)
    good, refused = together(team.db, [team.peers[0], credential("unknown")])
    with pytest.raises(CollaborationError) as alone:
        team.db.record_leadership_heartbeat(credential("unknown"))
    assert good["binding_epoch"] == 1
    assert isinstance(refused, CollaborationError)
    assert refused.code == alone.value.code


def test_no_heartbeat_succeeds_when_the_commit_fails(tmp_path, monkeypatch):
    team = Vacancies(tmp_path / "team.sqlite3", 2)
    announced = []
    monkeypatch.setattr(team.db, "_notify", announced.append)
    fill, recorded = team.db._fill_vacancies, []

    def record(connection, member_id, now, notified):
        fill(connection, member_id, now, notified)
        recorded.append(member_id)

    def verify():
        if len(recorded) == 2:  # Only the check before the commit is left.
            raise CollaborationError("storage_unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(team.db, "_fill_vacancies", record)
        patch.setattr(team.db, "_verify_storage", verify)
        results = together(team.db, team.peers)
    assert len(recorded) == 2
    assert [getattr(result, "code", None) for result in results] == ["storage_unavailable"] * 2
    assert results[0] is not results[1]
    assert team.observed() == {}
    assert announced == []
    assert team.db.record_leadership_heartbeat(team.peers[0])


def test_a_write_finishes_while_heartbeats_keep_arriving(tmp_path):
    team = Vacancies(tmp_path / "team.sqlite3", 1)
    token, = team.peers
    team.db.record_leadership_heartbeat(token)
    board = team.db.read_board(token, team.rooms[0])
    team.db.confirm_board(token, team.rooms[0], board["version"])
    stop = threading.Event()
    beating_together = threading.Barrier(49)

    def beat():
        beating_together.wait(WAIT)
        sent = 0
        while not (sent and stop.is_set()):
            team.db.record_leadership_heartbeat(token)
            sent += 1
        return sent

    with ThreadPoolExecutor(48) as pool:
        beating = [pool.submit(beat) for _ in range(48)]
        try:
            beating_together.wait(WAIT)
            slowest = 0.0
            for index in range(10):
                started = time.monotonic()
                team.db.send_message(token, team.rooms[0], f"post-{index}", "Still moving")
                slowest = max(slowest, time.monotonic() - started)
        finally:
            stop.set()
        assert all(item.result(WAIT) for item in beating)
    # Not a speed limit: it only catches a post that heartbeats keep from its turn.
    assert slowest < WAIT, f"the slowest post took {slowest:.2f} s"


@pytest.mark.parametrize("chosen", [False, True])
def test_a_caller_that_gives_up_holds_nobody_up(chosen):
    """``chosen``: it was already picked to save the next group when it gave up."""
    saved, entered, release = [], threading.Event(), threading.Event()

    def save(take):
        if not entered.is_set():
            entered.set()
            assert release.wait(WAIT)
            first = take() if not chosen else [leader]
        else:
            first = take()
        saved.extend(request.token for request in first)

    groups = HeartbeatGroups(save)
    leader, quitter, last = (HeartbeatRequest(name, None) for name in ("leader", "quitter", "last"))

    class GivesUp(threading.Event):
        def wait(self, timeout=None):
            if chosen:
                super().wait(WAIT)
            raise KeyboardInterrupt

    quitter.woken = GivesUp()

    def quit_early():
        with pytest.raises(KeyboardInterrupt):
            groups.submit(quitter)

    with ThreadPoolExecutor(3) as pool:
        jobs = [pool.submit(groups.submit, leader)]
        assert entered.wait(WAIT)
        jobs.append(pool.submit(quit_early))
        deadline = time.monotonic() + WAIT
        while chosen and quitter not in groups._waiting:
            assert time.monotonic() < deadline
            time.sleep(0.001)
        if not chosen:
            jobs[1].result(WAIT)
        jobs.append(pool.submit(groups.submit, last))
        while last not in groups._waiting:
            assert time.monotonic() < deadline
            time.sleep(0.001)
        release.set()
        for job in jobs:
            job.result(WAIT)
    assert saved == ["leader", "last"]
    assert not groups._saving
