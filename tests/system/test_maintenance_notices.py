"""The maintenance API survives real Server and signed-in Client lifecycles."""

import pytest

from tests.scenarios._maintenance_notices import (
    ROUTE,
    announce,
    maintenance_cli,
    signed_in_consoles,
)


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
