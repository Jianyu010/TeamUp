"""Run two signed-in Clients and a Server for maintenance acceptance tests."""

import json
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from subprocess import run

from tests.scenarios._scenario_browser import account_cli, client_console, console_login
from tests.scenarios._stack import Api, Server, allow, clean_env, command, new_secret

ROUTE = "/api/maintenance-notice"
IMPACT = "Sending messages and updating tasks may be interrupted."


def maintenance_cli(server, *arguments, exit_code=0):
    argv, env = command("server")
    result = run(
        [*argv, "maintenance-notice", "--db", str(server.db), *arguments],
        check=False,
        capture_output=True,
        text=True,
        env=clean_env() | env,
        timeout=allow(10),
    )
    assert result.returncode == exit_code, result.stderr
    return json.loads(result.stdout)["notice"] if exit_code == 0 else result.stderr


def announce(server, notice_id):
    now = datetime.now(UTC)
    return maintenance_cli(
        server, "announce", "--id", notice_id, "--message", IMPACT,
        "--starts-at", (now + timedelta(seconds=15)).isoformat(),
        "--ends-at", (now + timedelta(minutes=3)).isoformat(),
    )


@contextmanager
def signed_in_consoles(ws):
    password = new_secret()
    server = Server(ws, {})
    account_cli(server, "create", "alice", password=password)
    account_cli(server, "create", "bob", password=password)
    server.start()
    with (
        client_console(ws, server, "alice") as (alice, first, first_url),
        client_console(ws, server, "bob", bindings=0) as (_, second, second_url),
        closing(Api(server.url, trust_env=False)) as api,
    ):
        token = api.call(
            "POST", "/v1/auth/login", json={"username": "alice", "password": password}
        )["access_token"]
        binding = alice.bindings[0]
        api.enroll(
            token, "Alice agent", harness=binding["harness_instance_id"],
            session=binding["session_key"], token=binding["member_token"],
        )
        assert second.get(ROUTE).status_code == 409
        assert second.get(ROUTE, headers={"Authorization": ""}).status_code == 401
        console_login(first, "alice", password)
        console_login(second, "bob", password)
        assert first.get("/api/workspace").json()["sessions"][0]["state"] == "ready"
        assert second.get("/api/workspace").json()["sessions"] == []
        assert second.get(ROUTE).json() == {"state": "ready", "notice": None}

        yield server, (first, first_url), (second, second_url)
