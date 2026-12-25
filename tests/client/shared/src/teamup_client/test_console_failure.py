"""The failure class on `POST /api/login` and `GET /api/destination` (#572)."""

import asyncio
import sys
from itertools import count
from secrets import token_urlsafe
from types import SimpleNamespace

import httpx
import pytest
from teamup_client import _console, _upstream
from teamup_client._console import ConsoleSession, serve_console
from teamup_client._console_cache import open_console_cache
from teamup_client._console_data import ConsoleReader
from teamup_client.ipc import ClientError

from tests._private import private_data_dir

HTTPS = {"transport": "https", "origin": "https://team.example.com:8765"}
LOCAL = {"transport": "http", "origin": "http://127.0.0.1:8765"}
SOCKET = {**LOCAL, "private_socket": True}
SSH = {"transport": "ssh", "host": "team-server", "port": 8765}
CLASSES = ("connection_failed", "certificate_untrusted", "server_unavailable")
CREDENTIALS = {"username": "alice", "password": "a password"}


async def _unreachable(method, path, token, *, query=None):
    raise ClientError("unavailable", "The Server did not answer")


def _console_with(sign_in, destination, scenario):
    async def run():
        async with serve_console(None, sign_in=sign_in, destination=destination) as url:
            origin, token = url.split("/#")
            headers = {"Authorization": "Bearer " + token, "Origin": origin}
            async with httpx.AsyncClient(base_url=origin, headers=headers, trust_env=False) as http:
                await scenario(http)

    asyncio.run(run())


async def _attempt(http):
    answer = await http.post("/api/login", json=CREDENTIALS)
    return answer.status_code, answer.json(), (await http.get("/api/destination")).json()


def test_only_a_direct_destination_gets_the_class_and_it_stays_beside_the_destination():
    # One Console for every case: starting one costs more than all the requests.
    case = []

    async def sign_in(username, password, remember_scope):
        raise _upstream.unavailable(case[1])

    async def scenario(http):
        for destination in (HTTPS, LOCAL):
            for failure in CLASSES:
                case[:] = [destination, failure]
                assert await _attempt(http) == (
                    503, {"state": "unavailable", "failure": failure},
                    {"destination": destination, "failure": failure},
                )
        for destination in (SSH, SOCKET, None):
            case[:] = [destination, "connection_failed"]
            assert await _attempt(http) == (503, {"state": "unavailable"}, {"destination": destination})

    _console_with(sign_in, lambda: case[0], scenario)


def test_a_rejection_a_local_failure_and_an_older_error_keep_their_exact_answers():
    outcome = []
    reader = ConsoleReader(lambda: (), _unreachable)

    async def sign_in(username, password, remember_scope):
        if outcome:
            raise outcome[0]
        return reader, None

    async def scenario(http):
        # An error raised without the attribute, as an older code path would.
        outcome[:] = [ClientError("unavailable", "TeamUp Server is unavailable")]
        assert await _attempt(http) == (503, {"state": "unavailable"}, {"destination": HTTPS})
        outcome[:] = [_upstream.unavailable("certificate_untrusted")]
        assert (await _attempt(http))[2] == {"destination": HTTPS, "failure": "certificate_untrusted"}
        # Failures without a class leave the recorded class as it is.
        for local in (_upstream.NoTurn(), OSError("local storage"), _upstream.unavailable("not_a_class")):
            outcome[:] = [local]
            assert await _attempt(http) == (
                503, {"state": "unavailable"}, {"destination": HTTPS, "failure": "certificate_untrusted"},
            )
        # A TeamUp sign-in rejection is a different answer, and it shows the Server was reached.
        outcome[:] = [ClientError("unauthorized", "Server rejected the credentials")]
        assert await _attempt(http) == (401, {"state": "wrong_credentials"}, {"destination": HTTPS})
        outcome[:] = [_upstream.unavailable("connection_failed")]
        assert (await _attempt(http))[1] == {"state": "unavailable", "failure": "connection_failed"}
        outcome[:] = [ClientError("rate_limited", "Too many login attempts")]
        assert await _attempt(http) == (429, {"state": "rate_limited"}, {"destination": HTTPS})
        # A sign-in that succeeds removes the class.
        outcome[:] = [_upstream.unavailable("server_unavailable")]
        assert (await _attempt(http))[2] == {"destination": HTTPS, "failure": "server_unavailable"}
        outcome.clear()
        assert await _attempt(http) == (200, {"state": "ready"}, {"destination": HTTPS})

    _console_with(sign_in, HTTPS, scenario)


def test_a_recorded_class_is_reported_for_five_minutes():
    now = [1000.0]

    async def sign_in(username, password, remember_scope):
        raise _upstream.unavailable("connection_failed")

    async def scenario():
        session = ConsoleSession(None, sign_in, None, destination=HTTPS, clock=lambda: now[0])
        assert session.destination_status() == {"destination": HTTPS}
        assert await session.login("alice", "a password") == {
            "state": "unavailable", "failure": "connection_failed",
        }
        now[0] += 299
        assert session.destination_status() == {"destination": HTTPS, "failure": "connection_failed"}
        now[0] += 1
        assert session.destination_status() == {"destination": HTTPS}

    asyncio.run(scenario())


def test_a_class_belongs_to_the_server_it_was_about_and_not_to_an_edited_profile():
    # With no Workspace the form names the profile as it is now (#573). A failure
    # at the old address must not be shown as a failure of the new one (#572).
    other = {"transport": "https", "origin": "https://other.example.com"}
    current = [HTTPS]
    edit_during_attempt = []

    async def sign_in(username, password, remember_scope):
        if edit_during_attempt:
            current[0] = edit_during_attempt.pop()
        raise _upstream.unavailable("certificate_untrusted")

    async def scenario():
        session = ConsoleSession(
            None, sign_in, None, destination=lambda: HTTPS, current_destination=lambda: current[0],
        )
        failed = {"state": "unavailable", "failure": "certificate_untrusted"}
        assert await session.login("alice", "a password") == failed
        assert session.destination_status() == {"destination": HTTPS, "failure": "certificate_untrusted"}
        for edited in (other, SSH, None):
            current[0] = edited
            assert session.destination_status() == {"destination": edited}
        current[0] = other
        assert await session.login("alice", "a password") == failed
        assert session.destination_status() == {"destination": other, "failure": "certificate_untrusted"}
        # Edited while the attempt was under way: neither answer names a class.
        edit_during_attempt.append(HTTPS)
        assert await session.login("alice", "a password") == {"state": "unavailable"}
        assert session.destination_status() == {"destination": HTTPS}

    asyncio.run(scenario())


def test_the_saved_account_check_is_about_the_profile_the_client_loaded():
    other = {"transport": "https", "origin": "https://other.example.com"}
    current = [HTTPS]

    async def verify():
        raise _upstream.unavailable("connection_failed")

    async def scenario():
        session = ConsoleSession(
            None, None, "scope", verify_saved_account=verify,
            destination=lambda: HTTPS, current_destination=lambda: current[0],
        )
        await session._check_saved_account()
        assert session.destination_status() == {"destination": HTTPS, "failure": "connection_failed"}
        current[0] = other
        await session._check_saved_account()
        assert session.destination_status() == {"destination": other}

    asyncio.run(scenario())


def test_an_exchange_with_another_server_or_an_older_one_leaves_the_class():
    # An edited profile: the sign-in goes to the new Server while the Workspace and
    # the saved account still belong to the Server this Client loaded.
    other = {"transport": "https", "origin": "https://other.example.com"}
    current, now, outcome = [other], [1000.0], []

    async def attempt(*_arguments, **_options):
        now[0] += 1
        if outcome[0] is not None:
            raise outcome[0]
        return None, None

    async def scenario():
        session = ConsoleSession(
            None, attempt, "scope", verify_saved_account=attempt, clock=lambda: now[0],
            destination=lambda: HTTPS, current_destination=lambda: current[0],
        )
        failed = {"destination": other, "failure": "certificate_untrusted"}

        async def fail():
            outcome[:] = [_upstream.unavailable("certificate_untrusted")]
            await session.login("alice", "a password")
            assert session.destination_status() == failed

        await fail()
        # Neither an answer nor a failure of the first Server is about the one shown.
        for result in (None, ClientError("unauthorized", "refused"), _upstream.unavailable("connection_failed")):
            outcome[:] = [result]
            await session._check_saved_account()
            assert session.destination_status() == failed

        # The same Server: an exchange that started before the failure ends late.
        current[0] = HTTPS
        failed["destination"] = HTTPS
        started, release = asyncio.Event(), asyncio.Event()

        async def slow():
            started.set()
            await release.wait()

        session._verify_saved_account = slow
        older = asyncio.create_task(session._check_saved_account())
        await started.wait()
        now[0] += 1
        await fail()
        release.set()
        await older
        assert session.destination_status() == failed
        # The next one that the Server answers ends it.
        outcome[:] = [None]
        session._verify_saved_account = attempt
        await session._check_saved_account()
        assert session.destination_status() == {"destination": HTTPS}

    asyncio.run(scenario())


@pytest.mark.parametrize("clock", ["running", "coarse"])
@pytest.mark.parametrize("older,newer,shown", [
    ("connection_failed", None, None),
    ("connection_failed", "certificate_untrusted", "certificate_untrusted"),
    (None, "certificate_untrusted", "certificate_untrusted"),
    ("connection_failed", "session_revoked", None),
])
def test_of_two_overlapping_exchanges_the_one_that_started_last_counts(older, newer, shown, clock):
    # A saved-account check hangs while a sign-in goes to the same Server and ends
    # first. A coarse clock, as on Windows, gives both the same time.
    ticks = count()

    def result(outcome):
        if outcome == "session_revoked":
            raise ClientError("session_revoked", "revoked")
        if outcome is not None:
            raise _upstream.unavailable(outcome)

    async def scenario():
        started, release = asyncio.Event(), asyncio.Event()

        async def verify():
            started.set()
            await release.wait()
            result(older)

        async def newest():
            result(newer)

        session = ConsoleSession(
            None, None, "scope", verify_saved_account=verify, destination=HTTPS,
            clock=lambda: next(ticks) if clock == "running" else 1000.0,
        )
        late = asyncio.create_task(session._check_saved_account())
        await started.wait()
        session._verify_saved_account = newest
        await session._check_saved_account()
        expected = {"destination": HTTPS, **({"failure": shown} if shown else {})}
        assert session.destination_status() == expected
        release.set()
        await late
        assert session.destination_status() == expected
        # The late one moved nothing back: the next exchange counts as usual.
        older_again = "connection_failed"
        session._verify_saved_account = lambda: fail(older_again)
        await session._check_saved_account()
        assert session.destination_status() == {"destination": HTTPS, "failure": older_again}

    async def fail(failure):
        result(failure)

    asyncio.run(scenario())


@pytest.mark.parametrize("waiting_for", ["server", "local work", "local work after an answer"])
@pytest.mark.parametrize("ended_by", ["time limit", "time limit after an edit", "cancellation"])
def test_only_a_wait_for_the_server_that_reaches_the_limit_is_a_connection_failure(monkeypatch, waiting_for, ended_by):
    limit = ended_by != "cancellation"
    monkeypatch.setattr(_console, "CONSOLE_LOGIN_SECONDS", 0.05 if limit else 10)
    other = {"transport": "https", "origin": "https://other.example.com"}
    current = [HTTPS]

    async def scenario():
        started = asyncio.Event()

        async def never(*_arguments, **_options):
            started.set()
            if ended_by == "time limit after an edit":
                current[0] = other
            await asyncio.Event().wait()

        async def answer(*_arguments, **_options):
            return httpx.Response(200, json={"access_token": token_urlsafe(32), "expires_at": 1})

        after = waiting_for == "local work after an answer"
        upstream = _upstream.Upstream([SimpleNamespace(request=answer if after else never)], None)

        async def sign_in(username, password, remember_scope, **_options):
            if waiting_for != "local work":
                await upstream.login(username, password)
            await never()

        session = ConsoleSession(None, sign_in, None, destination=lambda: current[0])
        if after:
            session._note_exchange(HTTPS, next(session._exchanges), _upstream.unavailable("certificate_untrusted"))
        attempt = asyncio.create_task(session.login("alice", "a password"))
        async with asyncio.timeout(5):
            await started.wait()
        failed = {"failure": "connection_failed"} if (waiting_for, ended_by) == ("server", "time limit") else {}
        if limit:
            assert await attempt == {"state": "unavailable", **failed}
        else:
            attempt.cancel()
            with pytest.raises(asyncio.CancelledError):
                await attempt
        if current[0] == other:
            assert session.destination_status() == {"destination": other}
        # Recorded for the Server it was about, or not at all.
        current[0] = HTTPS
        recorded = "connection_failed" if waiting_for == "server" and limit else None
        if after and not limit:
            recorded = "certificate_untrusted"  # Cancelled: not even the answer counts.
        assert session.destination_status().get("failure") == recorded

    asyncio.run(scenario())


@pytest.mark.parametrize("destination,failed", [
    (HTTPS, {"failure": "connection_failed"}), (SSH, {}), (SOCKET, {}), (None, {}),
])
def test_only_a_direct_destination_gets_a_class_at_the_time_limit(monkeypatch, destination, failed):
    monkeypatch.setattr(_console, "CONSOLE_LOGIN_SECONDS", 0)  # Reached at the first wait.

    async def never(*_arguments, **_options):
        await asyncio.Event().wait()

    upstream = _upstream.Upstream([SimpleNamespace(request=never)], None)

    async def sign_in(username, password, remember_scope):
        await upstream.login(username, password)

    async def scenario():
        session = ConsoleSession(None, sign_in, None, destination=destination)
        assert await session.login("alice", "a password") == {"state": "unavailable", **failed}
        assert session.destination_status() == {"destination": destination, **failed}

    asyncio.run(scenario())


def test_a_local_timeout_during_a_request_is_not_the_limit_of_the_sign_in():
    async def local_error(*_arguments, **_options):
        raise TimeoutError("a local file operation")

    upstream = _upstream.Upstream([SimpleNamespace(request=local_error)], None)

    async def sign_in(username, password, remember_scope):
        await upstream.login(username, password)

    async def scenario():
        session = ConsoleSession(None, sign_in, None, destination=HTTPS)
        assert await session.login("alice", "a password") == {"state": "unavailable"}
        assert session.destination_status() == {"destination": HTTPS}

    asyncio.run(scenario())


@pytest.mark.parametrize("path", ["login", "_check_account", "_confirm_session"])
def test_a_revocation_counts_as_an_answer_although_it_ends_the_sign_in(tmp_path, path):
    async def revoked(*_arguments, **_options):
        raise ClientError("session_revoked", "revoked")

    async def scenario():
        with open_console_cache(private_data_dir(tmp_path) / "client.sock") as cache:
            reader = ConsoleReader(lambda: (), _unreachable)
            reader.verify_console_account = revoked
            session = ConsoleSession(
                None if path == "login" else reader, revoked, "scope", cache, destination=HTTPS,
            )
            hanging = next(session._exchanges)
            if path == "login":
                assert (await session.login("alice", "a password"))["reason"] == "session_revoked"
            else:
                assert await getattr(session, path)(reader) is False
            assert session.reader is None
            assert session.status()["state"] == "sign_in_required"
            # A sign-in that started before the revocation was reported fails late.
            session._note_exchange(HTTPS, hanging, _upstream.unavailable("connection_failed"))
            assert session.destination_status() == {"destination": HTTPS}

    asyncio.run(scenario())


@pytest.mark.parametrize("outcome", [_upstream.unavailable("connection_failed"), TimeoutError(), None])
def test_a_saved_account_check_that_outlives_its_sign_in_changes_nothing(outcome):
    async def scenario():
        started, release = asyncio.Event(), asyncio.Event()

        async def verify():
            started.set()
            await release.wait()
            if outcome is not None:
                raise outcome

        session = ConsoleSession(None, None, "scope", verify_saved_account=verify, destination=HTTPS)
        check = asyncio.create_task(session._check_saved_account())
        await started.wait()
        session._end_session("offline_expired")
        release.set()
        await check
        assert session.destination_status() == {"destination": HTTPS}
        assert session._answered == {}

    asyncio.run(scenario())


@pytest.mark.parametrize("code", ["session_revoked", "session_expired"])
def test_a_refused_sign_in_ends_no_saved_account(tmp_path, code):
    # The desktop offers a sign-in beside a saved Workspace while it reconnects.
    reader = ConsoleReader(lambda: (), _unreachable)

    async def refuse(*_arguments, **_options):
        return httpx.Response(401, json={"error": {"code": code}})

    upstream = _upstream.Upstream([SimpleNamespace(request=refuse)], None)

    async def scenario():
        async def sign_in(username, password, remember_scope, **_options):
            if password != "wrong":
                return reader, "scope", "credential", "owner"
            await upstream.login(username, password)

        with open_console_cache(private_data_dir(tmp_path) / "client.sock") as cache:
            session = ConsoleSession(None, sign_in, "scope", cache, destination=HTTPS)
            answer = await session.login("alice", "right", private=True, remember_offline=True)
            assert answer["state"] == "ready" and answer["offline_grant"]
            session.connection = "connecting"
            assert await session.login("alice", "wrong") == {"state": "unavailable"}
            assert session.reader is reader
            assert session.loopback_status()["state"] == "ready"
            assert cache.sign_out_reason("scope") is None
            assert cache.holds("scope")

    asyncio.run(scenario())


def test_the_newest_answer_is_kept_for_each_server():
    other = {"transport": "https", "origin": "https://other.example.com"}
    current = [HTTPS]
    lost = _upstream.unavailable("connection_failed")
    session = ConsoleSession(None, None, None, destination=lambda: current[0])
    session._note_exchange(HTTPS, 3)
    session._note_exchange(HTTPS, 1)  # An older answer that arrives late.
    session._note_exchange(HTTPS, 2, lost)
    assert session.destination_status() == {"destination": HTTPS}
    current[0] = other  # Its Server answered nothing yet.
    session._note_exchange(other, 2, lost)
    assert session.destination_status() == {"destination": other, "failure": "connection_failed"}
    # Editing the profile again and again does not grow this without end.
    for number in range(10, 40):
        session._note_exchange({**other, "origin": f"https://{number}.example.com"}, number)
    # What is dropped is the oldest.
    assert sorted(session._answered.values()) == list(range(32, 40))


def test_a_check_that_hangs_during_an_answered_sign_in_records_nothing_when_it_fails():
    async def scenario():
        started, release = asyncio.Event(), asyncio.Event()

        async def verify():
            started.set()
            await release.wait()
            raise _upstream.unavailable("connection_failed")

        async def refuse(username, password, remember_scope):
            raise ClientError("unauthorized", "Server rejected the credentials")

        session = ConsoleSession(None, refuse, "scope", verify_saved_account=verify, destination=HTTPS)
        late = asyncio.create_task(session._check_saved_account())
        await started.wait()
        assert await session.login("alice", "a password") == {"state": "wrong_credentials"}
        release.set()
        await late
        assert session.destination_status() == {"destination": HTTPS}

    asyncio.run(scenario())


def test_a_sign_in_that_is_answered_ends_the_failure_of_the_check_before_it():
    ticks = count()  # Every reading of the clock is later than the one before.

    async def verify():
        raise _upstream.unavailable("connection_failed")

    async def refuse(username, password, remember_scope):
        raise ClientError("unauthorized", "Server rejected the credentials")

    async def scenario():
        session = ConsoleSession(
            None, refuse, "scope", verify_saved_account=verify, destination=HTTPS, clock=lambda: next(ticks),
        )
        assert await session.login("alice", "a password", remember_scope="scope") == {"state": "wrong_credentials"}
        assert session.destination_status() == {"destination": HTTPS}

    asyncio.run(scenario())


@pytest.mark.parametrize("ended_by", ["error", "time limit"])
def test_a_profile_edited_during_the_account_check_names_the_server_the_sign_in_used(monkeypatch, ended_by):
    other = {"transport": "https", "origin": "https://other.example.com"}
    current = [HTTPS]

    async def verify():
        current[0] = other

    async def never(*_arguments, **_options):
        limits[0].reschedule(asyncio.get_running_loop().time())
        await asyncio.Event().wait()

    limits, timeout = [], asyncio.timeout

    def recorded(delay):
        limits.append(timeout(delay))
        return limits[-1]

    upstream = _upstream.Upstream([SimpleNamespace(request=never)], None)

    async def sign_in(username, password, remember_scope, **_options):
        if ended_by == "error":
            raise _upstream.unavailable("connection_failed")
        await upstream.login(username, password)

    async def scenario():
        session = ConsoleSession(
            None, sign_in, "scope", verify_saved_account=verify, destination=lambda: HTTPS,
            current_destination=lambda: current[0],
        )
        monkeypatch.setattr(asyncio, "timeout", recorded)
        assert await session.login("alice", "a password", remember_scope="scope") == {
            "state": "unavailable", "failure": "connection_failed",
        }
        assert session.destination_status() == {"destination": other, "failure": "connection_failed"}
        current[0] = HTTPS
        assert session.destination_status() == {"destination": HTTPS}

    asyncio.run(scenario())


@pytest.mark.parametrize("ended_by", ["error", "time limit"])
@pytest.mark.parametrize("newer", ["answered", "failed"])
def test_only_a_newer_answer_withholds_the_class_of_a_sign_in(monkeypatch, newer, ended_by):
    if ended_by == "time limit":
        monkeypatch.setattr(_console, "CONSOLE_LOGIN_SECONDS", 0)  # Reached at the first wait.
    sessions = []
    error = _upstream.unavailable("connection_failed") if newer == "failed" else None
    failure = {"failure": "connection_failed"} if newer == "failed" else {}

    async def overtaken(*_arguments, **_options):
        # A newer exchange with the same Server ends while this one runs.
        sessions[0]._note_exchange(HTTPS, next(sessions[0]._exchanges), error)
        if ended_by == "error":
            raise httpx.ConnectError("refused")
        await asyncio.Event().wait()

    upstream = _upstream.Upstream([SimpleNamespace(request=overtaken)], None)

    async def sign_in(username, password, remember_scope):
        await upstream.login(username, password)

    async def scenario():
        sessions.append(ConsoleSession(None, sign_in, None, destination=HTTPS))
        assert await sessions[0].login("alice", "a password") == {"state": "unavailable", **failure}
        assert sessions[0].destination_status() == {"destination": HTTPS, **failure}

    asyncio.run(scenario())


def test_the_end_of_a_sign_in_removes_the_class():
    outcome = [_upstream.unavailable("connection_failed"), ClientError("session_revoked", "revoked")]

    async def verify():
        raise outcome.pop(0)

    async def scenario():
        session = ConsoleSession(None, None, "scope", verify_saved_account=verify, destination=HTTPS)
        await session._check_saved_account()
        assert session.destination_status() == {"destination": HTTPS, "failure": "connection_failed"}
        await session._check_saved_account()
        assert session.destination_status() == {"destination": HTTPS}

    asyncio.run(scenario())


class _Reader:
    """A signed-in reader whose account check ends the way the test says."""

    def __init__(self):
        self.outcome = None

    async def verify_console_account(self, *, include_session_status=False):
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        if self.outcome == "never":
            await asyncio.sleep(3600)

    async def access(self, **_):
        return {"state": "ready"}


def test_the_account_check_of_a_browser_console_records_and_removes_the_class(monkeypatch):
    monkeypatch.setattr(_console, "ACCOUNT_CHECK_SECONDS", 0.05)
    monkeypatch.setattr(_console, "ACCOUNT_READ_SECONDS", 0)

    async def scenario():
        reader = _Reader()
        session = ConsoleSession(reader, None, None, account_checked=True, destination=HTTPS)
        async with serve_console(reader, session=session) as url:
            origin, token = url.split("/#")
            headers = {"Authorization": "Bearer " + token, "Origin": origin}
            async with httpx.AsyncClient(base_url=origin, headers=headers, trust_env=False) as http:
                async def after(outcome):
                    reader.outcome = outcome
                    await http.get("/api/access")
                    return (await http.get("/api/destination")).json()

                assert await after(None) == {"destination": HTTPS}
                assert await after(_upstream.unavailable("certificate_untrusted")) == {
                    "destination": HTTPS, "failure": "certificate_untrusted",
                }
                # No answer within the check's time limit is a connection failure.
                assert await after("never") == {"destination": HTTPS, "failure": "connection_failed"}
                # A local failure says nothing about the Server.
                assert await after(OSError("local")) == {"destination": HTTPS, "failure": "connection_failed"}
                # A TeamUp refusal and a success both show the Server was reached.
                assert await after(ClientError("session_expired", "expired")) == {"destination": HTTPS}
                assert await after(_upstream.unavailable("server_unavailable")) == {
                    "destination": HTTPS, "failure": "server_unavailable",
                }
                assert await after(None) == {"destination": HTTPS}
                # A check that belongs to an earlier sign-in changes nothing.
                earlier = _Reader()
                earlier.outcome = _upstream.unavailable("connection_failed")
                assert await session._confirm_session(earlier) is False
                assert session.destination_status() == {"destination": HTTPS}

    asyncio.run(scenario())


@pytest.mark.skipif(sys.platform == "win32", reason="desktop private listener uses Unix sockets")
def test_the_workspace_of_the_desktop_console_reports_the_class_while_the_server_is_away(tmp_path):
    class Reader(ConsoleReader):
        outcome = None

        async def verify_console_account(self, *, include_session_status=False):
            if self.outcome is not None:
                raise self.outcome
            return "owner"

    async def scenario():
        reader = Reader(lambda: (), _unreachable)

        async def sign_in(username, password, remember_scope):
            return reader, "scope", "cred", "owner"

        with open_console_cache(tmp_path / "client.sock") as cache:
            async with serve_console(
                None, sign_in=sign_in, desktop=True, remember_scope="scope", offline_cache=cache,
                destination=HTTPS,
            ) as endpoint:
                url, login_socket = endpoint.splitlines()
                origin, token = url.split("/#")
                headers = {"Authorization": "Bearer " + token, "Origin": origin}
                async with httpx.AsyncClient(
                    transport=httpx.AsyncHTTPTransport(uds=login_socket), base_url=origin, headers=headers,
                ) as private:
                    assert (await private.post("/api/login", json=CREDENTIALS)).json()["state"] == "ready"
                    reader.outcome = _upstream.unavailable("certificate_untrusted")
                    workspace = (await private.get("/api/workspace")).json()
                    assert workspace.get("connection") != "live"
                    # The Workspace answer itself is unchanged; the class is beside the destination.
                    assert "failure" not in workspace
                    assert (await private.get("/api/destination")).json() == {
                        "destination": HTTPS, "failure": "certificate_untrusted",
                    }

    asyncio.run(scenario())
