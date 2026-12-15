"""Tests for local-first room tasks, window_floor contiguity, capability gating, and /api/tasks."""

import asyncio
from dataclasses import dataclass

import pytest
from teamup_client._console import Handler
from teamup_client._console_data import ConsoleReader, ConsoleSession
from teamup_client._room_store import open_room_store
from teamup_client._room_sync import RoomSync
from teamup_client.ipc import ClientError

ROOM = "00000000-0000-4000-8000-000000000001"
MEMBER_A = "00000000-0000-4000-8000-0000000000a1"
MEMBER_B = "00000000-0000-4000-8000-0000000000b2"
MEMBER_OUT = "00000000-0000-4000-8000-0000000000c3"


@dataclass(frozen=True)
class FakeBinding:
    session_id: str
    member_id: str
    token: str
    server_profile: str = "profile-1"
    account_id: str = "acct-1"
    revision: int = 1


def _task(number: int, *, status: str = "finished", addressed: list[str] | None = None) -> dict:
    return {
        "task_id": f"00000000-0000-4000-8000-{number:012x}",
        "task_number": number,
        "room_id": ROOM,
        "creator_member_id": MEMBER_A,
        "title": f"Task #{number}",
        "description": None,
        "addressed_member_ids": addressed or [],
        "participant_member_ids": [],
        "status": status,
        "version": 1,
        "created_at": "2026-12-13T00:00:00Z",
        "updated_at": "2026-12-13T00:00:00Z",
        "started_at": None,
        "last_progress_at": None,
        "finished_at": "2026-12-13T01:00:00Z" if status == "finished" else None,
        "stalled_since": None,
    }


def _baseline_response(
    *,
    generation: str,
    member_id: str,
    membership_id: str,
    tasks: list[dict],
    has_more_open: bool,
    has_more_finished: bool,
    window_floor_open: int | None,
    window_floor_finished: int | None,
    task_counts: dict[str, int],
    cursor: str = "c-1",
) -> dict:
    return {
        "server_generation": generation,
        "member_id": member_id,
        "room_id": ROOM,
        "membership_id": membership_id,
        "board_version": 1,
        "next_cursor": cursor,
        "has_more": False,
        "changes": [
            {"collection": "room", "entity_id": ROOM, "record": {"room_id": ROOM, "name": "Dev"}},
            {"collection": "board", "entity_id": ROOM, "record": {"room_id": ROOM, "version": 1}},
            *(
                {"collection": "tasks", "entity_id": t["task_id"], "record": t}
                for t in tasks
            ),
        ],
        "coverage": {
            "room": {"has_more": False},
            "board": {"has_more": False},
            "roster": {"has_more": False},
            "messages": {"has_older": False},
            "tasks": {
                "has_more": has_more_open or has_more_finished,
                "has_more_open": has_more_open,
                "has_more_finished": has_more_finished,
                "window_floor_open": window_floor_open,
                "window_floor_finished": window_floor_finished,
            },
        },
        "task_counts": task_counts,
    }


def test_room_sync_window_floor_contiguity_with_outlier_late_finished_task(tmp_path):
    async def scenario():
        binding = FakeBinding("sess-a", MEMBER_A, "tok-a")
        session = ConsoleSession("sess-a", "codex", "Alpha", "tok-a")
        # Baseline: 100 finished tasks (#101..#200) + 1 open task (#5)
        finished_100 = [_task(n, status="finished") for n in range(101, 201)]
        open_5 = _task(5, status="open")
        sync_calls = 0
        task_http_calls: list[dict] = []

        async def sync_read(path, query):
            nonlocal sync_calls
            if path == "/sync/capabilities":
                return {"version": 1, "server_generation": "gen-1", "task_paging": True}
            sync_calls += 1
            if sync_calls == 1:
                return _baseline_response(
                    generation="gen-1",
                    member_id=MEMBER_A,
                    membership_id="mem-1",
                    tasks=[open_5, *finished_100],
                    has_more_open=False,
                    has_more_finished=True,
                    window_floor_open=5,
                    window_floor_finished=101,
                    task_counts={
                        "open": 1,
                        "finished": 150,
                        "open_unaddressed": 1,
                        "finished_unaddressed": 150,
                    },
                    cursor="c-1",
                )
            # Delta: old open task #5 finishes (below window_floor_finished=101!)
            finished_5 = {**_task(5, status="finished"), "version": 2}
            return {
                "server_generation": "gen-1",
                "member_id": MEMBER_A,
                "room_id": ROOM,
                "membership_id": "mem-1",
                "board_version": 1,
                "next_cursor": "c-2",
                "has_more": False,
                "changes": [
                    {"collection": "tasks", "entity_id": finished_5["task_id"], "record": finished_5}
                ],
                "task_counts": {
                    "open": 0,
                    "finished": 151,
                    "open_unaddressed": 0,
                    "finished_unaddressed": 151,
                },
            }

        async def console_request(method, path, token, *, query=None, body=None):
            if path == f"/rooms/{ROOM}/tasks":
                task_http_calls.append(dict(query or {}))
                before = int(query["before"])
                limit = int(query["limit"])
                older = [_task(n, status="finished") for n in range(before - 1, max(0, before - 1 - limit), -1)]
                return {
                    "tasks": older,
                    "next_after": None,
                    "next_before": older[-1]["task_number"] if older and older[-1]["task_number"] > 1 else None,
                    "total_count": None,
                    "unaddressed_count": None,
                }
            raise AssertionError(f"Unexpected request {method} {path}")

        with open_room_store(tmp_path / "client.sock") as store:
            async def confirmed(sid):
                return binding if sid == "sess-a" else None

            sync = RoomSync(store, confirmed, lambda b: True)
            selected = {
                "room_id": ROOM,
                "membership_id": "mem-1",
                "current_board_version": 1,
                "acked_board_version": 1,
            }
            async with sync.open("sess-a", "tok-a", ROOM) as access:
                await sync.refresh(access, selected, sync_read)
            # Second refresh applies the delta with late-finished task #5
            async with sync.open("sess-a", "tok-a", ROOM) as access:
                await sync.refresh(access, selected, sync_read)

            proj = sync.read_tasks("sess-a", ROOM, status="finished")
            assert proj is not None
            # window_floor_finished MUST remain anchored at 101, NOT drop to 5!
            assert proj.window_floor_finished == 101
            assert proj.has_more_finished is True
            assert proj.task_counts == {
                "open": 0,
                "finished": 151,
                "open_unaddressed": 0,
                "finished_unaddressed": 151,
            }
            assert all(t["task_number"] >= 101 for t in proj.tasks)
            assert len(proj.tasks) == 100

            reader = ConsoleReader(lambda: (session,), console_request, room_sync=sync)
            # What the last Workspace read recorded for this reader's confirmed membership.
            reader._room_memberships = {ROOM: {"sess-a": (1, 1, "mem-1", MEMBER_A)}}

            # Page 1 (200..151) served local-first with zero Server HTTP calls
            p1 = await reader.tasks(ROOM, "finished", order="desc", limit=50)
            assert p1["freshness"] == "cached"
            assert p1["total_count"] == 151
            assert p1["total_count_exact"] is True
            assert [t["task_number"] for t in p1["tasks"]][:3] == ["200", "199", "198"]
            assert p1["next_before"] == "151"
            assert p1["next_after"] is None
            assert task_http_calls == []

            # Page 2 (150..101) ALSO served local-first with zero Server HTTP calls
            p2 = await reader.tasks(ROOM, "finished", order="desc", before=151, limit=50)
            assert p2["freshness"] == "cached"
            assert p2["tasks"][0]["task_number"] == "150"
            assert p2["tasks"][-1]["task_number"] == "101"
            assert p2["next_before"] == "101"
            assert task_http_calls == []

            # Page 3 (before=101 <= window_floor_finished=101) falls back to Server!
            p3 = await reader.tasks(ROOM, "finished", order="desc", before=101, limit=50)
            assert p3["freshness"] == "live"
            assert p3["tasks"][0]["task_number"] == "100"
            assert p3["total_count"] == 50
            assert p3["total_count_exact"] is False
            assert len(task_http_calls) == 1
            assert task_http_calls[0]["before"] == 101
            assert task_http_calls[0]["include_counts"] == "false"

    asyncio.run(scenario())


def test_task_paging_capability_cache_generation_invalidation_and_422_downgrade(tmp_path):
    async def scenario():
        binding = FakeBinding("sess-a", MEMBER_A, "tok-a")
        session = ConsoleSession("sess-a", "codex", "Alpha", "tok-a")
        current_gen = "gen-1"
        current_cap = True
        calls: list[dict] = []

        async def sync_read(path, query):
            assert path == "/sync/capabilities"
            return {
                "version": 1,
                "server_generation": current_gen,
                "task_paging": current_cap,
            }

        async def console_request(method, path, token, *, query=None, body=None):
            calls.append(dict(query or {}))
            if query and query.get("order") == "desc":
                raise ClientError("invalid_request", "Unsupported order")
            return {"tasks": [_task(1, status="finished")], "next_after": None}

        with open_room_store(tmp_path / "client.sock") as store:
            async def confirmed(sid):
                return binding if sid == "sess-a" else None

            sync = RoomSync(store, confirmed, lambda b: True)
            async with sync.open("sess-a", "tok-a", ROOM) as access:
                await sync.observe_generation(access, sync_read)
            assert sync.task_paging_supported("profile-1") is True

            reader = ConsoleReader(lambda: (session,), console_request, room_sync=sync)

            # First call tries order=desc -> 422 invalid_request -> downgrades & retries asc
            res1 = await reader.tasks(ROOM, "finished", order="desc", limit=50)
            assert res1["state"] == "ready"
            assert len(calls) == 2
            assert calls[0]["order"] == "desc"
            assert "order" not in calls[1]
            assert sync.task_paging_supported("profile-1") is False

            # Second call skips order=desc immediately because downgrade is cached for gen-1
            res2 = await reader.tasks(ROOM, "finished", order="desc", limit=50)
            assert res2["state"] == "ready"
            assert len(calls) == 3
            assert "order" not in calls[2]

            # Generation change invalidates the cached downgrade!
            current_gen = "gen-2"
            async with sync.open("sess-a", "tok-a", ROOM) as access:
                await sync.observe_generation(access, sync_read)
            assert sync.task_paging_supported("profile-1") is True

    asyncio.run(scenario())


def test_bad_before_cursor_422_does_not_downgrade_task_paging(tmp_path):
    async def scenario():
        binding = FakeBinding("sess-a", MEMBER_A, "tok-a")
        session = ConsoleSession("sess-a", "codex", "Alpha", "tok-a")
        calls: list[dict] = []

        async def sync_read(path, query):
            assert path == "/sync/capabilities"
            return {
                "version": 1,
                "server_generation": "gen-1",
                "task_paging": True,
            }

        async def console_request(method, path, token, *, query=None, body=None):
            calls.append(dict(query or {}))
            if query and query.get("before") == 999:
                raise ClientError("invalid_request", "Bad before cursor")
            return {
                "tasks": [_task(2, status="finished")],
                "next_after": None,
                "next_before": None,
                "total_count": 1,
                "unaddressed_count": 1,
            }

        with open_room_store(tmp_path / "client.sock") as store:
            async def confirmed(sid):
                return binding if sid == "sess-a" else None

            sync = RoomSync(store, confirmed, lambda b: True)
            async with sync.open("sess-a", "tok-a", ROOM) as access:
                await sync.observe_generation(access, sync_read)
            assert sync.task_paging_supported("profile-1") is True

            reader = ConsoleReader(lambda: (session,), console_request, room_sync=sync)

            # A 422 on a continuation page with `before` must NOT downgrade task_paging
            bad = await reader.tasks(ROOM, "finished", order="desc", before=999, limit=50)
            assert bad["state"] != "ready"
            assert len(calls) == 1
            assert calls[0]["order"] == "desc" and calls[0]["before"] == 999
            assert sync.task_paging_supported("profile-1") is True

            # Subsequent first-page call still uses order=desc
            ok = await reader.tasks(ROOM, "finished", order="desc", limit=50)
            assert ok["state"] == "ready"
            assert len(calls) == 2
            assert calls[1]["order"] == "desc"

    asyncio.run(scenario())


def test_console_reader_downgrade_resets_on_generation_change_without_room_sync():
    async def scenario():
        session = ConsoleSession("sess-a", "codex", "Alpha", "tok-a")
        current_gen = "gen-1"
        reject_desc = True
        calls: list[dict] = []

        async def console_request(method, path, token, *, query=None, body=None):
            if path == "/sync/capabilities":
                return {
                    "version": 1,
                    "server_generation": current_gen,
                    "task_paging": not reject_desc,
                }
            calls.append(dict(query or {}))
            if reject_desc and query and query.get("order") == "desc":
                raise ClientError("invalid_request", "Unsupported order")
            return {
                "tasks": [_task(1, status="finished")],
                "next_after": None,
                "next_before": None,
                "total_count": 1,
                "unaddressed_count": 1,
            }

        reader = ConsoleReader(lambda: (session,), console_request)
        assert await reader.room_preview_generation("sess-a", ROOM) == "gen-1"

        # First-page desc 422 downgrades for gen-1 and retries asc
        res1 = await reader.tasks(ROOM, "finished", order="desc", limit=50)
        assert res1["state"] == "ready"
        assert calls[0]["order"] == "desc"
        assert "order" not in calls[1]

        # Still downgraded within gen-1
        res2 = await reader.tasks(ROOM, "finished", order="desc", limit=50)
        assert res2["state"] == "ready"
        assert "order" not in calls[2]

        # Server upgrades to gen-2: downgrade clears automatically
        current_gen = "gen-2"
        reject_desc = False
        assert await reader.room_preview_generation("sess-a", ROOM) == "gen-2"

        res3 = await reader.tasks(ROOM, "finished", order="desc", limit=50)
        assert res3["state"] == "ready"
        assert calls[3]["order"] == "desc"

    asyncio.run(scenario())


def test_member_scoped_fanout_and_multi_session_union_counts():
    async def scenario():
        s_a = ConsoleSession("sess-a", "codex", "Alpha", "tok-a")
        s_b = ConsoleSession("sess-b", "codex", "Beta", "tok-b")
        s_unacked = ConsoleSession("sess-u", "codex", "Unacked", "tok-u")
        s_out = ConsoleSession("sess-out", "codex", "Outsider", "tok-out")
        queried_tokens: list[str] = []

        async def request(method, path, token, *, query=None, body=None):
            if path == "/members/me":
                return {
                    "tok-a": {"member_id": MEMBER_A, "role_description": "Alpha"},
                    "tok-b": {"member_id": MEMBER_B, "role_description": "Beta"},
                    "tok-u": {
                        "member_id": "00000000-0000-4000-8000-0000000000d4",
                        "role_description": "Unacked",
                    },
                    "tok-out": {"member_id": MEMBER_OUT, "role_description": "Outsider"},
                }[token]
            if path == "/rooms":
                if token == "tok-out":
                    return {"rooms": []}
                acked = 0 if token == "tok-u" else 1
                return {
                    "rooms": [
                        {
                            "room_id": ROOM,
                            "name": "Dev",
                            "latest_message_id": None,
                            "current_board_version": 1,
                            "acked_board_version": acked,
                            "membership_id": f"mem-{token}",
                        }
                    ]
                }
            if path == "/room-directory":
                return {"rooms": [], "next_after": None}
            if path == f"/rooms/{ROOM}/tasks":
                if query and query.get("status") == "open":
                    return {"tasks": [], "next_after": None, "next_before": None, "total_count": 0, "unaddressed_count": 0}
                queried_tokens.append(token)
                if token == "tok-a":
                    return {
                        "tasks": [_task(10, status="finished"), _task(9, status="finished", addressed=[MEMBER_A])],
                        "next_after": None,
                        "next_before": 9,
                        "total_count": 12,
                        "unaddressed_count": 10,
                    }
                if token == "tok-b":
                    return {
                        "tasks": [_task(10, status="finished"), _task(8, status="finished", addressed=[MEMBER_B])],
                        "next_after": None,
                        "next_before": 8,
                        "total_count": 11,
                        "unaddressed_count": 10,
                    }
                raise AssertionError(f"Unexpected fan-out to {token}")
            raise AssertionError(f"Unexpected {method} {path}")

        reader = ConsoleReader(lambda: (s_a, s_b, s_unacked, s_out), request)
        await reader.workspace()
        queried_tokens.clear()

        result = await reader.tasks(ROOM, "finished", order="desc", limit=2)
        # Only joined, board-acknowledged sessions (tok-a, tok-b) were queried!
        assert set(queried_tokens) == {"tok-a", "tok-b"}
        assert result["state"] == "ready"
        assert result["freshness"] == "live"
        # Lower bound: max(max(12, 11), len(loaded_union=3)) = 12, exact=False because private tasks unloaded
        assert result["total_count"] == 12
        assert result["total_count_exact"] is False
        assert [t["task_number"] for t in result["tasks"]] == ["10", "9"]
        assert result["next_before"] == "9"

    asyncio.run(scenario())


def test_board_ack_required_session_excluded_from_union_exact_and_freshness():
    async def scenario():
        s_a = ConsoleSession("sess-a", "codex", "Alpha", "tok-a")
        s_b = ConsoleSession("sess-b", "codex", "Beta", "tok-b")

        async def request(method, path, token, *, query=None, body=None):
            if token == "tok-b":
                raise ClientError("board_ack_required", "Ack board")
            return {
                "tasks": [_task(10, status="finished")],
                "next_after": None,
                "next_before": 10,
                "total_count": 42,
                "unaddressed_count": 40,
            }

        reader = ConsoleReader(lambda: (s_a, s_b), request)
        result = await reader.tasks(ROOM, "finished", order="desc", limit=1)
        assert result["state"] == "ready"
        assert result["total_count"] == 42
        assert result["total_count_exact"] is True
        assert result["freshness"] == "live"

    asyncio.run(scenario())


def test_console_api_tasks_accepts_five_query_params_and_validates_exclusivity():
    params = Handler._params(
        f"room={ROOM}&status=finished&order=desc&before=50&limit=25"
    )
    assert params == {
        "room": ROOM,
        "status": "finished",
        "order": "desc",
        "before": "50",
        "limit": "25",
    }

    class DummyReader:
        def __init__(self):
            self.calls = []

        def tasks(self, room, status, after, *, order="asc", before=None, limit=None):
            self.calls.append((room, status, after, order, before, limit))
            return "ok"

    handler = object.__new__(Handler)
    handler._reader = DummyReader()
    handler._loopback_host = None
    assert (
        handler._operation(
            "/api/tasks",
            f"room={ROOM}&status=finished&order=desc&before=50&limit=25",
        )
        == "ok"
    )
    assert handler._reader.calls == [(ROOM, "finished", 0, "desc", 50, 25)]

    for bad_query in (
        f"room={ROOM}&status=finished&order=asc&before=10",
        f"room={ROOM}&status=finished&order=desc&after=10",
        f"room={ROOM}&status=finished&after=1&before=10",
        f"room={ROOM}&status=finished&limit=0",
        f"room={ROOM}&status=finished&limit=101",
    ):
        try:
            handler._operation("/api/tasks", bad_query)
        except ValueError:
            pass
        else:
            raise AssertionError(f"Expected ValueError for {bad_query}")


def test_transient_reader_failure_makes_the_union_count_inexact():
    async def scenario():
        s_a = ConsoleSession("sess-a", "codex", "Alpha", "tok-a")
        s_b = ConsoleSession("sess-b", "codex", "Beta", "tok-b")

        async def request(method, path, token, *, query=None, body=None):
            if token == "tok-b":
                raise ClientError("unavailable", "Server unavailable")
            return {
                "tasks": [_task(10, status="finished")],
                "next_after": None,
                "next_before": None,
                "total_count": 1,
                "unaddressed_count": 1,
            }

        reader = ConsoleReader(lambda: (s_a, s_b), request)
        result = await reader.tasks(ROOM, "finished", order="desc", limit=5)
        assert result["state"] == "ready"
        assert result["total_count_exact"] is False

    asyncio.run(scenario())


def test_local_projection_is_not_served_without_confirmed_membership():
    async def scenario():
        s_a = ConsoleSession("sess-a", "codex", "Alpha", "tok-a")
        calls = []

        class Sync:
            def read_tasks(self, *args, **kwargs):
                calls.append((args, kwargs))
                raise AssertionError("local projection read without membership metadata")

            def task_paging_for_session(self, session):
                return True

        async def request(method, path, token, *, query=None, body=None):
            return {
                "tasks": [_task(10, status="finished")],
                "next_after": None,
                "next_before": None,
                "total_count": 1,
                "unaddressed_count": 1,
            }

        reader = ConsoleReader(lambda: (s_a,), request, room_sync=Sync())
        result = await reader.tasks(ROOM, "finished", order="desc", limit=5)
        assert result["state"] == "ready" and result["freshness"] == "live"
        assert calls == []

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("code", "exact"),
    [("rate_limited", False), ("invalid_response", False), ("not_found", True), ("forbidden", True)],
)
def test_union_exactness_depends_on_whether_a_failure_is_a_by_design_exclusion(code, exact):
    async def scenario():
        s_a = ConsoleSession("sess-a", "codex", "Alpha", "tok-a")
        s_b = ConsoleSession("sess-b", "codex", "Beta", "tok-b")

        async def request(method, path, token, *, query=None, body=None):
            if token == "tok-b":
                raise ClientError(code, "Reader failed")
            return {
                "tasks": [_task(10, status="finished")],
                "next_after": None,
                "next_before": None,
                "total_count": 1,
                "unaddressed_count": 1,
            }

        reader = ConsoleReader(lambda: (s_a, s_b), request)
        result = await reader.tasks(ROOM, "finished", order="desc", limit=5)
        assert result["state"] == "ready"
        assert result["total_count_exact"] is exact

    asyncio.run(scenario())


def test_room_sync_restores_task_counts_on_empty_head_delta_page(tmp_path):
    async def scenario():
        binding = FakeBinding("sess-a", MEMBER_A, "tok-a")
        open_1 = _task(1, status="open")
        responses = [
            _baseline_response(
                generation="gen-1",
                member_id=MEMBER_A,
                membership_id="mem-1",
                tasks=[],
                has_more_open=False,
                has_more_finished=False,
                window_floor_open=None,
                window_floor_finished=None,
                task_counts={
                    "open": 0,
                    "finished": 0,
                    "open_unaddressed": 0,
                    "finished_unaddressed": 0,
                },
                cursor="c-0",
            ),
            # Page 1 touches tasks and omits task_counts while has_more=True.
            {
                "server_generation": "gen-1",
                "member_id": MEMBER_A,
                "room_id": ROOM,
                "membership_id": "mem-1",
                "board_version": 1,
                "next_cursor": "c-1",
                "has_more": True,
                "changes": [
                    {"collection": "tasks", "entity_id": open_1["task_id"], "record": open_1}
                ],
            },
            # Page 2 reaches head with empty changes (invisible groups only) and carries task_counts.
            {
                "server_generation": "gen-1",
                "member_id": MEMBER_A,
                "room_id": ROOM,
                "membership_id": "mem-1",
                "board_version": 1,
                "next_cursor": "c-2",
                "has_more": False,
                "changes": [],
                "task_counts": {
                    "open": 1,
                    "finished": 0,
                    "open_unaddressed": 1,
                    "finished_unaddressed": 0,
                },
            },
        ]

        async def sync_read(path, query):
            if path == "/sync/capabilities":
                return {"version": 1, "server_generation": "gen-1", "task_paging": True}
            return responses.pop(0)

        with open_room_store(tmp_path / "client.sock") as store:
            async def confirmed(sid):
                return binding if sid == "sess-a" else None

            sync = RoomSync(store, confirmed, lambda b: True)
            selected = {
                "room_id": ROOM,
                "membership_id": "mem-1",
                "current_board_version": 1,
                "acked_board_version": 1,
            }
            async with sync.open("sess-a", "tok-a", ROOM) as access:
                await sync.refresh(access, selected, sync_read)
            async with sync.open("sess-a", "tok-a", ROOM) as access:
                await sync.refresh(access, selected, sync_read)

            proj = sync.read_tasks("sess-a", ROOM, status="open")
            assert proj is not None
            assert [t["task_number"] for t in proj.tasks] == [1]
            assert proj.task_counts == {
                "open": 1,
                "finished": 0,
                "open_unaddressed": 1,
                "finished_unaddressed": 0,
            }
            assert responses == []

    asyncio.run(scenario())


def test_console_reader_sends_include_counts_false_on_continuations_only():
    async def scenario():
        s_a = ConsoleSession("sess-a", "codex", "Alpha", "tok-a")
        calls: list[dict] = []

        async def request(method, path, token, *, query=None, body=None):
            calls.append(dict(query or {}))
            skip_counts = (query or {}).get("include_counts") == "false"
            return {
                "tasks": [_task(10, status="finished")],
                "next_after": None,
                "next_before": None,
                "total_count": None if skip_counts else 25,
                "unaddressed_count": None if skip_counts else 25,
            }

        reader = ConsoleReader(lambda: (s_a,), request)

        # Page 1 (desc and asc) must NOT send include_counts=false
        p1_desc = await reader.tasks(ROOM, "finished", order="desc", limit=50)
        assert p1_desc["total_count"] == 25
        assert p1_desc["total_count_exact"] is True
        assert "include_counts" not in calls[0]

        p1_asc = await reader.tasks(ROOM, "finished", after=0, order="asc", limit=50)
        assert p1_asc["total_count"] == 25
        assert p1_asc["total_count_exact"] is True
        assert "include_counts" not in calls[1]

        # Continuation pages (before and after > 0) MUST send include_counts="false"
        p2_desc = await reader.tasks(ROOM, "finished", order="desc", before=10, limit=50)
        assert calls[2]["before"] == 10
        assert calls[2]["include_counts"] == "false"
        assert p2_desc["total_count"] == 1
        assert p2_desc["total_count_exact"] is False

        p2_asc = await reader.tasks(ROOM, "finished", after=10, order="asc", limit=50)
        assert calls[3]["after"] == 10
        assert calls[3]["include_counts"] == "false"
        assert p2_asc["total_count"] == 1
        assert p2_asc["total_count_exact"] is False

    asyncio.run(scenario())


def test_task_count_unions_addressed_numbers_across_sessions():
    async def scenario():
        s_a = ConsoleSession("sess-a", "codex", "Alpha", "tok-a")
        s_b = ConsoleSession("sess-b", "codex", "Beta", "tok-b")
        s_c = ConsoleSession("sess-c", "codex", "Gamma", "tok-c")
        numbers = {"tok-a": [3, 5, 9], "tok-b": [5, 8]}
        behaviour = {"tok-c": ClientError("board_ack_required", "Ack board")}
        calls: list[tuple[str, dict]] = []

        async def request(method, path, token, *, query=None, body=None):
            assert path == f"/rooms/{ROOM}/addressed-task-numbers"
            assert query["status"] == "finished"
            calls.append((token, dict(query)))
            if token in behaviour:
                raise behaviour[token]
            after, limit = query["after"], 2
            remaining = [n for n in numbers[token] if n > after]
            page = remaining[:limit]
            return {
                "task_numbers": page,
                "next_after": page[-1] if len(remaining) > limit else None,
                "unaddressed_count": 240 if after == 0 else None,
            }

        reader = ConsoleReader(lambda: (s_a, s_b, s_c), request)
        result = await reader.task_count(ROOM, "finished")
        # 240 unaddressed + {3, 5, 8, 9}; a stale-Board session is excluded by design.
        assert result == {"state": "ready", "total_count": 244, "total_count_exact": True}
        assert [q["after"] for t, q in calls if t == "tok-a"] == [0, 5]

        # An older Server without the route answers 404: its private tasks are unknown.
        behaviour["tok-c"] = ClientError("not_found", "Not found")
        result = await reader.task_count(ROOM, "finished")
        assert result == {"state": "ready", "total_count": 244, "total_count_exact": False}

        behaviour.update({token: ClientError("unavailable", "down") for token in numbers})
        assert (await reader.task_count(ROOM, "finished"))["state"] == "not_found"
        behaviour["tok-c"] = ClientError("unavailable", "down")
        assert (await reader.task_count(ROOM, "finished"))["state"] == "unavailable"

def test_console_task_write_reads_live_until_a_later_sync_refresh(tmp_path):
    """A joined task leaves Available at once, even before the room view syncs again."""

    async def scenario():
        binding = FakeBinding("sess-a", MEMBER_A, "tok-a")
        session = ConsoleSession("sess-a", "codex", "Alpha", "tok-a")
        open_1 = _task(1, status="open")
        joined_1 = {**open_1, "participant_member_ids": [MEMBER_A], "version": 2}
        counts = {"open": 1, "finished": 0, "open_unaddressed": 1, "finished_unaddressed": 0}
        sync_calls = 0
        hold_sync: asyncio.Event | None = None
        sync_started = asyncio.Event()
        server_task = open_1
        http_calls: list[tuple[str, str]] = []

        async def sync_read(path, query):
            nonlocal sync_calls
            if path == "/sync/capabilities":
                return {"version": 1, "server_generation": "gen-1", "task_paging": True}
            sync_calls += 1
            if sync_calls == 1:
                return _baseline_response(
                    generation="gen-1", member_id=MEMBER_A, membership_id="mem-1",
                    tasks=[open_1], has_more_open=False, has_more_finished=False,
                    window_floor_open=1, window_floor_finished=None, task_counts=counts,
                )
            sync_started.set()
            if hold_sync is not None:
                await hold_sync.wait()
            return {
                "server_generation": "gen-1", "member_id": MEMBER_A, "room_id": ROOM,
                "membership_id": "mem-1", "board_version": 1,
                "next_cursor": f"c-{sync_calls}", "has_more": False,
                "changes": [
                    {"collection": "tasks", "entity_id": open_1["task_id"], "record": joined_1}
                ],
                "task_counts": counts,
            }

        async def console_request(method, path, token, *, query=None, body=None):
            nonlocal server_task
            http_calls.append((method, path))
            if method == "POST" and path == f"/rooms/{ROOM}/tasks/{open_1['task_id']}/join":
                server_task = joined_1
                return joined_1
            if method == "GET" and path == f"/rooms/{ROOM}/tasks":
                return {
                    "tasks": [server_task], "next_after": None, "next_before": None,
                    "total_count": 1, "unaddressed_count": 1,
                }
            raise AssertionError(f"Unexpected request {method} {path}")

        selected = {
            "room_id": ROOM, "membership_id": "mem-1",
            "current_board_version": 1, "acked_board_version": 1,
        }
        with open_room_store(tmp_path / "client.sock") as store:
            async def confirmed(sid):
                return binding if sid == "sess-a" else None

            sync = RoomSync(store, confirmed, lambda b: True)
            async with sync.open("sess-a", "tok-a", ROOM) as access:
                await sync.refresh(access, selected, sync_read)
            reader = ConsoleReader(lambda: (session,), console_request, room_sync=sync)
            reader._room_memberships = {ROOM: {"sess-a": (1, 1, "mem-1", MEMBER_A)}}

            before = await reader.tasks(ROOM, "open")
            assert before["freshness"] == "cached"
            assert before["tasks"][0]["participant_member_ids"] == []
            assert http_calls == []

            # A room sync already reading when the write lands cannot vouch for it.
            hold_sync = asyncio.Event()

            async def racing_refresh():
                async with sync.open("sess-a", "tok-a", ROOM) as access:
                    await sync.refresh(access, selected, sync_read)

            racing = asyncio.create_task(racing_refresh())
            await sync_started.wait()
            joined = await reader.task_action("sess-a", ROOM, open_1["task_id"], "join", None)
            assert joined["state"] == "ready"
            hold_sync.set()
            await racing
            assert sync.read_tasks("sess-a", ROOM, status="open") is None

            after = await reader.tasks(ROOM, "open")
            assert after["freshness"] == "live"
            assert after["tasks"][0]["participant_member_ids"] == [MEMBER_A]

            # A sync that starts after the write serves the local projection again.
            hold_sync = None
            async with sync.open("sess-a", "tok-a", ROOM) as access:
                await sync.refresh(access, selected, sync_read)
            synced = await reader.tasks(ROOM, "open")
            assert synced["freshness"] == "cached"
            assert synced["tasks"][0]["participant_member_ids"] == [MEMBER_A]

    asyncio.run(scenario())


def test_console_api_task_count_validates_query():
    handler = Handler.__new__(Handler)

    class Reader:
        def task_count(self, room, status):
            return ("count", room, status)

    handler._reader = Reader()
    assert handler._operation("/api/task-count", f"room={ROOM}&status=finished") == (
        "count", ROOM, "finished",
    )
    for query in (
        f"room={ROOM}",
        f"room={ROOM}&status=archived",
        "room=nope&status=open",
        f"room={ROOM}&status=open&limit=5",
    ):
        with pytest.raises(ValueError):
            handler._operation("/api/task-count", query)

def test_console_task_write_failure_also_expires_local_tasks(tmp_path):
    async def scenario():
        binding = FakeBinding("sess-a", MEMBER_A, "tok-a")
        session = ConsoleSession("sess-a", "codex", "Alpha", "tok-a")
        open_1 = _task(1, status="open")
        counts = {"open": 1, "finished": 0, "open_unaddressed": 1, "finished_unaddressed": 0}

        async def sync_read(path, query):
            if path == "/sync/capabilities":
                return {"version": 1, "server_generation": "gen-1", "task_paging": True}
            return _baseline_response(
                generation="gen-1", member_id=MEMBER_A, membership_id="mem-1",
                tasks=[open_1], has_more_open=False, has_more_finished=False,
                window_floor_open=1, window_floor_finished=None, task_counts=counts,
            )

        async def console_request(method, path, token, *, query=None, body=None):
            raise ClientError("conflict", "Task changed")

        with open_room_store(tmp_path / "client.sock") as store:
            async def confirmed(sid):
                return binding if sid == "sess-a" else None

            sync = RoomSync(store, confirmed, lambda b: True)
            async with sync.open("sess-a", "tok-a", ROOM) as access:
                await sync.refresh(access, selected := {
                    "room_id": ROOM, "membership_id": "mem-1",
                    "current_board_version": 1, "acked_board_version": 1,
                }, sync_read)
            assert sync.read_tasks("sess-a", ROOM, status="open") is not None
            reader = ConsoleReader(lambda: (session,), console_request, room_sync=sync)
            result = await reader.task_action("sess-a", ROOM, open_1["task_id"], "finish", None)
            assert result == {"state": "conflict"}
            assert sync.read_tasks("sess-a", ROOM, status="open") is None
            async with sync.open("sess-a", "tok-a", ROOM) as access:
                await sync.refresh(access, selected, sync_read)
            assert sync.read_tasks("sess-a", ROOM, status="open") is not None

            # Write bookkeeping lasts only while the room has a validated reader.
            await reader.task_action("sess-a", ROOM, open_1["task_id"], "finish", None)
            assert ROOM in sync._task_writes
            sync.invalidate_reader("sess-a", ROOM)
            assert sync._task_writes == {}
            assert sync._task_writes_seen == {}

    asyncio.run(scenario())
