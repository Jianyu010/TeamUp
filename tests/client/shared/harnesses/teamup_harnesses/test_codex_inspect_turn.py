"""``CodexDriver.inspect_turn(address, marker, submission_id)`` for the owner release of #951.

Contract (Lab lead's decision of 2026-12-30, issue 951 comment 8211325115): an optional,
read-only Driver method that reads the newest turns of the chat and answers ``active``,
``ended``, ``interrupted``, ``not_found`` or ``unknown``. Only ``active``, ``ended``,
``interrupted`` and ``not_found`` allow a release; everything else is ``unknown``. It never
changes, removes, resumes or submits anything. The app-server is a fake; nothing starts Codex.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from uuid import UUID

import pytest
from teamup_harnesses import codex as codex_adapter

THREAD = str(UUID(int=4))
MARKER = "m" * 16
CLIENT_ID = f"teamup-wake-{MARKER}"


def turn(status, *, client_id=CLIENT_ID, items_view="full", items=None):
    return {
        "status": status,
        "itemsView": items_view,
        "items": items if items is not None else [{"type": "userMessage", "clientId": client_id, "content": []}],
    }


OTHER_INPUT = turn("completed", client_id="someone-else")


def fake_app_server(monkeypatch, pages, fail=None):
    """Answer ``thread/turns/list`` from ``pages`` keyed by cursor (``None`` for the first page).

    ``fail`` is an exception to raise instead of answering. Every request is recorded.
    """
    calls: list[tuple[str, object]] = []

    @asynccontextmanager
    async def rpc(command, *, home=None):
        async def request(method, params):
            calls.append((method, params.get("cursor")))
            if fail is not None:
                raise fail
            if method == "thread/read":  # the driver finds the chat's home before listing turns
                return {"thread": {"id": THREAD}}
            assert method == "thread/turns/list"
            page = pages[params.get("cursor")]
            if isinstance(page, Exception):
                raise page
            return page
        yield request

    monkeypatch.setattr(codex_adapter, "_codex_rpc", rpc)
    return calls


def driver(**kwargs) -> codex_adapter.CodexDriver:
    options = {"queue_tracking": True, "homes": kwargs.pop("homes", ())}
    options.update(kwargs)
    return codex_adapter.CodexDriver(("codex",), **options)


async def inspect(driver_instance, **kwargs):
    return await driver_instance.inspect_turn(kwargs.get("address", THREAD), kwargs.get("marker", MARKER), "sub-1")


@pytest.mark.parametrize("status, expected", [("completed", "ended"), ("failed", "ended"), ("interrupted", "interrupted")])
def test_inspect_turn_recognises_the_turn_with_our_input(monkeypatch, tmp_path, status, expected):
    fake_app_server(monkeypatch, {None: {"data": [OTHER_INPUT, turn(status)]}})
    assert asyncio.run(inspect(driver(homes=(tmp_path,)))) == expected


def test_inspect_turn_answers_active_for_any_turn_in_progress(monkeypatch, tmp_path):
    fake_app_server(monkeypatch, {None: {"data": [turn("inProgress", client_id="another-chat"), turn("completed")]}})
    assert asyncio.run(inspect(driver(homes=(tmp_path,)))) == "active"


def test_inspect_turn_answers_not_found_when_the_newest_page_is_complete_and_ours_is_absent(monkeypatch, tmp_path):
    fake_app_server(monkeypatch, {None: {"data": [OTHER_INPUT, turn("completed", client_id="x")]}})
    assert asyncio.run(inspect(driver(homes=(tmp_path,)))) == "not_found"


def test_inspect_turn_answers_not_found_when_the_item_limit_is_reached_deeper_in_a_long_chat(monkeypatch, tmp_path):
    """Reaching the 1,024-item limit further back is not_found, never unknown: a long chat
    must stay releasable. 128 pages of 8 turns without our input, each with a cursor."""
    pages = {None: {"data": [OTHER_INPUT] * 8, "nextCursor": "c1"}}
    for n in range(1, 130):
        pages[f"c{n}"] = {"data": [OTHER_INPUT] * 8, "nextCursor": f"c{n + 1}"}
    calls = fake_app_server(monkeypatch, pages)
    assert asyncio.run(inspect(driver(homes=(tmp_path,)))) == "not_found"
    assert [m for m, _ in calls].count("thread/turns/list") == 128  # the limit, not the history


@pytest.mark.parametrize("page", [
    {"data": "not-a-list"},
    {"data": [turn("some-new-state")]},
    {"data": [turn("completed", items_view="summary")]},
    {"data": [turn("completed", items=["not-a-dict"])]},
    {"data": [turn("completed", client_id=12345)]},
    {"data": [], "nextCursor": "c"},
    {"data": [OTHER_INPUT], "nextCursor": ""},
])
def test_inspect_turn_answers_unknown_for_data_it_cannot_read(monkeypatch, tmp_path, page):
    fake_app_server(monkeypatch, {None: page, "c": {**page, "nextCursor": "c"}})
    assert asyncio.run(inspect(driver(homes=(tmp_path,)))) == "unknown"


def test_inspect_turn_answers_unknown_when_the_read_fails(monkeypatch, tmp_path):
    for failure in (ConnectionError("reset"), TimeoutError(), RuntimeError("boom")):
        fake_app_server(monkeypatch, {None: {"data": []}}, fail=failure)
        assert asyncio.run(inspect(driver(homes=(tmp_path,)))) == "unknown"


def test_inspect_turn_answers_unknown_for_a_driver_without_queue_tracking_or_a_route(monkeypatch, tmp_path):
    fake_app_server(monkeypatch, {None: {"data": [turn("completed")]}})
    assert asyncio.run(inspect(driver(queue_tracking=False, homes=(tmp_path,)))) == "unknown"
    assert asyncio.run(inspect(driver(homes=()), address="not-a-uuid")) == "unknown"
    assert asyncio.run(inspect(driver(homes=(tmp_path,)), marker="")) == "unknown"


def test_inspect_turn_only_reads_turns(monkeypatch, tmp_path):
    calls = fake_app_server(monkeypatch, {None: {"data": [OTHER_INPUT], "nextCursor": "c"}, "c": {"data": [turn("interrupted")]}})
    assert asyncio.run(inspect(driver(homes=(tmp_path,)))) == "interrupted"
    assert {method for method, _ in calls} == {"thread/read", "thread/turns/list"}  # reads only


@pytest.mark.parametrize("view", [None, "summary"], ids=["omitted", "empty-summary"])
def test_release_requires_explicit_full_turn_items(monkeypatch, tmp_path, view):
    result = turn("completed", items=[])
    if view is None:
        del result["itemsView"]
    else:
        result["itemsView"] = view
    fake_app_server(monkeypatch, {None: {"data": [result]}})
    assert asyncio.run(inspect(driver(homes=(tmp_path,)))) == "unknown"
