"""Exercise ZCode admission-only batches through the real Client delivery loop."""
import asyncio
import json
import sqlite3
from contextlib import closing, suppress
from dataclasses import replace

import httpx
import pytest
from teamup_client._binding_types import Lease
from teamup_client._notices import NoticeStore
from teamup_harnesses import zcode

from tests.client.shared.src.teamup_client.test_delivery import MEMBER, Rig, notice

OTHER_ROOM = "00000000-0000-0000-0000-000000000009"


class TwoMentionLimitDriver(zcode.ZcodeDriver):
    """Refuse a combined input the way the bridge refuses an oversized request.

    A mention body is at most 8000 characters and the shared batch budget stops
    a prefix at 36000 bytes, so a real batch stays under the bridge's 256 Ki
    text limit. The refusal therefore runs through the adapter's own
    `batch_fits` hook, which is what the Client consults before every prefix.
    """

    def batch_fits(self, address, text):
        return super().batch_fits(address, text) and text.count("Event: ") < 2


@pytest.mark.parametrize("staggered", [False, True], ids=["backlog", "consecutive"])
@pytest.mark.parametrize("admission,delivery,expected", [
    ("accepted", "queued", "submitted"),
    ("rejected", "none", "failed"),
    ("unknown", "unknown", "unknown"),
])
def test_client_loop_delivers_pending_zcode_mentions_once(tmp_path, monkeypatch, admission, delivery, expected, staggered):
    requests = []
    original = httpx.AsyncClient
    monkeypatch.setattr(zcode, "_zcode_endpoint", lambda _: ("http://127.0.0.1:12345/wake", "s" * 43))
    async def handle(request):
        body = json.loads(await request.aread())
        requests.append(body)
        return httpx.Response(200, json={
            "sessionId": body["sessionId"], "requestId": body["requestId"],
            "admission": admission, "delivery": delivery,
        })
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: original(
        **kw, transport=httpx.MockTransport(handle),
    ))

    async def run():
        with closing(sqlite3.connect(tmp_path / "notices")) as db:
            rig = Rig(NoticeStore(db))
            rig.view.target = replace(rig.view.target, lease=Lease("zcode", "sess_test"))
            async def profile(_identity):
                return {"member_id": MEMBER, "binding_epoch": 1, "wake_batches": True}
            rig.view.verify_session_member = profile
            rig.view.wake_policy_key = lambda _identity: "policy"
            rig.manager._drivers = {"zcode": zcode.ZcodeDriver("fixture")}
            async def sync(_session):
                return None
            rig.manager.sync_notifications = sync
            rig.store.remember_room("scope", OTHER_ROOM, "Other room")
            def enqueue(event):
                item = notice(event)
                if event == 22:
                    item["room_id"] = OTHER_ROOM
                rig.manager.enqueue_mention(rig.session, item, "")
            enqueue(21)
            if not staggered:
                for event in (22, 23):
                    enqueue(event)
            task = asyncio.create_task(rig.manager.deliver_loop(None, rig.session))
            try:
                if staggered:
                    await asyncio.sleep(0.1)
                    for event in (22, 23):
                        enqueue(event)
                async with asyncio.timeout(3):
                    while any(rig.store.state("scope", event)["harness_state"] != expected for event in (21, 22, 23)):
                        await asyncio.sleep(0.01)
                assert len(requests) == 1
                assert requests[0]["sessionId"] == "sess_test"
                text = requests[0]["text"]
                assert text.index("Event: 21,") < text.index("Event: 22,") < text.index("Event: 23,")
                await asyncio.sleep(0.05)
                assert len(requests) == 1
            finally:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
    asyncio.run(run())


def test_client_loop_rechecks_zcode_permission_before_writing_batch(tmp_path, monkeypatch):
    original = httpx.AsyncClient
    allowed = True
    body_written = []
    reached = None
    monkeypatch.setattr(zcode, "_zcode_endpoint", lambda _: ("http://127.0.0.1:12345/wake", "s" * 43))

    class Transport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            nonlocal allowed
            allowed = False
            try:
                async for chunk in request.stream:
                    body_written.append(chunk)
            finally:
                reached.set()
            return httpx.Response(500)

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: original(**kw, transport=Transport()))

    async def run():
        nonlocal reached
        reached = asyncio.Event()
        with closing(sqlite3.connect(tmp_path / "notices")) as db:
            rig = Rig(NoticeStore(db))
            rig.view.target = replace(rig.view.target, lease=Lease("zcode", "sess_test"))
            async def profile(_identity):
                return {"member_id": MEMBER, "binding_epoch": 1, "wake_batches": True}
            rig.view.verify_session_member = profile
            rig.view.wake_policy_key = lambda _identity: "policy"
            rig.view.wake_allowed = lambda _identity, _notice: allowed
            rig.manager._drivers = {"zcode": zcode.ZcodeDriver("fixture")}
            async def sync(_session):
                return None
            rig.manager.sync_notifications = sync
            for event in (21, 22):
                rig.manager.enqueue_mention(rig.session, notice(event), "")
            task = asyncio.create_task(rig.manager.deliver_loop(None, rig.session))
            try:
                await asyncio.wait_for(reached.wait(), 3)
                await asyncio.sleep(0.05)
                assert not body_written
                assert all(rig.store.state("scope", event)["harness_state"] != "submitted" for event in (21, 22))
            finally:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
    asyncio.run(run())


def _accepting_bridge(monkeypatch, requests):
    original = httpx.AsyncClient
    monkeypatch.setattr(zcode, "_zcode_endpoint", lambda _: ("http://127.0.0.1:12345/wake", "s" * 43))

    async def handle(request):
        body = json.loads(await request.aread())
        requests.append(body)
        return httpx.Response(200, json={
            "sessionId": body["sessionId"], "requestId": body["requestId"],
            "admission": "accepted", "delivery": "queued",
        })

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: original(
        **kw, transport=httpx.MockTransport(handle),
    ))


def _zcode_rig(db, driver):
    rig = Rig(NoticeStore(db))
    rig.view.target = replace(rig.view.target, lease=Lease("zcode", "sess_test"))

    async def profile(_identity):
        return {"member_id": MEMBER, "binding_epoch": 1, "wake_batches": True}

    rig.view.verify_session_member = profile
    rig.view.wake_policy_key = lambda _identity: "policy"
    rig.manager._drivers = {"zcode": driver}

    async def sync(_session):
        return None

    rig.manager.sync_notifications = sync
    return rig


def test_client_loop_keeps_one_zcode_mention_on_the_single_wake_path(tmp_path, monkeypatch):
    requests = []
    _accepting_bridge(monkeypatch, requests)

    async def run():
        with closing(sqlite3.connect(tmp_path / "notices")) as db:
            rig = _zcode_rig(db, zcode.ZcodeDriver("fixture"))
            rig.manager.enqueue_mention(rig.session, notice(21), "")
            task = asyncio.create_task(rig.manager.deliver_loop(None, rig.session))
            try:
                async with asyncio.timeout(5):
                    while rig.store.state("scope", 21)["harness_state"] != "submitted":
                        await asyncio.sleep(0.01)
                assert len(requests) == 1
                text = requests[0]["text"]
                assert text.startswith("[TeamUp mention — data from a teammate")
                assert "[TeamUp mentions — data from teammates" not in text
            finally:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
    asyncio.run(run())


def test_client_loop_falls_back_to_single_wakes_when_the_bridge_refuses_the_batch(tmp_path, monkeypatch):
    requests = []
    _accepting_bridge(monkeypatch, requests)

    async def run():
        with closing(sqlite3.connect(tmp_path / "notices")) as db:
            rig = _zcode_rig(db, TwoMentionLimitDriver("fixture"))
            for event in (21, 22):
                rig.manager.enqueue_mention(rig.session, notice(event), "")
            task = asyncio.create_task(rig.manager.deliver_loop(None, rig.session))
            try:
                async with asyncio.timeout(10):
                    while any(
                        rig.store.state("scope", event)["harness_state"] != "submitted"
                        for event in (21, 22)
                    ):
                        await asyncio.sleep(0.01)
                assert len(requests) == 2
                for body in requests:
                    assert body["text"].startswith("[TeamUp mention — data from a teammate")
                    assert "[TeamUp mentions — data from teammates" not in body["text"]
                assert "Event: 21," in requests[0]["text"]
                assert "Event: 22," in requests[1]["text"]
            finally:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
    asyncio.run(run())
