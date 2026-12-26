"""Waiting requests are bounded, and a stop answers them (docs/modules/server-health.md)."""

import ast
import asyncio
import re
import threading
import time
from pathlib import Path
from secrets import token_urlsafe
from types import SimpleNamespace

import httpx
import pytest
import teamup_core.collaboration as core_module
import teamup_server.gateway as gateway_module
import uvicorn
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from starlette.responses import JSONResponse
from teamup_server import request_slots
from teamup_server.collaboration import Collaboration, CollaborationError
from teamup_server.gateway import Gateway
from teamup_server.main import _compose, _Server, _StorageClose
from teamup_server.presence import Presence
from teamup_server.request_slots import Group, RequestSlots, SlotGate, may_write

WAIT = 30
QUEUE_SECONDS, LONGEST_SECONDS = request_slots.QUEUE_SECONDS, request_slots.LONGEST_SECONDS


@pytest.fixture(autouse=True)
def queues_do_not_time_out(monkeypatch):
    """However slow the machine is, a queue empties only when a test makes it."""
    monkeypatch.setattr(request_slots, "QUEUE_SECONDS", 10 * WAIT)
    monkeypatch.setattr(request_slots, "LONGEST_SECONDS", 10 * WAIT)


def unavailable():
    return JSONResponse({"error": {"code": "unavailable"}}, 503)


async def until(condition):
    async with asyncio.timeout(WAIT):
        while not condition():
            # Not 0: a loop that spins keeps the interpreter from the worker threads.
            await asyncio.sleep(0.001)


class Bench:
    """A gate in front of an application whose requests end when a test says so."""

    def __init__(self):
        self.slots = RequestSlots()
        self.reached, self.checks = [], []
        self.release = asyncio.Event()
        self.gate = SlotGate(self.app, self.slots, self.signed_in, unavailable, "error_key")
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(self.gate),
            base_url="http://test",
            headers={"Authorization": "Bearer member"},
        )
        self.tasks = []

    def signed_in(self, credentials):
        self.checks.append(sorted(credentials))
        return {"member"} & set(credentials)

    async def app(self, scope, receive, send):
        body = (await receive())["body"]
        self.reached.append((scope["method"], scope["path"], body))
        await self.release.wait()
        await JSONResponse({})(scope, receive, send)

    def start(self, method, count=1, path="/v1/x", **options):
        tasks = [
            asyncio.create_task(
                self.client.request(method, path, content=str(len(self.tasks) + n).encode(), **options)
            )
            for n in range(count)
        ]
        self.tasks += tasks
        return tasks

    def waiting(self):
        return sum(len(q) for lane in self.slots.lanes.values() for q in lane.queues.values())

    async def finish(self):
        self.release.set()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        assert {n for lane in self.slots.lanes.values() for n in lane.active.values()} == {0}
        assert self.waiting() == 0


def bench(test, remembered=True, limit=WAIT):
    async def run():
        world = Bench()
        if remembered:
            world.gate._signed_in.remember("member")
        async with asyncio.timeout(limit), world.client:
            await test(world)
            await world.finish()

    asyncio.run(run())


@pytest.mark.parametrize(("stuck", "other"), [("POST", "GET"), ("GET", "POST")])
def test_one_kind_of_request_never_takes_the_last_slots_of_the_other(stuck, other):
    async def test(world):
        world.start(stuck, 50)
        await until(lambda: len(world.reached) + world.waiting() == 50)
        assert len(world.reached) == 22
        world.start(other, 15)
        await until(lambda: len(world.reached) + world.waiting() == 65)
        assert [method for method, _, _ in world.reached].count(other) == 8
        assert len(world.reached) == 30

    bench(test)


@pytest.mark.parametrize(
    "authorization", [None, "Bearer stranger", "Basic member", "Bearer member twice"]
)
def test_requests_that_are_not_signed_in_have_slots_and_queues_of_their_own(authorization):
    async def test(world):
        others = {"Authorization": authorization} if authorization else {}
        world.client.headers.pop("Authorization")
        world.start("POST", 300, headers=others)
        world.start("GET", 300, headers=others)
        await until(lambda: sum(task.done() for task in world.tasks) == 600 - 4 - 200)
        assert len(world.reached) == 4 and world.waiting() == 200
        # However many there are, a signed-in request goes on at once.
        world.gate._signed_in._known.clear()
        member = {"Authorization": "bearer  member"}  # As the routes accept it.
        world.start("POST", 22, headers=member)
        world.start("GET", 8, headers=member)
        await until(lambda: len(world.reached) == 4 + 30)

    bench(test)


def test_a_flood_of_bad_credentials_keeps_nobody_from_signing_in():
    async def test(world):
        world.client.headers.pop("Authorization")
        bad = {"Authorization": "Bearer stranger"}
        world.start("POST", 300, headers=bad)
        await until(lambda: sum(task.done() for task in world.tasks) == 300 - 3 - 100)
        world.start("POST", 2, path="/v1/auth/login")
        world.start("POST", 2, path="/v1/members", headers=bad)  # Such as an enrollment key.
        await until(lambda: len(world.reached) == 3 + 4)
        # Sign-ins have a limit too. An enrollment with a valid session does not share it.
        flood = world.start("POST", 150, path="/v1/auth/login")
        await until(lambda: sum(task.done() for task in flood) == 50)
        assert {t.result().status_code for t in flood if t.done()} == {503}
        world.start("POST", path="/v1/members", headers={"Authorization": "Bearer member"})
        await until(lambda: len(world.reached) == 3 + 4 + 1)

    bench(test, remembered=False)


@pytest.mark.parametrize("path", sorted(request_slots._NO_SLOT))
def test_the_version_and_console_files_need_no_slot(tmp_path, monkeypatch, path):
    # The caller has no credential, so these are the groups it could need.
    for group in (Group.OTHERS, Group.SIGNING_IN):
        monkeypatch.setitem(request_slots.LIMITS, group, request_slots.Limits(0, 0, 0))
    collaboration = Collaboration(tmp_path / "team.sqlite3", {})
    gateway = Gateway(collaboration, Presence(collaboration))
    (route,) = [r for r in gateway.app.routes if isinstance(r, APIRoute) and r.path == path]
    assert asyncio.iscoroutinefunction(route.endpoint)  # It waits for no worker thread.
    with TestClient(gateway.app) as client:
        assert client.get("/v1/members/me").status_code == 503
        assert client.get(path).status_code == 200
        assert client.post(path).status_code == 503  # Only GET is free.
        gateway.stop()
        assert client.get(path).status_code == 503
    assert collaboration.close()


def test_credentials_are_checked_together_and_a_good_one_is_remembered(monkeypatch):
    slots = None

    async def take_any(group, writes, *_):
        slots.lanes[group].active[writes] += 1
        return True

    async def test(world):
        nonlocal slots
        slots = world.slots
        world.release.set()
        # From the real time on, because the loop already has a deadline from it.
        clock = [asyncio.get_running_loop().time()]
        monkeypatch.setattr(asyncio.get_running_loop(), "time", lambda: clock[0])
        world.gate._signed_in._known.clear()
        # Nothing waits yet, so nobody is asked.
        await asyncio.gather(*world.start("GET", 3))
        assert world.checks == []
        monkeypatch.setattr(world.slots.lanes[Group.OTHERS], "limits", request_slots.Limits(0, 0, 200))
        monkeypatch.setattr(world.slots, "take", take_any)
        # The first check takes until everybody else has asked.
        entered, everybody, known = [], threading.Event(), world.gate._signed_in

        def check(credentials):
            entered.append(len(credentials))
            assert everybody.wait(WAIT)
            return world.signed_in(credentials)

        monkeypatch.setattr(known, "_check", check)
        strangers = [
            world.start("GET", headers={"Authorization": f"Bearer s{n}"})[0] for n in range(100)
        ]
        members = world.start("GET", 3)
        # Not `until`: the loop's own clock stands still here, so neither its timeouts nor
        # its sleeps would end.
        latest = time.monotonic() + WAIT
        try:
            while not entered or entered[0] + len(known._asked) < 101:
                assert time.monotonic() < latest, "not everybody asked"
                await asyncio.to_thread(time.sleep, 0.001)
        finally:
            everybody.set()
        await asyncio.gather(*strangers, *members)
        # Whoever asks during a check is in the next one, all together.
        assert len(world.checks) <= 2 and sum(map(len, world.checks)) == 101
        world.checks.clear()
        clock[0] += 29.9
        await world.start("GET")[0]
        assert world.checks == []
        clock[0] += 0.2
        await world.start("GET")[0]
        await world.start("GET", headers={"Authorization": "Bearer s1"})[0]
        assert world.checks == [["member"], ["s1"]]  # A refusal is never remembered.

    bench(test, limit=10 * WAIT)  # The test moves the clock by more than WAIT.


def test_a_check_that_fails_or_hangs_counts_as_not_signed_in(monkeypatch):
    monkeypatch.setattr(request_slots, "QUEUE_SECONDS", 0.1)

    async def test(world):
        world.release.set()
        lanes, take, hang = [], world.slots.take, threading.Event()

        async def observed(group, *rest):
            lanes.append(group)
            return await take(group, *rest)

        def broken(credentials):
            raise CollaborationError("storage_closed")

        monkeypatch.setattr(world.slots, "take", observed)
        gate = world.gate
        gate._signed_in._known.clear()
        monkeypatch.setattr(world.slots, "at_once", lambda group, writes: group is Group.SIGNED_IN)
        gate._signed_in._check = broken
        assert (await world.start("GET")[0]).status_code == 503
        gate._signed_in._check = lambda credentials: hang.wait(WAIT) and set()
        assert (await world.start("GET")[0]).status_code == 503
        hang.set()
        assert lanes == [Group.OTHERS, Group.OTHERS]

    bench(test)


def hold_checks(world):
    """Let every check of a credential hang until the returned event is set."""
    known, hang, entered = world.gate._signed_in, threading.Event(), threading.Event()
    check = known._check

    def hanging(credentials):
        entered.set()
        assert hang.wait(WAIT)
        return check(credentials)

    known._check = hanging
    world.slots.lanes[Group.OTHERS].limits = request_slots.Limits(0, 0, 200)
    return hang, entered


def test_who_no_longer_waits_for_a_check_is_not_asked_about(monkeypatch):
    async def test(world):
        hang, entered = hold_checks(world)
        try:
            first = world.start("GET", headers={"Authorization": "Bearer first"})
            await until(entered.is_set)
            monkeypatch.setattr(request_slots, "QUEUE_SECONDS", 0.05)
            late = [
                world.start("GET", headers={"Authorization": f"Bearer s{n}"})[0] for n in range(50)
            ]
            assert {r.status_code for r in await asyncio.gather(*late)} == {503}
            assert world.gate._signed_in._asked == {}
            # Two share a credential: when one leaves, the other is still answered.
            monkeypatch.setattr(request_slots, "QUEUE_SECONDS", 10 * WAIT)
            leaves, stays = world.start("GET", 2)
            await until(lambda: "member" in world.gate._signed_in._asked)
            await asyncio.sleep(0.05)
            leaves.cancel()
            await asyncio.wait({leaves})
        finally:
            hang.set()
        world.release.set()
        async with asyncio.timeout(WAIT):
            assert (await stays).status_code == 200
        assert world.checks == [["first"], ["member"]]
        first[0].cancel()

    bench(test, remembered=False)


def test_a_stop_does_not_wait_for_a_check_of_credentials():
    async def test(world):
        hang, entered = hold_checks(world)
        try:
            waiting = world.start("GET", 2)
            await until(entered.is_set)
            waiting += world.start("GET", 2)  # For the next check.
            await until(lambda: world.gate._signed_in._asked)
            world.slots.stop()
            async with asyncio.timeout(WAIT / 3):
                answers = await asyncio.gather(*waiting)
            assert {r.status_code for r in answers} == {503}
            assert all("retry-after" in r.headers for r in answers)
            assert world.slots.refused == 4
        finally:
            hang.set()

    bench(test, remembered=False)


@pytest.mark.parametrize("ends", [False, True])
@pytest.mark.parametrize("stopped_first", [False, True])
def test_a_stop_does_not_wait_for_the_rest_of_a_body(monkeypatch, stopped_first, ends):
    monkeypatch.setattr(request_slots, "LAST_BODY_SECONDS", WAIT if ends else 0.05, raising=False)

    async def test(world):
        rest, sent, asked, kept, take_in = asyncio.Queue(), [], [], [], world.gate._body

        async def body(*args):
            kept.append(await take_in(*args))

        monkeypatch.setattr(world.gate, "_body", body)
        rest.put_nowait({"type": "http.request", "body": b"start", "more_body": True})

        async def receive():
            asked.append(1)
            return await rest.get()

        async def send(message):
            sent.append(message)

        scope = {"type": "http", "method": "POST", "path": "/v1/x", "headers": []}
        if stopped_first:
            world.slots.stop()
        request = asyncio.create_task(world.gate(scope, receive, send))
        if not stopped_first:
            await until(lambda: len(asked) == 2)
            world.slots.stop()
        try:
            async with asyncio.timeout(WAIT / 3):
                await until(lambda: len(sent) >= 2)  # The whole answer, though not its end.
                assert sent[0]["status"] == 503
                assert b"retry-after" in dict(sent[0]["headers"])
                assert int(dict(sent[0]["headers"])[b"content-length"]) == len(sent[1]["body"])
                if ends:
                    assert len(sent) == 2 and sent[1]["more_body"]
                    rest.put_nowait({"type": "http.request", "body": b"end", "more_body": False})
                await request
            assert sent[2:] == [{"type": "http.response.body", "body": b""}]
            assert world.slots.refused == 1 and world.reached == []
            assert not ends or [*kept[0]] == []  # The rest was thrown away.
        finally:
            request.cancel()

    bench(test)


def test_a_body_that_no_route_reads_is_not_kept(tmp_path):
    collaboration = Collaboration(tmp_path / "team.sqlite3", {})
    gateway = Gateway(collaboration, Presence(collaboration))
    app, parts = gateway.app, 8

    async def offered(target, method, path):
        """How many parts of a body ``target`` takes."""
        taken = [0]

        async def receive():
            taken[0] += 1
            assert taken[0] <= parts
            body = b"" if taken[0] == 1 else b"x" * 1024  # The empty part is not a body yet.
            return {"type": "http.request", "body": body, "more_body": taken[0] < parts}

        async def send(message):
            pass

        await target({
            "type": "http", "http_version": "1.1", "method": method, "path": path, "app": app,
            "raw_path": path.encode(), "root_path": "", "scheme": "http", "query_string": b"",
            "headers": [], "client": None, "server": None,
        }, receive, send)
        return taken[0]

    kept = []

    async def inner(scope, receive, send):
        size, more = 0, True
        while more:
            message = await receive()
            size, more = size + len(message["body"]), message["more_body"]
        kept.append(size // 1024)

    async def run():
        gate = SlotGate(inner, RequestSlots(), collaboration.signed_in, unavailable, "error_key")
        app.user_middleware = [m for m in app.user_middleware if m.cls is not SlotGate]
        targets = {("POST", "/nowhere"), ("GET", "/nowhere"), ("PATCH", "/v1/rooms")}
        for route in app.routes:
            targets |= {
                (method, re.sub(r"\{[^}]*\}", "1", route.path))
                for method in route.methods
                if method != "GET" or route.path not in request_slots._NO_SLOT
            }
        seen = set()
        for method, path in sorted(targets):
            reads = await offered(app, method, path)
            await offered(gate, method, path)
            expected = parts - 1 if reads == parts and method != "GET" else 1
            assert kept.pop() == expected, (method, path)
            seen.add((method == "GET", reads))
        assert seen == {(True, 0), (True, parts), (False, 0), (False, parts)}

    asyncio.run(run())
    assert collaboration.close()


def test_an_open_stream_holds_no_slot():
    async def test(world):
        opened, close = asyncio.Event(), asyncio.Event()

        async def stream(scope, receive, send):
            await send({"type": "http.response.start", "status": 200, "headers": []})
            opened.set()
            await close.wait()
            await send({"type": "http.response.body", "body": b""})

        gate = SlotGate(stream, slots := RequestSlots(), world.signed_in, unavailable, "error_key")
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(gate), base_url="http://test"
        ) as client:
            reading = asyncio.create_task(client.get("/v1/events"))
            await opened.wait()
            assert slots.lanes[Group.OTHERS].active == {True: 0, False: 0}
            close.set()
            assert (await reading).status_code == 200

    bench(test)


def test_waiting_requests_go_on_in_order_and_reach_the_app_whole():
    async def test(world):
        for number in range(27):
            world.start("POST")
            await until(lambda n=number: len(world.reached) + world.waiting() == n + 1)
        assert world.waiting() == 5
        world.release.set()
        for response in await asyncio.gather(*world.tasks):
            assert response.status_code == 200
        assert world.reached == [("POST", "/v1/x", str(n).encode()) for n in range(27)]

    bench(test)


def test_a_full_queue_refuses_at_once_without_reaching_the_app(monkeypatch):
    limits = request_slots.LIMITS[Group.SIGNED_IN]._replace(queue=3)
    monkeypatch.setitem(request_slots.LIMITS, Group.SIGNED_IN, limits)

    async def test(world):
        world.start("POST", 25)
        await until(lambda: world.waiting() == 3)
        responses = [await world.start("POST")[0] for _ in range(40)]
        assert {r.status_code for r in responses} == {503}
        assert {r.headers["cache-control"] for r in responses} == {"no-store"}
        spread = {int(r.headers["retry-after"]) for r in responses}
        assert spread <= set(range(2, 9)) and len(spread) > 1
        assert len(world.reached) == 22

    bench(test)


def test_a_request_waits_only_for_a_limited_time(monkeypatch):
    monkeypatch.setattr(request_slots, "QUEUE_SECONDS", 0.05)

    async def test(world):
        world.start("POST", 22)
        await until(lambda: len(world.reached) == 22)
        response = await world.start("POST")[0]
        assert response.status_code == 503 and "retry-after" in response.headers
        assert world.waiting() == 0

    bench(test)


class Clock:
    """The time by which queues are judged. It moves only when a test says so."""

    def __init__(self, monkeypatch):
        self.now = 1000.0
        monkeypatch.setattr(request_slots, "monotonic", lambda: self.now)
        monkeypatch.setattr(request_slots, "QUEUE_SECONDS", QUEUE_SECONDS)
        monkeypatch.setattr(request_slots, "LONGEST_SECONDS", LONGEST_SECONDS)
        real = asyncio.wait

        async def wait(futures, *, timeout=None, **options):
            """Look at the clock again after a moment, not after ``timeout`` real seconds."""
            return await real(futures, timeout=timeout and min(timeout, 0.01), **options)

        monkeypatch.setattr(request_slots.asyncio, "wait", wait)


async def ask(app, path="/v1/x", method="POST", token="member", left=None, body=b""):
    """Send a request with no client between. Set ``left`` to close the connection."""
    rest, sent = [{"type": "http.request", "body": body, "more_body": False}], []

    async def receive():
        if rest:
            return rest.pop()
        await (left or asyncio.Event()).wait()
        return {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)
        if message.get("body") == b": ready\n\n":
            left.set()  # The stream is open; that is all the caller wants.

    await app({
        "type": "http", "http_version": "1.1", "method": method, "path": path,
        "raw_path": path.encode(), "root_path": "", "scheme": "http", "query_string": b"",
        "headers": [(b"authorization", f"Bearer {token}".encode()), (b"accept", b"text/event-stream")],
        "client": None, "server": None,
    }, receive, send)
    return sent


async def refusals(tasks, count):
    """The answers, once ``count`` of the tasks have one. The others hold their slots.

    Which ones is open: credentials are checked in threads, so requests can overtake.
    """
    await until(lambda: sum(task.done() for task in tasks) == count)
    return [task.result().status_code for task in tasks if task.done()]


def test_a_burst_of_signed_in_requests_is_served_completely():
    async def test(world):
        world.start("GET", 700)
        world.start("POST", 700)
        await until(lambda: len(world.reached) + world.waiting() == 1400)
        world.release.set()
        answers = await asyncio.gather(*world.tasks)
        assert [r.status_code for r in answers] == [200] * 1400

    bench(test)


def test_a_burst_of_event_streams_is_served_completely(tmp_path, monkeypatch):
    """Everybody reconnects at once after a restart (#918)."""
    count, key, token = 400, token_urlsafe(32), token_urlsafe(32)
    core = Collaboration(tmp_path / "team.sqlite3", {"alice": key})
    core.enroll(
        key, harness_instance_id="harness", session_key="session", name="Worker",
        description="Works.", member_token=token,
    )
    everybody, open_inbox = threading.Event(), core.inbox_changes

    def hold(token):
        assert everybody.wait(WAIT)
        return open_inbox(token)

    monkeypatch.setattr(core, "inbox_changes", hold)
    gateway = Gateway(core, Presence(core))

    async def run():
        lanes = gateway._slots.lanes.values()
        streams = [
            asyncio.create_task(ask(gateway.app, "/v1/events", "GET", token, asyncio.Event()))
            for _ in range(count)
        ]
        try:
            await until(lambda: count == sum(task.done() for task in streams) + sum(
                sum(lane.active.values()) + len(lane.queues[False]) for lane in lanes
            ))
        finally:
            everybody.set()
        return await asyncio.gather(*streams)

    assert [sent[0]["status"] for sent in asyncio.run(run())] == [200] * count
    assert core.close()


@pytest.mark.parametrize(("stuck", "other"), [("POST", "GET"), ("GET", "POST")])
def test_only_a_queue_that_moves_lets_its_requests_wait_longer(monkeypatch, stuck, other):
    async def test(world):
        clock = Clock(monkeypatch)
        monkeypatch.setattr(request_slots, "LONGEST_SECONDS", 1000.0)
        running = world.start(stuck, 22)
        await until(lambda: len(world.reached) == 22)
        waiting = world.start(stuck, 12)
        await until(lambda: world.waiting() == 12)
        for number in range(10):
            clock.now += 3
            await asyncio.sleep(0.05)  # Everybody looks at the clock.
            assert world.waiting() == 12 - number
            running[number].cancel()
            await until(lambda n=number: world.waiting() == 11 - n)
        # From now on only the other kind gets on, and other groups.
        for _ in range(3):
            clock.now += 1.5
            for headers in ({}, {"Authorization": "Bearer stranger"}):
                reached = len(world.reached)
                quick = world.start(other, headers=headers)[0]
                await until(lambda n=reached: len(world.reached) == n + 1)
                quick.cancel()
                await asyncio.wait({quick})
        assert await refusals(waiting, 2) == [503] * 2

    bench(test)


@pytest.mark.parametrize("method", ["GET", "POST"])
def test_a_trickle_does_not_let_a_request_outlast_its_sender(monkeypatch, method):
    async def test(world):
        clock, longest = Clock(monkeypatch), LONGEST_SECONDS
        assert QUEUE_SECONDS == 4 < longest < 10  # When Clients give up.
        running = world.start(method, 22)
        await until(lambda: len(world.reached) == 22)
        waiting = world.start(method, 50)
        await until(lambda: world.waiting() == 50)
        for number, step in enumerate((3.9, 3.9, longest - 7.81, 0.02)):
            clock.now += step
            await asyncio.sleep(0.05)
            if step != 0.02:
                assert world.waiting() == 50 - number
                running[number].cancel()
                await until(lambda n=number: world.waiting() == 49 - n)
        assert await refusals(waiting, 47) == [503] * 47

    bench(test)


@pytest.mark.parametrize("moment", ["waiting", "left first", "slot first"])
def test_a_request_whose_sender_has_left_never_starts(moment):
    async def test(world):
        slots, left = world.slots, asyncio.Event()
        for _ in range(22):
            assert await slots.take(Group.SIGNED_IN, True)
        request = asyncio.create_task(ask(world.gate, left=left))
        await until(lambda: world.waiting() == 1)
        if moment == "slot first":
            slots.release(Group.SIGNED_IN, True)
        left.set()
        if moment == "left first":
            slots.release(Group.SIGNED_IN, True)
        async with asyncio.timeout(WAIT / 3):
            assert await request == []
        assert world.reached == [] and world.waiting() == 0
        kept = slots.lanes[Group.SIGNED_IN].active[True]
        assert kept == (22 if moment == "waiting" else 21)
        for _ in range(kept):
            slots.release(Group.SIGNED_IN, True)

    bench(test)


def test_a_request_that_has_started_runs_to_its_end_although_its_sender_leaves():
    async def test(world):
        left = asyncio.Event()
        request = asyncio.create_task(ask(world.gate, left=left))
        await until(lambda: len(world.reached) == 1)
        left.set()
        await asyncio.sleep(0.05)
        assert not request.done()
        world.release.set()
        assert (await request)[0]["status"] == 200

    bench(test)


def test_the_write_turn_gets_only_what_is_left_of_the_time(monkeypatch):
    async def test(world):
        clock, seen = Clock(monkeypatch), []

        async def app(scope, receive, send):
            seen.append(await asyncio.to_thread(core_module.write_turn_by.get) - clock.now)
            await JSONResponse({})(scope, receive, send)

        for _ in range(22):
            assert await world.slots.take(Group.SIGNED_IN, True)
        monkeypatch.setattr(world.gate, "_app", app)
        waiting = world.start("POST")[0]
        await until(lambda: world.waiting() == 1)
        clock.now += 3
        world.slots.release(Group.SIGNED_IN, True)
        assert (await waiting).status_code == 200
        assert seen == [request_slots.LONGEST_SECONDS - 3]
        assert core_module.write_turn_by.get() is None
        for _ in range(21):
            world.slots.release(Group.SIGNED_IN, True)

    bench(test)


def test_waiting_bodies_have_a_limit_in_bytes(monkeypatch):
    monkeypatch.setattr(request_slots, "WAITING_BYTES", 1000)

    async def test(world):
        world.start("POST", 22)
        await until(lambda: len(world.reached) == 22)

        def post(size):
            return asyncio.create_task(ask(world.gate, left=asyncio.Event(), body=b"x" * size))

        first = post(700)
        await until(lambda: world.waiting() == 1)
        assert (await post(400))[0]["status"] == 503
        world.tasks += [first, post(300)]
        await until(lambda: world.waiting() == 2)
        assert (await post(1))[0]["status"] == 503
        first.cancel()  # It gives its bytes back.
        await asyncio.wait({first})
        world.tasks.append(post(700))
        await until(lambda: world.waiting() == 2)
        world.release.set()
        await asyncio.gather(*world.tasks[-2:])
        assert {lane.bytes for lane in world.slots.lanes.values()} == {0}

    bench(test)


def test_a_long_queue_that_moves_is_no_lack_of_room_and_a_stop_answers_it(monkeypatch):
    async def test(world):
        clock = Clock(monkeypatch)
        running = world.start("POST", 22)
        await until(lambda: len(world.reached) == 22)
        waiting = world.start("POST", 1000)
        await until(lambda: world.waiting() == 1000)
        clock.now += 3
        assert world.slots.signed_in_blocked() == 3
        running[0].cancel()
        await until(lambda: world.waiting() == 999)
        assert world.slots.signed_in_blocked() == 0
        world.slots.stop()  # The clock stands still: only the stop can end the waiting.
        assert await refusals(waiting, 999) == [503] * 999
        assert world.slots.refused == 999

    bench(test)


def test_a_slow_body_holds_no_slot():
    async def test(world):
        sent, go_on = asyncio.Event(), asyncio.Event()

        async def body():
            yield b"hel"
            sent.set()
            await go_on.wait()
            yield b"lo"

        # ASGITransport asks for the next part only when the gate does.
        slow = asyncio.create_task(world.client.post("/v1/x", content=body()))
        world.tasks.append(slow)
        await sent.wait()
        assert world.slots.lanes[Group.SIGNED_IN].active[True] == 0 and world.reached == []
        go_on.set()
        world.release.set()
        assert (await slow).status_code == 200

    bench(test)


def test_a_cancelled_or_failing_request_gives_its_slot_back():
    async def test(world):
        world.start("POST", 24)
        await until(lambda: world.waiting() == 2)
        world.tasks[0].cancel()  # One that runs.
        world.tasks[23].cancel()  # One that waits.
        await until(lambda: len(world.reached) == 23)
        assert world.slots.lanes[Group.SIGNED_IN].active[True] == 22 and world.waiting() == 0

        async def broken(scope, receive, send):
            raise RuntimeError("broken")

        gate = SlotGate(broken, slots := RequestSlots(), world.signed_in, unavailable, "error_key")
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(gate), base_url="http://test"
        ) as client:
            with pytest.raises(RuntimeError, match="broken"):
                await client.post("/v1/x")
        assert slots.lanes[Group.OTHERS].active[True] == 0

    bench(test)


def test_signed_in_requests_are_blocked_only_while_none_finishes(monkeypatch):
    now = [100.0]
    monkeypatch.setattr(request_slots, "monotonic", lambda: now[0])

    async def test():
        slots, member = RequestSlots(), Group.SIGNED_IN
        for group in (Group.OTHERS, Group.SIGNING_IN):  # Strangers raise no alarm.
            while slots.at_once(group, False):
                await slots.take(group, False)
        for _ in range(21):
            await slots.take(member, False)
        now[0] += 50
        assert slots.signed_in_blocked() == 0
        await slots.take(member, False)  # The last slot for reads.
        now[0] += 10
        assert slots.signed_in_blocked() == 10
        await slots.take(member, True)
        slots.release(member, True)  # Writes that finish do not help the reads.
        assert slots.signed_in_blocked() == 10
        waiting = asyncio.create_task(slots.take(member, False))
        await asyncio.sleep(0)
        slots.release(member, False)
        assert await waiting
        now[0] += 1
        assert slots.signed_in_blocked() == 1
        slots.release(member, False)
        assert slots.signed_in_blocked() == 0
        # Together they fill the group: whichever kind finishes makes room.
        for _ in range(9):
            await slots.take(member, True)
        now[0] += 5
        assert slots.signed_in_blocked() == 5
        slots.release(member, True)
        await slots.take(member, False)  # Now the reads are at their own limit,
        now[0] += 3
        slots.release(member, True)
        await slots.take(member, True)  # and only the writes go on.
        assert slots.signed_in_blocked() == 3
        slots.release(member, False)
        await slots.take(member, True)
        assert slots.signed_in_blocked() == 0

    asyncio.run(test())


def test_a_slot_handed_over_while_its_request_is_cancelled_is_not_lost():
    async def test(world):
        slots = world.slots
        for _ in range(22):
            assert await slots.take(Group.SIGNED_IN, True)
        waiting = asyncio.create_task(slots.take(Group.SIGNED_IN, True))
        await until(lambda: world.waiting() == 1)
        slots.release(Group.SIGNED_IN, True)
        waiting.cancel()  # Before the task saw that it has the slot.
        with pytest.raises(asyncio.CancelledError):
            await waiting
        assert slots.lanes[Group.SIGNED_IN].active[True] == 21
        for _ in range(21):
            slots.release(Group.SIGNED_IN, True)

    bench(test)


def test_a_stop_answers_waiting_and_late_requests_and_counts_them():
    async def test(world):
        running = world.start("POST", 22)
        await until(lambda: len(world.reached) == 22)
        waiting = world.start("POST", 3)
        await until(lambda: world.waiting() == 3)
        assert world.slots.summary() is None
        world.slots.stop()
        late = world.start("GET")
        for response in await asyncio.gather(*waiting, *late):
            assert response.status_code == 503 and "retry-after" in response.headers
        # What the HTTP server does when the time for running requests is over.
        running[0].cancel()
        with pytest.raises(BaseException):  # noqa: B017 - the test client may see either
            (await running[0]).raise_for_status()
        await until(lambda: world.slots.cancelled == 1)
        assert world.slots.summary() == (
            "The stop turned away 4 waiting requests and cancelled 1 running request"
        )

    bench(test)


def _write_reach():
    """Which Collaboration methods open a write turn, directly or through another one."""
    tree = ast.parse(Path(core_module.__file__).read_text(encoding="utf-8"))
    core = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "Collaboration"
    )
    methods = {m.name: m for m in core.body if isinstance(m, ast.FunctionDef)}
    writing = {n for n, m in methods.items() if "_transaction(write=True)" in ast.unparse(m)}
    calls = {
        n: set(re.findall(r"self\.(\w+)\(", ast.unparse(m))) for n, m in methods.items()
    }
    while more := {n for n, called in calls.items() if called & writing} - writing:
        writing |= more
    return writing


def test_every_get_route_that_needs_a_write_turn_counts_as_a_write(tmp_path):
    collaboration = Collaboration(tmp_path / "team.sqlite3", {})
    app = Gateway(collaboration, Presence(collaboration)).app
    writing, checked = _write_reach(), 0
    tree = ast.parse(Path(gateway_module.__file__).read_text(encoding="utf-8"))
    handlers = {
        n.name: set(re.findall(r"collaboration\.(\w+)", ast.unparse(n)))
        for n in ast.walk(tree)
        if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef)
    }
    for route in app.routes:
        if isinstance(route, APIRoute) and "GET" in route.methods:
            checked += 1
            called = handlers.get(route.endpoint.__name__, set())
            path = re.sub(r"\{[^}]+\}", "x", route.path)
            assert may_write("GET", path) == bool(called & writing), route.path
    assert checked > 40
    assert may_write("POST", "/v1/anything")
    assert collaboration.close()


def test_reads_are_answered_while_a_write_is_stuck(tmp_path, monkeypatch):
    """The real Gateway and core: writes are refused, nothing they asked for happens later."""
    monkeypatch.setattr(core_module, "_WRITE_WAIT_SECONDS", 0.2)
    collaboration = Collaboration(tmp_path / "team.sqlite3", {})
    collaboration.create_account("alice", "correct horse battery")
    token = collaboration.login("alice", "correct horse battery", "enrollment")["access_token"]
    app = Gateway(collaboration, Presence(collaboration)).app
    entered, release = threading.Event(), threading.Event()

    def stuck():
        with collaboration._transaction(write=True):
            entered.set()
            release.wait(WAIT)

    holder = threading.Thread(target=stuck, daemon=True)
    holder.start()
    assert entered.wait(WAIT)

    async def run() -> SimpleNamespace:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app), base_url="http://test",
            headers={"Authorization": f"Bearer {token}"}, timeout=WAIT,
        ) as client:
            writes = [
                asyncio.create_task(client.post("/v1/members", json={
                    "harness_instance_id": "harness", "session_key": f"session-{number}",
                    "name": f"Worker {number}", "description": "Works.",
                    "member_token": token_urlsafe(32),
                }))
                for number in range(35)
            ]
            reads = [await client.get("/v1/account/members") for _ in range(5)]
            assert not any(write.done() and write.result().status_code == 200 for write in writes)
            return SimpleNamespace(reads=reads, writes=await asyncio.gather(*writes))

    try:
        answers = asyncio.run(run())
        assert {r.status_code for r in answers.reads} == {200}
        assert {r.status_code for r in answers.writes} == {503}
        assert all(r.json()["error"]["code"] == "unavailable" for r in answers.writes)
        assert all(2 <= int(r.headers["retry-after"]) <= 8 for r in answers.writes)
    finally:
        release.set()
        holder.join(WAIT)
    assert collaboration.list_account_members(token)["members"] == []
    assert collaboration.close(timeout=WAIT)



@pytest.mark.parametrize("stuck", [False, True])
def test_the_http_server_stops_with_one_line_and_no_traceback(
    tmp_path, caplog, monkeypatch, stuck
):
    """A real listener: one write holds the turn, others wait, then the Server is told to stop."""
    # Only the stop ends the waiting, however long the requests take to arrive.
    monkeypatch.setattr(core_module, "_WRITE_WAIT_SECONDS", 10 * WAIT)
    key, storage_close = token_urlsafe(32), _StorageClose()
    gateway = _compose(
        tmp_path / "team.sqlite3", {"alice": key}, maintenance_cadence=None,
        storage_close=storage_close,
    )
    core = gateway._collaboration
    entered, release = threading.Event(), threading.Event()
    real = core._now_datetime

    def now():
        # Inside the first write turn, whoever asks for the time.
        if core.write_turn() is not None and not entered.is_set():
            entered.set()
            assert release.wait(WAIT)
        return real()

    core._now_datetime = now
    close = core.close

    def close_after_release(**options):
        release.set()  # The stop itself never waits for the test.
        return close(**options)

    core.close = close_after_release
    # Only a stuck write has to meet this limit; it is the Server's own then.
    config = uvicorn.Config(
        gateway.app, host="127.0.0.1", port=0, timeout_graceful_shutdown=5 if stuck else WAIT,
        access_log=False, log_config=None,
    )
    server = _Server(config, gateway, storage_close=storage_close)

    async def run():
        serving = asyncio.create_task(server.serve())
        await until(lambda: server.started)
        port = server.servers[0].sockets[0].getsockname()[1]
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{port}", timeout=WAIT,
            headers={"Authorization": f"Bearer {key}"},
        ) as client:

            def enroll(number):
                return asyncio.create_task(client.post("/v1/members", json={
                    "harness_instance_id": "harness", "session_key": f"session-{number}",
                    "name": f"Worker {number}", "description": "Works.",
                    "member_token": token_urlsafe(32),
                }))

            first = enroll(0)
            await until(entered.is_set)
            waiting = [enroll(number) for number in range(1, 36)]
            await until(lambda: len(gateway._slots.lanes[Group.SIGNING_IN].queues[True]) == 32)
            server.should_exit = True
            refused = await asyncio.gather(*waiting)
            if not stuck:
                release.set()
            answer = await first
            await serving
        return answer, refused

    answer, refused = asyncio.run(run())
    assert {r.status_code for r in refused} == {503}
    assert all("retry-after" in r.headers for r in refused)
    assert answer.status_code == (503 if stuck else 200)
    assert "retry-after" not in answer.headers  # Its write was still applied.
    lines = [r.getMessage() for r in caplog.records if r.name == "teamup_server.gateway"]
    running = "1 running request" if stuck else "0 running requests"
    assert lines == [f"The stop turned away 35 waiting requests and cancelled {running}"]
    assert not [r for r in caplog.records if r.exc_info]


def test_a_refused_reminder_scan_logs_one_line_without_a_traceback(tmp_path, monkeypatch, caplog):
    scanned = threading.Event()

    def scan(self):
        scanned.set()
        raise CollaborationError("unavailable")

    monkeypatch.setattr(Collaboration, "scan_task_reminders", scan)
    collaboration = Collaboration(tmp_path / "team.sqlite3", {})
    gateway = Gateway(collaboration, Presence(collaboration), task_tracer_period=1000)
    with TestClient(gateway.app):
        assert scanned.wait(WAIT)
    assert [(r.getMessage(), r.exc_info) for r in caplog.records if r.name == "teamup_server.gateway"] == [
        ("The task reminder scan was refused (unavailable)", None)
    ]
    assert collaboration.close()


def test_only_members_and_valid_sessions_are_signed_in(tmp_path):
    key, now = token_urlsafe(32), [None]
    core = Collaboration(tmp_path / "team.sqlite3", {"zed": key})
    for name in ("alice", "bobby"):
        core.create_account(name, "correct horse battery")
    session = {n: core.login(n, "correct horse battery")["access_token"] for n in ("alice", "bobby")}

    def member(owner, number):
        token = token_urlsafe(32)
        core.enroll(
            session[owner], harness_instance_id="harness", session_key=f"session-{number}",
            name=f"Worker {number}", description="Works.", member_token=token,
        )
        return token

    active, retired, disabled = member("alice", 1), member("alice", 2), member("bobby", 3)
    for released in (False, True):
        gone, successor = member("alice", 4 + released), token_urlsafe(32)
        assert core.signed_in([gone]) == {gone}
        if released:
            core.release_member_binding(session["alice"], gone)
        else:
            core.bind_member(
                session["alice"], core.get_member(gone)["member_id"], harness_instance_id="other",
                session_key="successor", member_token=successor, force=True,
            )
        assert core.signed_in([gone, successor]) == (set() if released else {successor})
    core.create_account("carol", "correct horse battery")
    revoked = core.login("carol", "correct horse battery")["access_token"]
    assert core.signed_in([revoked]) == {revoked}
    core.reset_account_password("carol", "another horse battery")
    assert core.signed_in([revoked]) == set()
    asked = [*session.values(), active, retired, disabled, key, token_urlsafe(32), "", "short", "\xe9"]
    assert core.signed_in(asked) == {*session.values(), active, retired, disabled}
    core.retire_self(retired)
    # Disabling an account also retires its members; here each condition counts alone.
    with core._transaction(write=True) as connection:
        connection.execute("UPDATE accounts SET disabled = 1 WHERE username = 'bobby'")
    assert core.signed_in(asked) == {session["alice"], active}
    now[0] = core_module._session_now() + core_module._SESSION_SECONDS + 1
    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(core_module, "_session_now", lambda: now[0])
        assert core.signed_in(asked) == {active}
    assert core.close()
