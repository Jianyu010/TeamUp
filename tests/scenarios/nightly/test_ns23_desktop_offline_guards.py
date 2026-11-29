"""Installed guards for interrupted authorization and late room reads."""

import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import pytest

from tests.scenarios._desktop_offline import (
    OFFLINE_SECONDS,
    WORKSPACE,
    grant_header,
    live,
    populate,
    read,
    sign_in,
)
from tests.scenarios._room_sync import room_sync_stack
from tests.scenarios._scenario_browser import account_cli, console_listener
from tests.scenarios._stack import (
    clean_env,
    command,
    new_secret,
    run_with_tty,
)


@pytest.fixture
def offline_stack(ws, workspace_venv):
    with room_sync_stack(ws, workspace_venv, desktop=True) as stack:
        yield stack


@pytest.mark.scenario("NS-23", "Interrupted desktop renewal preserves the active offline deadline")
def test_interrupted_renewal_does_not_extend_cached_pages(offline_stack):
    stack = offline_stack
    grant, actor, room, _ = populate(stack)
    path = stack.first_reader.socket_path.with_suffix(".sock.console.sqlite3")

    def issue_time(value):
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("UPDATE admission SET issued = ?", (value,))

    deadline = int(time.time()) + 45
    issue_time(deadline - OFFLINE_SECONDS)
    stack.relay.online.clear()
    with console_listener(stack.first_reader, desktop=True) as (console, _):
        cached = read(console, WORKSPACE, grant)
        assert (cached["connection"], cached["offline_expires_at"]) == ("connecting", deadline)
        stack.relay.online.set()
        assert sign_in(console, stack, grant)["offline_grant"] == grant
        stack.relay.online.clear()
        updating = read(console, WORKSPACE, grant)
        assert (updating["connection"], updating["offline_expires_at"]) == ("updating", deadline)
        assert read(console, "/api/room", grant, session=actor, room=room)["messages"]
        issue_time(int(time.time()) - OFFLINE_SECONDS)
        assert console.get("/api/room", params={"session": actor, "room": room},
                           headers=grant_header(grant)).status_code == 409
        assert console.get("/api/tasks", params={"room": room},
                           headers=grant_header(grant)).status_code == 409
        expired = console.get(WORKSPACE, headers=grant_header(grant))
        assert expired.status_code == 409
        assert expired.json() == {"state": "sign_in_required", "reason": "offline_expired"}
        stack.relay.online.set()
        renewed = sign_in(console, stack, grant, automatic=False)["offline_grant"]
        assert renewed != grant
        live(console, renewed)


@pytest.mark.scenario("NS-24A", "A CLI account switch invalidates the former desktop cache")
def test_profile_change_rejects_previous_account_cache(offline_stack):
    stack = offline_stack
    grant, actor, room, _ = populate(stack)
    password = new_secret()
    account_cli(stack.relay.upstream, "create", "another-account", password=password)
    argv, env = command("client", stack.first_reader.bin_dir)
    status, output = run_with_tty(
        [*argv, "login", "--config", str(stack.first_reader.config_path), "--username", "another-account"],
        [password],
        clean_env() | env,
    )
    assert status == 0, output.replace(password, "[redacted]")
    stack.relay.online.clear()
    with console_listener(stack.first_reader, desktop=True) as (console, _):
        assert console.get(WORKSPACE, headers=grant_header(grant)).status_code == 409
        assert console.get("/api/room", params={"session": actor, "room": room},
                           headers=grant_header(grant)).status_code == 409


@pytest.mark.scenario("NS-24B", "Forgetting a profile invalidates a grant before native startup completes")
def test_forget_without_loaded_grant(offline_stack):
    stack = offline_stack
    grant, _, _, _ = populate(stack)
    stack.relay.online.clear()
    with console_listener(stack.first_reader, desktop=True) as (console, _):
        assert read(console, WORKSPACE, grant)["connection"] == "connecting"
        route = "/api/offline-forget"
        assert console.post(route).status_code == 403
        assert console.post(route, headers={"Origin": str(console.base_url).rstrip("/")}).status_code == 200
        assert console.get(WORKSPACE, headers=grant_header(grant)).status_code == 409
    with console_listener(stack.first_reader, desktop=True) as (console, _):
        assert console.get(WORKSPACE, headers=grant_header(grant)).status_code == 409


@pytest.mark.scenario("NS-25", "A late authorized task response cannot repopulate an invalidated cache")
def test_late_task_page_cannot_repopulate_cache(offline_stack):
    stack = offline_stack
    grant, _, room, _ = populate(stack)
    path = "/api/tasks"
    with console_listener(stack.first_reader, desktop=True) as (console, _):
        assert sign_in(console, stack, grant)["offline_grant"] == grant
        live(console, grant)
        with (
            ThreadPoolExecutor(max_workers=1) as pool,
            stack.relay.pause_exchange(f"/v1/rooms/{room}/tasks") as paused,
        ):
            task = pool.submit(read, console, path, grant, room=room, status="open")
            assert paused.reached.wait(5)
            stack.api.call("POST", f"/v1/rooms/{room}/leave", stack.reader.token)
            authorized = read(console, WORKSPACE, grant)
            assert not any(item["id"] == room and item["memberships"] for item in authorized["rooms"])
            paused.release.set()
            assert task.result(timeout=8) == {"state": "unavailable"}
        stack.relay.online.clear()
        assert read(console, WORKSPACE, grant)["connection"] == "connecting"
        assert read(console, path, grant, room=room, status="open") == {"state": "unavailable"}


@pytest.mark.scenario("NS-27", "A late account check cannot authorize a write after revocation")
def test_late_account_check_cannot_dispatch_write(offline_stack):
    stack = offline_stack
    grant, _, _, _ = populate(stack)
    with console_listener(stack.first_reader, desktop=True) as (console, _):
        assert sign_in(console, stack, grant)["offline_grant"] == grant
        live(console, grant)
        origin = str(console.base_url).rstrip("/")
        with (
            ThreadPoolExecutor(max_workers=1) as pool,
            stack.relay.pause_exchange("/v1/auth/capabilities") as paused,
        ):
            write = pool.submit(
                console.post, "/api/wake-settings",
                headers={**grant_header(grant), "Origin": origin}, json={"enabled": False},
            )
            assert paused.reached.wait(5)
            account_cli(stack.relay.upstream, "disable", stack.account)
            denied = console.get(WORKSPACE, headers=grant_header(grant))
            assert denied.status_code == 409
            assert denied.json() == {"state": "sign_in_required", "reason": "session_revoked"}
            paused.release.set()
            response = write.result(timeout=8)
            assert response.status_code == 409 and response.json() == {"state": "offline"}
        stack.relay.online.clear()
        assert console.get(WORKSPACE, headers=grant_header(grant)).status_code == 409
