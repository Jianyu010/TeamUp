"""Waiting requests are bounded, and a stop answers them (docs/modules/server-health.md)."""

import ast
import asyncio
import re
import threading
from pathlib import Path
from secrets import token_urlsafe
from types import SimpleNamespace

import httpx
import pytest
import teamup_core.collaboration as core_module
import teamup_server.gateway as gateway_module
from fastapi.routing import APIRoute
from starlette.responses import JSONResponse
from teamup_server import request_slots
from teamup_server.collaboration import Collaboration
from teamup_server.gateway import Gateway
from teamup_server.presence import Presence
from teamup_server.request_slots import RequestSlots, SlotGate, may_write

WAIT = 30


def unavailable():
    return JSONResponse({"error": {"code": "unavailable"}}, 503)


async def until(condition):
    async with asyncio.timeout(WAIT):
        while not condition():
            await asyncio.sleep(0)


class Bench:
    """A gate in front of an application whose requests end when a test says so."""

    def __init__(self):
        self.slots = RequestSlots()
        self.reached = []
        self.release = asyncio.Event()
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(
                SlotGate(self.app, self.slots, unavailable, "error_key")
            ),
            base_url="http://test",
        )
        self.tasks = []

    async def app(self, scope, receive, send):
        body = (await receive())["body"]
        self.reached.append((scope["method"], scope["path"], body))
        await self.release.wait()
        await JSONResponse({})(scope, receive, send)

    def start(self, method, count=1):
        tasks = [
            asyncio.create_task(self.client.request(method, "/v1/x", content=b"hello"))
            for _ in range(count)
        ]
        self.tasks += tasks
        return tasks

    def waiting(self):
        return sum(len(queue) for queue in self.slots._queues.values())

    async def finish(self):
        self.release.set()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        assert set(self.slots._active.values()) == {0}
        assert self.waiting() == 0


def bench(test):
    async def run():
        world = Bench()
        async with asyncio.timeout(WAIT), world.client:
            await test(world)
            await world.finish()

    asyncio.run(run())


@pytest.mark.parametrize(("stuck", "other"), [("POST", "GET"), ("GET", "POST")])
def test_one_kind_of_request_never_takes_the_last_slots_of_the_other(stuck, other):
    async def test(world):
        world.start(stuck, 50)
        await until(lambda: len(world.reached) + world.waiting() == 50)
        assert len(world.reached) == 30
        world.start(other, 15)
        await until(lambda: len(world.reached) + world.waiting() == 65)
        assert [method for method, _, _ in world.reached].count(other) == 10
        assert len(world.reached) == 40

    bench(test)


def test_waiting_requests_go_on_in_order_and_reach_the_app_whole(monkeypatch):
    async def test(world):
        first = world.start("POST", 30)
        await until(lambda: len(world.reached) == 30)
        world.start("POST", 5)
        await until(lambda: world.waiting() == 5)
        world.release.set()
        for response in await asyncio.gather(*first, *world.tasks):
            assert response.status_code == 200
        assert world.reached == [("POST", "/v1/x", b"hello")] * 35

    bench(test)


def test_a_full_queue_refuses_at_once_without_reaching_the_app(monkeypatch):
    monkeypatch.setattr(request_slots, "QUEUE_LENGTH", 3)

    async def test(world):
        world.start("POST", 33)
        await until(lambda: world.waiting() == 3)
        responses = [await world.start("POST")[0] for _ in range(40)]
        assert {r.status_code for r in responses} == {503}
        assert {r.headers["cache-control"] for r in responses} == {"no-store"}
        spread = {int(r.headers["retry-after"]) for r in responses}
        assert spread <= set(range(2, 9)) and len(spread) > 1
        assert len(world.reached) == 30

    bench(test)


def test_a_request_waits_only_for_a_limited_time(monkeypatch):
    monkeypatch.setattr(request_slots, "QUEUE_SECONDS", 0.05)

    async def test(world):
        world.start("POST", 30)
        await until(lambda: len(world.reached) == 30)
        response = await world.start("POST")[0]
        assert response.status_code == 503 and "retry-after" in response.headers
        assert world.waiting() == 0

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
        assert world.slots._active[True] == 0 and world.reached == []
        go_on.set()
        world.release.set()
        assert (await slow).status_code == 200

    bench(test)


def test_a_cancelled_or_failing_request_gives_its_slot_back():
    async def test(world):
        world.start("POST", 32)
        await until(lambda: world.waiting() == 2)
        world.tasks[0].cancel()  # One that runs.
        world.tasks[31].cancel()  # One that waits.
        await until(lambda: len(world.reached) == 31)
        assert world.slots._active[True] == 30 and world.waiting() == 0

        async def broken(scope, receive, send):
            raise RuntimeError("broken")

        gate = SlotGate(broken, slots := RequestSlots(), unavailable, "error_key")
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(gate), base_url="http://test"
        ) as client:
            with pytest.raises(RuntimeError, match="broken"):
                await client.post("/v1/x")
        assert slots._active[True] == 0

    bench(test)


def test_a_slot_handed_over_while_its_request_is_cancelled_is_not_lost():
    async def test(world):
        slots = world.slots
        for _ in range(30):
            assert await slots.take(True)
        waiting = asyncio.create_task(slots.take(True))
        await until(lambda: world.waiting() == 1)
        slots.release(True)
        waiting.cancel()  # Before the task saw that it has the slot.
        with pytest.raises(asyncio.CancelledError):
            await waiting
        assert slots._active[True] == 29
        for _ in range(29):
            slots.release(True)

    bench(test)


def test_a_stop_answers_waiting_and_late_requests_and_counts_them():
    async def test(world):
        running = world.start("POST", 30)
        await until(lambda: len(world.reached) == 30)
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


