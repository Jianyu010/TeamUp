"""The maintenance API survives real Server and signed-in Client lifecycles."""

import pytest

from tests.scenarios._maintenance_notices import (
    ROUTE,
    announce,
    maintenance_cli,
    signed_in_consoles,
)
from tests.scenarios._stack import Server


@pytest.mark.parametrize("outcome", ["completed", "rolled_back"])
def test_notice_and_outcome_recover_across_restarts(ws, outcome):
    with signed_in_consoles(ws) as (server, (first, _), (second, _)):
        pending = announce(server, "deployment")
        for console in (first, second):
            assert console.get(ROUTE).json() == {"state": "ready", "notice": pending}

        server.stop()
        assert second.get(ROUTE).json() == {"state": "unavailable"}
        server.start()
        assert second.get(ROUTE).json() == {"state": "ready", "notice": pending}

        server.stop()
        finished = maintenance_cli(server, "finish", "--id", "deployment", "--outcome", outcome)
        server.start()
        for console in (first, second):
            assert console.get(ROUTE).json() == {"state": "ready", "notice": finished}


def test_operator_can_reconcile_an_exact_missing_notice(ws):
    server = Server(ws, {})
    options = ("finish", "--id", "absent", "--outcome", "rolled_back")
    assert "Unknown maintenance notice ID" in maintenance_cli(server, *options, exit_code=2)
    assert maintenance_cli(server, *options, "--if-present") is None
    assert maintenance_cli(
        server, "finish", "--id", "bad id", "--outcome", "rolled_back", "--if-present", exit_code=2
    )


    sidecar = server.db.with_name(server.db.name + ".maintenance-notices.sqlite3")
    sidecar.touch(mode=0o600)
    sidecar.write_bytes(b"not a SQLite database")
    assert "storage is unavailable" in maintenance_cli(
        server, *options, "--if-present", exit_code=2,
    )
