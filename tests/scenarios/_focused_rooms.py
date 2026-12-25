"""Loopback HTTP fixture with the Server's supported composition clock.

The Server runs in-process with its production lifespan on a loopback port, so
the startup sweep and the 15-second maintenance cadence behave as deployed. Only
time is replaced: leases, deadlines and heartbeats read ``RoomClock``.
"""

import asyncio
import hashlib
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import httpx
import uvicorn
from teamup_server.main import MAINTENANCE_CADENCE, LivenessPolicy, create_app

from tests.scenarios._stack import Member, WaitTimeout, allow, free_port, new_secret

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

    def __init__(self, ws, keys, clock, *, connections=32, liveness=None, accounts=False):
        self.keys, self.clock = keys, clock
        # With ``accounts``, every name in ``keys`` becomes an enabled human account
        # on entry and its value an enrollment login token for that account, so the
        # members it enrolls can hold trusted room roles (leadership.md, #289).
        # ``owners`` maps each name to the account's ``owner_id``.
        self.accounts = accounts
        self.owners = {}
        self._passwords = {}
        self._tokens = {}
        self._app_keys = None  # The legacy keys the app serves once ``accounts`` signs in.
        # ``liveness`` is a mapping of ``LivenessPolicy`` durations; it enables the
        # timers like ``teamup-server --liveness`` with the matching options.
        self.liveness = (
            None if liveness is None else LivenessPolicy(enabled=True, **liveness)
        )
        # None leaves the maintenance sweeps out, for a scenario that compares stored
        # state before and after, or that moves the clock and sweeps by itself.
        self.maintenance_cadence = MAINTENANCE_CADENCE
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
        if self.accounts:
            self._create_accounts()
        await self.start()
        if self.accounts:
            await self._sign_in()
        return self

    @staticmethod
    def username(name):
        """A valid, distinct account username (3-64 lowercase characters) per key name."""
        digest = hashlib.sha256(name.encode()).hexdigest()[:8]
        readable = "".join(c if c.isalnum() else "-" for c in name.lower())[:40]
        return f"acct-{readable}-{digest}"

    def _create_accounts(self):
        # Before the Server starts, so no timer is armed and no request races it. Login
        # here too: a large crew (NP-21 weekly signs in ~330 accounts) would exceed the
        # 60 password checks per minute that one Collaboration instance allows.
        from teamup_server.collaboration import Collaboration

        self._app_keys = dict(self.keys)
        created = [name for name in self.keys if name not in self._passwords]
        for start in range(0, len(created), 50):
            accounts = Collaboration(self.db, {})
            for name in created[start : start + 50]:
                self._passwords[name] = new_secret()
                accounts.create_account(self.username(name), self._passwords[name])
                login = accounts.login(self.username(name), self._passwords[name])
                self._tokens[name] = login["access_token"]

    async def _sign_in(self):
        for name, token in self._tokens.items():
            response = await self.client.get(
                "/v1/auth/capabilities",
                params={"include_owner": "true"},
                headers={"Authorization": f"Bearer {token}"},
            )
            assert response.status_code == 200, response.text
            self.keys[name] = token
            self.owners[name] = response.json()["owner_id"]

    async def __aexit__(self, *exc):
        await self.stop()
        await self.client.aclose()

    async def start(self):
        app = create_app(
            self.db,
            self.keys if self._app_keys is None else self._app_keys,
            clock=lambda: self.clock.now,
            liveness=self.liveness,
            maintenance_cadence=self.maintenance_cadence,
            reconciliation_ledger_path=getattr(self, "ledger_path", None),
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
        async with asyncio.timeout(allow(20)):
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
            key,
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
    timeout = allow(timeout)
    try:
        async with asyncio.timeout(timeout):
            while not (value := await predicate()):
                await asyncio.sleep(interval)
            return value
    except TimeoutError:
        raise WaitTimeout(f"Timed out after {timeout}s waiting for {what}") from None
