"""The Client remembers which installations are or were set up for background workers (#983, step 1).

Contract: docs/modules/member-origin.md. The Client reads a worker policy only when it starts, so a
setup is switched on by a restart. It can be switched off while the Client runs. The memory is the
table ``worker_installations`` in the Client's own database. v0.5.3 had no such table: what is left of
its workers is the supervisor's journal, a file of its own next to the socket. The tests break the table
and the journal from outside, because no public operation can.
"""

import os
import sqlite3
import subprocess
import sys
import time
from contextlib import closing, contextmanager
from uuid import uuid4

import pytest
from teamup_client.ipc import ClientError
from test_adapter_source import release  # noqa: F401 - a fixture
from test_loop import client_is_ready, process, wait_for_start
from test_member_origin_approval import (
    PROVISION,
    desk,  # noqa: F401 - a fixture
    worker_desk,  # noqa: F401 - a fixture
)
from test_worker_client_loss import client, held, lab, wait_until  # noqa: F401 - lab is a fixture

from tests._env import minimal_env
from tests._old_release import client_paths
from tests._source import CLIENT_PYTHONPATH

posix_workers = pytest.mark.skipif(os.name != "posix", reason="POSIX worker supervisor")


def member_without_a_kind(desk, install="ordinary"):  # noqa: F811
    session = desk.knock(install)
    desk.decide(session, install=install)
    return session, desk.register(session, install)


def session_with_a_proof(desk, install="ordinary"):  # noqa: F811
    session, before = desk.knock(install), desk.proofs()
    desk.decide(session, install=install, owner_decision=True)
    assert desk.proofs() == before + 1
    return session


def record(desk, session, member, install="ordinary"):  # noqa: F811
    return desk.owner("record_session_origin", harness_instance_id=install, session_key=session,
                      expected_member_id=member, origin="normal")


def settled(desk, session):  # noqa: F811
    """After a restart the Client first confirms the session with the Server. No refusal may come from that."""
    deadline = time.monotonic() + 15
    while True:
        try:
            return desk.ask(session, "list_rooms")
        except ClientError as error:
            assert error.code == "unavailable" and time.monotonic() < deadline, error
            time.sleep(0.05)


def refused(desk, session, member, install="ordinary"):  # noqa: F811
    """The one-time call is refused, the Server isn't asked and nothing is written."""
    asked = len(desk.relay.posts)
    with pytest.raises(ClientError) as error:
        record(desk, session, member, install)
    assert not [path for path, _ in desk.relay.posts[asked:] if path.startswith(PROVISION)]
    assert desk.kind(session, install) == "unknown"
    return error.value.code


def can_be_normal(desk, install="ordinary"):  # noqa: F811
    """Both ways lead to a normal member: the one-time call, and an enrollment with a proof."""
    session, member = member_without_a_kind(desk, install)
    assert record(desk, session, member, install)["origin"] == "normal"
    vouched = session_with_a_proof(desk, install)
    desk.register(vouched, install)
    assert desk.kinds_sent(vouched) == {"normal"}
    assert desk.kind(vouched, install) == "normal"


def nothing_is_normal(desk, session, member, *newcomers):  # noqa: F811
    """Neither way does, whatever the owner has decided about the newcomers."""
    code = refused(desk, session, member)
    for newcomer in newcomers:
        desk.register(newcomer)
        assert desk.kinds_sent(newcomer) == {None}
        assert desk.kind(newcomer) == "unknown"
    return code


# A setup is switched on, and off again


@posix_workers
def test_an_installation_with_sessions_of_its_own_is_set_up_for_workers_later(worker_desk):  # noqa: F811
    desk = worker_desk  # noqa: F811
    assert desk.lab.policy.exists()
    with desk.client():  # The grant was made with ``workers authorize``, which alone changes nothing.
        can_be_normal(desk, "workers")
        session, member = member_without_a_kind(desk, "workers")
        waiting = [session_with_a_proof(desk, "workers") for _ in range(3)]

    def is_for_workers():
        assert refused(desk, session, member, "workers") == "conflict"
        newcomer, proofs = desk.knock("workers"), desk.proofs()
        with pytest.raises(ClientError):
            desk.decide(newcomer, install="workers", owner_decision=True)
        assert (desk.state(newcomer), desk.proofs()) == ("pending", proofs)
        # The owner vouched for this one before the installation was for workers.
        vouched = waiting.pop()
        desk.register(vouched, "workers")
        assert desk.kinds_sent(vouched) == {None}
        assert desk.kind(vouched, "workers") == "unknown"

    with client(desk.lab, "on"):
        is_for_workers()
        desk.lab.policy.unlink()
        wait_until(lambda: '"revoked"' in (desk.lab.root / "on.log").read_text())
        is_for_workers()
    with desk.client():
        is_for_workers()


# The memory can't be written


@contextmanager
def started_with_workers(lab):  # noqa: F811
    """Unlike ``client``, this also accepts a Client that refuses to start."""
    with (lab.root / "broken.log").open("wb") as output:
        child = subprocess.Popen(
            [sys.executable, "-m", "teamup_client.main", "serve", "--config", lab.dev.config_path,
             "--worker-policy", lab.policy],
            env=minimal_env({"PYTHONPATH": CLIENT_PYTHONPATH}, home=lab.dev.config_path.parent),
            start_new_session=True, stdout=output, stderr=output,
        )
        try:
            wait_until(lambda: child.poll() is not None or client_is_ready(lab.dev.socket_path), 60)
            yield child
        finally:
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait(timeout=5)


@posix_workers
def test_a_setup_that_cannot_be_remembered_does_not_take_effect(worker_desk):  # noqa: F811
    """Whether the Client starts without its workers or not at all is left open here."""
    desk, lab = worker_desk, worker_desk.lab  # noqa: F811
    home = lab.root / "dsh"
    with desk.client():
        pass  # It creates the table.
    desk.sql("CREATE TRIGGER full BEFORE INSERT ON worker_installations "
             "BEGIN SELECT RAISE(ABORT, 'the memory cannot be written'); END")
    (home / "hold").write_text("0")
    with started_with_workers(lab) as child:
        # The supervisor takes only tasks that come after its own "ready", and looks every two seconds.
        for _ in range(2):
            time.sleep(4)
            if child.poll() is None:
                lab.create("dsh")
        assert '"ready"' not in (lab.root / "broken.log").read_text()
    assert desk.sql("SELECT * FROM worker_installations") == []
    assert not (home / "turns").exists(), "a worker has run"
    assert desk.sql("SELECT * FROM sessions WHERE harness_instance_id = 'workers'") == []
    # The same setup works as soon as it can be remembered.
    desk.sql("DROP TRIGGER full")
    (home / "hold").write_text("2")
    with client(lab, "repaired"):
        lab.create("dsh")
        held(home)
        assert desk.sql("SELECT * FROM worker_installations") == [("workers",)]


# The memory can't be read


@pytest.mark.parametrize("when", ["while the client runs", "before it starts"])
def test_an_unreadable_memory_never_counts_as_never_had_workers(desk, when):  # noqa: F811
    def unreadable():
        desk.sql("ALTER TABLE worker_installations RENAME TO kept")
        desk.sql("CREATE TABLE worker_installations (unreadable TEXT)")

    with desk.client():
        can_be_normal(desk)
        session, member = member_without_a_kind(desk)
        vouched, approved = session_with_a_proof(desk), desk.knock()
        desk.decide(approved)
        if when == "while the client runs":
            unreadable()
            nothing_is_normal(desk, session, member, vouched, approved)
            return
    unreadable()
    with desk.client():
        settled(desk, session)
        nothing_is_normal(desk, session, member, vouched, approved)


# A session that the supervisor isn't registering


@posix_workers
def test_only_the_session_that_the_supervisor_registers_is_a_worker(worker_desk):  # noqa: F811
    desk, lab = worker_desk, worker_desk.lab  # noqa: F811
    home = lab.root / "dsh"
    with desk.client():
        vouched = session_with_a_proof(desk, "workers")
    (home / "hold").write_text("2")
    with client(lab, "busy"):
        lab.create("dsh")
        held(home)
        (worker,), = desk.sql("SELECT session_key FROM sessions WHERE harness_instance_id = 'workers' "
                              "AND session_key != ?", vouched)
        # The supervisor has registered its worker, whose turn goes on.
        by_hand = desk.knock("workers")
        desk.decide(by_hand, install="workers")
        for session in (by_hand, vouched):
            desk.register(session, "workers")
            assert {(body.get("origin"), body.get("requester_member_id"))
                    for _, body in desk.enrollments(session)} == {(None, None)}
            assert desk.kind(session, "workers") == "unknown"
        # The worker itself registers again, without the supervisor.
        done = len(desk.enrollments(worker))
        assert done
        desk.ask(worker, "release_binding", "workers")
        desk.register(worker, "workers")
        again = desk.enrollments(worker)[done:]
        assert {body.get("origin") for _, body in again} <= {None}


# What v0.5.3 left behind


def journal(desk):  # noqa: F811
    return desk.dev.socket_path.with_name(desk.dev.socket_path.name + ".workers.sqlite3")


def launches(desk, statement, *values):  # noqa: F811
    with closing(sqlite3.connect(journal(desk), timeout=10)) as db, db:
        return db.execute(statement, values).fetchall()


@pytest.fixture
def after_v0_5_3(worker_desk, release):  # noqa: F811
    """The real v0.5.3 has run a worker on this profile. Then the owner has removed the setup."""
    desk, lab = worker_desk, worker_desk.lab  # noqa: F811
    # The lab has already run today's Client here. A profile of v0.5.3 has nothing of its tables.
    for name, in desk.sql("SELECT name FROM sqlite_master WHERE type = 'trigger' AND sql LIKE '%session_proofs%'"):
        desk.sql(f"DROP TRIGGER {name}")
    for name in ("session_proofs", "worker_installations"):
        desk.sql(f"DROP TABLE IF EXISTS {name}")
    log = lab.root / "released.log"
    with process("teamup_client.main", "client/shared/src",
                 ["serve", "--config", desk.dev.config_path, "--worker-policy", lab.policy], log,
                 home=desk.dev.config_path.parent, prepend=client_paths(release)) as child:
        wait_for_start(lambda: client_is_ready(desk.dev.socket_path, child) and '"ready"' in log.read_text(), child)
        (lab.root / "dsh" / "hold").write_text("0")  # The worker isn't held up in any turn.
        lab.create("dsh")
        wait_until(lambda: any("FIRST" in row["text"] for row in lab.call("read_messages", limit=100)["messages"]), 30)
        (worker, member), = launches(desk, "SELECT session, member FROM launches")
        assert desk.ask(worker, "binding_status", "workers")["bound_member"]["member_id"] == member
    lab.policy.unlink()
    assert not desk.sql("SELECT 1 FROM sqlite_master WHERE name = 'worker_installations'")
    return desk


@posix_workers
def test_workers_of_v0_5_3_are_remembered_after_the_update(after_v0_5_3):
    desk = after_v0_5_3  # noqa: F811
    before = journal(desk).read_bytes()
    for _ in range(2):  # Also when the journal is gone, because the Client has its own memory by then.
        with desk.client():
            session, member = member_without_a_kind(desk, "workers")
            assert refused(desk, session, member, "workers") == "conflict"
            newcomer = desk.knock("workers")
            with pytest.raises(ClientError):
                desk.decide(newcomer, install="workers", owner_decision=True)
            assert desk.state(newcomer) == "pending"
            can_be_normal(desk)  # Another installation of the same Client isn't affected.
        if journal(desk).exists():
            assert journal(desk).read_bytes() == before, "the Client only reads the journal"
            journal(desk).unlink()


@posix_workers
@pytest.mark.parametrize("launch", ["another member", "unfinished"])
def test_a_launch_without_an_exact_match_names_no_installation(after_v0_5_3, launch):
    """The session's name alone could belong to another installation. This is a known limit."""
    desk = after_v0_5_3  # noqa: F811
    launches(desk, "UPDATE launches SET member = ?", str(uuid4()) if launch == "another member" else None)
    with desk.client():
        assert desk.sql("SELECT * FROM worker_installations") == []
        can_be_normal(desk, "workers")
        can_be_normal(desk)


def test_a_journal_that_cannot_be_read_leaves_every_kind_open(desk):  # noqa: F811
    with desk.client():
        session, member = member_without_a_kind(desk)
        vouched, approved, other = session_with_a_proof(desk), desk.knock(), session_with_a_proof(desk)
        desk.decide(approved)
        sender, _ = member_without_a_kind(desk)
    journal(desk).write_bytes(b"This is not a database. " * 200)
    journal(desk).chmod(0o600)
    with desk.client():
        settled(desk, session)
        assert nothing_is_normal(desk, session, member, vouched, approved)
        # Everything else goes on: a new session is approved, and it chats.
        newcomer = desk.knock()
        desk.decide(newcomer)
        desk.register(newcomer)
        room = desk.ask(sender, "create_room", name="Goes on", visibility="public")["room_id"]
        desk.ask(newcomer, "join_room", room_id=room, client_request_id="join")
        board = desk.ask(newcomer, "get_board", room_id=room)
        desk.ask(newcomer, "ack_board", room_id=room, version=board["version"])
        sent = desk.ask(newcomer, "send_message", room_id=room, client_message_id="first", text="Hello")
        assert sent["message_id"]
    journal(desk).unlink()
    with closing(sqlite3.connect(journal(desk))) as db, db:  # It can be read again, and names no worker.
        db.execute("CREATE TABLE launches (task TEXT PRIMARY KEY, grant_id TEXT NOT NULL, number INTEGER, "
                   "kind TEXT, session TEXT UNIQUE, member TEXT, epoch INTEGER, state TEXT)")
    journal(desk).chmod(0o600)
    with desk.client():
        settled(desk, session)
        assert record(desk, session, member)["origin"] == "normal"
        desk.register(other)
        assert desk.kinds_sent(other) == {"normal"}


def test_without_a_journal_nothing_changes(desk):  # noqa: F811
    for _ in range(2):
        with desk.client():
            can_be_normal(desk)
        assert not journal(desk).exists()
