"""NP-27. Concurrent room mentions and handoffs between two independently stored Clients."""

import asyncio
import json
import re
import time
from collections import Counter
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import timedelta

from teamup_client.ipc import ClientError, attach, call

from tests.scenarios import _results, _stack
from tests.scenarios._focused_rooms import FocusedApi, FocusedServer, RoomClock, until
from tests.scenarios._leadership import accounts_cli
from tests.scenarios.perf.benchmarks import metric, ms

BENCHMARK = "NP-27"
EVENT_LINE = re.compile(r"^Event: (\d+), message msg-(\d+)$", re.MULTILINE)


class Machine:
    """A real Client process with an approved installation and a reachable session."""

    def __init__(self, ws, server, name, account):
        self.ws = ws
        self.name = name
        self.directory = ws.path(name)
        self.directory.mkdir(mode=0o700)
        self.socket = self.directory / "client.sock"
        self.config = self.directory / "client.json"
        self.account = account
        self.install = _stack.new_secret()
        self.harness = _stack.FakeHarness(name)
        self.session = {"id": self.harness.session_id, "kind": "claude-code"}
        self.config.touch(mode=0o600)
        self.config.write_text(
            json.dumps(
                {
                    "server_url": str(server.client.base_url).rstrip("/"),
                    "socket_path": str(self.socket),
                    "account_token": account,
                    "bindings": [],
                    "installs": [
                        {
                            "harness_instance_id": name,
                            "binding_key": self.install,
                            "auto_approve": True,
                        }
                    ],
                    "notify_command": [],
                }
            )
        )

    @asynccontextmanager
    async def running(self):
        argv, env = _stack.command("client")
        process = self.ws.spawn(
            self.name, [*argv, "serve", "--config", str(self.config)], env
        )
        try:
            await asyncio.to_thread(
                _stack.wait_for, self.socket.is_socket, process, 20, self.name
            )
            async with (
                self.harness.running(),
                attach(
                    self.socket,
                    self.install,
                    self.session,
                    str(self.harness.socket_path),
                    self.harness.token,
                ),
            ):
                yield self
        finally:
            await asyncio.to_thread(process.stop)

    async def invoke(self, operation, **params):
        return await call(
            self.socket, self.install, operation, params, session=self.session
        )

    async def allow_rooms(self, rooms):
        argv, env = _stack.command("client")
        result = await asyncio.to_thread(
            _stack.run_process,
            [
                *argv,
                "wake",
                "--config",
                str(self.config),
                self.name,
                self.session["id"],
                *(f"--room={room}" for room in rooms),
            ],
            capture_output=True,
            text=True,
            env=_stack.clean_env() | env,
            timeout=_stack.allow(30),
        )
        assert result.returncode == 0, result.stderr[-400:]

    def frames(self, message_ids):
        found = {}
        for group in self.harness.received:
            for frame in group:
                text = frame.get("message", {}).get("content", "")
                if frame.get("type") != "user" or not text.startswith(
                    "[TeamUp mention"
                ):
                    continue
                match = EVENT_LINE.search(text)
                assert match, "a mention wake had no event and message IDs"
                event_id, message_id = map(int, match.groups())
                if message_id in message_ids:
                    found[message_id] = event_id
        return found

    async def receive(self, expected, timeout):
        async def received():
            found = self.frames(expected)
            return found if found.keys() == expected else None

        return await until(
            received,
            what=f"{len(expected)} wake frames at {self.name}",
            timeout=timeout,
        )


async def signed_in_machines(ws, server):
    password = _stack.new_secret()
    await asyncio.to_thread(
        accounts_cli, server.db, "create", "handoff", password=password
    )
    result = []
    for name in ("first", "second"):
        response = await server.client.post(
            "/v1/auth/login", json={"username": "handoff", "password": password}
        )
        response.raise_for_status()
        result.append(Machine(ws, server, name, response.json()["access_token"]))
    return result


async def expect_code(request, code):
    try:
        await request
    except ClientError as error:
        assert error.code == code, (error.code, code, error.message)
    else:
        raise AssertionError(f"Expected {code}")


async def swap(current, successor, member, force):
    started = time.perf_counter()
    if not force:
        receipt = await current.invoke("release_binding")
        assert receipt["released"] and receipt["member_id"] == member, receipt
    bound = await successor.invoke("connect_binding", member_id=member, force=force)
    assert bound["member_id"] == member and bound["displaced"] == force, bound
    return bound, ms(time.perf_counter() - started)


async def reply(machine, member, room, message_id, event_id):
    args = {
        "room_id": room,
        "client_message_id": f"wake-{event_id}",
        "text": f"Handled msg-{message_id}",
    }
    accepted = await machine.invoke("send_message", **args)
    assert accepted["sender_member_id"] == member
    return args, accepted["message_id"]


async def exercise(
    ws, server, clock, sender_key, rooms_count, concurrency, rounds, timeout
):
    api = FocusedApi(server.client)
    current, successor = await signed_in_machines(ws, server)
    async with AsyncExitStack() as context:
        for machine in (current, successor):
            await context.enter_async_context(machine.running())
            await machine.invoke("binding_status")
        member = (
            await current.invoke(
                "register",
                name="Release Check",
                description="Verifies every numbered room ping.",
            )
        )["member_id"]
        writers = await asyncio.gather(
            *[api.enroll(sender_key, f"Writer {index}") for index in range(rooms_count)]
        )
        rooms = {}
        for index, writer in enumerate(writers):
            room = (
                await api.call(
                    "POST",
                    "/v1/rooms",
                    writer.token,
                    json={"name": f"Handoff pressure {index}"},
                )
            )["room_id"]
            rooms[room] = writer
            await api.acknowledge(f"/v1/rooms/{room}", writer.token)
            await current.invoke("join_room", room_id=room)
            board = await current.invoke("get_board", room_id=room)
            await current.invoke("ack_board", room_id=room, version=board["version"])
        for machine in (current, successor):
            await machine.allow_rooms(rooms)

        swap_ms, recovery_ms = [], []
        acknowledged = {}
        room_ids = list(rooms)
        latest_epoch = 1

        async def ping(room, key):
            message = await api.call(
                "POST",
                f"/v1/rooms/{room}/messages",
                rooms[room].token,
                json={
                    "text": key,
                    "client_message_id": key,
                    "mention_member_id": member,
                },
            )
            return message["message_id"], room

        for wave in range(rounds):
            # Require one unanswered ping on the incumbent before every swap.
            seed = await ping(room_ids[wave % rooms_count], f"wave-{wave}-seed")
            await current.receive({seed[0]}, timeout)
            force = wave % 2 == 1
            started = time.perf_counter()

            # All the requests race the release/bind or force transaction at the Server.
            (bound, elapsed), *batch = await asyncio.gather(
                swap(current, successor, member, force),
                *(
                    ping(room_ids[i % rooms_count], f"wave-{wave}-ping-{i}")
                    for i in range(concurrency)
                ),
            )
            assert bound["binding_epoch"] > latest_epoch, bound
            latest_epoch = bound["binding_epoch"]
            swap_ms.append(elapsed)
            assert (bound["cooldown_remaining_seconds"] > 0) == force, bound
            current, successor = successor, current
            if force:
                await expect_code(current.invoke("release_binding"), "binding_cooldown")
                clock.now += timedelta(seconds=59)
                await expect_code(current.invoke("release_binding"), "binding_cooldown")
                clock.now += timedelta(seconds=1)
            # A ping after commit exercises the live inbox alongside the recovery page.
            last = await ping(room_ids[-1], f"wave-{wave}-tail")
            messages = dict([seed, *batch, last])
            assert len(messages) == concurrency + 2
            recovered = await current.receive(set(messages), timeout)
            recovery_ms.append(ms(time.perf_counter() - started))
            assert len(set(recovered.values())) == len(messages)

            receipts = await asyncio.gather(
                *(
                    reply(current, member, messages[mid], mid, eid)
                    for mid, eid in recovered.items()
                )
            )
            retry, committed = receipts[0]
            assert (await current.invoke("send_message", **retry))[
                "message_id"
            ] == committed
            acknowledged.update(
                {event: (messages[mid], mid) for mid, event in recovered.items()}
            )

        actual = Counter()
        for room, writer in rooms.items():
            after = 0
            while True:
                page = (
                    await api.call(
                        "GET",
                        f"/v1/rooms/{room}/messages",
                        writer.token,
                        params={"after": after, "limit": 100},
                    )
                )["messages"]
                for row in page:
                    if row["sender_member_id"] == member:
                        actual[room, row["client_message_id"], row["text"]] += 1
                if len(page) < 100:
                    break
                after = page[-1]["message_id"]
        expected = Counter(
            (room, f"wake-{event}", f"Handled msg-{mid}")
            for event, (room, mid) in acknowledged.items()
        )
        assert len(expected) == rounds * (concurrency + 2)
        assert actual == expected, (expected - actual, actual - expected)
        # A fresh credential on a new epoch observes the canonical Server inbox.
        # Independent Clients can both have local receipts for these same pings.
        await current.invoke("release_binding")
        audit_token = _stack.new_secret()
        await api.call(
            "POST",
            f"/v1/members/{member}/bind",
            current.account,
            json={
                "harness_instance_id": "audit",
                "session_key": "final",
                "member_token": audit_token,
                "connect_wake": False,
            },
        )
        pending = await api.call(
            "GET", "/v1/inbox", audit_token, params={"unprocessed": "true"}
        )
        assert not pending["events"], (
            "handled mentions survived in the canonical recovery inbox"
        )
        return swap_ms, recovery_ms, len(expected)


async def binding_swap(ws, quick, profile):
    rooms, concurrency, rounds = (2, 4, 2) if quick else (8, 32, 6)
    clock = RoomClock()
    sender_key = _stack.new_secret()
    async with (
        asyncio.timeout(_stack.allow(90 if quick else 420)),
        FocusedServer(
            ws, {"senders": sender_key}, clock, connections=concurrency + 12
        ) as server,
    ):
        swap_ms, recovery_ms, count = await exercise(
            ws,
            server,
            clock,
            sender_key,
            rooms,
            concurrency,
            rounds,
            25 if quick else 60,
        )
    labels = {
        "profile": profile,
        "rooms": rooms,
        "concurrent_sends": concurrency,
        "handoffs": rounds,
    }
    return [
        metric(
            BENCHMARK, "binding_swap_latency", "ms", labels, _results.stats(swap_ms)
        ),
        metric(
            BENCHMARK,
            "binding_wake_recovery_latency",
            "ms",
            labels,
            _results.stats(recovery_ms),
        ),
        metric(
            BENCHMARK,
            "unique_wake_replies",
            "count",
            labels,
            _results.single(count),
            pings=count,
        ),
    ]
