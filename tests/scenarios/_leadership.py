"""Shared steps for the leadership and liveness scenarios (NS-29, NS-30, NP-21).

Everything runs against ``FocusedServer``: the production lifespan on a loopback
port with a controllable clock. Availability is driven only through public
entry points: a member is made unavailable by withholding its heartbeat while the
clock passes the 45-second freshness bound, or by reporting reachability other
than ``ready``. Sweeps come from the 15-second cadence or from ``restart``, which
runs the startup sweep at once. The admin-only room log is read through the
console route with a console-purpose session of an operator account created with
the ``teamup-server accounts`` command line.
"""

import asyncio
from dataclasses import dataclass, field
from datetime import timedelta

from tests.scenarios._focused_rooms import FocusedApi, room_path
from tests.scenarios._stack import (
    Member,
    account_username,
    clean_env,
    command,
    enrollment_token,
    new_secret,
    run_process,
    run_with_tty,
)

FRESH = timedelta(seconds=45)  # leadership.md#availability
STALE = timedelta(seconds=46)
HOLD = timedelta(seconds=61)  # acting-leader and emergency-deputy damping (room-log.md)
TEAMUP_SENDER = "00000000-0000-4000-8000-000000000000"
FORBIDDEN = {403: {"forbidden"}}
CONFLICT = {409: {"conflict"}}
READY = {"state": "ready", "rooms": None}


def role_ids(projection):
    """(leader, deputy, emergency deputy) member IDs of a leadership projection."""
    return tuple(
        (projection[key] or {}).get("member_id")
        for key in ("leader", "deputy", "emergency_deputy")
    )


def accounts_cli(db, *args, password=None):
    """Run ``teamup-server accounts --db <db> ...``; passwords go through a terminal."""
    argv, env = command("server")
    argv += ["accounts", "--db", str(db), *args]
    if password is not None:
        status, output = run_with_tty(argv, [password, password], env)
        assert status == 0, output.replace(password, "[redacted]")[-1500:]
        return
    result = run_process(
        argv, capture_output=True, text=True, env=clean_env() | env, timeout=60
    )
    assert result.returncode == 0, result.stderr[-1500:]


@dataclass
class Operator:
    """An operator account and the credentials the room-log checks need."""

    console: str  # console-purpose session with console_read
    enrollment: str  # enrollment-purpose session of the same account
    ungranted: str  # console-purpose session of an account without the grant


async def operator(server):
    """Create a console operator and a plain account on the running Server's database."""
    passwords = {name: new_secret() for name in ("operator", "reader")}
    for name, password in passwords.items():
        await asyncio.to_thread(
            accounts_cli, server.db, "create", name, password=password
        )
    await asyncio.to_thread(accounts_cli, server.db, "grant-console", "operator")

    async def login(name, purpose):
        response = await server.client.post(
            "/v1/auth/login",
            json={"username": name, "password": passwords[name]}
            | ({"purpose": purpose} if purpose else {}),
        )
        assert response.status_code == 200, response.text
        return response.json()["access_token"]

    return Operator(
        console=await login("operator", "console"),
        enrollment=await login("operator", None),
        ungranted=await login("reader", "console"),
    )


@dataclass
class Crew:
    """Members on distinct or shared accounts of one ``FocusedServer``.

    ``keys`` maps each account name to its enrollment key; members enrolled with the
    same key share an account (``owner_id``), which the deputy rules exclude.
    """

    api: FocusedApi
    server: object
    clock: object
    keys: dict
    names: dict = field(default_factory=dict)
    member_accounts: dict = field(default_factory=dict)  # member_id -> account name
    _admin: Operator | None = None

    @classmethod
    def accounts(cls, *names):
        return {name: new_secret() for name in names}

    async def enroll(self, name, account):
        member = await self.api.enroll(self.keys[account], name)
        self.names[member.member_id] = name
        self.member_accounts[member.member_id] = account
        return member

    async def trust_crew(self, leader, room, members=None):
        """Trust every crew account in ``room``, as the leader's signed-in human.

        Since #289 only accounts in a room's trusted pool can hold its privileged
        roles, and a new room trusts only its creator's account. These scenarios
        exercise the role rules among the whole crew, so the leader's human adds
        the other crew accounts through the direct pool update (#302). Accounts the
        crew did not create through its Server, such as NS-29G's, are left alone.
        With ``members``, only those members' accounts are added.
        """
        account = self.member_accounts.get(leader.member_id)
        if account is None:
            return
        path = room_path(room)
        pool = await self.api.call("GET", f"{path}/trusted-pool", leader.token)
        names = (
            self.keys
            if members is None
            else {
                self.member_accounts[member.member_id]
                for member in members
                if member.member_id in self.member_accounts
            }
        )
        crew = {account_username(name) for name in names}
        add = [
            row["owner_id"]
            for row in pool["candidate_accounts"]
            if row["username"] in crew
        ]
        if add:
            await self.api.call(
                "POST",
                f"/v1/account/rooms/{room['room_id']}/trusted-pool",
                enrollment_token(self.keys[account]),
                json={"policy_revision": pool["policy_revision"], "add_owner_ids": add},
            )

    async def beat(self, *members, reachability=None):
        """Heartbeat now; ``reachability`` is the optional report body."""
        body = None if reachability is None else {"reachability": reachability}
        await asyncio.gather(
            *(
                self.api.call(
                    "POST",
                    "/v1/presence/heartbeat",
                    member.token,
                    **({} if body is None else {"json": body}),
                )
                for member in members
            )
        )

    async def tick(self, *available, by=STALE):
        """Advance the clock past heartbeat freshness; refresh only ``available``."""
        self.clock.now += by
        if available:
            await self.beat(*available)

    async def admin(self):
        """The console operator, created once per Server database."""
        if self._admin is None:
            self._admin = await operator(self.server)
        return self._admin

    async def sweep(self, *available):
        """Heartbeat ``available``, run the startup sweep and wait for it to settle.
        Heartbeats are stored, so availability survives the restart."""
        if available:
            await self.beat(*available)
        await self.server.restart()
        await self.quiesce()

    async def quiesce(self, *, interval=0.1, quiet=5, timeout=30):
        """Wait until the maintenance passes started by a restart have finished.

        The startup pass runs on the Server's maintenance thread and repeats at once
        while work remains due. Every observable effect of the leadership and
        liveness sweeps writes a room-log entry in its transaction, so the passes
        have finished once no room's log has grown for half a second. Every room on
        the Server is watched, as the console lists it, not just the caller's.
        """
        token = (await self.admin()).console
        cursors = {}

        async def snapshot():
            listed = await self.api.call("GET", "/v1/console/rooms", token)
            for room in listed["rooms"]:
                entries, _ = await room_log(
                    self.api, token, room, after=cursors.get(room["room_id"], 0)
                )
                if entries:
                    cursors[room["room_id"]] = entries[-1]["log_id"]
            return len(listed["rooms"]), dict(cursors)

        last, stable = await snapshot(), 0
        async with asyncio.timeout(timeout):
            while stable < quiet:
                await asyncio.sleep(interval)
                current = await snapshot()
                stable = stable + 1 if current == last else 0
                last = current

    async def settle(self, *available):
        """Sweep, hold 61 s with ``available`` heartbeating twice, and sweep again, so
        the 60-second debounce of acting-leader and emergency entries has passed."""
        await self.sweep()
        for _ in range(2):
            self.clock.now += HOLD / 2
            await self.beat(*available)
        await self.sweep()

    async def open_room(self, leader, name, members=()):
        room = await self.api.call(
            "POST", "/v1/rooms", leader.token, json={"name": name}
        )
        await self.api.acknowledge(room_path(room), leader.token)
        await self.trust_crew(leader, room)
        for member in members:
            await self.join(member, room)
        return room

    async def join(self, member, room):
        await self.api.call("POST", f"{room_path(room)}/join", member.token)
        await self.api.acknowledge(room_path(room), member.token)

    async def leadership(self, member, room):
        rooms = await self.api.call("GET", "/v1/rooms", member.token)
        [summary] = [r for r in rooms["rooms"] if r["room_id"] == room["room_id"]]
        return summary["leadership"]

    async def roles(self, member, room):
        return role_ids(await self.leadership(member, room))

    async def acting(self, member, room):
        return (await self.leadership(member, room))["acting_member_id"]

    async def membership(self, member, room):
        summaries = await self.api.call(
            "GET", "/v1/rooms", member.token, params={"include_membership": "true"}
        )
        [summary] = [r for r in summaries["rooms"] if r["room_id"] == room["room_id"]]
        return summary["membership_id"]

    async def appoint(self, leader, room, deputy, *, epoch=None, expected=None):
        if epoch is None:
            epoch = (await self.leadership(leader, room))["leadership_epoch"]
        body = {
            "leadership_epoch": epoch,
            "member_id": deputy.member_id,
            "membership_id": await self.membership(deputy, room),
        }
        return await self.api.request(
            "POST",
            f"{room_path(room)}/leadership/deputy",
            leader.token,
            expected=expected,
            json=body,
        )

    async def publish(self, member, room, *, expected=None):
        """Publish a new Board version as ``member``; return the HTTP status."""
        board = await self.api.call(
            "GET", f"{room_path(room)}/board/view", member.token
        )
        status, _ = await self.api.request(
            "POST",
            f"{room_path(room)}/board",
            member.token,
            expected=expected,
            json={
                "version": board["version"],
                "rules": f"Rules {board['version'] + 1}",
                "protocol": "Post progress in the room.",
            },
        )
        if status == 200:
            await self.api.acknowledge(room_path(room), member.token)
        return status

    async def post(self, member, room, text, *, mentions=(), key=None):
        """Acknowledge the current Board, then send a room message."""
        await self.api.acknowledge(room_path(room), member.token)
        body = {"client_message_id": key or new_secret()[:16], "text": text}
        if mentions:
            body["mention_member_ids"] = [m.member_id for m in mentions]
        return await self.api.call(
            "POST", f"{room_path(room)}/messages", member.token, json=body
        )

    async def history(self, member, room):
        """The member's whole room history, after acknowledging the current Board."""
        await self.api.acknowledge(room_path(room), member.token)
        rows, after = [], 0
        while True:
            page = await self.api.call(
                "GET",
                f"{room_path(room)}/messages",
                member.token,
                params={"after": after, "limit": 100},
            )
            rows.extend(page["messages"])
            if len(page["messages"]) < 100:
                return rows
            after = page["messages"][-1]["message_id"]

    async def system_lines(self, member, room, kind=None):
        return [
            message
            for message in await self.history(member, room)
            if message["sender_member_id"] == TEAMUP_SENDER
            and (kind is None or (message.get("system") or {}).get("kind") == kind)
        ]

    async def roster(self, member, room):
        page = await self.api.call(
            "GET",
            f"{room_path(room)}/members",
            member.token,
            params={"include_membership": "true"},
        )
        return {row["member_id"]: row for row in page["members"]}

    async def liveness(self, viewer, room, member):
        """``member``'s roster liveness fields in ``room`` as ``viewer`` reads them."""
        return (await self.roster(viewer, room))[member.member_id]["liveness"]

    async def notices(self, member, *wanted, room=None):
        """Unacknowledged room notices of the given kinds, optionally in one room."""
        return [
            notice
            for notice in await self.api.notices(member.token)
            if (not wanted or notice["kind"] in wanted)
            and (room is None or notice["room_id"] == room["room_id"])
        ]

    async def check_in(self, member, room, status, eta=None, *, expected=None):
        await self.api.acknowledge(room_path(room), member.token)
        return await self.api.request(
            "POST",
            f"{room_path(room)}/check-in",
            member.token,
            expected=expected,
            json={"status": status, "eta": eta},
        )


async def room_log(api, token, room, *, after=0):
    """Every room-log entry after ``after`` through the console route, in order."""
    entries, members = [], {}
    while True:
        page = await api.call(
            "GET",
            f"/v1/console/rooms/{room['room_id']}/log",
            token,
            params={"after": after, "limit": 100},
        )
        entries.extend(page["entries"])
        members.update(page["members"])
        if len(page["entries"]) < 100:
            return entries, members
        after = page["entries"][-1]["log_id"]


def kinds(entries, *wanted):
    return [entry for entry in entries if entry["kind"] in wanted]


def transitions(entries, kind):
    """``(from, to, reason)`` of every entry of one role kind, in log order."""
    return [
        (entry["detail"]["from"], entry["detail"]["to"], entry["detail"]["reason"])
        for entry in entries
        if entry["kind"] == kind
    ]


__all__ = [
    "CONFLICT",
    "FORBIDDEN",
    "FRESH",
    "HOLD",
    "READY",
    "STALE",
    "TEAMUP_SENDER",
    "Crew",
    "Member",
    "Operator",
    "accounts_cli",
    "kinds",
    "operator",
    "role_ids",
    "room_log",
    "transitions",
]
