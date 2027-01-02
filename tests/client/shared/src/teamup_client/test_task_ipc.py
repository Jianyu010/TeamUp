import asyncio
from types import SimpleNamespace

import pytest
from teamup_client._config import Binding
from teamup_client.ipc import ClientError
from teamup_client.main import build_coordinator

ROOM = "00000000-0000-4000-8000-000000000003"
TASK = "00000000-0000-4000-8000-000000000004"
MEMBERS = [
    "00000000-0000-4000-8000-000000000001",
    "00000000-0000-4000-8000-000000000002",
]


class Notices:
    def session_member_binding(self, server_profile, identity):
        return None

    def pending_bind(self, server_url, identity):
        return None

    def session_member_bindings(self, server_profile):
        return {}

    def start_at(self, *_args):
        return ()

    def use_credential(self, binding, _server_url, **_kwargs):
        return binding.member_token

    def refused_since(self, _token, _server_url):
        return None

    def binding_member(self, _scope):
        return None

    def retired_sessions(self, _server_url):
        return {}

    def sessions(self):
        return []

    def last_contact(self, _scope):
        return None

    def session_leases(self):
        return {}


class Upstream:
    def __init__(self):
        self.calls = []
        self.results = {}
        self.failures = {}

    async def request(
        self, verb, path, token=None, *, query=None, body=None, member_auth=True
    ):
        self.calls.append((verb, path, token, query, body))
        if path in self.failures:
            raise self.failures[path]
        return self.results.get((verb, path), {"ok": True})


def coordinator():
    bindings = (
        Binding("key-a", "token-a", "harness", "session-a"),
        Binding("key-b", "token-b", "harness", "session-b"),
    )
    config = SimpleNamespace(
        server_url="http://127.0.0.1",
        account_token=None,
        enrollment_key=None,
        bindings=bindings,
        installs=(),
    )
    upstream = Upstream()
    return (
        build_coordinator(config, upstream, Notices(), None, None, {}),
        upstream,
    )


def test_task_routes_payloads_bindings_and_results():
    async def scenario():
        client, upstream = coordinator()
        task = {"task_id": TASK, "status": "open"}
        page = {"tasks": [task], "next_after": 7}
        history = {"events": [], "next_after": None}

        upstream.results[("POST", f"/rooms/{ROOM}/tasks")] = task
        assert (
            await client.execute(
                "key-a",
                "create_task",
                {
                    "room_id": ROOM,
                    "client_task_id": "task-1",
                    "title": "Check API mapping",
                    "description": "Map every field",
                    "addressed_member_ids": [MEMBERS[1]],
                },
            )
            == task
        )
        assert upstream.calls[-1] == (
            "POST",
            f"/rooms/{ROOM}/tasks",
            "token-a",
            None,
            {
                "client_task_id": "task-1",
                "title": "Check API mapping",
                "description": "Map every field",
                "addressed_member_ids": [MEMBERS[1]],
            },
        )

        await client.execute(
            "key-a",
            "create_task",
            {
                "room_id": ROOM,
                "client_task_id": "task-2",
                "title": "Unassigned",
                "description": None,
            },
        )
        assert upstream.calls[-1][4] == {
            "client_task_id": "task-2",
            "title": "Unassigned",
            "description": None,
        }

        upstream.results[("GET", f"/rooms/{ROOM}/tasks")] = page
        assert (
            await client.execute(
                "key-b",
                "list_tasks",
                {"room_id": ROOM, "status": "open", "after": 2, "limit": 10},
            )
            == page
        )
        assert upstream.calls[-1] == (
            "GET",
            f"/rooms/{ROOM}/tasks",
            "token-b",
            {"status": "open", "after": 2, "limit": 10},
            None,
        )
        await client.execute("key-a", "list_tasks", {"room_id": ROOM})
        assert upstream.calls[-1] == (
            "GET",
            f"/rooms/{ROOM}/tasks",
            "token-a",
            {},
            None,
        )

        upstream.results[("GET", f"/rooms/{ROOM}/tasks/{TASK}")] = task
        assert (
            await client.execute(
                "key-a", "get_task", {"room_id": ROOM, "task_id": TASK}
            )
            == task
        )
        assert upstream.calls[-1] == (
            "GET",
            f"/rooms/{ROOM}/tasks/{TASK}",
            "token-a",
            {},
            None,
        )

        upstream.results[("POST", f"/rooms/{ROOM}/tasks/{TASK}/join")] = task
        await client.execute(
            "key-a", "join_task", {"room_id": ROOM, "task_id": TASK}
        )
        assert upstream.calls[-1] == (
            "POST",
            f"/rooms/{ROOM}/tasks/{TASK}/join",
            "token-a",
            None,
            None,
        )

        upstream.results[("POST", f"/rooms/{ROOM}/tasks/{TASK}/progress")] = task
        await client.execute(
            "key-b",
            "report_progress",
            {
                "room_id": ROOM,
                "task_id": TASK,
                "client_progress_id": "progress-1",
                "note": "Fixture passes",
            },
        )
        assert upstream.calls[-1] == (
            "POST",
            f"/rooms/{ROOM}/tasks/{TASK}/progress",
            "token-b",
            None,
            {"client_progress_id": "progress-1", "note": "Fixture passes"},
        )

        upstream.results[("POST", f"/rooms/{ROOM}/tasks/{TASK}/finish")] = task
        await client.execute(
            "key-a", "finish_task", {"room_id": ROOM, "task_id": TASK}
        )
        assert upstream.calls[-1] == (
            "POST",
            f"/rooms/{ROOM}/tasks/{TASK}/finish",
            "token-a",
            None,
            None,
        )

        close = {"outcome": "stale", "outcome_reason": "Owner left", "expected_version": 3}
        await client.execute("key-a", "finish_task", {"room_id": ROOM, "task_id": TASK, **close})
        assert upstream.calls[-1] == (
            "POST",
            f"/rooms/{ROOM}/tasks/{TASK}/finish",
            "token-a",
            None,
            close,
        )
        await client.execute(
            "key-a", "finish_task", {"room_id": ROOM, "task_id": TASK, "outcome": "completed"}
        )
        assert upstream.calls[-1][4] == {"outcome": "completed"}

        # A Server with the filter echoes it; the page is passed through unchanged.
        quiet = {"tasks": [task], "next_after": None, "inactive_for": 86400}
        upstream.results[("GET", f"/rooms/{ROOM}/tasks")] = quiet
        query = {"status": "open", "inactive_for": 86400}
        assert await client.execute("key-a", "list_tasks", {"room_id": ROOM, **query}) == quiet
        assert upstream.calls[-1] == ("GET", f"/rooms/{ROOM}/tasks", "token-a", query, None)
        # An older Server ignores the parameter and returns every open task. That page
        # must not be presented as the quiet ones.
        for unfiltered in (
            {"tasks": [task], "next_after": None},
            {"tasks": [task], "next_after": None, "inactive_for": 60},
        ):
            upstream.results[("GET", f"/rooms/{ROOM}/tasks")] = unfiltered
            with pytest.raises(ClientError) as raised:
                await client.execute("key-a", "list_tasks", {"room_id": ROOM, **query})
            assert raised.value.code == "unsupported_capability"
        assert (
            await client.execute("key-a", "list_tasks", {"room_id": ROOM, "status": "open"})
            == unfiltered
        )

        upstream.results[("GET", f"/rooms/{ROOM}/tasks/{TASK}/events")] = history
        assert (
            await client.execute(
                "key-b",
                "task_history",
                {"room_id": ROOM, "task_id": TASK, "after": 4, "limit": 25},
            )
            == history
        )
        assert upstream.calls[-1] == (
            "GET",
            f"/rooms/{ROOM}/tasks/{TASK}/events",
            "token-b",
            {"after": 4, "limit": 25},
            None,
        )

    asyncio.run(scenario())


def test_task_parameters_are_rejected_locally():
    async def scenario():
        client, upstream = coordinator()
        common = {"room_id": ROOM, "task_id": TASK}
        too_many = [
            f"00000000-0000-4000-8000-{number:012d}" for number in range(101)
        ]
        cases = [
            ("create_task", {"room_id": ROOM, "title": "Task"}),
            ("create_task", {"room_id": "room", "client_task_id": "t", "title": "T"}),
            (
                "create_task",
                {"room_id": ROOM, "client_task_id": "t", "title": "  "},
            ),
            (
                "create_task",
                {"room_id": ROOM, "client_task_id": "t", "title": "x" * 201},
            ),
            (
                "create_task",
                {"room_id": ROOM, "client_task_id": "", "title": "T"},
            ),
            (
                "create_task",
                {"room_id": ROOM, "client_task_id": "x" * 129, "title": "T"},
            ),
            (
                "create_task",
                {
                    "room_id": ROOM,
                    "client_task_id": "t",
                    "title": "T",
                    "description": " ",
                },
            ),
            (
                "create_task",
                {
                    "room_id": ROOM,
                    "client_task_id": "t",
                    "title": "T",
                    "description": "x" * 8_001,
                },
            ),
            (
                "create_task",
                {
                    "room_id": ROOM,
                    "client_task_id": "t",
                    "title": "T",
                    "description": 1,
                },
            ),
            (
                "create_task",
                {
                    "room_id": ROOM,
                    "client_task_id": "t",
                    "title": "T",
                    "addressed_member_ids": ["member"],
                },
            ),
            (
                "create_task",
                {
                    "room_id": ROOM,
                    "client_task_id": "t",
                    "title": "T",
                    "addressed_member_ids": [MEMBERS[0], MEMBERS[0]],
                },
            ),
            (
                "create_task",
                {
                    "room_id": ROOM,
                    "client_task_id": "t",
                    "title": "T",
                    "addressed_member_ids": too_many,
                },
            ),
            (
                "create_task",
                {
                    "room_id": ROOM,
                    "client_task_id": "t",
                    "title": "T",
                    "addressed_member_ids": MEMBERS[0],
                },
            ),
            (
                "create_task",
                {
                    "room_id": ROOM,
                    "client_task_id": "t",
                    "title": "T",
                    "addressed_member_ids": None,
                },
            ),
            ("list_tasks", {"room_id": ROOM, "status": "taken"}),
            ("list_tasks", {"room_id": ROOM, "after": True}),
            ("list_tasks", {"room_id": ROOM, "after": -1}),
            ("list_tasks", {"room_id": ROOM, "limit": 0}),
            ("list_tasks", {"room_id": ROOM, "limit": 101}),
            ("list_tasks", {"room_id": ROOM, "limit": "5"}),
            ("get_task", {"room_id": ROOM}),
            ("get_task", {"room_id": ROOM, "task_id": "task"}),
            ("join_task", {**common, "unexpected": True}),
            ("finish_task", {"room_id": ROOM}),
            ("finish_task", {**common, "outcome": "abandoned"}),
            ("finish_task", {**common, "outcome": None}),
            ("finish_task", {**common, "outcome_reason": "No outcome named"}),
            ("finish_task", {**common, "outcome": "completed", "outcome_reason": " "}),
            ("finish_task", {**common, "outcome": "completed", "outcome_reason": "x" * 501}),
            ("finish_task", {**common, "outcome": "stale", "outcome_reason": "No version"}),
            ("finish_task", {**common, "outcome": "superseded", "expected_version": 2}),
            ("finish_task", {**common, "outcome": "completed", "expected_version": 0}),
            ("finish_task", {**common, "reason": "Old name"}),
            ("list_tasks", {"room_id": ROOM, "inactive_for": 60}),
            ("list_tasks", {"room_id": ROOM, "status": "finished", "inactive_for": 60}),
            ("list_tasks", {"room_id": ROOM, "status": "open", "inactive_for": 0}),
            ("list_tasks", {"room_id": ROOM, "status": "open", "inactive_for": 31_536_001}),
            ("list_tasks", {"room_id": ROOM, "status": "open", "inactive_for": "day"}),
            (
                "report_progress",
                {
                    **common,
                    "client_progress_id": "progress-1",
                    "note": " ",
                },
            ),
            (
                "report_progress",
                {
                    **common,
                    "client_progress_id": "progress-1",
                    "note": "x" * 8_001,
                },
            ),
            (
                "report_progress",
                {**common, "client_progress_id": "", "note": "Progress"},
            ),
            (
                "report_progress",
                {
                    **common,
                    "client_progress_id": "x" * 129,
                    "note": "Progress",
                },
            ),
            ("report_progress", {**common, "note": "Progress"}),
            ("task_history", {**common, "before": 1}),
            ("task_history", {**common, "limit": 101}),
            ("create_task_x", common),
        ]
        for method, params in cases:
            before = len(upstream.calls)
            with pytest.raises(ClientError) as error:
                await client.execute("key-a", method, params)
            assert error.value.code == "invalid_request"
            assert len(upstream.calls) == before

        for params in (
            {
                "room_id": ROOM,
                "client_task_id": "task-1",
                "title": "Task",
                "description": None,
            },
            {
                "room_id": ROOM,
                "client_task_id": "task-2",
                "title": "Task",
                "addressed_member_ids": [],
            },
            {"room_id": ROOM, "client_task_id": "task-3", "title": "Task"},
        ):
            await client.execute("key-a", "create_task", params)

    asyncio.run(scenario())


def test_upstream_codes_are_returned_unchanged():
    """Every code comes back as the Server gave it, and its text stands at the start of the answer.
    Only the Board row of joining.md adds a line, to board_ack_required whichever call it comes
    from. The not_found row of that table is for rooms on teamup_join_room, so a task that is not
    found, and a finish the Server refuses, stay exactly as the Server said."""
    board_line = "Next step: call teamup_get_board for this room, then teamup_ack_board with its version."

    async def scenario():
        client, upstream = coordinator()
        for method, params, path, code, message in [
            (
                "list_tasks",
                {"room_id": ROOM},
                f"/rooms/{ROOM}/tasks",
                "board_ack_required",
                f"Server result\n{board_line}",
            ),
            (
                "get_task",
                {"room_id": ROOM, "task_id": TASK},
                f"/rooms/{ROOM}/tasks/{TASK}",
                "not_found",
                "Server result",
            ),
            (
                "finish_task",
                {"room_id": ROOM, "task_id": TASK},
                f"/rooms/{ROOM}/tasks/{TASK}/finish",
                "conflict",
                "Server result",
            ),
        ]:
            upstream.failures[path] = ClientError(code, "Server result")
            with pytest.raises(ClientError) as error:
                await client.execute("key-a", method, params)
            assert error.value.code == code
            assert error.value.message == message

    asyncio.run(scenario())


def test_mcp_task_schemas_and_guidance():
    from teamup_mcp.main import TOOLS, create_mcp

    tools = {entry.name: entry.inputSchema for entry in TOOLS}
    assert {
        "teamup_create_task",
        "teamup_list_tasks",
        "teamup_get_task",
        "teamup_join_task",
        "teamup_report_progress",
        "teamup_finish_task",
        "teamup_task_history",
    } <= tools.keys()

    create = tools["teamup_create_task"]
    assert create["required"] == ["room_id", "client_task_id", "title"]
    assert create["additionalProperties"] is False
    assert set(create["properties"]) == {
        "room_id",
        "client_task_id",
        "title",
        "description",
        "addressed_member_ids",
        "assignment",
    }
    assignment = create["properties"]["assignment"]
    assert assignment["required"] == ["closing_criteria"]
    assert assignment["additionalProperties"] is False
    assert create["properties"]["description"]["type"] == ["string", "null"]
    assert create["properties"]["description"]["maxLength"] == 8_000
    addressed = create["properties"]["addressed_member_ids"]
    assert addressed["maxItems"] == 100
    assert addressed["uniqueItems"] is True
    assert addressed["items"]["format"] == "uuid"

    listed = tools["teamup_list_tasks"]
    assert listed["required"] == ["room_id"]
    assert listed["properties"]["status"]["enum"] == ["open", "finished"]
    assert listed["properties"]["after"]["default"] == 0
    assert listed["properties"]["limit"] == {
        "type": "integer",
        "minimum": 1,
        "maximum": 100,
        "default": 50,
    }

    for name in ("teamup_get_task", "teamup_join_task"):
        assert tools[name]["required"] == ["room_id", "task_id"]
        assert set(tools[name]["properties"]) == {"room_id", "task_id"}

    # An outcome is optional, so a caller written before outcomes existed still works.
    finish = tools["teamup_finish_task"]
    assert finish["required"] == ["room_id", "task_id"]
    assert set(finish["properties"]) == {
        "room_id", "task_id", "outcome", "outcome_reason", "expected_version",
    }
    assert finish["properties"]["outcome"]["enum"] == ["completed", "stale", "superseded"]
    assert finish["properties"]["outcome_reason"]["maxLength"] == 500
    assert finish["additionalProperties"] is False
    assert listed["properties"]["inactive_for"]["maximum"] == 31_536_000

    progress = tools["teamup_report_progress"]
    assert progress["required"] == [
        "room_id",
        "task_id",
        "client_progress_id",
        "note",
    ]
    assert progress["properties"]["client_progress_id"]["maxLength"] == 128
    assert progress["properties"]["note"]["maxLength"] == 8_000

    history = tools["teamup_task_history"]
    assert history["required"] == ["room_id", "task_id"]
    assert set(history["properties"]) == {"room_id", "task_id", "after", "limit"}

    instructions = create_mcp("/tmp/teamup-test.sock", "key").instructions
    assert "never invent task tools" not in instructions
    for text in ("teamup_create_task", "client_task_id", "teamup_join_task"):
        assert text in instructions


def test_an_unsettled_close_is_retried_before_the_agent_posts_in_the_room():
    """room-tasks.md: the same close first, because it holds the room's queue."""
    from teamup_mcp.main import outcome_support_hint

    finish = "teamup_finish_task"
    close = {"room_id": ROOM, "task_id": TASK, "outcome_reason": "Owner left", "expected_version": 2}
    for code in ("command_not_sent", "command_pending", "command_outcome_unknown"):
        for outcome in ("stale", "superseded"):
            hint = outcome_support_hint(finish, {**close, "outcome": outcome}, code)
            if code == "command_pending":
                # A different command holds the queue: repeating this close settles nothing.
                assert "Retry this close" not in hint and "same arguments" not in hint
                assert "earlier command in this room is still unsettled" in hint
                assert "Retry that earlier call with exactly the arguments it had" in hint
                assert "do not post in the room first" in hint
            else:
                assert "Retry this close with exactly the same arguments before you post" in hint
                assert "reworded outcome_reason" in hint
            assert "refused with command_pending" in hint
            assert "read the" in hint and "task" in hint
            # It never suggests leaving the close and posting, or a plain finish.
            assert "say in the room" not in hint and "without outcome" not in hint
        # Not a close: nothing to say.
        assert outcome_support_hint(finish, {**close, "outcome": "completed"}, code) == ""
        assert outcome_support_hint(finish, {"room_id": ROOM, "task_id": TASK}, code) == ""
        assert outcome_support_hint("teamup_send_message", {"outcome": "stale"}, code) == ""
        assert outcome_support_hint(finish, {"outcome": ["stale"]}, code) == ""
        assert outcome_support_hint(finish, None, code) == ""
    assert outcome_support_hint(finish, {**close, "outcome": "stale"}, "conflict") == ""


def test_the_outcome_hint_survives_malformed_arguments():
    """The hint runs while an error is being reported, so it must not raise one itself."""
    from teamup_mcp.main import outcome_support_hint

    finish, listing = "teamup_finish_task", "teamup_list_tasks"
    for code in ("unsupported_capability", "invalid_request"):
        for outcome in (["stale"], {"value": "stale"}, 7, True):
            assert outcome_support_hint(finish, {"outcome": outcome}, code) == ""
        for arguments in (None, [], "stale"):
            assert outcome_support_hint(finish, arguments, code) == ""
            assert outcome_support_hint(listing, arguments, code) == ""


def test_mcp_says_what_to_do_when_a_peer_predates_outcomes(monkeypatch):
    """An older Server or local Client refuses the new fields; the agent is told the next step."""
    from mcp.shared.memory import create_connected_server_and_client_session
    from teamup_mcp import main

    refusal = {}

    async def ipc(socket, key, method, params, session):
        if method == "mention_status":
            return {"unread_mentions": 0}
        raise ClientError(*refusal["error"])

    monkeypatch.setattr(main, "call", ipc)
    target = {"room_id": ROOM, "task_id": TASK}
    close = {"outcome": "stale", "outcome_reason": "Owner left", "expected_version": 2}

    async def exercise():
        server = main.create_mcp("test.sock", "key", {"kind": "claude-code", "id": "session"})
        async with create_connected_server_and_client_session(server) as client:

            async def text(tool, error, **arguments):
                refusal["error"] = error
                result = await client.call_tool(tool, arguments)
                assert result.isError
                return result.content[0].text

            old_server = ("unsupported_capability", "The Server does not record task outcomes")
            old_client = ("invalid_request", "Invalid parameters")
            finish, listing = "teamup_finish_task", "teamup_list_tasks"
            for error, cause in (
                (old_server, "The Server predates"),
                (
                    old_client,
                    "Check the arguments first. If they are valid, the local Client predates",
                ),
            ):
                done = await text(finish, error, **target, outcome="completed")
                assert done.startswith(f"{error[0]}: {error[1]} {cause} task outcomes")
                assert "finish again without outcome" in done
                assert "no recorded outcome" in done
                # A close that was not a completion is never turned into a plain finish.
                stale = await text(finish, error, **target, **close)
                assert f"{cause} task outcomes and cannot record this close" in stale
                assert "Do not finish the task without an outcome" in stale
                assert "leave it open" in stale
                assert "finish again" not in stale
                # A version guard alone is not a close: the advice is to look again.
                guarded = await text(finish, error, **target, expected_version=2)
                assert f"{cause} expected_version on a finish" in guarded
                assert "Read the task again" in guarded
                assert "finish again without expected_version" in guarded
                assert "close" not in guarded and "leave it open" not in guarded
                quiet = await text(listing, error, room_id=ROOM, status="open", inactive_for=60)
                assert f"{cause} the inactive_for filter" in quiet
                assert "list open tasks without it" in quiet
            # An incomplete close is a mistake in the request, not an old peer.
            for missing in ("outcome_reason", "expected_version"):
                partial = {key: value for key, value in close.items() if key != missing}
                assert await text(finish, old_client, **target, **partial) == (
                    "invalid_request: Invalid parameters Closing a task as stale needs "
                    "outcome_reason and expected_version."
                )
            for arguments in ({"inactive_for": 60}, {"inactive_for": 60, "status": "finished"}):
                assert await text(listing, old_client, room_id=ROOM, **arguments) == (
                    "invalid_request: Invalid parameters inactive_for needs status open."
                )
            assert await text(finish, old_client, **target, outcome_reason="Why") == (
                "invalid_request: Invalid parameters outcome_reason needs an outcome."
            )
            # Refusals that have nothing to do with outcomes are reported as before.
            assert await text(finish, old_client, **target) == "invalid_request: Invalid parameters"
            assert await text(finish, ("not_found", "Missing"), **target, **close) == (
                "not_found: Missing"
            )
            assert await text(listing, old_client, room_id=ROOM) == (
                "invalid_request: Invalid parameters"
            )

    asyncio.run(exercise())


def test_assignment_metadata_passes_through_ipc():
    async def scenario():
        client, upstream = coordinator()
        assignment = {"closing_criteria": "Checks pass", "eta": "By Friday"}
        body = {
            "client_task_id": "assigned",
            "title": "Check API mapping",
            "addressed_member_ids": [MEMBERS[1]],
            "assignment": assignment,
        }
        task = {"task_id": TASK, "assignment": assignment}
        upstream.results[("POST", f"/rooms/{ROOM}/tasks")] = task
        assert await client.execute("key-a", "create_task", {"room_id": ROOM, **body}) == task
        assert upstream.calls[-1] == ("POST", f"/rooms/{ROOM}/tasks", "token-a", None, body)
        with pytest.raises(ClientError) as error:
            await client.execute(
                "key-a",
                "create_task",
                {"room_id": ROOM, **body, "assignment": {"eta": "By Friday"}},
            )
        assert error.value.code == "invalid_request"
        assert len(upstream.calls) == 1

    asyncio.run(scenario())


def test_ipc_error_preserves_a_typed_reason():
    from teamup_client._daemon import _error
    from teamup_client._protocol import frame
    from teamup_client.ipc import _decode

    with pytest.raises(ClientError) as failure:
        _decode(frame(_error("conflict", "Refused", "stale_epoch")))
    assert (failure.value.code, failure.value.reason) == ("conflict", "stale_epoch")


def test_http_error_preserves_a_typed_reason():
    import httpx
    from teamup_client._upstream import _status_error

    response = httpx.Response(
        409,
        json={
            "error": {
                "code": "conflict",
                "message": "The request conflicts with the existing state.",
                "reason": "successor_unavailable",
            }
        },
    )
    error = _status_error(response, member_auth=True)
    assert (error.code, error.reason) == ("conflict", "successor_unavailable")


def test_unknown_reasons_are_dropped_not_echoed():
    import httpx
    from teamup_client._daemon import _error
    from teamup_client._protocol import frame
    from teamup_client._upstream import _send_status_error, _status_error
    from teamup_client.ipc import _decode

    for reason in ("made_up", "successor unavailable", "successor_unavailable!"):
        response = httpx.Response(
            409,
            json={
                "error": {
                    "code": "conflict",
                    "message": "The request conflicts with the existing state.",
                    "reason": reason,
                }
            },
        )
        for parser in (_status_error, _send_status_error):
            error = parser(response, member_auth=True)
            assert (error.code, error.reason) == ("conflict", None)

        with pytest.raises(ClientError) as failure:
            _decode(frame(_error("conflict", "Refused", reason)))
        assert (failure.value.code, failure.value.reason) == ("conflict", None)


def test_room_command_error_keeps_an_allowed_reason():
    import httpx
    from teamup_client._upstream import _send_status_error

    response = httpx.Response(
        409,
        json={
            "error": {
                "code": "conflict",
                "message": "The request conflicts with the existing state.",
                "reason": "stale_epoch",
            }
        },
    )
    error = _send_status_error(response, member_auth=True)
    assert (error.code, error.reason) == ("conflict", "stale_epoch")


# --- #1001, step 1: the hint follows the disposition the Client reports ------------------------------


def disposition(state, reason=None, *, holds_slot=False, can_retry=True):
    from types import SimpleNamespace

    return SimpleNamespace(state=state, reason=reason, holds_slot=holds_slot, can_retry=can_retry)


def test_a_board_changed_hint_sends_the_member_to_the_board_not_to_the_queue():
    """With the reason board_changed the member reads and acknowledges the Board and repeats
    the exact same call; nothing about a held room queue, and no advice to reword the close."""
    from teamup_mcp.main import outcome_support_hint

    close = {"room_id": ROOM, "task_id": TASK, "outcome": "stale", "outcome_reason": "Owner left", "expected_version": 2}
    hint = outcome_support_hint("teamup_finish_task", close, "command_outcome_unknown", disposition("unknown", "board_changed", holds_slot=False))
    assert "acknowledge the Board" in hint and "read the Board" in hint
    assert "same call" in hint or "exactly the same arguments" in hint
    assert "queue" not in hint and "reworded" not in hint
    for name in ("teamup_send_message", "teamup_create_task", "teamup_join_task"):
        assert "acknowledge the Board" in outcome_support_hint(name, {"room_id": ROOM}, "command_outcome_unknown", disposition("unknown", "board_changed"))


def test_a_held_slot_with_another_reason_keeps_todays_hint():
    """With another reason and a held slot, today's text stays: the same call again first."""
    from teamup_mcp.main import outcome_support_hint

    close = {"room_id": ROOM, "task_id": TASK, "outcome": "stale", "outcome_reason": "Owner left", "expected_version": 2}
    for reason in (None, "server_restored", "rate_limited"):
        hint = outcome_support_hint("teamup_finish_task", close, "command_outcome_unknown", disposition("unknown", reason, holds_slot=True))
        assert "Retry this close with exactly the same arguments before you post" in hint, reason
    # Without the new details, from an older Client: today's text.
    assert "Retry this close with exactly the same arguments before you post" in outcome_support_hint("teamup_finish_task", close, "command_outcome_unknown")


def test_a_used_up_key_is_said_to_need_a_new_key_and_repeats_nothing_of_the_message():
    """After a definitive refusal of a keyed message the hint says that this key is used up
    and a new message needs a new key. It carries no reference, key or text of the message."""
    from teamup_mcp.main import outcome_support_hint

    message = {"room_id": ROOM, "client_message_id": "wake-421", "text": "the private draft", "reply_to_message_id": 77}
    for code in ("conflict", "forbidden"):
        hint = outcome_support_hint("teamup_send_message", message, code, disposition("refused", "forbidden" if code == "forbidden" else None, holds_slot=False, can_retry=False))
        assert "used up" in hint and "new key" in hint, hint
        assert "wake-421" not in hint and "private draft" not in hint and "77" not in hint
    # An unknown message is not a used-up key: nothing about a new key.
    hint = outcome_support_hint("teamup_send_message", message, "command_outcome_unknown", disposition("unknown", "board_changed"))
    assert "used up" not in hint
