"""Joining without a question, step 1 (#983, #957): docs/modules/joining.md at
8e5665278851fac2c93afa8db822b5c02d8a430e, the rows J13, J14 and J19 of "Use cases / Joining".

All three need an installation that had workers, so they run on the POSIX worker rig of
test_worker_client_loss behind the relay of test_member_origin_approval.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from uuid import uuid4

import pytest
from teamup_client.ipc import ClientError
from test_member_origin_approval import install, posix_workers, worker_desk  # noqa: F401 - the fixture
from test_worker_client_loss import client, held, lab  # noqa: F401 - lab is a fixture


@posix_workers
def test_a_session_with_a_worker_installation_key_never_joins_by_itself(worker_desk):  # noqa: F811
    """J13: A session with the key of a worker installation that the supervisor didn't start,
    also after the policy is gone: `session_pending`. It never joins by itself. Holds today."""
    desk, lab = worker_desk, worker_desk.lab  # noqa: F811
    home = lab.root / "dsh"
    (home / "hold").write_text("2")
    with client(lab, "workers"):  # the supervisor starts a worker under the policy
        lab.create("dsh")
        held(home)
    lab.policy.unlink()  # the policy is gone
    session = str(uuid4())
    for _ in range(2):  # two starts of the Client without the policy
        with desk.client():
            for _ in range(2):  # two calls of the stray session each
                with pytest.raises(ClientError) as refused:
                    desk.ask(session, "register", install="workers", name="Stray chat", description="Joins.")
                assert refused.value.code == "session_pending", refused.value
            assert desk.state(session) == "pending"


@posix_workers
def test_the_supervisor_starts_a_worker_as_today(worker_desk):  # noqa: F811
    """J14: The supervisor starts a worker: the worker starts as today, with the kind `worker`.
    Holds today."""
    desk, lab = worker_desk, worker_desk.lab  # noqa: F811
    home = lab.root / "dsh"
    (home / "hold").write_text("2")
    with client(lab, "workers"):
        lab.create("dsh")
        held(home)
        (session, state), = desk.sql(
            "SELECT session_key, state FROM sessions WHERE harness_instance_id = 'workers'")
        assert (state, desk.proofs()) == ("approved", 0)
        sent = desk.enrollments(session)
        assert {(body.get("origin"), body.get("requester_member_id")) for _, body in sent} == {
            ("worker", lab.leader)}
        assert desk.kind(session, "workers") == "worker"


@posix_workers
def test_an_unreadable_journal_keeps_a_known_worker_installation_waiting_and_lets_another_join(
    worker_desk,  # noqa: F811
):
    """J19: The worker journal can't be read. A session calls with the key of an installation that
    the Client's memory or the policy names as a worker installation, and another with a key that
    only the journal could show to be one: the first gets `session_pending`. The second joins
    without a proof, and the Client sends no kind for it. Fails today.

    The part of the row about a yes for the app is step 9 and stays out. The Client runs without
    the policy, because a Client started with the option stops on a journal it can't read; what
    names the first installation is the Client's own memory of the worker that ran before."""
    desk, lab = worker_desk, worker_desk.lab  # noqa: F811
    home = lab.root / "dsh"
    (home / "hold").write_text("2")
    with client(lab, "workers"):  # a worker ran under the policy
        lab.create("dsh")
        held(home)
    config = json.loads(lab.dev.config_path.read_text())
    config["installs"] = [*config["installs"], install("former")]
    lab.dev.config_path.write_text(json.dumps(config))
    path = Path(str(lab.dev.socket_path) + ".workers.sqlite3")
    with closing(sqlite3.connect(path, autocommit=True)) as journal:  # only the journal knows "former"
        journal.execute(
            "INSERT INTO launches(task, grant_id, number, kind, state, install_id) "
            "VALUES ('past-task', 'past-grant', 1, 'dsh', 'done', 'former')"
        )
    path.write_bytes(b"not a database, " * 512)  # the journal can't be read
    known, former = str(uuid4()), str(uuid4())
    with desk.client():
        with pytest.raises(ClientError) as refused:
            desk.ask(known, "register", install="workers", name="Known worker chat", description="Joins.")
        assert refused.value.code == "session_pending", refused.value
        assert desk.state(known) == "pending"
        desk.register(former, "former", "Former worker chat")  # joins like an ordinary chat
        assert desk.state(former) == "approved"
        assert desk.proofs() == 0, "the chat that joined got a proof"
        assert desk.kinds_sent(former) == {None}, "the Client sent a kind for the chat that joined"
