"""The Client remembers which installations are or were set up for background workers (#983, step 1).

Contract: docs/modules/member-origin.md. The Client reads a worker policy only when it starts, so a
setup is switched on by a restart. It can be switched off while the Client runs. The memory is the
table ``worker_installations`` in the Client's own database. v0.5.3 had no such table: what is left of
its workers is the supervisor's journal, a file of its own next to the socket. The tests break the table
and the journal from outside, because no public operation can.
"""

import json
import os
import secrets
import sqlite3
import subprocess
import sys
import time
from contextlib import closing, contextmanager
from uuid import uuid4

import pytest
from teamup_client._local import private_file
from teamup_client.ipc import ClientError
from test_adapter_source import posix_socket, release, tapped  # noqa: F401 - release is a fixture
from test_loop import client_is_ready, process, wait_for_start
from test_member_origin_approval import (
    PROVISION,
    configure,
    desk,  # noqa: F401 - a fixture
    posix_terminal,
    relayed,
    worker_desk,  # noqa: F401 - a fixture
)
from test_member_origin_rows_and_owner import kind_of, talk
from test_worker_client_loss import client, held, lab, wait_until  # noqa: F401 - lab is a fixture

from tests._env import minimal_env
from tests._old_release import client_paths
from tests._source import CLIENT_PYTHONPATH

posix_workers = pytest.mark.skipif(os.name != "posix", reason="POSIX worker supervisor")


def member_without_a_kind(desk, install="ordinary", *, waits=False):  # noqa: F811
    session = desk.knock(install, waits=waits)
    if waits:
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
    assert refused(desk, session, member) == "unavailable"
    for newcomer in newcomers:
        desk.register(newcomer)
        assert desk.kinds_sent(newcomer) == {None}
        assert desk.kind(newcomer) == "unknown"


def journal(desk):  # noqa: F811
    return desk.dev.socket_path.with_name(desk.dev.socket_path.name + ".workers.sqlite3")


HISTORIES = pytest.mark.parametrize("history", ["memory", "journal"])
UNAVAILABLE = "worker_history_unavailable"


def make_unreadable(desk, history):  # noqa: F811
    """The file of this history, which the owner's warning names."""
    if history == "journal":
        journal(desk).write_bytes(b"This is not a database. " * 200)
        journal(desk).chmod(0o600)
        return journal(desk)
    desk.sql("ALTER TABLE worker_installations RENAME TO kept")
    desk.sql("CREATE TABLE worker_installations (unreadable TEXT)")
    return desk.dev.socket_path.with_name(desk.dev.socket_path.name + ".notices.sqlite3")


def make_readable(desk, history):  # noqa: F811
    if history == "memory":
        desk.sql("DROP TABLE worker_installations")
        desk.sql("ALTER TABLE kept RENAME TO worker_installations")
        return
    journal(desk).unlink()
    os.close(private_file(journal(desk), create=True))
    with closing(sqlite3.connect(journal(desk))) as db, db:  # The columns of v0.5.3. It names no worker.
        db.execute("CREATE TABLE launches (task TEXT PRIMARY KEY, grant_id TEXT NOT NULL, number INTEGER, "
                   "kind TEXT, session TEXT UNIQUE, member TEXT, epoch INTEGER, state TEXT)")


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
        newcomer, proofs = desk.knock("workers", waits=True), desk.proofs()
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
    with desk.client():
        can_be_normal(desk)
        session, member = member_without_a_kind(desk)
        vouched, approved = session_with_a_proof(desk), desk.knock()
        desk.decide(approved)
        if when == "while the client runs":
            make_unreadable(desk, "memory")
            nothing_is_normal(desk, session, member, vouched, approved)
            return
    make_unreadable(desk, "memory")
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
        by_hand = desk.knock("workers", waits=True)
        desk.decide(by_hand, install="workers")
        for session in (by_hand, vouched):
            desk.register(session, "workers")
            assert {(body.get("origin"), body.get("requester_member_id"))
                    for _, body in desk.enrollments(session)} == {(None, None)}
            assert desk.kind(session, "workers") == "unknown"
        # The worker's own session enrolls a new member, without the supervisor.
        (_, first), = desk.enrollments(worker)
        assert (first["origin"], first["requester_member_id"]) == ("worker", lab.leader)
        before = desk.ask(worker, "binding_status", "workers")["bound_member"]["member_id"]
        desk.ask(worker, "release_binding", "workers")
        member = desk.register(worker, "workers")
        assert member != before
        _, again = desk.enrollments(worker)
        assert again[1]["member_token"] != first["member_token"]
        assert (again[1].get("origin"), again[1].get("requester_member_id")) == (None, None)
        assert kind_of(desk, member) == "unknown"


# What v0.5.3 left behind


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


def is_for_workers(desk):  # noqa: F811
    session, member = member_without_a_kind(desk, "workers", waits=True)
    assert refused(desk, session, member, "workers") == "conflict"
    newcomer = desk.knock("workers", waits=True)
    with pytest.raises(ClientError) as error:
        desk.decide(newcomer, install="workers", owner_decision=True)
    assert (error.value.code, desk.state(newcomer)) == ("conflict", "pending")
    can_be_normal(desk)  # Another installation of the same Client isn't affected.


@posix_workers
def test_workers_of_v0_5_3_are_remembered_after_the_update(after_v0_5_3):
    desk = after_v0_5_3  # noqa: F811
    before = journal(desk).read_bytes()
    with desk.client():
        is_for_workers(desk)
    assert journal(desk).read_bytes() == before, "the Client only reads the journal"
    journal(desk).unlink()
    with desk.client():  # By now the Client has a memory of its own.
        is_for_workers(desk)


@posix_workers
def test_a_worker_of_v0_5_3_is_remembered_under_another_server_address(after_v0_5_3):
    """The active address says nothing about it. What counts is the address stored for the credential."""
    desk = after_v0_5_3  # noqa: F811
    with relayed(desk.server_port) as elsewhere:
        configure(desk.dev, server_url=f"http://127.0.0.1:{elsewhere.server_port}")
        desk.relay = elsewhere
        with desk.client():
            is_for_workers(desk)


def saved_for(desk, install, source):  # noqa: F811
    """The pair of the worker's launch, in another source and for this installation."""
    (session, member), = launches(desk, "SELECT session, member FROM launches")
    (address,), = desk.sql("SELECT server_url FROM sessions JOIN credential_servers GROUP BY server_url")
    if source == "saved binding":
        desk.sql("INSERT INTO session_member_bindings (server_url, harness_instance_id, session_key, member_id, "
                 "member_token, scope, state) VALUES (?, ?, ?, ?, ?, ?, 'unbound')",
                 address, install, session, member, secrets.token_urlsafe(32), secrets.token_hex(32))
    else:
        desk.sql("INSERT INTO retired_sessions VALUES (?, ?, ?, ?, 'dsh', ?, 'Worker')",
                 address, install, session, secrets.token_hex(32), member)


@posix_workers
@pytest.mark.parametrize("source", ["saved binding", "retired session"])
def test_a_pair_of_two_installations_in_two_sources_names_neither(after_v0_5_3, source):
    desk = after_v0_5_3  # noqa: F811
    saved_for(desk, "ordinary", source)
    with desk.client():
        assert desk.sql("SELECT * FROM worker_installations") == []
        can_be_normal(desk, "workers")
        can_be_normal(desk)


@posix_workers
@pytest.mark.parametrize("source", ["saved binding", "retired session"])
def test_an_installation_in_two_sources_counts_once(after_v0_5_3, source):
    desk = after_v0_5_3  # noqa: F811
    saved_for(desk, "workers", source)
    with desk.client():
        is_for_workers(desk)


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


# A launch that the journal shows only after the Client's start (#1171, F2)


@contextmanager
def launched_later(desk):  # noqa: F811
    """The Client starts while the journal names no worker. ``appears`` puts the launch back while it runs.

    The second value is a session of the worker's installation that waits for the owner's decision. It
    made its first call before the person signed in, so it hasn't joined by itself.
    """
    launches(desk, "ALTER TABLE launches RENAME TO later")
    launches(desk, "CREATE TABLE launches AS SELECT * FROM later WHERE 0")

    def appears():
        launches(desk, "INSERT INTO launches SELECT * FROM later")

    with desk.signed_out():
        waiting = desk.knock("workers", waits=True)
    with desk.client():
        assert desk.sql("SELECT * FROM worker_installations") == []
        yield appears, waiting


@posix_workers
@pytest.mark.parametrize("check", [
    "approval", "approval after joining", "one-time call", "session list", "origin list",
])
def test_a_launch_that_appears_later_counts_at_the_next_check(after_v0_5_3, check):
    """Each of these reads the journal again. The one that finds the launch already goes by it."""
    desk = after_v0_5_3  # noqa: F811
    with launched_later(desk) as (appears, waiting):
        session, member = member_without_a_kind(desk, "workers")
        joined, proofs = desk.knock("workers"), desk.proofs()
        appears()
        if check == "approval":
            with pytest.raises(ClientError) as error:
                desk.decide(waiting, install="workers", owner_decision=True)
            assert (error.value.code, desk.state(waiting)) == ("conflict", "pending")
            assert desk.proofs() == proofs
        elif check == "approval after joining":
            # The chat called before anything named its installation as one for workers, so it joined like
            # any other chat, without a proof (joining.md, condition 3). The launch found now still refuses
            # the owner's proof, and that refusal writes none.
            with pytest.raises(ClientError) as error:
                desk.decide(joined, install="workers", owner_decision=True)
            assert (error.value.code, desk.state(joined)) == ("conflict", "approved")
            assert desk.proofs() == proofs
        elif check == "one-time call":
            assert refused(desk, session, member, "workers") == "conflict"
        else:
            desk.owner("sessions" if check == "session list" else "session_origins")
        assert desk.sql("SELECT * FROM worker_installations") == [("workers",)]
        is_for_workers(desk)
        assert desk.sql("SELECT * FROM worker_installations") == [("workers",)], "the other one stays ordinary"


@posix_workers
def test_a_chat_that_calls_after_the_launch_was_found_waits_for_the_owner(after_v0_5_3):
    """J13: once a check has found the launch, a new chat with that key gets ``session_pending`` and does
    not join by itself. The chat that joined before the launch was found keeps working."""
    desk = after_v0_5_3  # noqa: F811
    with launched_later(desk) as (appears, _):
        early = desk.knock("workers")  # Nothing names the installation as one for workers yet.
        appears()
        desk.owner("sessions")  # A check finds the launch.
        assert desk.sql("SELECT * FROM worker_installations") == [("workers",)]
        late, proofs = str(uuid4()), desk.proofs()
        with pytest.raises(ClientError) as error:
            desk.ask(late, "list_rooms", "workers")
        assert (error.value.code, desk.state(late), desk.proofs()) == ("session_pending", "pending", proofs)
        # The chat that joined earlier keeps working.
        member = desk.register(early, "workers")
        assert desk.ask(early, "binding_status", "workers")["bound_member"]["member_id"] == member


@posix_workers
@pytest.mark.parametrize("launch", ["two installations", "another member", "unfinished"])
def test_a_later_launch_without_one_exact_match_names_no_installation(after_v0_5_3, launch):
    """A later check follows the same rule as the start."""
    desk = after_v0_5_3  # noqa: F811
    if launch == "two installations":
        saved_for(desk, "ordinary", "saved binding")
    else:
        launches(desk, "UPDATE launches SET member = ?", str(uuid4()) if launch == "another member" else None)
    with launched_later(desk) as (appears, _):
        appears()
        for method in ("sessions", "session_origins"):
            desk.owner(method)
        can_be_normal(desk, "workers")
        can_be_normal(desk)
        assert desk.sql("SELECT * FROM worker_installations") == []


def test_without_a_journal_nothing_changes(desk):  # noqa: F811
    for _ in range(2):
        with desk.client():
            can_be_normal(desk)
            assert UNAVAILABLE not in desk.owner("sessions")
        assert not journal(desk).exists()


# While the history can't be read


@HISTORIES
def test_without_a_readable_history_only_the_kind_is_missing(desk, history):  # noqa: F811
    newcomer = desk.waiting()
    with desk.client():
        session, member = member_without_a_kind(desk)
        vouched, approved, other = session_with_a_proof(desk), desk.knock(), session_with_a_proof(desk)
        desk.decide(approved)
        assert UNAVAILABLE not in desk.owner("sessions")
    file, written = make_unreadable(desk, history), desk.dev.log.stat().st_size
    with desk.client():
        settled(desk, session)
        nothing_is_normal(desk, session, member, vouched, approved)
        # The owner's word can't be recorded now, and nothing else is written in its place.
        # A new chat waits while the Client's own memory can't be read (J21), and joins when it's only the journal.
        late, proofs = desk.knock(waits=history == "memory"), desk.proofs()
        for undecided, state in ((newcomer, "pending"), (late, "pending" if history == "memory" else "approved")):
            with pytest.raises(ClientError) as error:
                desk.decide(undecided, owner_decision=True)
            assert (error.value.code, desk.state(undecided), desk.proofs()) == ("unavailable", state, proofs)
        # An ordinary approval works as always, also in a script, and the session chats.
        done = desk.command("approve", "ordinary", newcomer)
        assert done.returncode == 0, done.stderr
        assert (desk.state(newcomer), desk.proofs()) == ("approved", proofs)
        desk.decide(late)
        nothing_is_normal(desk, session, member, newcomer, late)
        room = desk.ask(session, "create_room", name="Goes on", visibility="public")["room_id"]
        desk.ask(newcomer, "join_room", room_id=room, client_request_id="join")
        board = desk.ask(newcomer, "get_board", room_id=room)
        desk.ask(newcomer, "ack_board", room_id=room, version=board["version"])
        assert desk.ask(newcomer, "send_message", room_id=room, client_message_id="first", text="Hello")["message_id"]
        # Only the owner reads about it.
        assert desk.owner("sessions")[UNAVAILABLE] is True
        for method in ("binding_status", "list_rooms", "notifications"):
            assert UNAVAILABLE not in json.dumps(desk.ask(newcomer, method))
        with pytest.raises(ClientError):
            desk.ask(newcomer, "sessions")
    log = desk.dev.log.read_bytes()[written:].decode(errors="replace")
    warning, = (line for line in log.splitlines() if file.name in line)
    config = json.loads(desk.dev.config_path.read_text())
    for private in (session, member, vouched, newcomer, config["account_token"], config["installs"][0]["binding_key"]):
        assert private not in warning

    make_readable(desk, history)
    with desk.client():
        settled(desk, session)
        assert UNAVAILABLE not in desk.owner("sessions")
        assert record(desk, session, member)["origin"] == "normal"
        desk.register(other)
        assert desk.kinds_sent(other) == {"normal"}


def test_a_new_chat_is_not_turned_away_while_the_memory_cannot_be_read(desk):  # noqa: F811
    """J21: Nothing can show then whether the installation is for workers, so a new chat waits for the owner.

    Chats that were already in go on. Once the memory can be read again, a chat that only waited for this
    reason joins with its next call, and a rejected one stays out.
    """
    def first_call(session):
        with pytest.raises(ClientError) as refused:
            desk.ask(session, "list_rooms")
        return refused.value

    with desk.client():
        already, _ = member_without_a_kind(desk)
        make_unreadable(desk, "memory")
        approved, patient, rejected = (str(uuid4()) for _ in range(3))
        for session in (approved, patient, rejected, patient):  # Asking again changes nothing.
            answer = first_call(session)
            assert answer.code == "session_pending", answer
            assert f" approve ordinary {session}" in str(answer)
            assert (desk.state(session), desk.proofs()) == ("pending", 0)
        desk.decide(approved)
        desk.decide(rejected, "rejected")
        desk.register(approved)
        assert (desk.kinds_sent(approved), desk.kind(approved), desk.proofs()) == ({None}, "unknown", 0)
        for session in (already, approved):
            assert desk.ask(session, "create_room", name="Goes on")["room_id"]

        make_readable(desk, "memory")
        assert desk.state(patient) == "pending"
        assert first_call(patient).code == "not_registered"
        assert (desk.state(patient), desk.proofs()) == ("approved", 0)
        desk.register(patient)
        assert desk.kind(patient) == "unknown"
        assert first_call(rejected).code == "unauthorized"
        assert desk.state(rejected) == "rejected"


@pytest.mark.parametrize("history, reserved", [
    ("readable", False), ("memory", False), ("journal", False), ("readable", True), ("journal", True),
], ids=["readable", "no_memory", "no_journal", "reserved", "reserved_no_journal"])
def test_the_owners_rejection_needs_no_worker_history(desk, history, reserved):  # noqa: F811
    """The history only decides about approvals. ``owner_decision`` changes nothing about a rejection (#1102)."""
    # Two chats of each sort: one rejected with the field, and one without it to compare with.
    with desk.signed_out():  # They wait since before the sign-in, until their own next call (joining.md).
        waiting = [desk.knock(waits=True) for _ in range(2)]
        undecided = desk.knock(waits=True)
    with desk.client():
        joined = [desk.knock() for _ in range(2)]
        members = [member_without_a_kind(desk)[0] for _ in range(2)]
        vouched = [session_with_a_proof(desk) for _ in range(2)]
    if reserved:
        desk.sql("INSERT INTO worker_installations VALUES ('ordinary')")
    if history != "readable":
        make_unreadable(desk, history)
    with desk.client():
        assert [desk.state(session) for session in (*waiting, undecided, *joined)] == ["pending"] * 3 + ["approved"] * 2
        for chat, twin in (waiting, joined, members, vouched):
            answers, proofs = [], [desk.proofs()]
            for session, fields in ((twin, {}), (chat, {"owner_decision": True})):
                answers.append(desk.decide(session, state="rejected", **fields))
                proofs.append(desk.proofs())
                assert desk.state(session) == "rejected"
                with pytest.raises(ClientError) as error:
                    desk.ask(session, "list_rooms")
                answers[-1] = (answers[-1], error.value.code)
            assert answers[0] == answers[1]
            assert proofs[0] - proofs[1] == proofs[1] - proofs[2], "only one of them lost its proof"
        # An approval by the owner's word still gets today's refusal, and changes nothing.
        proofs = desk.proofs()
        for session, state in ((undecided, "pending"), (waiting[0], "rejected")):
            if history == "readable" and not reserved:
                break
            with pytest.raises(ClientError) as error:
                desk.decide(session, owner_decision=True)
            assert error.value.code == ("conflict" if history == "readable" else "unavailable")
            assert (desk.state(session), desk.proofs()) == (state, proofs)


@posix_terminal
@HISTORIES
@pytest.mark.parametrize("answer", ["yes", "no"])
def test_at_a_terminal_the_owner_hears_first_that_there_will_be_no_proof(desk, history, answer):  # noqa: F811
    session = desk.waiting()
    make_unreadable(desk, history)
    with desk.client():
        parts = talk(desk, "approve", "ordinary", session, steps=[(session, lambda: None, f"{answer}\n")])
        assert len(parts) == 2, "one question is enough"
        assert sum("proof" in line for line in parts[0].splitlines()) == 1, parts
        assert (desk.state(session), desk.proofs()) == ("approved" if answer == "yes" else "pending", 0)
        if answer == "yes":
            desk.register(session)
            assert desk.kinds_sent(session) == {None}
            assert desk.kind(session) == "unknown"


@posix_terminal
def test_an_approval_that_loses_its_history_is_refused_and_not_repeated(desk):  # noqa: F811
    """It could be read when the question was chosen, and can't be read any more when the owner says yes."""
    session = desk.waiting()
    with desk.client():
        parts = talk(desk, "approve", "ordinary", session,
                     steps=[(session, lambda: make_unreadable(desk, "memory"), "yes\n")])
        assert len(parts) == 2, "no second question"
        assert "proof" not in parts[0]
        assert "again" in parts[1], "the owner is asked to run the command again"
        assert (desk.state(session), desk.proofs()) == ("pending", 0)


@posix_terminal
@posix_socket
@pytest.mark.parametrize("history", ["readable", "unreadable"])
def test_an_approval_whose_answer_is_lost_is_sent_once(desk, history):  # noqa: F811
    session = desk.waiting()
    with desk.client(), tapped(desk) as tap:
        if history == "unreadable":
            make_unreadable(desk, "memory")
        tap.lost.add("decide_session")
        own = desk.dev.config_path.read_text()
        configure(desk.dev, socket_path=str(tap.path))
        try:
            parts = talk(desk, "approve", "ordinary", session, steps=[(session, lambda: None, "yes\n")])
        finally:
            desk.dev.config_path.write_text(own)
        assert len(parts) == 2, "no second question"
        sent, = (request["params"] for request in tap.seen if request["method"] == "decide_session")
        assert sent.get("owner_decision", False) is (history == "readable")
        assert (desk.state(session), desk.proofs()) == ("approved", int(history == "readable"))
