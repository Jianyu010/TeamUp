"""A revoked account session ends the browser and Windows Console sign-in (#663)."""

import asyncio
import json
import os
import signal
import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager, suppress
from pathlib import Path
from time import monotonic, sleep
from urllib.parse import urlsplit

import httpx
import pytest

from tests.scenarios._room_sync import (
    console_room,
    console_session_id,
    room_sync_stack,
    transcript,
)
from tests.scenarios._scenario_browser import (
    account_cli,
    console_listener,
    console_login,
)
from tests.scenarios._stack import (
    ROOT,
    Developer,
    allow,
    clean_env,
    command,
    new_secret,
    run_process,
    run_with_tty,
    tool,
    wait_for,
)

CHECK = "/v1/auth/capabilities"
WAKE = "/api/wake-settings"
SIGNED_OUT = {"state": "sign_in_required", "reason": "session_revoked"}
TRIGGERS = ("password change", "administrator reset", "disabled account")


def revoke(stack, trigger="password change"):
    if trigger == "disabled account":
        account_cli(stack.relay.upstream, "disable", stack.account)
        return
    replacement = new_secret()
    if trigger == "administrator reset":
        account_cli(
            stack.relay.upstream, "reset-password", stack.account, password=replacement
        )
    else:
        elsewhere = stack.api.call(
            "POST",
            "/v1/auth/login",
            json={"username": stack.account, "password": stack.password},
        )["access_token"]
        stack.api.call(
            "POST",
            "/v1/auth/password",
            elsewhere,
            json={"current_password": stack.password, "new_password": replacement},
        )
    stack.password = replacement


def post(console, path, body=None, **params):
    return console.post(
        path,
        params=params,
        headers={"Origin": str(console.base_url).rstrip("/")},
        **({} if body is None else {"json": body}),
    )


def checks(stack):
    return [
        call
        for call in stack.relay.calls(CHECK)
        if "include_session_status" in call.query
    ]


def assert_signed_out(response, body=SIGNED_OUT):
    assert (response.status_code, response.json()) == (409, body)


def wait_until_signed_out(console):
    wait_for(
        lambda: console.get("/api/workspace").status_code == 409,
        timeout=9,
        what="the Console to notice the revoked session",
    )


def after_the_poll_interval():
    """Let the next Workspace poll ask the Server again."""
    sleep(5.1)


def create_task(stack, room, title):
    return stack.api.call(
        "POST",
        f"/v1/rooms/{room}/tasks",
        stack.reader.token,
        json={"client_task_id": title, "title": title},
    )["task_id"]


async def exchange_messages(stack, room, text, developer=None):
    """The agent sends through its own Client session, and receives a reply."""
    client = developer or stack.first_reader
    async with client.agent() as agent:
        sent = await tool(
            agent,
            "send_message",
            room_id=room,
            text=text,
            client_message_id=new_secret()[:16],
        )
        stack.api.send(stack.writer, room, f"Reply to {text}")
        page = await tool(agent, "read_messages", room_id=room, after=0)
        assert f"Reply to {text}" in [item["text"] for item in page["messages"]]
        return sent


@contextmanager
def signed_in_console(stack):
    with stack.console(stack.first_reader) as console:
        console_session_id(console, stack.reader)
        yield console


@contextmanager
def headless_console(stack, developer=None, fresh_token=None, *, private=False):
    """A Console attached to a headless Client with a saved account token (#675).

    The profile holds an account token and an agent binding, the Client runs
    `serve` without `--console`, and the Console is attached later through
    `console-endpoint`, exactly as an owner does after `teamup-client login`.
    With `private`, requests use the Unix socket that `console-endpoint` reports
    on its second line, as the macOS app does, and never the TCP listener.
    """
    developer = developer or stack.profile("headless")
    first_run = "account_token" not in json.loads(developer.config_path.read_text())
    # The saved account token: what `teamup-client login` would leave behind.
    token = stack.api.call(
        "POST",
        "/v1/auth/login",
        json={"username": stack.account, "password": stack.password},
    )["access_token"]
    config = json.loads(developer.config_path.read_text())
    if first_run:
        config["account_token"] = token
        config["bindings"] = [stack.binding.copy()]
        developer.config_path.write_text(json.dumps(config))
        # Keep the in-memory Developer view in sync with the profile it serves.
        developer.bindings = [config["bindings"][0]]
        # One agent session bound to that account, so the workspace has content.
        stack.api.enroll(
            token,
            "Headless",
            harness=stack.binding["harness_instance_id"],
            session=stack.binding["session_key"],
            token=stack.binding["member_token"],
        )
    elif fresh_token is not None:
        config["account_token"] = fresh_token
        developer.config_path.write_text(json.dumps(config))
    argv, env = command("client", stack.bin_dir)
    proc = developer.ws.spawn(
        f"serve-{developer.name}",
        [*argv, "serve", "--config", str(developer.config_path)],
        clean_env() | env,
    )
    try:
        # A stopped Client leaves the socket file behind; serve replaces it.
        developer.socket_path.unlink(missing_ok=True)
        (developer.socket_path.parent / (developer.socket_path.name + ".lock")).unlink(
            missing_ok=True
        )
        wait_for(
            developer.socket_path.exists, proc=proc,
            timeout=30, what="the headless Client socket",
        )
        result = run_process(
            [*argv, "console-endpoint", "--config", str(developer.config_path)],
            env=clean_env() | env, capture_output=True, text=True, timeout=30,
        )
        assert result.returncode == 0, result.stderr
        endpoint = result.stdout.splitlines()
        url = urlsplit(endpoint[0])
        with httpx.Client(
            base_url=f"http://{url.netloc}",
            headers={"Authorization": f"Bearer {url.fragment}"},
            timeout=21,
            trust_env=False,
            **({"transport": httpx.HTTPTransport(uds=endpoint[1])} if private else {}),
        ) as console:
            yield console
    finally:
        proc.stop()


@pytest.mark.parametrize("trigger", TRIGGERS)
def test_a_revocation_ends_the_sign_in_and_every_route_says_why(ws, trigger):
    with room_sync_stack(ws) as stack:
        room = stack.create_room(name="Revoked", history_policy="retained")
        stack.api.send(stack.writer, room, "Protected text")
        task = create_task(stack, room, "Protected task")
        with signed_in_console(stack) as console:
            session = console_session_id(console, stack.reader)
            assert transcript(console_room(console, session, room))
            scope = {"session": session, "room": room}
            revoke(stack, trigger)
            wait_until_signed_out(console)

            login = console.get("/api/login")
            assert (login.status_code, login.json()) == (200, SIGNED_OUT)
            for path, params in (
                ("/api/workspace", {}),
                ("/api/room", scope),
                ("/api/room-members", scope),
                ("/api/room-board", scope),
                ("/api/tasks", {"room": room}),
                ("/api/team", {"session": session}),
                ("/api/my-invitations", {"session": session}),
                (WAKE, {}),
                ("/api/access", {}),
            ):
                assert_signed_out(console.get(path, params=params))
            assert_signed_out(post(console, WAKE, {"enabled": False}))
            assert_signed_out(post(console, f"/api/tasks/{task}/join", **scope))
            assert_signed_out(
                post(console, "/api/sessions/retire", session=session)
            )
            # The Client and its agent socket are still there.
            assert stack.first_reader.socket_path.exists()


@pytest.mark.parametrize("path", ["/api/room", "/api/tasks", WAKE])
def test_a_page_that_never_polls_workspace_is_signed_out_too(ws, path):
    with room_sync_stack(ws) as stack:
        room = stack.create_room(name="No polling", history_policy="retained")
        stack.api.send(stack.writer, room, "Protected text")
        with signed_in_console(stack) as console:
            session = console_session_id(console, stack.reader)
            params = {
                "/api/room": {"session": session, "room": room},
                "/api/tasks": {"room": room},
                WAKE: {},
            }[path]
            assert console.get(path, params=params).status_code == 200
            revoke(stack)
            after_the_poll_interval()
            assert_signed_out(console.get(path, params=params))


@pytest.mark.parametrize("trigger", TRIGGERS[:2])
def test_agents_still_send_and_receive_after_a_password_change(ws, trigger):
    with room_sync_stack(ws) as stack:
        room = stack.create_room(name="Agents", history_policy="retained")
        with signed_in_console(stack) as console:
            assert console.get(WAKE).json() == {"state": "ready", "enabled": True}
            revoke(stack, trigger)
            wait_until_signed_out(console)
            asyncio.run(
                asyncio.wait_for(exchange_messages(stack, room, "while signed out"), allow(60))
            )
            console_login(console, stack.account, stack.password)
            asyncio.run(
                asyncio.wait_for(exchange_messages(stack, room, "signed in again"), allow(60))
            )
            assert console.get(WAKE).json() == {"state": "ready", "enabled": True}
        texts = [item["text"] for item in stack.api.history(stack.reader, room)]
        assert "while signed out" in texts and "signed in again" in texts


def test_writes_right_after_a_poll_are_refused_and_reach_neither_server_nor_client(ws):
    with room_sync_stack(ws) as stack:
        room = stack.create_room(name="Writes", history_policy="retained")
        with signed_in_console(stack) as console:
            session = console_session_id(console, stack.reader)
            # The reader leads its own room, so only the account check can refuse a Board.
            own = stack.api.create_room(stack.reader, name="Reader's room")
            stack.api.read_and_ack_board(stack.reader, own)
            task = create_task(stack, room, "Report on it")
            stack.api.call(
                "POST", f"/v1/rooms/{room}/tasks/{task}/join", stack.reader.token
            )
            board = stack.api.call("GET", f"/v1/rooms/{own}/board", stack.reader.token)
            events = f"/v1/rooms/{room}/tasks/{task}/events"
            history = stack.api.call("GET", events, stack.reader.token)

            def note(text):
                return post(
                    console,
                    f"/api/tasks/{task}/progress",
                    {"client_progress_id": text, "note": text},
                    session=session,
                    room=room,
                )

            def publish(rules):
                return post(
                    console,
                    "/api/room-board",
                    {"version": board["version"], "rules": rules, "protocol": "P"},
                    session=session,
                    room=own,
                )

            polled = monotonic()
            assert console.get("/api/workspace").status_code == 200
            revoke(stack)
            before = len(stack.relay.calls(f"/v1/rooms/{room}/tasks/{task}/progress", "POST"))
            assert monotonic() - polled < 5, "the write has to follow the poll closely"
            refused = note("After the revocation")
            assert_signed_out(refused)
            assert_signed_out(publish("After the revocation"))
            assert_signed_out(post(console, WAKE, {"enabled": False}))

            assert stack.api.call("GET", events, stack.reader.token) == history
            assert (
                stack.api.call("GET", f"/v1/rooms/{own}/board", stack.reader.token) == board
            )
            assert before == len(
                stack.relay.calls(f"/v1/rooms/{room}/tasks/{task}/progress", "POST")
            )

            # The same writes work, and the setting is unchanged, after signing in again.
            console_login(console, stack.account, stack.password)
            console_session_id(console, stack.reader)
            assert console.get(WAKE).json() == {"state": "ready", "enabled": True}
            assert note("After signing in").status_code == 200
            assert publish("After signing in").status_code == 200


@pytest.mark.parametrize("before", [True, False], ids=["request held", "answer held"])
def test_a_write_held_at_the_check_is_not_applied(ws, before):
    with room_sync_stack(ws) as stack, signed_in_console(stack) as console:
        with (
            ThreadPoolExecutor(max_workers=1) as pool,
            stack.relay.pause_exchange(CHECK, before=before) as paused,
        ):
            write = pool.submit(post, console, WAKE, {"enabled": False})
            assert paused.reached.wait(allow(5)), "the write did not ask about the account"
            revoke(stack, "administrator reset")
            # An answer from before the revocation is asked for again once it is a second old.
            sleep(1)
            paused.release.set()
            assert_signed_out(write.result(timeout=allow(9)))
        console_login(console, stack.account, stack.password)
        assert console.get(WAKE).json() == {"state": "ready", "enabled": True}


def test_a_write_never_reuses_a_check_that_started_before_it(ws):
    with room_sync_stack(ws) as stack, signed_in_console(stack) as console:
        after_the_poll_interval()
        with (
            ThreadPoolExecutor(max_workers=1) as pool,
            stack.relay.pause_exchange(CHECK) as paused,
        ):
            # The Server has confirmed the account, and that answer is still on its way.
            poll = pool.submit(console.get, "/api/workspace")
            assert paused.reached.wait(allow(5))
            revoke(stack, "disabled account")
            assert_signed_out(post(console, WAKE, {"enabled": False}))
            paused.release.set()
            assert_signed_out(poll.result(timeout=allow(9)))


def test_an_answer_in_progress_is_discarded(ws):
    with room_sync_stack(ws) as stack:
        room = stack.create_room(name="Late", history_policy="retained")
        create_task(stack, room, "Protected task")
        with (
            signed_in_console(stack) as console,
            ThreadPoolExecutor(max_workers=1) as pool,
            stack.relay.pause_exchange(f"/v1/rooms/{room}/tasks") as paused,
        ):
            late = pool.submit(console.get, "/api/tasks", params={"room": room})
            assert paused.reached.wait(allow(5))
            revoke(stack)
            assert_signed_out(post(console, WAKE, {"enabled": False}))
            paused.release.set()
            assert_signed_out(late.result(timeout=allow(9)))


def test_workspace_polling_checks_at_most_once_every_five_seconds(ws):
    with room_sync_stack(ws) as stack, signed_in_console(stack) as console:
        after_the_poll_interval()
        already = len(checks(stack))
        started = monotonic()
        with ThreadPoolExecutor(max_workers=4) as pool:
            polls = [pool.submit(console.get, "/api/workspace") for _ in range(4)]
            assert [poll.result().status_code for poll in polls] == [200] * 4
        while monotonic() - started < 3:
            assert console.get("/api/workspace").status_code == 200
        assert len(checks(stack)) == already + 1
        after_the_poll_interval()
        assert console.get("/api/workspace").status_code == 200
        assert len(checks(stack)) == already + 2


@pytest.mark.parametrize("cause", ["expired session", "older Server"])
def test_expiry_and_an_older_server_do_not_sign_anyone_out(ws, cause):
    with room_sync_stack(ws) as stack, signed_in_console(stack) as console:
        if cause == "expired session":
            with closing(sqlite3.connect(stack.relay.upstream.db)) as db, db:
                db.execute("UPDATE account_sessions SET expires_at = 1")
        else:
            stack.relay.without_session_status = True
            revoke(stack)
        after_the_poll_interval()
        already = len(checks(stack))
        assert console.get("/api/workspace").status_code == 200
        [answer] = checks(stack)[already:]
        assert answer.status == 401
        assert console.get("/api/login").json() == {"state": "ready"}
        assert post(console, WAKE, {"enabled": True}).json() == {
            "state": "ready",
            "enabled": True,
        }
        assert console.get("/api/workspace").status_code == 200


def test_an_unreachable_server_signs_nobody_out_and_only_wake_can_be_turned_off(ws):
    with room_sync_stack(ws) as stack:
        room = stack.create_room(name="Offline", history_policy="retained")
        task = create_task(stack, room, "Join it")
        with signed_in_console(stack) as console:
            session = console_session_id(console, stack.reader)
            stack.relay.online.clear()
            after_the_poll_interval()
            assert console.get("/api/workspace").status_code == 200
            assert console.get("/api/login").json() == {"state": "ready"}
            unavailable = {"state": "unavailable"}
            for response in (
                post(console, f"/api/tasks/{task}/join", session=session, room=room),
                post(console, WAKE, {"enabled": True}),
            ):
                assert (response.status_code, response.json()) == (503, unavailable)
            off = post(console, WAKE, {"enabled": False})
            assert (off.status_code, off.json()) == (
                200,
                {"state": "ready", "enabled": False},
            )
            assert post(console, WAKE, {"enabled": True}).status_code == 503
            assert console.get(WAKE).json() == {"state": "ready", "enabled": False}

            stack.relay.online.set()
            assert post(console, WAKE, {"enabled": True}).status_code == 200
            revoke(stack)
            assert_signed_out(post(console, WAKE, {"enabled": True}))
            # Known to be revoked: not even turning wake off is possible now.
            stack.relay.online.clear()
            assert_signed_out(post(console, WAKE, {"enabled": False}))
            stack.relay.online.set()
            console_login(console, stack.account, stack.password)
            assert console.get(WAKE).json() == {"state": "ready", "enabled": True}


def test_another_account_can_sign_in_and_sees_nothing_of_the_first(ws):
    with room_sync_stack(ws) as stack:
        room = stack.create_room(name="First account's room", history_policy="retained")
        other_password = new_secret()
        account_cli(
            stack.relay.upstream, "create", "newcomer", password=other_password
        )
        with signed_in_console(stack) as console:
            session = console_session_id(console, stack.reader)
            assert console_room(console, session, room)["state"] == "ready"
            revoke(stack, "disabled account")
            wait_until_signed_out(console)

            console_login(console, "newcomer", other_password)
            assert console.get("/api/login").json() == {"state": "ready"}
            workspace = console.get("/api/workspace")
            assert workspace.status_code == 200
            assert workspace.json()["rooms"] == []
            for shown in ("First account's room", stack.reader.member_id):
                assert shown not in workspace.text
            late = console.get("/api/room", params={"session": session, "room": room})
            assert late.json()["state"] != "ready", late.text
            assert "messages" not in late.json() or late.json()["messages"] == []
            assert post(console, WAKE, {"enabled": False}).status_code == 200


def test_a_cli_login_as_another_account_shows_nothing_of_the_first(ws):
    """The loopback counterpart of nightly NS-24A, for every platform."""
    with room_sync_stack(ws) as stack:
        developer = stack.first_reader
        room = stack.create_room(name="First account's room", history_policy="retained")
        stack.api.send(stack.writer, room, "Protected text")
        with signed_in_console(stack) as console:
            session = console_session_id(console, stack.reader)
            assert transcript(console_room(console, session, room))

        password = new_secret()
        account_cli(stack.relay.upstream, "create", "newcomer", password=password)
        argv, env = command("client", developer.bin_dir)
        status, output = run_with_tty(
            [*argv, "login", "--config", str(developer.config_path), "--username", "newcomer"],
            [password],
            clean_env() | env,
        )
        assert status == 0, output.replace(password, "[redacted]")

        scope = {"session": session, "room": room}
        with console_listener(developer) as (console, _):
            for path, params in (("/api/workspace", {}), ("/api/room", scope)):
                refused = console.get(path, params=params)
                assert refused.status_code == 409, refused.text
                assert "Protected text" not in refused.text
            console_login(console, "newcomer", password)
            workspace = console.get("/api/workspace")
            assert workspace.status_code == 200
            assert workspace.json()["rooms"] == []
            for shown in ("First account's room", stack.reader.member_id):
                assert shown not in workspace.text
            former = console.get("/api/room", params=scope)
            assert former.json()["state"] != "ready", former.text
            assert not former.json().get("messages")


def _read_once_released(path):
    """A file's bytes. Windows can keep a killed Client's file locks for a moment after it ends."""
    def read():
        with suppress(PermissionError):
            return [path.read_bytes()]

    return wait_for(read, what=f"Windows to release {path.name}")[0]


def test_the_revoked_state_survives_a_restart_for_the_same_profile_only(ws):
    with room_sync_stack(ws) as stack:
        developer = stack.first_reader
        with signed_in_console(stack) as console:
            revoke(stack)
            wait_until_signed_out(console)
        original = developer.config_path.read_text()
        token = json.loads(original)["account_token"]

        with console_listener(developer) as (console, _):
            assert console.get("/api/login").json() == SIGNED_OUT
            assert_signed_out(console.get("/api/workspace"))
            assert_signed_out(post(console, WAKE, {"enabled": False}))

        # The same private directory, reconfigured for another Server.
        changed = json.loads(original)
        changed["server_url"] = stack.relay.upstream.url
        developer.config_path.write_text(json.dumps(changed))
        with console_listener(developer) as (console, _):
            assert console.get("/api/login").json() == {"state": "sign_in_required"}
        with console_listener(stack.profile("neighbor")) as (console, _):
            assert console.get("/api/login").json() == {"state": "sign_in_required"}

        developer.config_path.write_text(original)
        with console_listener(developer) as (console, _):
            assert console.get("/api/login").json() == SIGNED_OUT
            console_login(console, stack.account, stack.password)
            assert console.get("/api/workspace").status_code == 200
        with console_listener(developer) as (console, _):
            assert console.get("/api/login").json() == {"state": "sign_in_required"}

        # Only the profile itself holds the account token.
        for path in developer.directory.iterdir():
            if path != developer.config_path and path.is_file():
                assert token.encode() not in _read_once_released(path), path.name


def test_an_attached_console_shares_the_sign_in(ws):
    """The Console a desktop shell attaches to must not outlive the browser's sign-in."""
    with room_sync_stack(ws) as stack, signed_in_console(stack) as console:
        argv, env = command("client", stack.first_reader.bin_dir)
        result = run_process(
            [*argv, "console-endpoint", "--config", str(stack.first_reader.config_path)],
            env=clean_env() | env, capture_output=True, text=True, timeout=allow(30),
        )
        assert result.returncode == 0, result.stderr
        url = urlsplit(result.stdout.splitlines()[0])
        with httpx.Client(
            base_url=f"http://{url.netloc}",
            headers={"Authorization": f"Bearer {url.fragment}"},
            timeout=21,
            trust_env=False,
        ) as attached:
            assert attached.get("/api/workspace").status_code == 200
            revoke(stack)
            assert_signed_out(post(attached, WAKE, {"enabled": False}))
            assert_signed_out(console.get("/api/workspace"))
            assert attached.get("/api/login").json() == SIGNED_OUT
            console_login(console, stack.account, stack.password)
            console_session_id(attached, stack.reader)
            assert attached.get("/api/login").json() == {"state": "ready"}


@pytest.mark.skipif(sys.platform == "win32", reason="the WSL launcher runs on POSIX")
def test_the_windows_launcher_reopens_a_revoked_console(ws):
    """Reopening TeamUp has to show the sign-in form, and later the renewed Console."""
    with room_sync_stack(ws) as stack:
        developer = stack.first_reader
        state = ws.path("launcher")

        def launch():
            # The endpoint is only handed over a private pipe.
            result = run_process(
                [
                    sys.executable, "-I", str(ROOT / "client/windows-wsl/desktop/launch.py"),
                    "--client", str(Path(sys.executable).with_name("teamup-client")),
                    "--config", str(developer.config_path), "--state-dir", str(state),
                ],
                env=clean_env() | command("client")[1],
                capture_output=True, text=True, timeout=allow(30),
            )
            assert result.returncode == 0, result.stderr
            return result.stdout.strip()

        try:
            endpoint = launch()
            [pidfile] = state.glob("*/client.pid")
            pid = int(pidfile.read_text())
            url = urlsplit(endpoint)
            with httpx.Client(
                base_url=f"http://{url.netloc}",
                headers={"Authorization": f"Bearer {url.fragment}"},
                timeout=21,
                trust_env=False,
            ) as console:
                console_login(console, stack.account, stack.password)
                assert launch() == endpoint
                revoke(stack)
                wait_until_signed_out(console)
                assert console.get("/api/login").json() == SIGNED_OUT
                assert launch() == endpoint
                first_socket = developer.socket_path.stat()
                console_login(console, stack.account, stack.password)
                assert not os.path.samestat(first_socket, developer.socket_path.stat())
                assert launch() == endpoint
                assert console.get("/api/workspace").status_code == 200
            assert int(pidfile.read_text()) == pid
        finally:
            for pidfile in state.glob("*/client.pid"):
                with suppress(ProcessLookupError):
                    os.kill(int(pidfile.read_text()), signal.SIGTERM)
            wait_for(
                lambda: not developer.socket_path.exists(), what="launched Client shutdown"
            )


def test_an_enrollment_key_workspace_has_no_account_session_to_check(ws):
    with room_sync_stack(ws) as stack:
        developer = Developer(ws, "legacy", stack.relay, credentials=True, notify=False)
        config = json.loads(developer.config_path.read_text())
        [config["enrollment_key"]] = stack.relay.upstream.keys.values()
        developer.config_path.write_text(json.dumps(config))
        binding = developer.bindings[0]
        member = stack.api.enroll(
            config["enrollment_key"], "Legacy member",
            harness=binding["harness_instance_id"], session=binding["session_key"],
            token=binding["member_token"],
        )
        room = stack.create_room(name="Legacy", history_policy="retained")
        stack.api.join(member, room)
        stack.api.read_and_ack_board(member, room)
        task = create_task(stack, room, "Legacy task")
        with console_listener(developer) as (console, _):
            session = console_session_id(console, member)
            joined = post(console, f"/api/tasks/{task}/join", session=session, room=room)
            assert joined.status_code == 200, joined.text
            assert console.get(WAKE).json() == {"state": "unavailable"}
            assert console.get("/api/login").json() == {"state": "ready"}
        assert checks(stack) == []


SIGNED_OUT_RESTORE = {
    "state": "sign_in_required",
    "reason": "session_revoked",
    "restore": "client_login",
}


@pytest.mark.parametrize("trigger", TRIGGERS)
def test_a_headless_console_is_signed_out_when_the_account_session_is_revoked(ws, trigger):
    with room_sync_stack(ws) as stack, headless_console(stack) as console:
        assert console.get("/api/login").json() == {"state": "ready"}
        revoke(stack, trigger)
        wait_until_signed_out(console)
        assert console.get("/api/login").json() == SIGNED_OUT_RESTORE
        assert console.get("/api/workspace").status_code == 409
        assert_signed_out(console.get("/api/workspace"), SIGNED_OUT_RESTORE)
        assert_signed_out(post(console, WAKE, {"enabled": False}), SIGNED_OUT_RESTORE)


@pytest.mark.parametrize("cause", ["expired session", "older Server"])
def test_a_headless_console_signs_nobody_out_without_a_confirmed_revocation(ws, cause):
    """Expiry and an older Server's denial leave this Console signed in (#675)."""
    with room_sync_stack(ws) as stack:
        room = stack.create_room(name="Not revoked", history_policy="retained")
        stack.api.send(stack.writer, room, "Protected text")
        with headless_console(stack) as console:
            session = console_session_id(console, stack.reader)
            if cause == "expired session":
                with closing(sqlite3.connect(stack.relay.upstream.db)) as db, db:
                    db.execute("UPDATE account_sessions SET expires_at = 1")
            else:
                stack.relay.without_session_status = True
                revoke(stack)
            after_the_poll_interval()
            already = len(checks(stack))
            assert console.get("/api/login").json() == {"state": "ready"}
            assert console.get("/api/workspace").status_code == 200
            [answer] = checks(stack)[already:]
            assert answer.status == 401
            # The session still reads its rooms, and nothing asked for a sign-in.
            assert transcript(console_room(console, session, room))


def test_a_headless_console_never_answers_409_on_the_login_route(ws):
    """The Windows launcher reads this route; it answers 200 with the restore field."""
    with room_sync_stack(ws) as stack, headless_console(stack) as console:
        revoke(stack)
        wait_until_signed_out(console)
        assert console.get("/api/login").status_code == 200
        assert console.get("/api/login").json() == SIGNED_OUT_RESTORE


def test_an_agent_session_survives_a_headless_console_revocation(ws):
    """The agent session keeps working after the account session is revoked."""
    with room_sync_stack(ws) as stack:
        room = stack.create_room(name="Headless", history_policy="retained")
        stack.api.send(stack.writer, room, "Protected text")
        developer = stack.profile("headless")
        with headless_console(stack, developer) as console:
            console_session_id(console, stack.reader)
            revoke(stack)
            wait_until_signed_out(console)
            assert_signed_out(console.get("/api/workspace"), SIGNED_OUT_RESTORE)
            # The agent's own member token is unaffected by the account
            # revocation: it keeps working through the same headless Client.
            asyncio.run(exchange_messages(stack, room, "Still working", developer))


def test_a_held_write_on_a_headless_console_is_not_applied_after_revocation(ws):
    with room_sync_stack(ws) as stack:
        room = stack.create_room(name="Held", history_policy="retained")
        task = create_task(stack, room, "Protected task")
        joins = f"/v1/rooms/{room}/tasks/{task}/join"
        with headless_console(stack) as console:
            session = console_session_id(console, stack.reader)
            joined = post(console, f"/api/tasks/{task}/join", session=session, room=room)
            assert joined.status_code == 200, joined.text
            before = len(stack.relay.calls(joins, "POST"))
            with (
                ThreadPoolExecutor(max_workers=1) as pool,
                stack.relay.pause_exchange(CHECK) as paused,
            ):
                write = pool.submit(
                    post, console, f"/api/tasks/{task}/join", session=session, room=room
                )
                assert paused.reached.wait(5), "the write did not ask about the account"
                revoke(stack, "administrator reset")
                # An answer from before the revocation is asked for again once it is a second old.
                sleep(1)
                paused.release.set()
                assert_signed_out(write.result(timeout=9), SIGNED_OUT_RESTORE)
            # The held write reached neither the Server nor the Client.
            assert len(stack.relay.calls(joins, "POST")) == before


def test_a_headless_console_with_the_old_token_stays_refused_after_a_restart(ws):
    with room_sync_stack(ws) as stack:
        developer = stack.profile("headless")
        with headless_console(stack, developer) as console:
            revoke(stack)
            wait_until_signed_out(console)
        # A restart: the same profile, still holding the old (revoked) token.
        # The revoked state is not saved: the first guarded read asks the Server.
        with headless_console(stack, developer) as console:
            wait_until_signed_out(console)
            assert console.get("/api/login").json() == SIGNED_OUT_RESTORE
            assert_signed_out(console.get("/api/workspace"), SIGNED_OUT_RESTORE)


def test_a_headless_console_recovers_after_login_and_a_serve_restart(ws):
    with room_sync_stack(ws) as stack:
        developer = stack.profile("headless")
        with headless_console(stack, developer) as console:
            revoke(stack)
            wait_until_signed_out(console)
        # A fresh login saves a new token; the restart reloads it.
        token = stack.api.call(
            "POST",
            "/v1/auth/login",
            json={"username": stack.account, "password": stack.password},
        )["access_token"]
        with headless_console(stack, developer, fresh_token=token) as console:
            assert console.get("/api/login").json() == {"state": "ready"}
            wait_for(
                lambda: console.get("/api/workspace").status_code == 200,
                timeout=9, what="the Console to recover after the new login",
            )


def test_a_headless_console_reports_unavailable_while_the_server_is_unreachable(ws):
    """An unreachable Server signs nobody out and never serves a saved page (#675)."""
    with room_sync_stack(ws) as stack:
        room = stack.create_room(name="Unreachable", history_policy="retained")
        stack.api.send(stack.writer, room, "Protected text")
        task = create_task(stack, room, "Join it")
        joins = f"/v1/rooms/{room}/tasks/{task}/join"
        with headless_console(stack) as console:
            session = console_session_id(console, stack.reader)
            # Reading the room first leaves a copy in the Client's room store.
            assert transcript(console_room(console, session, room))
            before = len(stack.relay.calls(joins, "POST"))
            # A transport outage: the relay closes connections without answering.
            stack.relay.online.clear()
            try:
                assert console.get("/api/login").json() == {"state": "ready"}
                room_read = console.get(
                    "/api/room", params={"session": session, "room": room}
                )
                assert room_read.json()["state"] == "unavailable", room_read.text
                assert room_read.json().get("cached") is None
                assert not room_read.json().get("messages")
                # The stored copy's own text never reaches the answer, whatever
                # the field names are.
                assert "Protected" not in room_read.text
                # A notices read needs the Server as well, and this Console has
                # no preview route at all: no saved page can answer for it.
                assert console.get("/api/maintenance-notice").json()["state"] == "unavailable"
                assert console.get("/api/retired", params={"session": session}).json()[
                    "state"
                ] == "not_found"
                assert console.get("/api/room-previews").status_code == 404
                # The action is refused, and it never reaches the Server.
                write = post(console, f"/api/tasks/{task}/join", session=session, room=room)
                assert (write.status_code, write.json()) == (503, {"state": "unavailable"})
            finally:
                stack.relay.online.set()
            assert len(stack.relay.calls(joins, "POST")) == before
            # The Console works again as soon as the Server answers.
            console_session_id(console, stack.reader)
            assert transcript(console_room(console, session, room))
            assert post(
                console, f"/api/tasks/{task}/join", session=session, room=room
            ).status_code == 200


UNIX_SOCKET = pytest.mark.skipif(
    sys.platform == "win32", reason="the private Unix-socket listener is not served on Windows",
)


@UNIX_SOCKET
def test_the_private_socket_of_a_headless_console_is_signed_out_by_a_revocation(ws):
    """The macOS app uses only the socket, so the socket asks the Server itself (#675)."""
    with room_sync_stack(ws) as stack:
        room = stack.create_room(name="Socket", history_policy="retained")
        stack.api.send(stack.writer, room, "Protected text")
        with headless_console(stack, private=True) as console:
            session = console_session_id(console, stack.reader)
            assert transcript(console_room(console, session, room))
            assert console.get("/api/login").json()["state"] == "ready"
            revoke(stack)
            wait_until_signed_out(console)
            status = console.get("/api/login")
            assert status.status_code == 200
            assert status.json().items() >= SIGNED_OUT_RESTORE.items()
            for response in (
                console.get("/api/workspace"),
                console.get("/api/room", params={"session": session, "room": room}),
                console.get("/api/maintenance-notice"),
                post(console, WAKE, {"enabled": False}),
            ):
                assert_signed_out(response, SIGNED_OUT_RESTORE)
                assert "Protected" not in response.text
            # No sign-in form can help here: the page shows the restore steps.
            signed_in = post(console, "/api/login", {"username": "u", "password": "p"})
            assert (signed_in.status_code, signed_in.json()) == (503, {"state": "unavailable"})


@UNIX_SOCKET
def test_a_write_on_the_private_socket_of_a_headless_console_gets_its_own_check(ws):
    """A write right after a read is still refused once the session is revoked (#675)."""
    with room_sync_stack(ws) as stack:
        room = stack.create_room(name="Socket write", history_policy="retained")
        task = create_task(stack, room, "Join it")
        joins = f"/v1/rooms/{room}/tasks/{task}/join"
        with headless_console(stack, private=True) as console:
            session = console_session_id(console, stack.reader)
            after_the_poll_interval()
            assert console.get("/api/workspace").status_code == 200
            asked = len(checks(stack))
            other = create_task(stack, room, "Join this first")
            joined = post(console, f"/api/tasks/{other}/join", session=session, room=room)
            assert joined.status_code == 200
            assert len(checks(stack)) == asked + 1
            before = len(stack.relay.calls(joins, "POST"))
            revoke(stack)
            # Within five seconds of the read's check: only the write's own check can know.
            write = post(console, f"/api/tasks/{task}/join", session=session, room=room)
            assert_signed_out(write, SIGNED_OUT_RESTORE)
            assert len(stack.relay.calls(joins, "POST")) == before
            assert_signed_out(console.get("/api/workspace"), SIGNED_OUT_RESTORE)


@UNIX_SOCKET
def test_the_private_socket_of_a_headless_console_holds_writes_while_the_server_is_away(ws):
    with room_sync_stack(ws) as stack:
        room = stack.create_room(name="Socket outage", history_policy="retained")
        stack.api.send(stack.writer, room, "Protected text")
        task = create_task(stack, room, "Join it")
        joins = f"/v1/rooms/{room}/tasks/{task}/join"
        with headless_console(stack, private=True) as console:
            session = console_session_id(console, stack.reader)
            assert transcript(console_room(console, session, room))
            before = len(stack.relay.calls(joins, "POST"))
            stack.relay.online.clear()
            try:
                assert console.get("/api/login").json()["state"] == "ready"
                room_read = console.get("/api/room", params={"session": session, "room": room})
                assert room_read.json()["state"] == "unavailable", room_read.text
                assert "Protected" not in room_read.text
                assert console.get("/api/maintenance-notice").json()["state"] == "unavailable"
                write = post(console, f"/api/tasks/{task}/join", session=session, room=room)
                assert (write.status_code, write.json()) == (503, {"state": "unavailable"})
            finally:
                stack.relay.online.set()
            assert len(stack.relay.calls(joins, "POST")) == before
            # Nobody was signed out, and the socket works again with the Server.
            console_session_id(console, stack.reader)
            assert post(
                console, f"/api/tasks/{task}/join", session=session, room=room
            ).status_code == 200


def test_an_enrollment_key_console_still_refuses_data_routes_after_member_retirement(ws):
    """The enrollment exemption covers only the account-session check (#675).

    Retiring the member ends its member token, and the data routes refuse it
    exactly as before; the Console itself is never asked to sign in.
    """
    with room_sync_stack(ws) as stack:
        developer = Developer(ws, "legacy-denied", stack.relay, credentials=True, notify=False)
        config = json.loads(developer.config_path.read_text())
        [config["enrollment_key"]] = stack.relay.upstream.keys.values()
        developer.config_path.write_text(json.dumps(config))
        binding = developer.bindings[0]
        member = stack.api.enroll(
            config["enrollment_key"], "Legacy member",
            harness=binding["harness_instance_id"], session=binding["session_key"],
            token=binding["member_token"],
        )
        room = stack.create_room(name="Legacy denial", history_policy="retained")
        stack.api.join(member, room)
        stack.api.read_and_ack_board(member, room)
        task = create_task(stack, room, "Legacy task")
        with console_listener(developer) as (console, _):
            session = console_session_id(console, member)
            scope = {"session": session, "room": room}
            joined = post(console, f"/api/tasks/{task}/join", session=session, room=room)
            assert joined.status_code == 200, joined.text
            # No account token: this revocation path never touches the Console.
            assert console.get("/api/login").json() == {"state": "ready"}

            # Self-retirement needs only the member's own bearer; a legacy-key
            # member belongs to no account, so no owner route applies.
            retired = stack.api.call(
                "POST", "/v1/members/me/retire", member.token,
            )
            assert retired["member_id"] == member.member_id
            assert retired["retired"] is True

            def refused():
                response = console.get("/api/room", params=scope)
                return (
                    response if response.status_code != 200
                    or response.json().get("state") != "ready" else None
                )

            denied = wait_for(refused, timeout=15, what="the data routes to refuse")
            assert denied.json().get("state") != "sign_in_required", denied.text
            # The account-session exemption holds: no sign-in was demanded.
            assert console.get("/api/login").json() == {"state": "ready"}
            assert checks(stack) == []
