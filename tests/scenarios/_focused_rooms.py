"""Loopback HTTP fixture with the Server's supported composition clock.

The Server runs in-process with its production lifespan on a loopback port, so
the startup sweep and the 15-second maintenance cadence behave as deployed. Only
time is replaced: leases, deadlines and heartbeats read ``RoomClock``.
"""

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import httpx
import uvicorn
from teamup_server.collaboration import Collaboration, CollaborationError
from teamup_server.main import LivenessPolicy, create_app

from tests.scenarios import _stack
from tests.scenarios._stack import Member, enrollment_token, free_port, new_secret

LEASE = timedelta(hours=5)
NOTICE_WINDOW = timedelta(minutes=15)
CADENCE = 15  # seconds a due notice or expiry can wait for the next maintenance pass


@dataclass
class RoomClock:
    now: datetime = datetime(2026, 1, 1, tzinfo=UTC)


class FocusedServer:
    """One database and clock served on one loopback port.

    ``restart`` serves the same database again, which runs the startup sweep.
    ``client`` never routes loopback traffic through a configured proxy.
    """

    def __init__(
        self, ws, keys, clock, *, connections=32, liveness=None, accounts=True
    ):
        self.keys, self.clock = keys, clock
        # Each developer ID in ``keys`` becomes an enabled human account, so the
        # rooms its agents create have a trusted leader (see ``human_accounts``).
        self.accounts = accounts
        self.account_tokens = {}
        # ``liveness`` is a mapping of ``LivenessPolicy`` durations; it enables the
        # timers like ``teamup-server --liveness`` with the matching options.
        self.liveness = (
            None if liveness is None else LivenessPolicy(enabled=True, **liveness)
        )
        self.db = ws.path("focused.db")
        self.port = free_port()
        self._server = None
        self._serving = None
        self.client = httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{self.port}",
            limits=httpx.Limits(
                max_connections=connections, max_keepalive_connections=connections
            ),
            timeout=30,
            # A system or environment proxy must not intercept loopback traffic.
            trust_env=False,
        )

    async def __aenter__(self):
        await self.start()
        return self

    async def __aexit__(self, *exc):
        await self.stop()
        await self.client.aclose()

    def _seed_accounts(self, keys):
        """Create and sign in one human account per developer ID before startup.

        This in-process fixture already composes the Server itself, so it seeds the
        accounts on the database directly, like NS-29G: hundreds of accounts would
        take minutes through the account CLI and the login rate limit, which allows
        60 password checks a minute per Collaboration instance. This is the only
        place the fixtures write accounts in-process; ``_stack.Server`` and every
        subprocess scenario use the ``teamup-server accounts`` CLI, so the public
        account path stays covered (README, "public entry points").
        """
        tokens, store = {}, None
        for index, (name, key) in enumerate(keys.items()):
            if index % 50 == 0:
                store = Collaboration(self.db, {})
            username = _stack.account_username(name)
            try:
                store.create_account(username, _stack.SCENARIO_PASSWORD)
            except CollaborationError as error:  # A restored database has it.
                if error.code != "conflict":
                    raise
            try:
                session = store.login(username, _stack.SCENARIO_PASSWORD)
            except CollaborationError as error:
                # There is no supported way to re-enable or reset an account, so
                # name the account instead of failing somewhere inside startup.
                raise AssertionError(
                    f"FocusedServer cannot sign in existing account {username!r} "
                    f"for {name!r} ({error.code}): it must be enabled and use "
                    "the scenario password"
                ) from error
            tokens[name] = _stack.sign_in_key(key, session["access_token"])
        return tokens

    async def start(self):
        pending = {
            name: key
            for name, key in self.keys.items()
            if self.accounts and name not in self.account_tokens
        }
        if pending:
            self.account_tokens |= await asyncio.to_thread(self._seed_accounts, pending)
        app = create_app(
            self.db, self.keys, clock=lambda: self.clock.now, liveness=self.liveness
        )
        config = uvicorn.Config(
            app,
            host="127.0.0.1",
            port=self.port,
            log_level="error",
            timeout_graceful_shutdown=5,
            # Outlast the client's idle pooled connections, so a request never
            # races the Server closing a keep-alive connection under load.
            timeout_keep_alive=600,
        )
        self._server = uvicorn.Server(config)
        self._serving = asyncio.create_task(self._server.serve())
        async with asyncio.timeout(20):
            while not self._server.started:
                if self._serving.done():
                    await self._serving
                    raise AssertionError("The focused-room Server did not start")
                await asyncio.sleep(0.01)

    async def stop(self):
        server, self._server, serving = self._server, None, self._serving
        if server is not None:
            server.should_exit = True
            await serving

    async def restart(self):
        """Serve the same database again; the lifespan's startup sweep runs at once."""
        await self.stop()
        await self.start()


class FocusedApi:
    def __init__(self, client):
        self.client = client

    async def request(self, method, path, token, *, expected=None, **kwargs):
        allowed = {200: {None}} if expected is None else expected
        response = await self.client.request(
            method, path, headers={"Authorization": f"Bearer {token}"}, **kwargs
        )
        try:
            body = response.json()
        except ValueError:
            raise AssertionError(
                f"{method} {path} returned {response.status_code} without JSON: "
                f"{response.text[:300]!r}"
            ) from None
        code = body.get("error", {}).get("code")
        status = response.status_code
        assert status in allowed and code in allowed[status], (
            f"{method} {path} returned {status} {code or ''}: {body}"
        )
        return status, body

    async def call(self, method, path, token, **kwargs):
        _, body = await self.request(method, path, token, **kwargs)
        return body

    async def reject(self, method, path, token, expected, **kwargs):
        """Assert a documented rejection and return its status."""
        status, _ = await self.request(method, path, token, expected=expected, **kwargs)
        return status

    async def enroll(self, key, name, *, heartbeat=False):
        """Enroll a member and record optional presence for successor eligibility."""
        token = new_secret()
        profile = await self.call(
            "POST",
            "/v1/members",
            enrollment_token(key),
            json={
                "harness_instance_id": "focused-scenarios",
                "session_key": name,
                "name": name,
                "description": f"{name} runs the focused-room scenario.",
                "member_token": token,
            },
        )
        if heartbeat:
            await self.call("POST", "/v1/presence/heartbeat", token)
        return Member(profile["member_id"], token, profile["role_description"])

    async def heartbeat(self, *members):
        await asyncio.gather(
            *(
                self.call("POST", "/v1/presence/heartbeat", member.token)
                for member in members
            )
        )

    async def acknowledge(self, path, token):
        board = await self.call("GET", f"{path}/board", token)
        await self.call(
            "POST", f"{path}/board/ack", token, json={"version": board["version"]}
        )

    async def pages(self, path, token, key, *, cursor=None, limit=50):
        rows = []
        while True:
            params = {"limit": limit}
            if cursor is not None:
                params["after"] = cursor
            page = await self.call("GET", path, token, params=params)
            rows.extend(page[key])
            next_after = page["next_after"]
            if next_after is None:
                return rows
            assert page[key] and (cursor is None or next_after > cursor), (
                path,
                cursor,
                next_after,
            )
            cursor = next_after

    async def notices(self, token):
        """Unacknowledged room notices; a full page means more may follow."""
        rows = []
        after = 0
        while True:
            page = await self.call(
                "GET", "/v1/room-notices", token, params={"after": after, "limit": 100}
            )
            rows.extend(page["notices"])
            if len(page["notices"]) < 100:
                return rows
            after = page["notices"][-1]["notice_id"]

    async def acknowledge_notices(self, token):
        """Acknowledge every currently visible notice for this member."""
        for notice in await self.notices(token):
            await self.call(
                "POST", f"/v1/room-notices/{notice['notice_id']}/ack", token
            )

    async def led_rooms(self, token):
        """The member's live rooms with their current leaders."""
        rooms = await self.call(
            "GET", "/v1/rooms", token, params={"include_membership": "true"}
        )
        return {room["room_id"]: room for room in rooms["rooms"]}


def room_path(room):
    return f"/v1/rooms/{room['room_id'] if isinstance(room, dict) else room}"


def task_path(room, task):
    return (
        f"{room_path(room)}/tasks/{task['task_id'] if isinstance(task, dict) else task}"
    )


async def until(predicate, *, what, timeout, interval=0.05):
    """Await the first truthy value of ``predicate``; maintenance work is asynchronous."""
    try:
        async with asyncio.timeout(timeout):
            while not (value := await predicate()):
                await asyncio.sleep(interval)
            return value
    except TimeoutError:
        raise AssertionError(f"Timed out after {timeout}s waiting for {what}") from None
