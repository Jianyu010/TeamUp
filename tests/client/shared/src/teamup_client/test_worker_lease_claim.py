"""Background workers take their sessions' saved leases over, all of them or none (#1108)."""

import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest
from teamup_client._binding_types import Lease
from teamup_client._config import Binding
from teamup_client._notices import open_store
from teamup_client.main import build_coordinator

INSTALL = "workers"
FIRST, SECOND = (INSTALL, "first-chat"), (INSTALL, "second-chat")
OTHER = ("desktop", "other-chat")
SAVED = {identity: ("dsh", identity[1]) for identity in (FIRST, SECOND, OTHER)}


async def _driver(*_args):
    return True


def client(store, workers=None):
    config = SimpleNamespace(
        server_url="http://127.0.0.1:1",
        enrollment_key=None,
        account_token="account-token",
        bindings=tuple(
            Binding(f"binding-{session}", f"token-{session}", install, session, harness="dsh")
            for install, session in SAVED
        ),
        installs=(),
    )
    return build_coordinator(config, None, store, None, None, {"dsh": _driver}, workers=workers)


def test_a_failed_deletion_leaves_every_saved_lease_of_the_workers_until_a_retry(tmp_path):
    """The second deletion fails: neither worker may be taken over, on disk or in memory."""
    socket = tmp_path / "client.sock"

    def rows(statement="SELECT harness_instance_id, session_key, kind, address FROM session_leases"):
        """Through a connection of its own, so only what the Client committed counts."""
        with closing(sqlite3.connect(f"{socket}.notices.sqlite3")) as db, db:
            return {(install, session): (kind, address)
                    for install, session, kind, address in db.execute(statement)}

    def routes(built):
        """Where the Client delivers each chat's mentions now."""
        leases = {identity: built.bindings.wake_target(identity).lease for identity in SAVED}
        return {identity: (lease.kind, lease.address) for identity, lease in leases.items()}

    # An earlier Client took the workers' chats for ordinary ones of the app.
    with open_store(socket) as store:
        earlier = client(store)
        for identity, (kind, address) in SAVED.items():
            earlier.bindings.set_lease(identity, Lease(kind, address))
    assert rows() == SAVED

    workers = SimpleNamespace(
        install_id=INSTALL,
        owns=lambda identity: identity in (FIRST, SECOND),
        ownership_pending=lambda identity: False,
        review=None,
    )
    with open_store(socket) as store:
        built = client(store, workers)
        assert routes(built) == SAVED

        # Whichever lease goes first, the deletion after it fails.
        rows("CREATE TRIGGER second_fails BEFORE DELETE ON session_leases "
             f"WHEN (SELECT count(*) FROM session_leases) < {len(SAVED)} "
             "BEGIN SELECT RAISE(ABORT, 'second deletion'); END")
        with pytest.raises(sqlite3.Error, match="second deletion"):
            built.bindings.claim_worker_leases(INSTALL)
        assert rows() == SAVED, "a saved lease is gone although the step failed"
        assert routes(built) == SAVED, "a worker was taken over although the step failed"

        rows("DROP TRIGGER second_fails")
        built.bindings.claim_worker_leases(INSTALL)
        assert rows() == {OTHER: SAVED[OTHER]}
        assert routes(built) == {
            FIRST: ("managed-worker", FIRST[1]),
            SECOND: ("managed-worker", SECOND[1]),
            OTHER: SAVED[OTHER],
        }
