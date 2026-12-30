"""``CodexDriver.inspect_queue(address)`` for the owner release of #951.

Contract (pull request 964, Lab lead's addition of 2026-12-30): an optional, read-only Driver
method that pages the Codex queue to completion and answers ``empty``, ``pending`` or
``unknown``. ``empty`` and ``pending`` need a complete read; a failed, partial or malformed read,
a missing route or a reached limit is ``unknown``. It never adds, removes, resumes, interrupts or
submits anything. The app-server is a fake; nothing here starts Codex.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from uuid import UUID

import pytest
from teamup_harnesses import codex as codex_adapter

THREAD = str(UUID(int=4))


def fake_app_server(monkeypatch, pages):
    """Answer ``thread/queue/list`` from ``pages`` keyed by cursor (``None`` for the first page).

    A page is a dict, or an exception to raise when that page is requested. Every request is
    recorded so a test can prove that nothing but a read happened.
    """
    calls: list[tuple[str, object]] = []

    @asynccontextmanager
    async def rpc(command, *, home=None):
        async def request(method, params):
            calls.append((method, params.get("cursor")))
            page = pages[params.get("cursor")]
            if isinstance(page, Exception):
                raise page
            return page
        yield request

    monkeypatch.setattr(codex_adapter, "_codex_rpc", rpc)
    return calls


def driver() -> codex_adapter.CodexDriver:
    return codex_adapter.CodexDriver(("codex",), queue_tracking=True, homes=())


def inspect(monkeypatch, pages) -> str:
    fake_app_server(monkeypatch, pages)

    async def run():
        return await driver().inspect_queue(THREAD)

    return asyncio.run(run())


ITEM = {"id": "item-1", "clientUserMessageId": "teamup-wake-1", "input": "x"}


def test_inspect_queue_answers_empty_for_an_empty_queue(monkeypatch):
    calls = fake_app_server(monkeypatch, {None: {"data": []}})

    async def run():
        return await driver().inspect_queue(THREAD)

    assert asyncio.run(run()) == "empty"
    assert calls == [("thread/queue/list", None)]


def test_inspect_queue_answers_pending_after_a_complete_read_with_items(monkeypatch):
    calls = fake_app_server(monkeypatch, {
        None: {"data": [ITEM], "nextCursor": "page-2"},
        "page-2": {"data": [{**ITEM, "id": "item-2"}]},
    })

    async def run():
        return await driver().inspect_queue(THREAD)

    assert asyncio.run(run()) == "pending"
    assert [cursor for _, cursor in calls] == [None, "page-2"]  # read to the end


def test_inspect_queue_answers_empty_only_after_the_last_page(monkeypatch):
    """A first page without items but with a cursor is not yet a complete read."""
    assert inspect(monkeypatch, {None: {"data": [], "nextCursor": "page-2"}, "page-2": {"data": []}}) == "empty"


def test_inspect_queue_answers_unknown_when_the_read_fails(monkeypatch):
    for failure in (ConnectionError("app-server gone"), TimeoutError(), RuntimeError("boom")):
        fake_app_server(monkeypatch, {None: failure})
        assert inspect(monkeypatch, {None: failure}) == "unknown"


def test_inspect_queue_answers_unknown_when_a_later_page_fails(monkeypatch):
    """The Lab lead's case: items on page one and a failed page two give unknown, not pending."""
    assert inspect(monkeypatch, {None: {"data": [ITEM], "nextCursor": "page-2"}, "page-2": ConnectionError("reset")}) == "unknown"


@pytest.mark.parametrize("page", [
    {"data": "not-a-list"},
    {"data": [ITEM], "nextCursor": ""},
    {"data": [ITEM], "nextCursor": "same"},
    {"unexpected": "shape"},
])
def test_inspect_queue_answers_unknown_for_a_malformed_page(monkeypatch, page):
    assert inspect(monkeypatch, {None: page, "same": {**page, "nextCursor": "same"}}) == "unknown"


def test_inspect_queue_only_reads_the_queue(monkeypatch):
    """Never add, remove, resume, interrupt or submit: every request is a queue list."""
    calls = fake_app_server(monkeypatch, {None: {"data": [ITEM], "nextCursor": "page-2"}, "page-2": {"data": []}})

    async def run():
        return await driver().inspect_queue(THREAD)

    assert asyncio.run(run()) == "pending"  # one recorder for the whole assertion
    assert {method for method, _ in calls} == {"thread/queue/list"}
    assert [cursor for _, cursor in calls] == [None, "page-2"]
