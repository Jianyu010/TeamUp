import errno
import json
import os
import sqlite3
import subprocess
import sys
from asyncio import gather, run
from contextlib import closing
from hashlib import sha256
from queue import Queue
from select import select
from threading import Thread
from time import monotonic, time
from unittest.mock import Mock
from uuid import UUID

import httpx
import pytest
from fastapi.testclient import TestClient
from teamup_core import collaboration
from teamup_server.main import create_app
from test_contract import (
    KEYS,
    auth,
    confirm,
    credential,
    error,
    get,
    join,
    live_server,
    member,
    room,
    send,
    server_env,
)

from tests._env import PROCESS_START_TIMEOUT
from tests._same_account import answered_no

PASSWORD = "  TeamUp 口令 for test  "
NEW_PASSWORD = "second TeamUp password"
WRONG_PASSWORD = "a wrong TeamUp password"


@pytest.fixture(autouse=True)
def password_cost():
    """These tests are about passwords, so they keep the product's real cost."""


def account_command(db_path, *args):
    return [
        sys.executable,
        "-m",
        "teamup_server.main",
        "accounts",
        "--db",
        str(db_path),
        *args,
    ]


def admin(db_path, *args):
    return subprocess.run(
        account_command(db_path, *args),
        env=server_env(),
        capture_output=True,
        text=True,
        timeout=PROCESS_START_TIMEOUT,
        check=True,
    ).stdout


def enter_password(
    db_path,
    action,
    username,
    password,
    confirmation=None,
    *,
    check=True,
    confirmed=True,
):
    if os.name != "posix":
        # No PTY here. Answer the prompts through the scripted terminal the scenario
        # harness uses on Windows (#610). It replaces getpass, so it proves the
        # password stays out of argv, the environment and the output, not terminal echo.
        from tests.scenarios._stack import run_with_tty

        answers = [password]
        if confirmed:
            answers.append(password if confirmation is None else confirmation)
        status, output = run_with_tty(
            account_command(db_path, action, username), answers, env=server_env()
        )
        assert (status == 0) == check, output
        new = f"New TeamUp password for {username} (12-128 characters): "
        confirm = f"Confirm the new password for {username}: "
        assert new in output, output
        if confirmed:
            assert confirm in output.split(new, 1)[1], output
        else:
            assert confirm not in output, output
        assert password not in output
        if confirmation is not None:
            assert confirmation not in output
        return output
    import pty

    master, slave = pty.openpty()
    try:
        with subprocess.Popen(
            account_command(db_path, action, username),
            env=server_env(),
            stdin=slave,
            stdout=slave,
            stderr=slave,
            start_new_session=True,  # Never ask at the terminal that runs the tests.
        ) as process:
            os.close(slave)
            slave = None
            output = bytearray()
            deadline = monotonic() + PROCESS_START_TIMEOUT
            try:
                prompts = [
                    (
                        f"New TeamUp password for {username} "
                        "(12-128 characters): ".encode(),
                        password,
                    )
                ]
                if confirmed:
                    prompts.append(
                        (
                            f"Confirm the new password for {username}: ".encode(),
                            password if confirmation is None else confirmation,
                        )
                    )
                for expected, value in prompts:
                    prompt = bytearray()
                    while expected not in prompt:
                        assert select([master], [], [], max(0, deadline - monotonic()))[
                            0
                        ], output
                        try:
                            chunk = os.read(master, 4096)
                        except OSError as exc:
                            if exc.errno == errno.EIO:
                                pytest.fail(
                                    f"Expected a password prompt, got {output!r}"
                                )
                            raise
                        assert chunk, output
                        prompt.extend(chunk)
                        output.extend(chunk)
                    os.write(master, (value + "\n").encode())
                exit_code = process.wait(timeout=max(0, deadline - monotonic()))
                while select([master], [], [], 0)[0]:
                    try:
                        chunk = os.read(master, 4096)
                    except OSError as exc:
                        if exc.errno != errno.EIO:
                            raise
                        break
                    if not chunk:
                        break
                    output.extend(chunk)
                assert (exit_code == 0) == check, output
                assert password.encode() not in output
                if confirmation is not None:
                    assert confirmation.encode() not in output
                return output.decode()
            finally:
                if process.poll() is None:
                    process.kill()
    finally:
        if slave is not None:
            os.close(slave)
        os.close(master)


def login(client, username, password):
    return client.post(
        "/v1/auth/login", json={"username": username, "password": password}
    )


def login_token(client, username, password):
    since = int(time())
    return token_from_login(login(client, username, password), since)


def token_from_login(response, since):
    """Check a login sent at or after ``since``, however long its answer took."""
    assert response.status_code == 200, response.text
    assert set(response.json()) == {"access_token", "expires_at"}
    assert (
        since + 8 * 3600
        <= response.json()["expires_at"]
        <= int(time()) + 8 * 3600
    )
    assert isinstance(response.json()["expires_at"], int)
    token = response.json()["access_token"]
    assert len(token) == 43
    return token


def bind(client, token, label, *, member_token=None):
    return client.post(
        "/v1/members",
        headers=auth(token),
        json={
            "harness_instance_id": "shared-harness",
            "session_key": label,
            "name": label,
            "description": "Coordinates assigned work.",
            "member_token": credential(label) if member_token is None else member_token,
        },
    )


def test_accounts_cli_refuses_passwords_from_a_pipe(tmp_path):
    result = subprocess.run(
        account_command(tmp_path / "team.sqlite3", "create", "alice"),
        env=server_env(),
        input=f"{PASSWORD}\n{PASSWORD}\n",
        capture_output=True,
        text=True,
        # The password contains non-ASCII text; do not encode stdin with the
        # Windows locale (cp1252).
        encoding="utf-8",
        timeout=PROCESS_START_TIMEOUT,
        check=False,
    )
    assert result.returncode != 0
    assert "terminal" in result.stderr.lower()
    assert PASSWORD not in result.stdout + result.stderr


def test_account_cli_confirmation_and_password_policy(tmp_path):
    db_path = tmp_path / "team.sqlite3"
    enter_password(db_path, "create", "alice", PASSWORD, NEW_PASSWORD, check=False)
    output = enter_password(
        db_path, "create", "alice", "too short", check=False, confirmed=False
    )
    assert "Confirm" not in output
    assert not admin(db_path, "list").strip()


@pytest.mark.parametrize("command", ["create", "reset-password"])
@pytest.mark.parametrize("length,valid", [(11, False), (12, True), (128, True), (129, False)])
def test_account_cli_password_boundaries(monkeypatch, command, length, valid):
    from teamup_server import account_cli

    args = account_cli.parser().parse_args(["--db", "unused", command, "alice"])
    password = "x" * length
    prompt = Mock(return_value=password)
    owner = Mock(spec=collaboration.Collaboration)
    monkeypatch.setattr(account_cli.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(account_cli, "getpass", prompt)
    if valid:
        account_cli.run(args, owner)
        assert prompt.call_count == 2
        operation = owner.create_account if command == "create" else owner.reset_account_password
        operation.assert_called_once_with("alice", password)
    else:
        with pytest.raises(ValueError, match=rf"has {length} characters\. Use 12–128 characters"):
            account_cli.run(args, owner)
        prompt.assert_called_once_with("New TeamUp password for alice (12-128 characters): ")
        assert not owner.mock_calls


@pytest.mark.parametrize("username", ["alice\nnext", "alice\x1b", "用户"])
def test_account_cli_omits_unsafe_prompt_name(monkeypatch, username):
    from teamup_server import account_cli

    args = account_cli.parser().parse_args(["--db", "unused", "create", username])
    prompt = Mock(return_value=PASSWORD)
    owner = Mock(spec=collaboration.Collaboration)
    monkeypatch.setattr(account_cli.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(account_cli, "getpass", prompt)
    account_cli.run(args, owner)
    assert [call.args[0] for call in prompt.call_args_list] == [
        "New TeamUp password (12-128 characters): ",
        "Confirm the new password: ",
    ]
    owner.create_account.assert_called_once_with(username, PASSWORD)


def test_account_lifecycle_and_credential_isolation(tmp_path):
    db_path = tmp_path / "team.sqlite3"
    enter_password(db_path, "create", "alice", PASSWORD)
    enter_password(db_path, "create", "bob", PASSWORD)
    # Other tests hash at a lower cost, so nothing else would notice if the product did too.
    with closing(sqlite3.connect(db_path)) as connection:
        digests = [digest for (digest,) in connection.execute("SELECT password_digest FROM accounts")]
    assert len(digests) == 2
    assert all(digest.startswith("$argon2id$v=19$m=19456,t=2,p=1$") for digest in digests)
    records = {
        line.split()[0]: line.split()[1:]
        for line in admin(db_path, "list").splitlines()
    }
    alice_owner = records["alice"][1]
    UUID(alice_owner)
    assert records["alice"][0] == "active"
    assert records["bob"][1] != alice_owner
    with live_server(db_path, legacy=False) as (client, _):
        alice = login_token(client, "alice", PASSWORD)
        second_alice = login_token(client, "alice", PASSWORD)
        bob = login_token(client, "bob", PASSWORD)
        assert alice != second_alice != bob
        error(bind(client, KEYS["alice"], "legacy"), 401, "unauthorized")
        error(bind(client, alice, "alice", member_token=bob), 422, "invalid_request")
        first = bind(client, alice, "sender")
        assert first.status_code == 200, first.text
        assert bind(client, second_alice, "sender").json() == first.json()
        second = bind(client, bob, "target")
        assert second.status_code == 200, second.text
        error(bind(client, credential("sender"), "separate"), 401, "unauthorized")
        error(client.get("/v1/members/me", headers=auth(alice)), 401, "unauthorized")
        original_room = room(client)
        confirm(client, "sender", original_room)
        join(client, "target", original_room)
        confirm(client, "target", original_room)
        sent = send(client, original_room, "before", target=second.json()["member_id"])
        assert sent.status_code == 200
        assert get(client, "target", "/inbox").json()["events"][0]["kind"] == "mention"

        enter_password(db_path, "reset-password", "alice", NEW_PASSWORD)
        error(bind(client, alice, "new"), 401, "unauthorized")
        error(bind(client, second_alice, "new"), 401, "unauthorized")
        error(bind(client, bob, "new", member_token=alice), 422, "invalid_request")
        assert member(client, "sender") == first.json()["member_id"]
        error(login(client, "alice", PASSWORD), 401, "unauthorized")
        new_alice = login_token(client, "alice", NEW_PASSWORD)
        assert bind(client, new_alice, "sender").json() == first.json()

        admin(db_path, "disable", "alice")
        admin(db_path, "disable", "alice")
        assert "alice\t" not in admin(db_path, "list")
        assert alice_owner not in admin(db_path, "list")
        error(login(client, "alice", NEW_PASSWORD), 401, "unauthorized")
        error(bind(client, new_alice, "new"), 401, "unauthorized")
        error(bind(client, bob, "new", member_token=new_alice), 422, "invalid_request")
        error(get(client, "sender", "/inbox"), 401, "unauthorized")
        error(send(client, original_room, "after"), 401, "unauthorized")
        history = get(client, "target", f"{original_room}/messages").json()["messages"]
        # Disabling the leader's account hands the room to the remaining member,
        # which TeamUp announces with a system line after the original message.
        assert history[:1] == answered_no(sent.json())
        assert [message["system"]["reason"] for message in history[1:]] == ["account_disabled"]
        assert bind(client, bob, "target").json() == second.json()
        enter_password(db_path, "create", "alice", NEW_PASSWORD, check=False)


def test_login_rejects_invalid_fields_without_echoing_them(tmp_path):
    with live_server(tmp_path / "team.sqlite3", legacy=False) as (client, _):
        error(login(client, "does-not-exist", WRONG_PASSWORD), 401, "unauthorized")
        for payload in (
            {"username": "ALICE", "password": PASSWORD},
            {"username": "alice", "password": 4},
            {"username": "alice", "password": PASSWORD, "owner_id": "someone"},
        ):
            response = client.post("/v1/auth/login", json=payload)
            error(response, 422, "invalid_request")
            assert PASSWORD not in response.text


def test_login_limits_concurrent_failures_by_username_and_total_checks(
    tmp_path, monkeypatch
):
    clock = 10.0
    monkeypatch.setattr(collaboration, "monotonic", lambda: clock, raising=False)

    async def exercise():
        nonlocal clock
        async with app_client(tmp_path / "team.sqlite3") as client:
            results = await gather(
                *(login(client, "missing", WRONG_PASSWORD) for _ in range(8))
            )
            assert (
                sorted(response.status_code for response in results)
                == [401] * 5 + [429] * 3
            )
            for index in range(55):
                error(
                    await login(client, f"person-{index}", WRONG_PASSWORD),
                    401,
                    "unauthorized",
                )
            error(
                await login(client, "last-person", WRONG_PASSWORD), 429, "rate_limited"
            )
            clock += 60
            error(await login(client, "missing", WRONG_PASSWORD), 401, "unauthorized")

    run(exercise())


def app_client(db_path):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(db_path)), base_url="http://test"
    )


def test_expired_login_cannot_enroll_but_members_remain_authorized(
    tmp_path, monkeypatch
):
    db_path = tmp_path / "team.sqlite3"
    enter_password(db_path, "create", "alice", PASSWORD)
    clock = int(time())
    monkeypatch.setattr(collaboration, "time", lambda: clock, raising=False)

    async def exercise():
        nonlocal clock
        async with app_client(db_path) as client:
            token = token_from_login(await login(client, "alice", PASSWORD), clock)
            assert (await bind(client, token, "sender")).status_code == 200
        async with app_client(db_path) as client:
            assert (await bind(client, token, "sender")).status_code == 200
            clock += 8 * 3600
            error(await bind(client, token, "target"), 401, "unauthorized")
            assert (await get(client, "sender", "/inbox")).status_code == 200
            response = await login(client, "alice", PASSWORD)
            assert response.status_code == 200
            new_token = response.json()["access_token"]
            error(
                await bind(client, new_token, "target", member_token=token),
                422,
                "invalid_request",
            )

    run(exercise())


def test_the_name_of_a_revoked_account_is_never_given_again(tmp_path):
    db_path = tmp_path / "team.sqlite3"
    store = collaboration.Collaboration(db_path, {})
    store.create_account("admin", PASSWORD)
    store.grant_console_read("admin")
    store.set_account_admin("admin", granted=True)
    with TestClient(create_app(db_path)) as client:
        signed_in = client.post(
            "/v1/auth/login", json={"username": "admin", "password": PASSWORD, "purpose": "console"}
        )
        admin_session = auth(signed_in.json()["access_token"])

        def create(username):
            return client.post("/v1/console/accounts", headers=admin_session,
                               json={"username": username, "password": NEW_PASSWORD})

        assert create("alice").status_code == 201
        disabled = client.post("/v1/console/accounts/alice/disable", headers=admin_session)
        assert disabled.status_code == 200
        listed = client.get("/v1/console/accounts", headers=admin_session).json()["accounts"]
        assert [account["username"] for account in listed] == ["admin"]
        for _ in range(2):
            error(create("alice"), 409, "conflict")
        error(login(client, "alice", NEW_PASSWORD), 401, "unauthorized")
        # Only that name is gone.
        assert create("bob").status_code == 201


def test_disabling_an_account_closes_open_sse_before_the_next_hint(tmp_path):
    db_path = tmp_path / "team.sqlite3"
    enter_password(db_path, "create", "bob", PASSWORD)
    with live_server(db_path) as (client, _):
        assert bind(client, KEYS["alice"], "sender").status_code == 200
        assert (
            bind(client, login_token(client, "bob", PASSWORD), "target").status_code
            == 200
        )
        room_path = room(client)
        confirm(client, "sender", room_path)
        join(client, "target", room_path)
        confirm(client, "target", room_path)
        headers = {**auth(credential("target")), "Accept": "text/event-stream"}
        lines = Queue()

        def read_stream():
            try:
                with client.stream("GET", "/v1/events", headers=headers) as response:
                    assert response.status_code == 200
                    for line in response.iter_lines():
                        if line:
                            lines.put(line)
            except (AssertionError, httpx.HTTPError) as exc:
                lines.put(exc)
            finally:
                lines.put(None)

        reader = Thread(target=read_stream, daemon=True)
        reader.start()
        assert lines.get(timeout=3) == ": ready"
        admin(db_path, "disable", "bob")
        assert send(client, room_path, "wake").status_code == 200
        assert lines.get(timeout=3) is None
        reader.join(timeout=3)
        error(client.get("/v1/events", headers=headers), 401, "unauthorized")


def test_v0_database_upgrade_keeps_member_credentials_and_history(tmp_path):
    db_path = tmp_path / "team.sqlite3"
    member_id = "c876568e-8819-40fe-a5f9-da904dcb45a3"
    room_id = "3cb9cbf2-aaf5-459b-a69f-4e256c300454"
    with closing(sqlite3.connect(db_path)) as connection, connection:
        connection.executescript(
            """
            PRAGMA user_version = 1;
            CREATE TABLE members (
                member_id TEXT PRIMARY KEY,
                owner_id TEXT NOT NULL,
                harness_instance_id TEXT NOT NULL,
                session_key TEXT NOT NULL,
                role_description TEXT NOT NULL,
                token_digest BLOB NOT NULL UNIQUE,
                UNIQUE (owner_id, harness_instance_id, session_key)
            );
            CREATE TABLE rooms (
                room_id TEXT PRIMARY KEY, name TEXT NOT NULL, version INTEGER NOT NULL,
                rules TEXT NOT NULL, protocol TEXT NOT NULL
            );
            CREATE TABLE room_members (
                room_id TEXT NOT NULL REFERENCES rooms(room_id),
                member_id TEXT NOT NULL REFERENCES members(member_id),
                joined_after INTEGER NOT NULL, read_board_version INTEGER,
                acked_board_version INTEGER, PRIMARY KEY (room_id, member_id)
            );
            CREATE TABLE messages (
                message_id INTEGER PRIMARY KEY, room_id TEXT NOT NULL REFERENCES rooms(room_id),
                sender_member_id TEXT NOT NULL REFERENCES members(member_id),
                client_message_id TEXT NOT NULL, text TEXT NOT NULL,
                mention_member_id TEXT REFERENCES members(member_id),
                UNIQUE (sender_member_id, client_message_id)
            );
            """
        )
        connection.execute(
            "INSERT INTO members VALUES (?, 'v0-owner', 'old-harness', 'old-session', 'Old role', ?)",
            (member_id, sha256(sha256(b"legacy").digest()).digest()),
        )
        connection.execute(
            "INSERT INTO rooms VALUES (?, 'Legacy room', 1, 'Rules', 'Protocol')",
            (room_id,),
        )
        connection.execute(
            "INSERT INTO room_members VALUES (?, ?, 0, 1, 1)", (room_id, member_id)
        )
        connection.execute(
            "INSERT INTO messages VALUES (1, ?, ?, 'old-message', 'Retain history', NULL)",
            (room_id, member_id),
        )

    enter_password(db_path, "create", "alice", PASSWORD)
    with live_server(db_path, legacy=False) as (client, _):
        assert member(client, "legacy") == member_id
        history = get(client, "legacy", f"/rooms/{room_id}/messages")
        assert history.status_code == 200
        assert history.json()["messages"][0]["text"] == "Retain history"
        assert (
            bind(client, login_token(client, "alice", PASSWORD), "sender").status_code
            == 200
        )


def test_change_password(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    from fastapi.testclient import TestClient

    db = tmp_path / "teamup.db"
    owner = collaboration.Collaboration(db, {})
    owner.create_account("alice", PASSWORD)
    owner.create_account("bob", PASSWORD)
    path = "/v1/auth/password"
    body = {"current_password": PASSWORD, "new_password": NEW_PASSWORD}
    with TestClient(create_app(db)) as client:
        alice = login_token(client, "alice", PASSWORD)
        other = login_token(client, "alice", PASSWORD)
        console = owner.login("alice", PASSWORD, "console")["access_token"]
        agent = bind(client, alice, "sender").json()["member_id"]

        def change(token, **fields):
            response = client.post(path, headers=auth(token), json=body | fields)
            assert response.headers["cache-control"] == "no-store"
            return response.status_code

        assert change(console) == change(credential("sender")) == 401
        assert change(alice, username="bob") == 422
        assert change(alice, current_password=WRONG_PASSWORD) == 401
        assert change(alice, new_password="short") == change(alice, new_password=PASSWORD) == 422
        with ThreadPoolExecutor(2) as pool:
            assert sorted(pool.map(change, [alice, other])) == [200, 401]
        assert change(alice) == change(other) == 401
        assert client.get("/v1/console/capabilities", headers=auth(console)).status_code == 401
        assert member(client, "sender") == agent
        assert login(client, "alice", PASSWORD).status_code == 401
        assert login_token(client, "alice", NEW_PASSWORD)
        assert login_token(client, "bob", PASSWORD)


def _kinds(ledger):
    return [json.loads(line)["kind"] for line in ledger.read_text().splitlines()]


def _accounts(db_path, *args):
    result = subprocess.run(
        account_command(db_path, *args),
        env=server_env(), capture_output=True, check=False, text=True, timeout=PROCESS_START_TIMEOUT,
    )
    return result.returncode, " ".join(result.stderr.split())


def _usernames(db_path):
    return [account["username"] for account in collaboration.Collaboration(db_path, {}).list_accounts()]


def test_an_account_disabled_offline_stays_disabled_after_a_restore(tmp_path):
    db, backup, ledger = tmp_path / "teamup.db", tmp_path / "backup.db", tmp_path / "ledger.jsonl"
    owner = collaboration.Collaboration(db, {})
    for name in ("alice", "bobby"):
        owner.create_account(name, PASSWORD)
    with closing(sqlite3.connect(db)) as source, closing(sqlite3.connect(backup)) as target:
        source.backup(target)
    ledger.touch()

    assert _accounts(db, "--ledger", str(ledger), "disable", "alice") == (0, "")
    assert _usernames(db) == ["bobby"]
    assert _kinds(ledger) == ["account_disabled"]

    restored = collaboration.Collaboration(backup, {})
    restored.reconcile_restored_database(ledger_path=ledger, require_ledger=True)
    assert _usernames(backup) == ["bobby"]

    # The reconciled database shows that a ledger is kept, so the option is now required.
    code, message = _accounts(backup, "disable", "bobby")
    assert code == 2 and "uses a reconciliation ledger. Nothing was changed" in message
    assert _usernames(backup) == ["bobby"]


def test_disabling_offline_without_a_ledger_warns(tmp_path):
    db = tmp_path / "teamup.db"
    collaboration.Collaboration(db, {}).create_account("alice", PASSWORD)
    code, message = _accounts(db, "disable", "alice")
    assert code == 0 and message.startswith("Warning: this command wrote nothing to a reconciliation ledger")
    assert _usernames(db) == []


def test_an_account_disabled_without_an_entry_gets_one_later(tmp_path):
    db, backup, ledger = tmp_path / "teamup.db", tmp_path / "backup.db", tmp_path / "ledger.jsonl"
    owner = collaboration.Collaboration(db, {})
    for name in ("alice", "bobby"):
        owner.create_account(name, PASSWORD)
    with closing(sqlite3.connect(db)) as source, closing(sqlite3.connect(backup)) as target:
        source.backup(target)
    for name in ("alice", "bobby"):
        owner.disable_account(name)
    ledger.touch()

    online = collaboration.Collaboration(db, {}, reconciliation_ledger_path=ledger)
    online.disable_account("alice")
    assert _kinds(ledger) == []  # a repeated request to the Server writes nothing, as before
    for name in ("alice", "bobby", "alice", "bobby"):  # each gets one entry, not two
        assert _accounts(db, "--ledger", str(ledger), "disable", name) == (0, "")
    assert _kinds(ledger) == ["account_disabled"] * 2

    restored = collaboration.Collaboration(backup, {})
    restored.reconcile_restored_database(ledger_path=ledger, require_ledger=True)
    assert _usernames(backup) == []
    with pytest.raises(collaboration.CollaborationError, match="conflict"):
        restored.create_account("alice", PASSWORD)


def test_two_commands_at_once_add_one_missing_entry(tmp_path, monkeypatch):
    db, ledger = tmp_path / "teamup.db", tmp_path / "ledger.jsonl"
    owner = collaboration.Collaboration(db, {})
    owner.create_account("alice", PASSWORD)
    owner.disable_account("alice")
    ledger.touch()
    # Each has its own connections and locks, like a process of its own.
    first, second = (
        collaboration.Collaboration(db, {}, reconciliation_ledger_path=ledger) for _ in range(2)
    )
    read = collaboration.load_and_verify_ledger
    other = Thread(target=second.disable_account, args=("alice",), kwargs={"record_missing": True})

    def read_and_let_the_other_try(*args, **kwargs):
        entries = read(*args, **kwargs)
        monkeypatch.setattr(collaboration, "load_and_verify_ledger", read)
        other.start()
        other.join(0.5)  # The database's write lock must keep it from looking until this one is done.
        return entries

    monkeypatch.setattr(collaboration, "load_and_verify_ledger", read_and_let_the_other_try)
    first.disable_account("alice", record_missing=True)
    other.join(PROCESS_START_TIMEOUT)
    assert not other.is_alive()
    assert _kinds(ledger) == ["account_disabled"]


@pytest.mark.parametrize("content", ["{nope\n", "foreign"])
def test_a_ledger_that_does_not_verify_is_a_clean_refusal(tmp_path, content):
    db, ledger = tmp_path / "teamup.db", tmp_path / "ledger.jsonl"
    collaboration.Collaboration(db, {}).create_account("alice", PASSWORD)
    if content == "foreign":
        other = collaboration.Collaboration(tmp_path / "o.db", {}, reconciliation_ledger_path=ledger)
        other.create_account("alice", PASSWORD)
        other.disable_account("alice")
    else:
        ledger.write_text(content)
    before = ledger.read_bytes()
    code, message = _accounts(db, "--ledger", str(ledger), "disable", "alice")
    assert code == 2 and "error: Reconciliation blocked: " in message and "Traceback" not in message
    assert (_usernames(db), ledger.read_bytes()) == (["alice"], before)


def test_a_ledger_that_cannot_be_looked_at_is_a_clean_refusal(tmp_path, monkeypatch, capsys):
    from teamup_server import main as server_main

    ledger = tmp_path / "ledger.jsonl"

    def denied(path):
        raise PermissionError(errno.EACCES, "Permission denied", str(path))

    monkeypatch.setattr(type(ledger), "is_file", denied)
    monkeypatch.setattr(sys, "argv", [
        "teamup-server", "accounts", "--db", str(tmp_path / "teamup.db"), "--ledger", str(ledger),
        "disable", "alice",
    ])
    with pytest.raises(SystemExit) as stop:
        server_main.main()
    assert stop.value.code == 2
    assert "could not be looked at (Permission denied). Nothing was changed" in capsys.readouterr().err
    assert not (tmp_path / "teamup.db").exists()


def test_a_hidden_room_decision_shows_that_a_ledger_is_used(tmp_path):
    db, ledger = tmp_path / "teamup.db", tmp_path / "ledger.jsonl"
    owner = collaboration.Collaboration(db, {}, reconciliation_ledger_path=ledger)
    owner.create_account("alice", PASSWORD)
    token = owner.login("alice", PASSWORD, "enrollment")["access_token"]
    lead = credential("lead")
    owner.enroll(
        token, harness_instance_id="h", session_key="s", member_token=lead, name="Lead",
        description="Leads",
    )
    owner.create_room(
        lead, "Hidden", rules="R", protocol="P", visibility="private",
        retention_choice="ordinary_backups", visible_to=["alice"],
    )
    assert _kinds(ledger) == ["visible_to_trusted"]
    code, message = _accounts(db, "disable", "alice")
    assert code == 2 and "uses a reconciliation ledger. Nothing was changed" in message
    assert _usernames(db) == ["alice"]


def test_a_ledger_that_would_not_record_the_command_is_refused(tmp_path):
    db, ledger = tmp_path / "teamup.db", tmp_path / "ledger.jsonl"
    collaboration.Collaboration(db, {}).create_account("alice", PASSWORD)
    code, message = _accounts(db, "--ledger", str(ledger), "disable", "alice")
    assert code == 2 and "is not an existing file. Nothing was changed" in message
    assert not ledger.exists()
    ledger.touch()
    code, message = _accounts(db, "--ledger", str(ledger), "revoke-console", "alice")
    assert code == 2 and "--ledger applies only to disable" in message
    assert _usernames(db) == ["alice"]


def test_an_account_stays_enabled_if_the_ledger_cannot_be_written(tmp_path, monkeypatch):
    from teamup_core import reconciliation_ledger
    from teamup_server import account_cli

    db, ledger = tmp_path / "teamup.db", tmp_path / "ledger.jsonl"
    ledger.touch()
    owner = collaboration.Collaboration(db, {}, reconciliation_ledger_path=ledger)
    owner.create_account("alice", PASSWORD)

    def full(fd, data):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(reconciliation_ledger, "_write_all", full)
    args = account_cli.parser().parse_args(
        ["--db", str(db), "--ledger", str(ledger), "disable", "alice"]
    )
    with pytest.raises(ValueError, match="No space left on device.*changed nothing"):
        account_cli.run(args, owner)
    assert _usernames(db) == ["alice"]
