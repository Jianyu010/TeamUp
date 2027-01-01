"""Joining without a question, step 1 (#983, #957): docs/modules/joining.md at
7cce4d52b10f74c17de4c5d7f13cd95d8e21ea15, the rows J13 and J14 of "Use cases / Joining".

Both need an installation that had workers, so both run on the POSIX worker rig of
test_worker_client_loss behind the relay of test_member_origin_approval.
"""

from __future__ import annotations

from uuid import uuid4

import pytest
from teamup_client.ipc import ClientError
from test_member_origin_approval import posix_workers, worker_desk  # noqa: F401 - the fixture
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
