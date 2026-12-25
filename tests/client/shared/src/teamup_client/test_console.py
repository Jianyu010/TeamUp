import asyncio
import json
import sys
from importlib.metadata import version
from types import SimpleNamespace

import httpx
import pytest
from teamup_client import _console, _console_data
from teamup_client._console import serve_console
from teamup_client._console_cache import OFFLINE_VIEWS, open_console_cache
from teamup_client._console_data import ConsoleReader, ConsoleSession
from teamup_client._upstream import Upstream as ServerTransport
from teamup_client.ipc import ClientError

ROOM = "247629c4-8e54-4d0e-8b25-7a8c43bf85b2"
DISCOVERABLE_ROOM = "847629c4-8e54-4d0e-8b25-7a8c43bf85b2"
BACKEND = "93e57f02-b2d7-4145-a968-9f0b60319c71"
REVIEWER = "a4a4610b-42b2-45d3-9002-c4ee89fe3427"
REMOTE = "1fb1fae4-88ac-4bb8-aec1-be36cb403825"
OUTSIDER = "bde4ac72-f5d5-4590-9ca0-51dcc075aa40"
DM = "5f2c1a0e-7c9b-4f2d-9a1e-3b6d5c8a2f41"
PEER = "0f9b8c7d-6e5a-4b3c-8d2e-1f0a9b8c7d6e"


class Upstream:
    def __init__(self):
        self.calls = []

    async def __call__(self, method, path, token, *, query=None):
        self.calls.append((method, path, token, query))
        if path == "/members/me":
            if token == "backend-secret":
                return {"member_id": BACKEND, "role_description": "Backend"}
            return {"member_id": REVIEWER, "role_description": "Reviewer"}
        if path == "/members":
            return {"members": [{"member_id": BACKEND, "role_description": "Backend"}]}
        if path == "/rooms":
            return {
                "rooms": [
                    {
                        "room_id": ROOM,
                        "name": "Compatibility",
                        "acked_board_version": 2 if token == "backend-secret" else None,
                        "current_board_version": 2,
                        "latest_message_id": 15,
                    }
                ],
            }
        if path == "/room-directory":
            raise ClientError("not_found", "Directory is unavailable on this Server")
        if path == f"/rooms/{ROOM}/tasks":
            if token == "reviewer-secret":
                raise ClientError("board_ack_required", "Current board needed")
            return {
                "tasks": [{"participant_member_ids": [BACKEND]}],
                "next_after": None,
            }
        if path == f"/rooms/{ROOM}/messages":
            if token == "reviewer-secret":
                raise ClientError(
                    "board_ack_required", "Read and acknowledge the board"
                )
            return {
                "messages": [
                    {
                        "message_id": 15,
                        "room_id": ROOM,
                        "sender_member_id": BACKEND,
                        "client_message_id": "ready-for-review",
                        "text": "Ready for review",
                        "mention_member_id": None,
                        "created_at": "2026-11-25T00:00:00Z",
                    }
                ]
            }
        raise AssertionError(path)


def sessions():
    return (
        ConsoleSession("primary", "codex", "api", "backend-secret"),
        ConsoleSession("review", "claude-code", "review", "reviewer-secret"),
    )


def test_workspace_projects_unconfirmed_wake_without_changing_binding_state():
    async def scenario():
        wake_unconfirmed = {"primary", "review"}
        reader = ConsoleReader(sessions, Upstream(), wake_unconfirmed=wake_unconfirmed.__contains__)
        inventory = await reader.workspace()
        live = reader.workspace_with_wake_status(inventory)
        by_id = {session["id"]: session for session in live["sessions"]}
        assert by_id["primary"]["state"] == "ready"
        assert by_id["primary"]["wake_unconfirmed"] is True
        assert "wake_unconfirmed" not in by_id["review"]
        assert all("wake_unconfirmed" not in session for session in inventory["sessions"])
        wake_unconfirmed.clear()
        live = reader.workspace_with_wake_status(inventory)
        assert all("wake_unconfirmed" not in session for session in live["sessions"])

    asyncio.run(scenario())


def test_workspace_and_room_reads_keep_session_scope_and_board_ack():
    async def scenario():
        request = Upstream()
        reader = ConsoleReader(sessions, request)
        workspace = await reader.workspace()
        assert [room["id"] for room in workspace["rooms"]] == [ROOM]
        assert workspace["directory_available"] is False
        assert {item["id"] for item in workspace["sessions"]} == {"primary", "review"}
        assert {item["session"] for item in workspace["rooms"][0]["memberships"]} == {
            "primary",
            "review",
        }
        status = {
            item["session"]: item["active_task"]
            for item in workspace["rooms"][0]["memberships"]
        }
        assert status == {"primary": True, "review": None}
        assert "-secret" not in str(workspace)
        room = await reader.room("primary", ROOM)
        assert [message["text"] for message in room["messages"]] == ["Ready for review"]
        assert room["board"] == {"current": 2, "acknowledged": 2}
        assert "expired_through_message_id" not in room
        assert "history_truncated" not in room
        assert (
            "GET",
            f"/rooms/{ROOM}/messages",
            "backend-secret",
            {"before": 16, "limit": 30},
        ) in request.calls
        reviewer = await reader.room("review", ROOM)
        assert reviewer["state"] == "board_ack_required"
        assert reviewer["messages"] == []
        assert all(not path.endswith("/board") for _, path, _, _ in request.calls)
        assert all(path != "/presence" for _, path, _, _ in request.calls)

    asyncio.run(scenario())


def test_workspace_combines_all_directory_pages_with_joined_rooms():
    async def scenario():
        upstream = Upstream()
        cursors = []

        async def request(method, path, token, *, query=None):
            if path == "/room-directory":
                assert token == "backend-secret"
                cursor = query.get("after")
                cursors.append(cursor)
                if cursor is None:
                    return {
                        "rooms": [
                            {
                                "room_id": ROOM,
                                "name": "Compatibility",
                                "history_policy": "since_joining",
                            }
                        ],
                        "next_after": ROOM,
                    }
                assert cursor == ROOM
                return {
                    "rooms": [
                        {
                            "room_id": DISCOVERABLE_ROOM,
                            "name": "Teammate room",
                            "history_policy": "retained",
                        }
                    ],
                    "next_after": None,
                }
            return await upstream(method, path, token, query=query)

        result = await ConsoleReader(sessions, request).workspace()
        assert cursors == [None, ROOM]
        assert result["directory_available"] is True
        joined, discoverable = result["rooms"]
        assert joined["id"] == ROOM
        assert [item["session"] for item in joined["memberships"]] == [
            "primary",
            "review",
        ]
        assert discoverable == {
            "id": DISCOVERABLE_ROOM,
            "name": "Teammate room",
            "history_policy": "retained",
            "visibility": "public",
            "latest_message_id": None,
            "memberships": [],
        }

    asyncio.run(scenario())


def test_directory_discards_pages_when_its_local_session_is_revoked():
    async def scenario():
        upstream = Upstream()
        approved = list(sessions())[:1]

        async def request(method, path, token, *, query=None):
            if path == "/room-directory":
                approved.clear()
                return {
                    "rooms": [
                        {"room_id": ROOM, "name": "Build", "history_policy": "retained"}
                    ],
                    "next_after": None,
                }
            return await upstream(method, path, token, query=query)

        result = await ConsoleReader(lambda: tuple(approved), request).workspace()
        assert result == {"sessions": [], "rooms": [], "directory_available": False}

    asyncio.run(scenario())


def test_slow_directory_keeps_joined_rooms_within_the_workspace_deadline(monkeypatch):
    monkeypatch.setattr(_console, "CONSOLE_REQUEST_SECONDS", 1)
    monkeypatch.setattr(_console, "WORKSPACE_RESPONSE_RESERVE_SECONDS", 0.25)

    async def scenario():
        upstream = Upstream()
        started = asyncio.Event()
        release = asyncio.Event()

        async def request(method, path, token, *, query=None):
            if path == "/rooms":
                await asyncio.sleep(0.3)
            if path == "/room-directory":
                started.set()
                await release.wait()
            return await upstream(method, path, token, query=query)

        async with serve_console(ConsoleReader(sessions, request)) as url:
            origin, token = url.split("#")
            async with httpx.AsyncClient(timeout=1.5, trust_env=False) as client:
                try:
                    response = await client.get(
                        origin + "api/workspace",
                        headers={"Authorization": f"Bearer {token}"},
                    )
                finally:
                    release.set()
        assert started.is_set()
        assert response.status_code == 200
        workspace = response.json()
        assert workspace["directory_available"] is False
        assert [room["id"] for room in workspace["rooms"]] == [ROOM]

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("target", "members", "sender", "mentioned"),
    [
        (None, [], "93e57f02", None),
        (REVIEWER, [(BACKEND, "Backend")], "Backend", "a4a4610b"),
        (
            REVIEWER,
            [(BACKEND, "Engineer"), (REVIEWER, "Engineer")],
            "Engineer (93e57f02)",
            "Engineer (a4a4610b)",
        ),
        (
            REVIEWER,
            [(BACKEND, "Backend"), (REVIEWER, "Reviewer")],
            "Backend",
            "Reviewer",
        ),
    ],
)
def test_room_projects_structured_mentions_with_member_labels(
    target, members, sender, mentioned
):
    async def scenario():
        upstream = Upstream()

        async def request(method, path, token, *, query=None):
            if path == "/members":
                return {
                    "members": [
                        {"member_id": identifier, "role_description": role}
                        for identifier, role in members
                    ]
                }
            result = await upstream(method, path, token, query=query)
            if path.endswith("/messages"):
                result["messages"][0].update(
                    text="Literal @Reviewer", mention_member_id=target
                )
            return result

        result = await ConsoleReader(sessions, request).room("primary", ROOM)
        assert result["messages"][0] == {
            "id": "15",
            "sender": sender,
            "text": "Literal @Reviewer",
            "created_at": "2026-11-25T00:00:00Z",
            "mentioned": mentioned,
            "sender_member_id": BACKEND,
            "recipient_member_ids": [target] if target else [],
        }

    asyncio.run(scenario())


def test_room_projects_all_structured_recipients_in_server_order():
    async def scenario():
        upstream = Upstream()

        async def request(method, path, token, *, query=None):
            if path == "/members":
                return {
                    "members": [
                        {"member_id": BACKEND, "role_description": "Backend"},
                        {"member_id": REVIEWER, "role_description": "Reviewer"},
                    ]
                }
            response = await upstream(method, path, token, query=query)
            if path.endswith("/messages"):
                response["messages"][0].update(
                    mention_member_id=REVIEWER,
                    mention_member_ids=[REVIEWER, REMOTE, OUTSIDER],
                )
            return response

        result = await ConsoleReader(sessions, request).room("primary", ROOM)
        message = result["messages"][0]
        assert message["sender_member_id"] == BACKEND
        assert message["recipient_member_ids"] == [REVIEWER, REMOTE, OUTSIDER]
        assert message["mentioned"] == "Reviewer"
        assert message["mentioned_recipients"] == ["Reviewer", "1fb1fae4", "bde4ac72"]

    asyncio.run(scenario())


def test_room_projects_compact_routing_and_retains_full_legacy_labels():
    async def scenario():
        upstream = Upstream()
        sender = "Coordinator: PR review support"
        first_recipient = "Release Lead：AS decisions and co-signs"
        structured = "API: Owner"
        extra_recipient = "Coordinator: Release rollbacks"

        async def request(method, path, token, *, query=None):
            if path == "/members":
                return {
                    "members": [
                        {"member_id": BACKEND, "role_description": sender},
                        {"member_id": REVIEWER, "role_description": first_recipient},
                        {"member_id": REMOTE, "role_description": structured, "name": structured},
                        {"member_id": OUTSIDER, "role_description": extra_recipient},
                    ]
                }
            response = await upstream(method, path, token, query=query)
            if path.endswith("/messages"):
                response["messages"][0].update(
                    text="Check #858",
                    mention_member_id=REVIEWER,
                    mention_member_ids=[REVIEWER, REMOTE, OUTSIDER],
                )
            return response

        result = await ConsoleReader(sessions, request).room("primary", ROOM)
        message = result["messages"][0]
        assert message["sender"] == sender
        assert message["sender_member_id"] == BACKEND
        assert message["mentioned"] == first_recipient
        assert message["mentioned_recipients"] == [first_recipient, structured, extra_recipient]
        assert message["recipient_member_ids"] == [REVIEWER, REMOTE, OUTSIDER]
        assert message["text"] == "Check #858"
        assert message["routing"] == {
            "sender": "Coordinator (93e57f02)",
            "recipients": ["Release Lead", structured],
            "legacy_titles": ["PR review support", "AS decisions and co-signs"],
        }

    asyncio.run(scenario())


@pytest.mark.parametrize("label", ["https://example.test", "Shift 09:30", ": Empty name", "Lead: "])
def test_room_leaves_ambiguous_legacy_sender_labels_intact(label):
    async def scenario():
        upstream = Upstream()

        async def request(method, path, token, *, query=None):
            if path == "/members":
                return {"members": [{"member_id": BACKEND, "role_description": label}]}
            return await upstream(method, path, token, query=query)

        result = await ConsoleReader(sessions, request).room("primary", ROOM)
        message = result["messages"][0]
        assert message["sender"] == label
        assert "routing" not in message

    asyncio.run(scenario())


def test_room_labels_messages_from_retired_senders():
    async def scenario():
        upstream = Upstream()

        async def request(method, path, token, *, query=None):
            if path == "/members":
                return {"members": []}
            response = await upstream(method, path, token, query=query)
            if path.endswith("/messages"):
                response["messages"][0].update(
                    sender_member_id=REMOTE, sender_retired=True
                )
            return response

        result = await ConsoleReader(sessions, request).room("primary", ROOM)
        message = result["messages"][0]
        assert message["sender"] == f"Retired member ({REMOTE[:8]})"
        assert message["sender_member_id"] == REMOTE

    asyncio.run(scenario())


@pytest.mark.parametrize("truncated", [True, False])
def test_empty_room_page_keeps_server_retention_boundary(truncated):
    async def scenario():
        upstream = Upstream()

        async def request(method, path, token, *, query=None):
            if path.endswith("/messages"):
                return {
                    "messages": [],
                    "expired_through_message_id": 2**53 + 1,
                    "history_truncated": truncated,
                }
            return await upstream(method, path, token, query=query)

        result = await ConsoleReader(sessions, request).room("primary", ROOM)
        assert result["messages"] == []
        assert result["expired_through_message_id"] == "9007199254740993"
        assert result["history_truncated"] is truncated

    asyncio.run(scenario())


class RosterUpstream(Upstream):
    as_of = "2026-11-25T00:00:10Z"
    observed_at = "2026-11-25T00:00:00Z"

    async def __call__(self, method, path, token, *, query=None):
        roles = {
            REMOTE: "Remote",
            BACKEND: "Backend",
            REVIEWER: "Reviewer",
            OUTSIDER: "Outside the room",
        }
        if path not in {
            f"/rooms/{ROOM}",
            f"/rooms/{ROOM}/members",
            f"/rooms/{ROOM}/tasks",
            "/members",
            "/presence",
        }:
            return await super().__call__(method, path, token, query=query)
        self.calls.append((method, path, token, query))
        if path == f"/rooms/{ROOM}":
            return {
                "room_id": ROOM,
                "name": "Compatibility",
                "history_policy": "retained",
                "current_board_version": 2,
                "member_count": 3,
            }
        if path == f"/rooms/{ROOM}/members":
            return {
                "members": [
                    {
                        "member_id": member,
                        "role_description": roles[member],
                        "acked_board_version": None if member == REVIEWER else 2,
                    }
                    for member in (REMOTE, BACKEND, REVIEWER)
                ]
            }
        if path == "/members":
            return {
                "members": [
                    {"member_id": member, "role_description": role}
                    for member, role in roles.items()
                ]
            }
        if path == "/presence":
            return {
                "as_of": self.as_of,
                "members": [
                    {
                        "member_id": REMOTE,
                        "state": "offline",
                        "observed_at": "2026-11-24T23:59:00Z",
                        "age_ms": 70_000,
                    },
                    {
                        "member_id": BACKEND,
                        "state": "online",
                        "observed_at": self.observed_at,
                        "age_ms": 700,
                    },
                ],
            }
        return await super().__call__(method, path, token, query=query)


def test_room_members_rows_carry_id_membership_and_leadership_role_for_the_console():
    """The console's Make deputy and removal controls read `id`, `membership_id` and
    `leadership_role` from these rows (console-focused-rooms.mjs)."""
    async def scenario():
        upstream = RosterUpstream()

        async def request(method, path, token, *, query=None):
            if path.endswith("/tasks"):
                return {"tasks": [], "next_after": None}
            data = await upstream(method, path, token, query=query)
            if path == f"/rooms/{ROOM}/members":
                roles = {BACKEND: "leader", REMOTE: "deputy"}
                for index, row in enumerate(data["members"]):
                    row["membership_id"] = f"{index:032x}"
                    row["leadership_role"] = roles.get(row["member_id"])
            return data

        result = await ConsoleReader(sessions, request).room_members("primary", ROOM)
        rows = {row["id"]: row for row in result["members"]}
        assert all("member_id" not in row and len(row["membership_id"]) == 32 for row in rows.values())
        assert (rows[BACKEND]["leadership_role"], rows[REMOTE]["leadership_role"]) == ("leader", "deputy")
        assert "leadership_role" not in rows[REVIEWER]

    asyncio.run(scenario())


def test_room_members_route_keeps_scope_and_projects_complete_active_task_pages():
    async def scenario():
        upstream = RosterUpstream()
        task_ids = (
            "ab881a6d-f39e-4070-bdc0-99f5426cddd1",
            "ee358086-24dd-4748-af54-bad669e85c26",
        )

        async def request(method, path, token, *, query=None):
            assert method == "GET" and token == "backend-secret"
            if path.endswith("/tasks"):
                assert query == {
                    "status": "open",
                    "after": query["after"],
                    "limit": 100,
                }
                assert query["after"] in (0, 1)
                task_number = query["after"] + 1
                return {
                    "tasks": [
                        {
                            "task_id": task_ids[task_number - 1],
                            "title": f"Task {task_number}",
                            "participant_member_ids": [BACKEND, REMOTE],
                        }
                    ],
                    "next_after": 1 if task_number == 1 else None,
                }
            return await upstream(method, path, token, query=query)

        async with serve_console(ConsoleReader(sessions, request)) as url:
            origin, token = url.split("#")
            async with httpx.AsyncClient(trust_env=False) as client:
                endpoint = origin + "api/room-members"
                params = {"session": "primary", "room": ROOM}
                assert (await client.get(endpoint, params=params)).status_code == 401
                headers = {"Authorization": "Bearer " + token}
                assert (
                    await client.get(
                        endpoint, headers=headers, params={**params, "after": 0}
                    )
                ).status_code == 400
                response = await client.get(endpoint, headers=headers, params=params)

        assert response.status_code == 200
        assert "-secret" not in response.text
        data = response.json()
        assert data["state"] == "ready"
        assert data["history_policy"] == "retained"
        assert data["current"] == 2
        assert data["presence_as_of"] == upstream.as_of
        assert [member["id"] for member in data["members"]] == [
            REMOTE,
            BACKEND,
            REVIEWER,
        ]
        remote, backend, reviewer = data["members"]
        assert remote["presence"]["state"] == "offline"
        assert remote["presence"]["age_ms"] == 70_000
        assert backend == {
            "id": BACKEND,
            "role": "Backend",
            "acknowledged": 2,
            "presence": {
                "state": "online",
                "observed_at": upstream.observed_at,
                "age_ms": 700,
            },
            "tasks": [
                {
                    "id": identifier,
                    "title": f"Task {number}",
                    "teammates": [{"id": REMOTE, "role": "Remote"}],
                }
                for number, identifier in enumerate(task_ids, 1)
            ],
        }
        assert reviewer["acknowledged"] is None and reviewer["tasks"] == []
        assert reviewer["presence"] == {
            "state": "unknown",
            "observed_at": None,
            "age_ms": None,
        }
        assert upstream.calls[-1][1] == f"/rooms/{ROOM}/members"
        assert all(not path.endswith("/board") for _, path, _, _ in upstream.calls)

    asyncio.run(scenario())


def test_member_profiles_project_owner_and_contextual_description():
    async def scenario():
        upstream = RosterUpstream()
        profile = {
            "name": "Backend",
            "description": "Maintains the release pipeline.",
            "owner_username": "alex",
        }
        override = "Coordinates this release's dependency upgrades."

        async def request(method, path, token, *, query=None):
            if path.endswith("/tasks"):
                return {"tasks": [], "next_after": None}
            result = await upstream(method, path, token, query=query)
            if path == "/members/me" and result["member_id"] == BACKEND:
                return result | profile
            if path == "/members" or path.endswith("/members"):
                for member in result["members"]:
                    if member["member_id"] == BACKEND:
                        member.update(profile)
                        if path != "/members":
                            member["description"] = override
            return result

        reader = ConsoleReader(sessions, request)
        workspace = await reader.workspace()
        local = next(item for item in workspace["sessions"] if item["id"] == "primary")
        assert local["label"] == profile["name"]
        assert {field: local[field] for field in profile} == profile

        team = await reader.team("primary")
        teammate = next(member for member in team["members"] if member["id"] == BACKEND)
        assert {field: teammate[field] for field in profile} == profile
        legacy = next(member for member in team["members"] if member["id"] == OUTSIDER)
        assert legacy["role"] == "Outside the room"
        assert not legacy.keys() & profile.keys()

        roster = await reader.room_members("primary", ROOM)
        room_member = next(member for member in roster["members"] if member["id"] == BACKEND)
        assert {field: room_member[field] for field in profile} == profile | {
            "description": override,
        }

    asyncio.run(scenario())


def test_team_uses_same_scoped_presence_for_local_remote_and_other_members():
    async def scenario():
        upstream = RosterUpstream()
        result = await ConsoleReader(sessions, upstream).team("primary")
        assert result["presence_as_of"] == upstream.as_of
        assert {
            item["id"]: item["presence"]["state"] for item in result["members"]
        } == {
            BACKEND: "online",
            REMOTE: "offline",
            REVIEWER: "unknown",
            OUTSIDER: "unknown",
        }
        assert {token for _, _, token, _ in upstream.calls} == {"backend-secret"}

    asyncio.run(scenario())


@pytest.mark.parametrize("online_for_ms", [0, 75_000, -1, True, None])
def test_team_projects_optional_uptime_from_authorized_presence(online_for_ms):
    async def scenario():
        upstream = RosterUpstream()
        uptime = {"online_since": upstream.observed_at, "online_for_ms": online_for_ms}

        async def request(method, path, token, *, query=None):
            if path.endswith("/tasks"):
                return {"tasks": [], "next_after": None}
            result = await upstream(method, path, token, query=query)
            if path == "/presence":
                for member in result["members"]:
                    member.update(uptime)
            return result

        reader = ConsoleReader(sessions, request)
        team = await reader.team("primary")
        observations = {item["id"]: item["presence"] for item in team["members"]}
        assert not uptime.keys() & observations[REMOTE].keys()
        assert not uptime.keys() & observations[OUTSIDER].keys()
        if type(online_for_ms) is int and online_for_ms >= 0:
            assert {field: observations[BACKEND][field] for field in uptime} == uptime
        else:
            assert not uptime.keys() & observations[BACKEND].keys()
        roster = await reader.room_members("primary", ROOM)
        assert all(not uptime.keys() & row["presence"].keys() for row in roster["members"])

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("reachability", "kept"),
    [
        ({"state": "disabled", "rooms": []}, True),
        ({"state": "ready", "rooms": [ROOM]}, True),
        ({"state": "failing", "rooms": None}, True),
        (None, False),
        ({"state": "asleep", "rooms": None}, False),
        ({"state": "ready"}, False),
        ({"state": "ready", "rooms": None, "extra": 1}, False),
        ({"state": "ready", "rooms": ["room"]}, False),
        ({"state": "ready", "rooms": "all"}, False),
        ("ready", False),
    ],
)
def test_presence_reads_project_valid_reachability_for_online_members(reachability, kept):
    async def scenario():
        upstream = RosterUpstream()

        async def request(method, path, token, *, query=None):
            if path.endswith("/tasks"):
                return {"tasks": [], "next_after": None}
            result = await upstream(method, path, token, query=query)
            if path == "/presence":
                for member in result["members"]:
                    member["reachability"] = reachability
            return result

        reader = ConsoleReader(sessions, request)
        for result in (await reader.team("primary"), await reader.room_members("primary", ROOM)):
            observations = {item["id"]: item["presence"] for item in result["members"]}
            # Reachability travels only with an online observation.
            assert "reachability" not in observations[REMOTE]
            if kept:
                assert observations[BACKEND]["reachability"] == reachability
            else:
                assert "reachability" not in observations[BACKEND]

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "metadata",
    [
        {},
        {"age_ms": None},
        {"age_ms": -1},
        {"age_ms": "7"},
        {"age_ms": 1.5},
        {"age_ms": True},
    ],
)
def test_team_projects_unknown_for_an_online_observation_without_valid_age(metadata):
    async def scenario():
        upstream = Upstream()

        async def request(method, path, token, *, query=None):
            if path == "/presence":
                return {
                    "as_of": RosterUpstream.as_of,
                    "members": [
                        {
                            "member_id": BACKEND,
                            "state": "online",
                            "observed_at": RosterUpstream.observed_at,
                            **metadata,
                        }
                    ],
                }
            return await upstream(method, path, token, query=query)

        team = await ConsoleReader(sessions, request).team("primary")
        assert team["state"] == "ready"
        assert team["members"][0]["presence"] == {
            "state": "unknown",
            "observed_at": None,
            "age_ms": None,
        }

    asyncio.run(scenario())


@pytest.mark.parametrize("failure", ["not_found", "unavailable"])
def test_older_server_without_metadata_preserves_team_and_transcript_reads(failure):
    async def scenario():
        upstream = Upstream()

        async def request(method, path, token, *, query=None):
            if path in {"/presence", f"/rooms/{ROOM}", f"/rooms/{ROOM}/members"}:
                raise ClientError(failure, "Unsupported route")
            return await upstream(method, path, token, query=query)

        reader = ConsoleReader(sessions, request)
        assert await reader.room_members("primary", ROOM) == {
            "state": failure,
            "members": [],
        }
        team = await reader.team("primary")
        assert team["state"] == "ready"
        assert team["presence_as_of"] is None
        assert team["members"][0]["presence"] is None
        transcript = await reader.room("primary", ROOM)
        assert transcript["messages"][0]["sender"] == "Backend"

    asyncio.run(scenario())


@pytest.mark.parametrize("blocked", [True, False])
def test_roster_keeps_pending_or_incomplete_task_details_unavailable(blocked):
    async def scenario():
        upstream = RosterUpstream()
        afters = []

        async def request(method, path, token, *, query=None):
            if path.endswith("/tasks"):
                afters.append(query["after"])
                if blocked:
                    raise ClientError("board_ack_required", "Current board needed")
                return {"tasks": [], "next_after": query["after"] + 1}
            return await upstream(method, path, token, query=query)

        result = await ConsoleReader(sessions, request).room_members("review", ROOM)
        assert result["state"] == "ready"
        assert all(member["tasks"] is None for member in result["members"])
        assert afters == ([0] if blocked else [0, 1])
        assert {token for _, _, token, _ in upstream.calls} == {"reviewer-secret"}

    asyncio.run(scenario())


@pytest.mark.parametrize("route", ["team", "roster"])
@pytest.mark.parametrize("local", [True, False])
def test_member_reads_discard_enrichment_if_access_revoked_mid_read(route, local):
    async def scenario():
        active = list(sessions())
        upstream = RosterUpstream()
        revoked = False

        async def request(method, path, token, *, query=None):
            nonlocal revoked
            if path == "/presence":
                revoked = True
                if local:
                    active.clear()
            if revoked and path in {"/members", f"/rooms/{ROOM}/members"}:
                raise ClientError(
                    "not_found" if route == "roster" else "not_registered", "Revoked"
                )
            return await upstream(method, path, token, query=query)

        reader = ConsoleReader(lambda: tuple(active), request)
        result = await (
            reader.team("primary")
            if route == "team"
            else reader.room_members("primary", ROOM)
        )
        assert revoked
        assert result == {
            "state": "not_found" if local or route == "roster" else "not_registered",
            "members": [],
        }

    asyncio.run(scenario())


def test_in_flight_history_is_discarded_when_local_approval_is_removed():
    async def scenario():
        active = list(sessions())
        upstream = Upstream()

        async def request(method, path, token, *, query=None):
            if path.endswith("/messages"):
                active.clear()
            return await upstream(method, path, token, query=query)

        result = await ConsoleReader(lambda: tuple(active), request).room(
            "primary", ROOM
        )
        assert result == {"state": "not_found"}

    asyncio.run(scenario())


def test_console_versions_follow_the_configured_server_without_member_credentials():
    async def scenario():
        replies = iter(
            [
                httpx.Response(200, json={"version": "0.0.1"}),
                httpx.Response(404),
                httpx.ReadTimeout("Server restarting"),
                httpx.Response(200, json={"version": "0.0.2.dev3"}),
                httpx.Response(200, json={"version": None}),
            ]
        )

        def upstream(request):
            assert request.method == "GET"
            assert str(request.url) == "https://teamup.example.test/v1/version"
            assert "authorization" not in request.headers
            reply = next(replies)
            if isinstance(reply, Exception):
                raise reply
            return reply

        installed = version("teamup-client")
        async with (
            httpx.AsyncClient(
                base_url="https://teamup.example.test",
                transport=httpx.MockTransport(upstream),
            ) as server,
            serve_console(
                ConsoleReader(lambda: (), ServerTransport([server], server).request)
            ) as url,
            httpx.AsyncClient(trust_env=False) as client,
        ):
            origin, token = url.split("#")
            endpoint = origin + "api/versions"
            auth = {"Authorization": "Bearer " + token}
            assert (await client.get(endpoint)).status_code == 401
            assert (
                await client.get(endpoint + "?server=other", headers=auth)
            ).status_code == 400
            assert (
                await client.get(
                    endpoint, headers={**auth, "Origin": "http://other.test"}
                )
            ).status_code == 403
            for server_version, state in (
                ("0.0.1", "ready"),
                (None, "unknown"),
                (None, "unavailable"),
                ("0.0.2.dev3", "ready"),
                (None, "unknown"),
            ):
                snapshot = await client.get(endpoint, headers=auth)
                assert snapshot.status_code == 200
                assert snapshot.headers["cache-control"] == "no-store"
                assert snapshot.json() == {
                    "client_version": None
                    if installed == "0.0.0+unknown"
                    else installed,
                    "server_version": server_version,
                    "server_state": state,
                }

    asyncio.run(scenario())


def test_loopback_listener_requires_its_credential_and_serves_bundled_assets():
    async def scenario():
        async with serve_console(ConsoleReader(sessions, Upstream())) as url:
            origin, token = url.split("#")
            async with httpx.AsyncClient(
                transport=httpx.AsyncHTTPTransport(), trust_env=False
            ) as client:
                home = await client.get(origin)
                assert home.status_code == 200
                assert "TeamUp" in home.text
                assert token not in home.text
                assert (await client.get(origin + "console.js")).status_code == 200
                for asset in (
                    "console-members.js",
                    "console-history.mjs",
                    "console-maintenance-notice.mjs",
                    "console-destination.mjs",
                    "console-sessions.mjs",
                ):
                    script = await client.get(origin + asset)
                    assert script.status_code == 200
                    assert (
                        script.headers["content-type"]
                        == "text/javascript; charset=utf-8"
                    )
                logo = await client.get(origin + "jet-pair.png")
                assert logo.headers["content-type"] == "image/png"
                assert logo.content.startswith(b"\x89PNG\r\n\x1a\n")
                assert (await client.get(origin + "api/workspace")).status_code == 401
                auth = {"Authorization": "Bearer " + token}
                notice = origin + "api/maintenance-notice"
                assert (await client.get(notice)).status_code == 401
                assert (await client.get(notice, headers=auth)).json() == {
                    "state": "unsupported"
                }
                assert (
                    await client.get(notice, headers=auth, params={"account": "other"})
                ).status_code == 400
                assert (
                    await client.request("GET", notice, headers=auth, json={})
                ).status_code == 400
                snapshot = await client.get(origin + "api/workspace", headers=auth)
                assert snapshot.status_code == 200
                assert snapshot.json()["rooms"][0]["id"] == ROOM
                assert snapshot.headers["cache-control"] == "no-store"
                bad_host = await client.get(
                    origin + "api/workspace", headers={**auth, "Host": "other.test"}
                )
                bad_origin = await client.get(
                    origin + "api/workspace",
                    headers={**auth, "Origin": "http://other.test"},
                )
                assert bad_host.status_code == bad_origin.status_code == 403
                assert (
                    await client.get(origin + "api/room", headers=auth)
                ).status_code == 400

    asyncio.run(scenario())


def test_task_actions_require_same_origin_and_keep_session_scope():
    task = "2f47cb81-36dc-42eb-8736-8f51a303455a"

    async def scenario():
        requests = []

        async def upstream(method, path, token, *, query=None, body=None):
            requests.append((method, path, token, query, body))
            if method == "POST" and token == "reviewer-secret":
                raise ClientError("board_ack_required", "Current board needed")
            if method == "GET":
                return {
                    "tasks": [{"task_id": task, "task_number": 1, "version": 1}],
                    "next_after": None,
                }
            return {"task_id": task, "task_number": 1, "status": "open"}

        async with serve_console(ConsoleReader(sessions, upstream)) as url:
            origin, token = url.split("#")
            async with httpx.AsyncClient(trust_env=False) as client:
                auth = {"Authorization": "Bearer " + token}
                endpoint = origin + f"api/tasks/{task}/join"
                params = {"session": "review", "room": ROOM}
                rejected = await client.post(endpoint, headers=auth, params=params)
                assert rejected.status_code == 403
                assert requests == []
                auth["Origin"] = origin.rstrip("/")
                rejected = await client.post(endpoint, headers=auth, params=params)
                assert rejected.status_code == 409
                assert rejected.json()["state"] == "board_ack_required"
                assert requests[-1][2] == "reviewer-secret"
                params["session"] = "primary"
                taken = await client.post(endpoint, headers=auth, params=params)
                assert (
                    taken.status_code == 200 and taken.json()["task"]["task_id"] == task
                )
                assert requests[-1] == (
                    "POST",
                    f"/rooms/{ROOM}/tasks/{task}/join",
                    "backend-secret",
                    None,
                    None,
                )
                page = await client.get(
                    origin + "api/tasks",
                    headers=auth,
                    params={"room": ROOM, "status": "open"},
                )
                assert page.json()["tasks"] == [
                    {
                        "task_id": task,
                        "task_number": "1",
                        "version": 1,
                        "visible_to": ["primary", "review"],
                    }
                ]
                assert "-secret" not in page.text

    asyncio.run(scenario())


def test_finish_carries_how_the_task_ended_and_refuses_malformed_closes():
    """client-console.md#finishing-with-an-outcome: forwarded unchanged or refused whole."""
    task = "2f47cb81-36dc-42eb-8736-8f51a303455a"
    actor = "9" * 64

    async def scenario():
        commands = []
        direct = []
        refusal = []

        async def upstream(method, path, token, *, query=None, body=None):
            direct.append((method, path, body))
            return {"task_id": task}

        class Lifecycle:
            async def room_command(self, identity, method, params):
                commands.append((identity, method, params))
                if refusal:
                    raise ClientError(refusal[0], "Refused")
                return {"task_id": task, "status": "finished"}

        active = [ConsoleSession(actor, "codex", "api", "selected-secret")]
        async with (
            serve_console(ConsoleReader(lambda: tuple(active), upstream, Lifecycle())) as url,
            httpx.AsyncClient(trust_env=False) as client,
        ):
            origin, token = url.split("#")
            auth = {"Authorization": "Bearer " + token, "Origin": origin.rstrip("/")}
            params = {"session": actor, "room": ROOM}
            target = {"room_id": ROOM, "task_id": task}

            async def post(action, **request):
                return await client.post(
                    origin + f"api/tasks/{task}/{action}", headers=auth, params=params, **request
                )

            close = {"outcome": "stale", "outcome_reason": "Owner left", "expected_version": 4}
            accepted = (
                {"outcome": "completed"},
                {"outcome": "completed", "outcome_reason": "Shipped in 1.4"},
                {"outcome": "completed", "expected_version": 2},
                close,
                {**close, "outcome": "superseded", "outcome_reason": "x" * 500},
                {"expected_version": 9},
                {},
            )
            for body in accepted:
                done = await post("finish", json=body)
                assert (done.status_code, done.json()["state"]) == (200, "ready"), body
                # The fields reach the Client's command path exactly as the page sent them.
                assert commands[-1] == (actor, "finish_task", {**body, **target})
            # A finish with no body is the plain finish it always was.
            assert (await post("finish")).json()["state"] == "ready"
            assert commands[-1] == (actor, "finish_task", target)

            sent = len(commands)
            malformed = (
                {"outcome": None},
                {"outcome": "abandoned"},
                {"outcome": "stale"},
                {"outcome": "stale", "outcome_reason": "Owner left"},
                {"outcome": "superseded", "expected_version": 4},
                {"outcome_reason": "Owner left"},
                {**close, "outcome_reason": "   "},
                {**close, "outcome_reason": "x" * 501},
                {**close, "outcome_reason": None},
                {**close, "expected_version": 0},
                {**close, "expected_version": True},
                {**close, "expected_version": "4"},
                {**close, "expected_version": None},
                {**close, "note": "extra"},
                {**close, "room_id": ROOM},
                {"client_progress_id": "progress-1", "note": "Not a finish"},
                [close],
            )
            for body in malformed:
                assert (await post("finish", json=body)).status_code == 400, body
            assert (await post("finish", content=b"{")).status_code == 400
            # A body with no Content-Length (chunked) is refused whole: the route never
            # decides from a header that a close has no body and finishes plainly.

            async def chunks():
                yield json.dumps(close).encode()

            chunked = await client.post(
                origin + f"api/tasks/{task}/finish", params=params, content=chunks(),
                headers={**auth, "Content-Type": "application/json"},
            )
            assert chunked.request.headers.get("Transfer-Encoding") == "chunked"
            assert "Content-Length" not in chunked.request.headers
            assert (chunked.status_code, chunked.json()) == (400, {"state": "invalid_request"})
            # Join takes no body, and progress does not take a finish body.
            assert (await post("join", json=close)).status_code == 400
            assert (await post("progress", json=close)).status_code == 400
            # A refused body is never sent in any form, least of all as a plain finish.
            assert len(commands) == sent and direct == []

            # Each refusal keeps its state. The HTTP status is the write table's: states it
            # does not list answer 503, and the Windows bridge's table gives the same numbers.
            for code, status in {
                "not_found": 404, "conflict": 409, "invalid_request": 422,
                "unsupported_capability": 503, "command_outcome_unknown": 503,
                "command_pending": 503, "command_not_sent": 503, "command_blocked": 503,
                "command_result_unavailable": 503,
            }.items():
                refusal[:] = [code]
                refused = await post("finish", json=close)
                assert (refused.status_code, refused.json()) == (status, {"state": code})
                assert commands[-1] == (actor, "finish_task", {**close, **target})
            assert direct == []

    asyncio.run(scenario())


def test_slow_task_observation_keeps_the_workspace_available(monkeypatch):
    monkeypatch.setattr(_console_data, "TASK_OBSERVATION_SECONDS", 0.02)

    async def scenario():
        upstream = Upstream()

        async def request(method, path, token, *, query=None):
            if path.endswith("/tasks"):
                await asyncio.Event().wait()
            return await upstream(method, path, token, query=query)

        result = await asyncio.wait_for(ConsoleReader(sessions, request).workspace(), 1)
        assert [room["id"] for room in result["rooms"]] == [ROOM]
        assert all(
            membership["active_task"] is None
            for membership in result["rooms"][0]["memberships"]
        )

    asyncio.run(scenario())


def test_workspace_keeps_inventory_when_many_task_reads_miss_the_deadline(monkeypatch):
    monkeypatch.setattr(_console_data, "TASK_OBSERVATION_SECONDS", 5)

    async def scenario():
        upstream = Upstream()

        async def request(method, path, token, *, query=None):
            if path == "/rooms":
                result = await upstream(method, path, token, query=query)
                (room,) = result["rooms"]
                result["rooms"] += [
                    {**room, "room_id": f"{index:08x}-{ROOM[9:]}"}
                    for index in range(20)
                ]
                return result
            if path == "/room-directory":
                return {
                    "rooms": [{
                        "room_id": DISCOVERABLE_ROOM,
                        "name": "Teammate room",
                        "history_policy": "retained",
                    }],
                    "next_after": None,
                }
            if path.endswith("/tasks") and path != f"/rooms/{ROOM}/tasks":
                await asyncio.Event().wait()
            return await upstream(method, path, token, query=query)

        reader = ConsoleReader(sessions, request)
        deadline = asyncio.get_running_loop().time() + 0.12
        workspace = await asyncio.wait_for(reader.workspace(directory_deadline=deadline), 0.75)

        rooms = {room["id"]: room for room in workspace["rooms"]}
        assert workspace["directory_available"] is True
        assert len(rooms) == 22
        assert rooms[DISCOVERABLE_ROOM]["memberships"] == []
        assert rooms[ROOM]["memberships"][0]["active_task"] is True
        assert rooms[f"00000000-{ROOM[9:]}"]["memberships"][0]["active_task"] is None

    asyncio.run(scenario())


def test_console_catches_up_using_the_last_displayed_message():
    async def scenario():
        upstream = Upstream()
        async with serve_console(ConsoleReader(sessions, upstream)) as url:
            origin, token = url.split("#")
            headers = {"Authorization": "Bearer " + token}
            async with httpx.AsyncClient(trust_env=False) as client:
                response = await client.get(
                    origin + "api/room",
                    headers=headers,
                    params={"room": ROOM, "session": "primary", "after": "10"},
                )
                assert response.status_code == 200
                assert response.json()["messages"][0]["id"] == "15"
                assert (
                    "GET",
                    f"/rooms/{ROOM}/messages",
                    "backend-secret",
                    {"after": 10, "limit": 30},
                ) in upstream.calls
                assert response.json()["more_recent"] is False

    asyncio.run(scenario())


def test_upstream_oserror_only_marks_the_affected_session_unavailable():
    async def scenario():
        upstream = Upstream()

        async def request(method, path, token, *, query=None):
            if token == "reviewer-secret":
                raise ConnectionResetError("connection closed")
            return await upstream(method, path, token, query=query)

        data = await ConsoleReader(sessions, request).workspace()
        assert {item["id"]: item["state"] for item in data["sessions"]} == {
            "primary": "ready",
            "review": "unavailable",
        }
        assert [room["id"] for room in data["rooms"]] == [ROOM]

    asyncio.run(scenario())


def test_empty_room_still_uses_the_server_board_gate():
    async def scenario():
        upstream = Upstream()

        async def request(method, path, token, *, query=None):
            if path == "/rooms":
                response = await upstream(method, path, token, query=query)
                response["rooms"][0]["latest_message_id"] = None
                return response
            if path.endswith("/messages"):
                assert query == {"after": 0, "limit": 30}
                if token == "reviewer-secret":
                    raise ClientError("board_ack_required", "Current board needed")
                return {"messages": []}
            return await upstream(method, path, token, query=query)

        console = ConsoleReader(sessions, request)
        assert (await console.room("review", ROOM))["state"] == "board_ack_required"
        empty = await console.room("primary", ROOM)
        assert empty["state"] == "ready" and empty["messages"] == []

    asyncio.run(scenario())


def test_incomplete_task_observation_bounds_upstream_pages():
    async def scenario():
        upstream = Upstream()
        cursors = []

        async def request(method, path, token, *, query=None):
            if path.endswith("/tasks"):
                cursors.append(query["after"])
                return {
                    "tasks": [{"participant_member_ids": []}],
                    "next_after": query["after"] + 1 if query["after"] < 5 else None,
                }
            return await upstream(method, path, token, query=query)

        data = await ConsoleReader(sessions, request).workspace()
        assert cursors == [0, 1]
        assert all(
            membership["active_task"] is None
            for membership in data["rooms"][0]["memberships"]
        )

    asyncio.run(scenario())


def test_archive_reads_use_the_selected_binding_and_keep_the_roster_when_chat_is_gated():
    async def scenario():
        upstream = Upstream()

        async def request(method, path, token, *, query=None):
            if path == "/rooms/archive":
                assert token == "reviewer-secret"
                return {"rooms": [{"room_id": ROOM}], "next_after": None}
            if path == f"/rooms/{ROOM}":
                assert token == "reviewer-secret"
                return {"archived_at": "2026-11-26T00:00:00Z", "archive_reason": "inactive"}
            if path == f"/rooms/{ROOM}/members":
                assert token == "reviewer-secret"
                return {"members": [{"member_id": BACKEND, "role_description": "Backend"}]}
            return await upstream(method, path, token, query=query)

        reader = ConsoleReader(sessions, request)
        assert (await reader.archived_rooms("review"))["rooms"] == [{"room_id": ROOM}]
        result = await reader.archived_room("review", ROOM)
        assert result["state"] == "ready"
        assert result["members"][0]["member_id"] == BACKEND
        assert result["history_state"] == "board_ack_required"
        assert result["messages"] == []
        assert await reader.archived_room("unknown", ROOM) == {"state": "not_found"}

    asyncio.run(scenario())


@pytest.mark.skipif(sys.platform == "win32", reason="desktop private listener uses Unix sockets")
def test_desktop_admin_session_requires_private_socket_and_launcher_authorization():
    class Reader:
        async def admin_session(self):
            return {"state": "ready", "session": {"access_token": "scoped-console"}}

    async def scenario():
        async with serve_console(Reader(), desktop=True) as endpoints:
            url, socket = endpoints.splitlines()
            base, secret = url.split("/#")
            headers = {"Authorization": "Bearer " + secret, "Origin": base}
            path = "/api/admin/session"
            async with httpx.AsyncClient(base_url=base, trust_env=False) as local:
                assert (await local.post(path, headers=headers)).status_code == 404
            transport = httpx.AsyncHTTPTransport(uds=socket)
            async with httpx.AsyncClient(base_url=base, transport=transport) as desktop:
                assert (
                    await desktop.post(path, headers={"Origin": base})
                ).status_code == 401
                assert (
                    await desktop.post(
                        path, headers={**headers, "Origin": "https://example.com"}
                    )
                ).status_code == 403
                assert (
                    await desktop.post(
                        path, headers=headers, json={"username": "other"}
                    )
                ).status_code == 400
                response = await desktop.post(path, headers=headers)
                assert response.status_code == 200
                assert response.headers["Cache-Control"] == "no-store"
                assert response.json()["session"] == {"access_token": "scoped-console"}

    asyncio.run(scenario())


@pytest.mark.skipif(sys.platform == "win32", reason="desktop private listener uses Unix sockets")
def test_room_page_limit_is_validated_on_the_private_listener():
    async def scenario():
        upstream = Upstream()
        async with serve_console(ConsoleReader(sessions, upstream), desktop=True) as endpoints:
            url, socket = endpoints.splitlines()
            base, secret = url.split("/#")
            headers = {"Authorization": "Bearer " + secret, "Origin": base}
            path = f"/api/room?session=primary&room={ROOM}&before=16"
            async with httpx.AsyncClient(base_url=base, trust_env=False) as browser:
                assert (await browser.get(path + "&limit=20", headers=headers)).status_code == 400
                assert (await browser.get(path, headers=headers)).json()["state"] == "ready"
            transport = httpx.AsyncHTTPTransport(uds=socket)
            async with httpx.AsyncClient(base_url=base, transport=transport) as desktop:
                for limit in ("0", "101", "+20", "20.0", "%2020"):
                    invalid = await desktop.get(path + "&limit=" + limit, headers=headers)
                    assert invalid.status_code == 400
                result = await desktop.get(path + "&limit=20", headers=headers)
                assert result.status_code == 200
                assert result.json()["state"] == "ready"
        assert [query for _, path, _, query in upstream.calls if path.endswith("/messages")] == [
            {"before": 16, "limit": 30},
            {"before": 16, "limit": 20},
        ]

    asyncio.run(scenario())


def test_the_loopback_console_refuses_every_private_only_route(tmp_path):
    # No win32 skip: the plain loopback Console is what the native Windows shell
    # attaches to, so these refusals are the Windows-side check (#646). The Console
    # is built with everything the desktop path has -- a real offline cache, a
    # managed connection and an update hook -- so the plain listener is the only
    # possible reason for every refusal below.
    class Connection:
        async def set_intent(self, intent):
            return {"state": "ready", "intent": intent}

    async def scenario():
        with open_console_cache(tmp_path / "client.sock") as cache:
            async with serve_console(
                ConsoleReader(sessions, Upstream()),
                remember_scope="a" * 64,
                offline_cache=cache,
                managed_connection=Connection(),
                finish_update=lambda: None,
            ) as url:
                base, secret = url.split("/#")
                headers = {"Authorization": "Bearer " + secret, "Origin": base}
                async with httpx.AsyncClient(
                    base_url=base, trust_env=False, headers=headers
                ) as console:
                    admin = await console.post("/api/admin/session")
                    assert admin.status_code == 404
                    assert admin.json() == {"state": "not_found"}

                    password = await console.post(
                        "/api/password",
                        json={"current_password": "a" * 12, "new_password": "b" * 12},
                    )
                    assert password.status_code == 404
                    assert password.json() == {"state": "not_found"}

                    stop = await console.post("/api/connection/stop-for-update")
                    assert stop.status_code == 404
                    assert stop.json() == {"state": "not_found"}

                    connection = await console.get("/api/connection")
                    assert connection.status_code == 404
                    assert connection.json() == {"state": "not_found"}

                    intent = await console.post(
                        "/api/connection", json={"intent": "disconnected"}
                    )
                    assert intent.status_code == 404
                    assert intent.json() == {"state": "not_found"}

                    limited = await console.get(
                        f"/api/room?session=primary&room={ROOM}&before=16&limit=20"
                    )
                    assert limited.status_code == 400
                    assert limited.json() == {"state": "invalid_request"}

                    forget = await console.post(
                        "/api/offline-forget", headers={"X-TeamUp-Offline-Grant": "a" * 43}
                    )
                    assert forget.status_code == 404
                    assert forget.json() == {"state": "not_found"}

                    previews = await console.get(
                        f"/api/room-previews?session=primary&room={ROOM}"
                    )
                    assert previews.status_code == 404
                    assert previews.json() == {"state": "not_found"}

                    # A private-only login option is refused, and the offline grant
                    # header is ignored on the plain listener.
                    login = await console.post(
                        "/api/login",
                        json={
                            "username": "alice",
                            "password": "secret",
                            "remember_scope": "a" * 64,
                        },
                        headers={"X-TeamUp-Offline-Grant": "a" * 43},
                    )
                    assert login.status_code == 400
                    assert login.json() == {"state": "invalid_request"}

        # Signed out, with a cache present, an offline grant still cannot open a
        # Workspace on the loopback Console.
        with open_console_cache(tmp_path / "signed-out.sock") as cache:
            async with serve_console(
                None, remember_scope="a" * 64, offline_cache=cache
            ) as url:
                base, secret = url.split("/#")
                async with httpx.AsyncClient(
                    base_url=base,
                    trust_env=False,
                    headers={
                        "Authorization": "Bearer " + secret,
                        "X-TeamUp-Offline-Grant": "a" * 43,
                    },
                ) as console:
                    workspace = await console.get("/api/workspace")
                    assert workspace.status_code == 409
                    assert workspace.json() == {"state": "sign_in_required"}

    asyncio.run(scenario())


def test_the_loopback_console_forwards_room_reads_without_widening_them():
    other_room = "8b7d2f2c-6f2a-4f1e-9f0e-2f1c9a4d6b77"

    async def scenario():
        class RefusingUpstream(Upstream):
            async def __call__(self, method, path, token, *, query=None):
                if path == f"/rooms/{other_room}/messages":
                    raise ClientError("not_found", "Not a member of this room")
                return await super().__call__(method, path, token, query=query)

        upstream = RefusingUpstream()
        async with serve_console(ConsoleReader(sessions, upstream)) as url:
            base, secret = url.split("/#")
            headers = {"Authorization": "Bearer " + secret}
            async with httpx.AsyncClient(
                base_url=base, trust_env=False, headers=headers
            ) as console:
                page = await console.get(
                    f"/api/room?session=primary&room={ROOM}&before=16"
                )
                assert page.status_code == 200
                assert page.json()["state"] == "ready"
                assert [message["id"] for message in page.json()["messages"]] == ["15"]
                assert (
                    "GET",
                    f"/rooms/{ROOM}/messages",
                    "backend-secret",
                    {"before": 16, "limit": 30},
                ) in upstream.calls

                refused = await console.get(
                    f"/api/room?session=primary&room={other_room}&before=16"
                )
                assert refused.status_code == 200
                assert refused.json() == {"state": "not_found"}

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "route,suffix,body",
    [
        ("room-invitations", "invitations", {"member_id": REMOTE, "client_request_id": "invite"}),
        ("child-rooms", "children", {"name": "Investigate", "client_request_id": "new-child"}),
        ("child-rooms", "children", {
            "name": "Private", "client_request_id": "private-child", "visibility": "private",
            "retention_choice": "indefinite_archive", "retention_approval_id": REMOTE,
        }),
        ("room-lease", "lease/extend", {"seconds": 3600, "expected_expires_at": "2026-11-29T00:00:00Z"}),
        ("room-leadership", "leadership/handoff", {
            "leadership_epoch": 7, "mode": "choose", "leave": True,
            "member_id": REVIEWER, "membership_id": "a" * 32,
        }),
        ("room-deputy", "leadership/deputy", {
            "leadership_epoch": 7, "member_id": REVIEWER, "membership_id": "a" * 32,
        }),
    ],
)
def test_focused_room_write_uses_exact_origin_and_requested_approved_session(route, suffix, body):
    async def scenario():
        actor = "9" * 64
        active = [ConsoleSession(actor, "codex", "api", "selected-secret")]
        calls = []
        commands = []
        queued = route in {"room-invitations", "room-leadership"}

        async def upstream(method, path, token, *, query=None, body=None):
            calls.append((method, path, token, query, body))
            if body.get("client_request_id") == "conflict":
                raise ClientError("conflict", "Conflicting request")
            return {"room_id": ROOM}

        class Lifecycle:
            async def room_command(self, identity, method, params):
                commands.append((identity, method, params))
                return {"room_id": ROOM}

        async with (
            serve_console(
                ConsoleReader(
                    lambda: tuple(active), upstream, Lifecycle() if queued else None
                )
            ) as url,
            httpx.AsyncClient(trust_env=False) as client,
        ):
            origin, token = url.split("#")
            address = origin + "api/" + route
            params = {"session": actor, "room": ROOM}
            auth = {"Authorization": "Bearer " + token}
            blocked = await client.post(address, params=params, json=body, headers=auth)
            assert blocked.status_code == 403
            auth["Origin"] = origin.rstrip("/")
            accepted = await client.post(address, params=params, json=body, headers=auth)
            assert accepted.status_code == 200
            assert accepted.json() == {"state": "ready", "room_id": ROOM}
            if queued:
                assert calls == []
                assert len(commands) == 1
            else:
                assert calls == [("POST", f"/rooms/{ROOM}/{suffix}", "selected-secret", None, body)]
            active.clear()
            missing = await client.post(address, params=params, json=body, headers=auth)
            assert missing.status_code == 404
            assert len(calls) == (0 if queued else 1)

    asyncio.run(scenario())


@pytest.mark.parametrize("route,suffix", [("child-rooms", "children"), ("room-leadership", "leadership/candidates")])
def test_focused_room_reads_keep_the_selected_scope(route, suffix):
    async def scenario():
        actor = "9" * 64
        calls = []
        active = ConsoleSession(actor, "codex", "api", "selected-secret")

        async def upstream(method, path, token, *, query=None):
            calls.append((method, path, token, query))
            return {"rooms": [], "next_after": None} if route == "child-rooms" else {
                "candidates": [], "leadership_epoch": 7,
            }

        async with (
            serve_console(ConsoleReader(lambda: (active,), upstream)) as url,
            httpx.AsyncClient(trust_env=False) as client,
        ):
            origin, token = url.split("#")
            address = origin + "api/" + route
            child_query = {"after": DISCOVERABLE_ROOM} if route == "child-rooms" else {}
            params = {"session": actor, "room": ROOM, **child_query}
            blocked = await client.get(address, params=params)
            assert blocked.status_code == 401
            page = await client.get(address, params=params, headers={"Authorization": "Bearer " + token})
            assert page.status_code == 200
            assert page.json()["state"] == "ready"
            assert calls == [("GET", f"/rooms/{ROOM}/{suffix}", "selected-secret", child_query or None)]

    asyncio.run(scenario())


def test_focused_room_workspace_preserves_joined_leadership_and_lease_metadata():
    async def scenario():
        upstream = Upstream()
        lease = {
            "parent_room_id": DISCOVERABLE_ROOM,
            "created_at": "2026-11-28T19:00:00Z",
            "expires_at": "2026-11-29T00:00:00Z",
        }

        async def request(method, path, token, *, query=None):
            data = await upstream(method, path, token, query=query)
            if path == "/rooms":
                data["rooms"][0].update(leader_member_id=BACKEND, leadership_epoch=7, **lease)
            return data

        result = await ConsoleReader(sessions, request).workspace()
        assert {name: result["rooms"][0][name] for name in lease} == lease
        assert result["rooms"][0]["leader_member_id"] == BACKEND
        assert result["rooms"][0]["leadership_epoch"] == 7

    asyncio.run(scenario())


def test_workspace_keeps_the_server_leadership_projection_and_drops_malformed_ones():
    async def scenario():
        upstream = Upstream()
        projection = {
            "leadership_epoch": 7,
            "leader": {"member_id": BACKEND, "role_description": "Lead", "description": None, "available": False},
            "deputy": {
                "member_id": REVIEWER, "role_description": "QA", "description": "Tests",
                "available": True, "source": "auto",
            },
            "emergency_deputy": None,
            "acting_member_id": REVIEWER,
        }
        current = {"value": projection}

        async def request(method, path, token, *, query=None):
            data = await upstream(method, path, token, query=query)
            if path == "/rooms":
                data["rooms"][0].update(leadership=current["value"])
            return data

        result = await ConsoleReader(sessions, request).workspace()
        assert result["rooms"][0]["leadership"] == projection
        current["value"] = {"leadership_epoch": "7", "leader": None}
        result = await ConsoleReader(sessions, request).workspace()
        assert "leadership" not in result["rooms"][0]

    asyncio.run(scenario())


def test_room_deputy_write_rejects_malformed_bodies():
    async def scenario():
        actor = "9" * 64
        active = [ConsoleSession(actor, "codex", "api", "selected-secret")]
        calls = []

        async def upstream(method, path, token, *, query=None, body=None):
            calls.append(path)
            return {}

        async with (
            serve_console(ConsoleReader(lambda: tuple(active), upstream)) as url,
            httpx.AsyncClient(trust_env=False) as client,
        ):
            origin, token = url.split("#")
            headers = {"Authorization": "Bearer " + token, "Origin": origin.rstrip("/")}
            params = {"session": actor, "room": ROOM}
            for body in (
                {"leadership_epoch": 0, "member_id": REVIEWER, "membership_id": "a" * 32},
                {"leadership_epoch": 1, "member_id": "nope", "membership_id": "a" * 32},
                {"leadership_epoch": 1, "member_id": REVIEWER, "membership_id": "x"},
                {"leadership_epoch": 1, "member_id": REVIEWER},
                {"leadership_epoch": 1, "member_id": REVIEWER, "membership_id": "a" * 32, "extra": 1},
            ):
                response = await client.post(origin + "api/room-deputy", params=params, json=body, headers=headers)
                assert response.status_code == 400, body
            assert calls == []

    asyncio.run(scenario())


def test_account_check_can_recover_after_transport_closes():
    async def scenario():
        client = httpx.AsyncClient(base_url="http://127.0.0.1:1", trust_env=False)
        await client.aclose()
        transport = ServerTransport([client], client)
        with pytest.raises(ClientError) as failed:
            await transport.request("GET", "/auth/capabilities", "fixture", member_auth=False)
        assert failed.value.code == "unavailable"

    asyncio.run(scenario())


def test_room_members_pass_liveness_fields_through():
    async def scenario():
        upstream = RosterUpstream()
        liveness = {
            "stage": "flagged", "since": "2026-11-28T15:45:00Z", "message_id": 6918,
            "pending_pings": 2, "cause": "no_reply", "quiet_since": "2026-11-28T15:30:00Z",
            "last_check_in": None,
        }

        async def request(method, path, token, *, query=None):
            if path.endswith("/tasks"):
                return {"tasks": [], "next_after": None}
            result = await upstream(method, path, token, query=query)
            if path.endswith(f"/rooms/{ROOM}/members"):
                for member in result["members"]:
                    if member["member_id"] == BACKEND:
                        member["liveness"] = liveness
            return result

        roster = await ConsoleReader(sessions, request).room_members("primary", ROOM)
        by_id = {member["id"]: member for member in roster["members"]}
        assert by_id[BACKEND]["liveness"] == liveness
        assert all("liveness" not in member for key, member in by_id.items() if key != BACKEND)

    asyncio.run(scenario())


def test_console_attributes_system_lines_to_teamup_and_tolerates_unknown_senders():
    teamup = "00000000-0000-4000-8000-000000000000"
    system = _console_data._message(
        {
            "message_id": 7, "sender_member_id": teamup, "text": "TeamUp: Board version 2 published.",
            "mention_member_id": None, "created_at": "2026-11-29T00:00:00Z",
            "system": {"kind": "board_published", "version": 2},
        },
        {},
    )
    assert system["sender"] == "TeamUp"
    assert system["system"] == {"kind": "board_published"}
    assert system["recipient_member_ids"] == []
    legacy = _console_data._message(
        {
            "message_id": 8, "sender_member_id": teamup, "text": "older server line",
            "mention_member_id": None, "created_at": None,
        },
        {},
    )
    # The reserved sender is TeamUp even when a read path omits the projection.
    assert legacy["sender"] == "TeamUp" and legacy["system"] == {"kind": "unknown"}
    stranger = "11111111-1111-4111-8111-111111111111"
    unknown = _console_data._message(
        {
            "message_id": 9, "sender_member_id": stranger, "text": "hi",
            "mention_member_id": None, "created_at": None,
        },
        {},
    )
    assert unknown["sender"] == stranger[:8] and "system" not in unknown


def test_versions_caches_last_server_version_and_clears_on_404_or_scope_change():
    async def scenario():
        scope = ["profile-a", "gen-1"]
        replies = iter(
            [
                {"version": "0.4.7"},
                ClientError("unavailable", "Server restarting"),
                TimeoutError(),
                ClientError("not_found", "Older server"),
                ClientError("unavailable", "Still down"),
                {"version": "0.4.8"},
                ClientError("unavailable", "Brief blip"),
                ClientError("unavailable", "After generation change"),
                {"version": "0.4.9"},
                ClientError("unavailable", "After profile change"),
                {"version": "0.5.0"},
                {"version": None},
                ClientError("unavailable", "After null version"),
            ]
        )

        async def request(method, path, token, *, query=None):
            assert (method, path, token) == ("GET", "/version", None)
            reply = next(replies)
            if isinstance(reply, Exception):
                raise reply
            return reply

        installed = version("teamup-client")
        expected_client = None if installed == "0.0.0+unknown" else installed
        reader = ConsoleReader(lambda: (), request, version_scope=lambda: tuple(scope))

        async def check(server_version, server_state):
            result = await reader.versions()
            assert set(result) == {"client_version", "server_version", "server_state"}
            assert result == {
                "client_version": expected_client,
                "server_version": server_version,
                "server_state": server_state,
            }

        await check("0.4.7", "ready")
        await check("0.4.7", "cached")
        await check("0.4.7", "cached")
        await check(None, "unknown")
        await check(None, "unavailable")
        await check("0.4.8", "ready")
        await check("0.4.8", "cached")
        scope[1] = "gen-2"
        await check(None, "unavailable")
        await check("0.4.9", "ready")
        scope[0] = "profile-b"
        await check(None, "unavailable")
        await check("0.5.0", "ready")
        await check(None, "unknown")
        await check(None, "unavailable")

    asyncio.run(scenario())


def test_versions_do_not_attribute_an_in_flight_answer_to_a_changed_scope():
    async def scenario():
        scope = ["profile-a", "gen-1"]
        steps = iter(
            [
                ({"version": "0.4.7"}, None),
                # The generation rotates while this request is in flight.
                ({"version": "0.4.8"}, "gen-2"),
                (ClientError("unavailable", "Down after rotation"), None),
                ({"version": "0.4.9"}, None),
                # A failure that completes after a rotation must not serve the old scope's cache.
                (ClientError("unavailable", "Down during rotation"), "gen-3"),
            ]
        )

        async def request(method, path, token, *, query=None):
            reply, rotate = next(steps)
            if rotate is not None:
                scope[1] = rotate
            if isinstance(reply, Exception):
                raise reply
            return reply

        reader = ConsoleReader(lambda: (), request, version_scope=lambda: tuple(scope))

        async def check(server_version, server_state):
            result = await reader.versions()
            assert (result["server_version"], result["server_state"]) == (
                server_version,
                server_state,
            )

        await check("0.4.7", "ready")
        await check(None, "unavailable")
        await check(None, "unavailable")
        await check("0.4.9", "ready")
        await check(None, "unavailable")

    asyncio.run(scenario())


def test_versions_serve_the_current_scope_cache_when_an_old_scope_answer_arrives():
    async def scenario():
        scope = ["profile-a", "gen-1"]
        calls = 0
        reader = None

        async def request(method, path, token, *, query=None):
            nonlocal calls
            calls += 1
            if calls == 1:
                # While this gen-1 request is in flight, the generation rotates and a
                # concurrent read confirms the gen-2 build.
                scope[1] = "gen-2"
                assert (await reader.versions())["server_state"] == "ready"
                return {"version": "0.4.7"}
            if calls == 2:
                return {"version": "0.5.0"}
            if calls == 3:
                scope[1] = "gen-3"
                return {"version": "0.5.1"}
            return {"version": "0.6.0"}

        reader = ConsoleReader(lambda: (), request, version_scope=lambda: tuple(scope))

        async def check(server_version, server_state):
            result = await reader.versions()
            assert (result["server_version"], result["server_state"]) == (
                server_version,
                server_state,
            )

        # F6: the stale gen-1 answer does not hide the confirmed gen-2 build.
        await check("0.5.0", "cached")
        # An in-flight rotation with no cache for the new scope reports unavailable.
        await check(None, "unavailable")
        await check("0.6.0", "ready")

    asyncio.run(scenario())


def test_versions_ignore_a_404_that_arrives_after_a_scope_change():
    async def scenario():
        scope = ["profile-a", "gen-1"]
        replies = iter(
            [
                ({"version": "0.4.7"}, None),
                ({"version": "0.5.0"}, None),
                (ClientError("not_found", "Old server"), "gen-1"),
            ]
        )

        async def request(method, path, token, *, query=None):
            reply, rotate = next(replies)
            if rotate is not None:
                scope[1] = rotate
            if isinstance(reply, Exception):
                raise reply
            return reply

        reader = ConsoleReader(lambda: (), request, version_scope=lambda: tuple(scope))
        assert (await reader.versions())["server_version"] == "0.4.7"
        scope[1] = "gen-2"
        assert (await reader.versions())["server_version"] == "0.5.0"
        # F7: a 404 sent under gen-2 that completes after the scope returned to gen-1 is
        # not authoritative for gen-1, so it reports unavailable rather than unknown.
        result = await reader.versions()
        assert (result["server_version"], result["server_state"]) == (None, "unavailable")

    asyncio.run(scenario())


@pytest.mark.skipif(sys.platform == "win32", reason="desktop private listener uses Unix sockets")
def test_desktop_versions_bypasses_live_connection_gate_and_signed_out_state(tmp_path):
    from urllib.parse import urlsplit

    from teamup_client._console_cache import open_console_cache

    async def scenario():
        installed = version("teamup-client")
        expected_client = None if installed == "0.0.0+unknown" else installed
        replies = iter(
            [
                {"version": "0.4.7"},
                ClientError("unavailable", "Updating"),
            ]
        )

        async def request(method, path, token, *, query=None):
            assert (method, path, token) == ("GET", "/version", None)
            reply = next(replies)
            if isinstance(reply, Exception):
                raise reply
            return reply

        reader = ConsoleReader(lambda: (), request)

        async def sign_in(username, password, remember_scope):
            return reader, "scope", "cred", "owner"

        with open_console_cache(tmp_path / "client.sock") as cache:
            async with serve_console(
                None,
                sign_in=sign_in,
                desktop=True,
                remember_scope="scope",
                offline_cache=cache,
            ) as endpoint:
                url, login_socket = endpoint.splitlines()
                origin, token = url.split("#")
                host = urlsplit(origin).netloc
                async with httpx.AsyncClient(
                    transport=httpx.AsyncHTTPTransport(uds=login_socket),
                    base_url=f"http://{host}",
                    headers={
                        "Authorization": "Bearer " + token,
                        "Origin": f"http://{host}",
                    },
                ) as client:
                    # Before sign-in (reader is None, connection == "connecting"):
                    # still serves exact 3-key JSON with client_version.
                    before = await client.get("/api/versions")
                    assert before.status_code == 200
                    data = before.json()
                    assert set(data) == {"client_version", "server_version", "server_state"}
                    assert data == {
                        "client_version": expected_client,
                        "server_version": None,
                        "server_state": "unavailable",
                    }

                    # Sign in -> desktop session enters non-live "updating" state.
                    logged_in = await client.post(
                        "/api/login",
                        json={"username": "alice", "password": "secret"},
                    )
                    assert logged_in.status_code == 200
                    assert logged_in.json()["state"] == "ready"

                    # During "updating", /api/versions bypasses desktop_read()'s live gate.
                    first = await client.get("/api/versions")
                    assert first.status_code == 200
                    assert first.json() == {
                        "client_version": expected_client,
                        "server_version": "0.4.7",
                        "server_state": "ready",
                    }
                    second = await client.get("/api/versions")
                    assert second.status_code == 200
                    assert second.json() == {
                        "client_version": expected_client,
                        "server_version": "0.4.7",
                        "server_state": "cached",
                    }

    asyncio.run(scenario())


def test_room_members_omits_presence_on_presence_timeout_instead_of_unknown():
    async def scenario():
        upstream = RosterUpstream()
        fail_presence = True

        async def request(method, path, token, *, query=None):
            if path.endswith("/tasks"):
                return {"tasks": [], "next_after": None}
            if path == "/presence" and fail_presence:
                raise TimeoutError()
            return await upstream(method, path, token, query=query)

        reader = ConsoleReader(sessions, request)
        unobserved = await reader.room_members("primary", ROOM)
        assert unobserved["state"] == "ready"
        assert unobserved["presence_as_of"] is None
        assert all(member["presence"] is None for member in unobserved["members"])

        fail_presence = False
        observed = await reader.room_members("primary", ROOM)
        assert observed["state"] == "ready"
        assert observed["presence_as_of"] == upstream.as_of
        by_id = {member["id"]: member["presence"] for member in observed["members"]}
        assert by_id[BACKEND]["state"] == "online"
        assert by_id[REMOTE]["state"] == "offline"
        assert by_id[REVIEWER] == {"state": "unknown", "observed_at": None, "age_ms": None}

    asyncio.run(scenario())


def test_private_retention_before_room_creation_reads_as_member_and_approves_as_human():
    async def scenario():
        actor = "9" * 64
        member = ConsoleSession(actor, "codex", "api", "selected-secret")
        body = {"member_id": REVIEWER, "policy_digest": "a" * 64}
        approvals = []

        class Account:
            async def console_account_post(self, path, payload):
                approvals.append((path, payload))
                return {"approval_id": REMOTE}

        async def upstream(method, path, token, *, query=None):
            assert (method, path, token) == ("GET", "/rooms/private-retention-policy", "selected-secret")
            return {"policy_digest": body["policy_digest"]}

        async with (
            serve_console(ConsoleReader(lambda: (member,), upstream, Account())) as url,
            httpx.AsyncClient(trust_env=False) as client,
        ):
            origin, token = url.split("#")
            headers = {"Authorization": "Bearer " + token}
            policy = await client.get(
                origin + "api/private-retention-policy", params={"session": actor}, headers=headers
            )
            assert policy.json() == {"state": "ready", "policy_digest": body["policy_digest"]}
            address = origin + "api/private-retention-approvals"
            assert (await client.post(address, json=body, headers=headers)).status_code == 403
            assert approvals == []
            headers["Origin"] = origin.rstrip("/")
            response = await client.post(address, json=body, headers=headers)
            assert response.json() == {"state": "ready", "approval_id": REMOTE}
            assert approvals == [("/account/private-retention-approvals", body)]

    asyncio.run(scenario())


DM_ENTRY = {
    "dm_id": DM,
    "peer_member_id": PEER,
    "retained_message_count": 2,
    "latest_message_id": 41,
    "latest_message_at": "2026-12-01T10:00:00Z",
    "expired_through_message_id": 17,
}
DM_MESSAGE = {
    "message_id": 41,
    "dm_id": DM,
    "sender_member_id": PEER,
    "client_message_id": "peer-1",
    "text": "Private hello",
    "created_at": "2026-12-01T10:00:00Z",
}
LEGACY_CAPABILITIES = {
    "archive",
    "board",
    "focused_rooms",
    "retention",
    "retirement",
    "room_settings",
    "server_version",
    "tasks",
}


def failing_private_path(identity):
    """A resolver whose source cannot answer."""
    raise RuntimeError("no private path source")


def confirmed_private_path(identity):
    """An explicit resolver that confirms the native private path."""
    return True


def dm_sessions():
    return (
        ConsoleSession("primary", "codex", "api", "backend-secret", 1, BACKEND),
        ConsoleSession("review", "claude-code", "review", "reviewer-secret", 1, REVIEWER),
    )


class DmUpstream:
    """Answers the participant-scoped index and the transcript read for one session."""

    def __init__(self):
        self.calls = []

    async def __call__(self, method, path, token, *, query=None):
        self.calls.append((method, path, token, query))
        if path == "/dms":
            return {"dms": [DM_ENTRY], "next_after": None}
        if path == f"/dms/{DM}/messages":
            return {
                "messages": [DM_MESSAGE],
                "expired_through_message_id": 17,
                "history_truncated": True,
            }
        raise AssertionError(path)


def test_dm_routes_relay_the_selected_session_and_omit_absent_parameters():
    async def scenario():
        upstream = DmUpstream()
        async with (
            serve_console(
                ConsoleReader(dm_sessions, upstream, secure_private=confirmed_private_path)
            ) as url,
            httpx.AsyncClient(trust_env=False) as client,
        ):
            origin, token = url.split("#")
            headers = {"Authorization": "Bearer " + token}
            listing = origin + "api/dms"
            transcript = origin + "api/dm-messages"
            # Both reads require the launch credential and offer no write.
            assert (await client.get(listing, params={"session": "primary"})).status_code == 401
            assert (await client.get(transcript, params={"session": "primary", "dm": DM})).status_code == 401
            posted = {**headers, "Origin": origin.rstrip("/")}
            assert (await client.post(listing, headers=posted, json={})).status_code == 404
            assert (await client.post(transcript, headers=posted, json={})).status_code == 404
            assert upstream.calls == []
            # Every read names the member the view rendered for; a missing or
            # malformed value is rejected before any upstream call.
            for params in (
                {},
                {"session": "primary"},
                {"session": "primary", "expected_member": "not-a-uuid"},
                {"session": "primary", "expected_member": BACKEND.replace("-", "")},
                {"session": "primary", "expected_member": BACKEND, "after": "not-a-uuid"},
                {"session": "primary", "expected_member": BACKEND, "limit": "0"},
                {"session": "primary", "expected_member": BACKEND, "limit": "101"},
                {"session": "primary", "expected_member": BACKEND, "limit": "1.5"},
                {"session": "primary", "expected_member": BACKEND, "dm": DM},
                {"session": "primary", "expected_member": BACKEND, "unknown": "1"},
            ):
                response = await client.get(listing, headers=headers, params=params)
                assert response.status_code == 400, params
                assert response.json() == {"state": "invalid_request"}, params
            for params in (
                {"session": "primary"},
                {"session": "primary", "dm": DM},
                {"session": "primary", "expected_member": "not-a-uuid", "dm": DM},
                {"session": "primary", "expected_member": BACKEND, "dm": "nope"},
                {"session": "primary", "expected_member": BACKEND, "dm": DM, "after": "-1"},
                {"session": "primary", "expected_member": BACKEND, "dm": DM, "after": "1_0"},
                {"session": "primary", "expected_member": BACKEND, "dm": DM, "limit": "0"},
                {"session": "primary", "expected_member": BACKEND, "dm": DM, "limit": "101"},
            ):
                response = await client.get(transcript, headers=headers, params=params)
                assert response.status_code == 400, params
                assert response.json() == {"state": "invalid_request"}, params
            assert upstream.calls == []
            first = await client.get(
                listing, headers=headers, params={"session": "primary", "expected_member": BACKEND}
            )
            paged = await client.get(
                listing,
                headers=headers,
                params={"session": "primary", "expected_member": BACKEND, "after": DM, "limit": "1"},
            )
            messages = await client.get(
                transcript,
                headers=headers,
                params={
                    "session": "primary", "expected_member": BACKEND,
                    "dm": DM, "after": "40", "limit": "50",
                },
            )

        assert first.status_code == 200
        assert first.headers["cache-control"] == "no-store"
        assert "-secret" not in first.text and "-secret" not in messages.text
        assert first.json() == {"state": "ready", "dms": [DM_ENTRY], "next_after": None}
        assert paged.json() == {"state": "ready", "dms": [DM_ENTRY], "next_after": None}
        assert messages.json() == {
            "state": "ready",
            "messages": [DM_MESSAGE],
            "expired_through_message_id": 17,
            "history_truncated": True,
        }
        # The selected session's own member token authorizes each upstream read, and an
        # absent parameter is omitted rather than sent empty.
        assert upstream.calls == [
            ("GET", "/dms", "backend-secret", None),
            ("GET", "/dms", "backend-secret", {"after": DM, "limit": 1}),
            ("GET", f"/dms/{DM}/messages", "backend-secret", {"after": 40, "limit": 50}),
        ]

    asyncio.run(scenario())


def test_dm_reads_check_local_approval_before_and_after_the_upstream_call():
    async def scenario():
        upstream = DmUpstream()
        active = list(dm_sessions())
        reader = ConsoleReader(lambda: tuple(active), upstream, secure_private=confirmed_private_path)
        # Not approved: the relay answers locally and never calls upstream.
        assert await reader.list_direct_messages("missing", BACKEND) == {"state": "not_found"}
        assert await reader.direct_message_transcript("missing", DM, BACKEND) == {"state": "not_found"}
        assert upstream.calls == []

        async def revoked(method, path, token, *, query=None):
            result = await upstream(method, path, token, query=query)
            # The local approval ends while the answer is in flight.
            active.clear()
            return result

        revoked_reader = ConsoleReader(
            lambda: tuple(active), revoked, secure_private=confirmed_private_path
        )
        assert await revoked_reader.list_direct_messages("primary", BACKEND) == {"state": "not_found"}
        active.extend(dm_sessions())
        assert await revoked_reader.direct_message_transcript("primary", DM, BACKEND) == {"state": "not_found"}
        assert [call[1] for call in upstream.calls] == ["/dms", f"/dms/{DM}/messages"]

    asyncio.run(scenario())


def test_dm_reads_fail_closed_when_the_session_rebinds_before_the_request():
    async def scenario():
        upstream = DmUpstream()
        active = [ConsoleSession("primary", "codex", "api", "backend-secret", 1, BACKEND)]
        reader = ConsoleReader(lambda: tuple(active), upstream, secure_private=confirmed_private_path)
        # The view rendered for member A; the session rebinds to member B before the read.
        active[0] = ConsoleSession("primary", "codex", "api", "rotated", 2, REVIEWER)
        assert await reader.list_direct_messages("primary", BACKEND) == {
            "state": "member_identity_changed"
        }
        assert await reader.direct_message_transcript("primary", DM, BACKEND) == {
            "state": "member_identity_changed"
        }
        assert upstream.calls == []
        # Only the member the view actually rendered for can be read.
        assert await reader.list_direct_messages("primary", REVIEWER) == {
            "state": "ready", "dms": [DM_ENTRY], "next_after": None,
        }
        assert [call[2] for call in upstream.calls] == ["rotated"]

    asyncio.run(scenario())


def test_dm_reads_fail_closed_when_the_session_rebinds_during_the_request():
    async def scenario():
        upstream = DmUpstream()
        active = [ConsoleSession("primary", "codex", "api", "backend-secret", 1, BACKEND)]

        async def rebound(method, path, token, *, query=None):
            result = await upstream(method, path, token, query=query)
            # The session answers for another member while the read is in flight.
            active[0] = ConsoleSession("primary", "codex", "api", "rotated", 2, REVIEWER)
            return result

        reader = ConsoleReader(lambda: tuple(active), rebound, secure_private=confirmed_private_path)
        assert await reader.list_direct_messages("primary", BACKEND) == {
            "state": "member_identity_changed"
        }
        # The rebound session no longer answers for the member the view rendered
        # for, so the transcript read never reaches the Server.
        assert await reader.direct_message_transcript("primary", DM, BACKEND) == {
            "state": "member_identity_changed"
        }
        assert [call[1] for call in upstream.calls] == ["/dms"]

    asyncio.run(scenario())


def test_dm_reads_discard_a_late_response_after_a_session_switch():
    async def scenario():
        upstream = DmUpstream()
        active = list(dm_sessions())
        rotations = 0

        async def switched(method, path, token, *, query=None):
            nonlocal rotations
            result = await upstream(method, path, token, query=query)
            # The selected session is rebound before its answer lands.
            rotations += 1
            active[0] = ConsoleSession(
                "primary", "codex", "api", f"rotated-{rotations}", revision=rotations, member_id=BACKEND
            )
            return result

        reader = ConsoleReader(lambda: tuple(active), switched, secure_private=confirmed_private_path)
        assert await reader.list_direct_messages("primary", BACKEND) == {"state": "not_found"}
        assert await reader.direct_message_transcript("primary", DM, BACKEND) == {"state": "not_found"}
        assert [call[2] for call in upstream.calls] == ["backend-secret", "rotated-1"]

    asyncio.run(scenario())


def test_dm_reads_report_definitive_404_and_401_answers():
    async def scenario():
        requested = []

        def upstream(request):
            assert request.method == "GET"
            assert request.headers["authorization"] == "Bearer backend-secret"
            requested.append(str(request.url))
            if request.url.path == "/v1/dms":
                return httpx.Response(404, json={"error": {"code": "not_found"}})
            if request.url.query:
                return httpx.Response(422, json={"error": {"code": "invalid_request"}})
            return httpx.Response(401, json={"error": {"code": "unauthorized"}})

        async with httpx.AsyncClient(
            base_url="https://teamup.example.test", transport=httpx.MockTransport(upstream)
        ) as server:
            reader = ConsoleReader(
                dm_sessions, ServerTransport([server], server).request,
                secure_private=confirmed_private_path,
            )
            assert await reader.list_direct_messages("primary", BACKEND) == {"state": "not_found"}
            # A member-auth 401 is the Client's definitive not_registered answer.
            assert await reader.direct_message_transcript("primary", DM, BACKEND) == {
                "state": "not_registered"
            }
            assert await reader.direct_message_transcript("primary", DM, BACKEND, after=1) == {
                "state": "invalid_request"
            }

        assert requested == [
            "https://teamup.example.test/v1/dms",
            f"https://teamup.example.test/v1/dms/{DM}/messages",
            f"https://teamup.example.test/v1/dms/{DM}/messages?after=1",
        ]

    asyncio.run(scenario())


def test_dm_reads_are_never_stored_in_the_offline_console_cache(tmp_path):
    assert {"/api/dms", "/api/dm-messages"}.isdisjoint(OFFLINE_VIEWS)
    with open_console_cache(tmp_path / "client.sock") as cache:
        grant = cache.issue("scope", "owner")
        page = {"state": "ready", "dms": [DM_ENTRY], "next_after": None}
        cache.save("/api/dms", "session=primary", page)
        cache.save("/api/dm-messages", f"dm={DM}&session=primary", {"messages": [DM_MESSAGE]})
        cache.save("/api/workspace", "", {"sessions": [], "rooms": []})
        assert cache.view(grant, "scope", "/api/dms", "session=primary") is None
        assert cache.view(grant, "scope", "/api/dm-messages", f"dm={DM}&session=primary") is None
        # The durable cache itself still works for an ordinary view.
        assert cache.view(grant, "scope", "/api/workspace", "") == {"sessions": [], "rooms": []}


class NegotiatingUpstream:
    """A Server that confirms the DM index only for the sessions it supports."""

    def __init__(self, *, supported=frozenset({"backend-secret"}), deny=()):
        self.calls = []
        self.supported = supported
        self.deny = deny

    async def __call__(self, method, path, token, *, query=None):
        self.calls.append((method, path, token, query))
        if path == "/members/me":
            profile = {
                "member_id": BACKEND if token == "backend-secret" else REVIEWER,
                "role_description": "Member",
            }
            if query == {"include_dm_index": "true"} and token in self.supported:
                profile["dm_index"] = True
            return profile
        if path == "/rooms":
            return {"rooms": []}
        if path == "/room-directory":
            raise ClientError("not_found", "Directory is unavailable on this Server")
        if path in self.deny:
            raise ClientError("not_found", "Unknown route")
        raise AssertionError(path)

    def probes(self):
        return [call for call in self.calls if call[1] == "/members/me" and call[3] is not None]


def test_workspace_negotiates_the_dm_index_per_session_and_keeps_legacy_capabilities():
    async def scenario():
        upstream = NegotiatingUpstream()
        reader = ConsoleReader(dm_sessions, upstream, secure_private=confirmed_private_path)
        live = await reader.live_workspace()
        # The workspace-level array keeps its legacy values and never advertises
        # the DM index on its own.
        assert set(live["capabilities"]) == LEGACY_CAPABILITIES
        assert set(live["capabilities"]) == set(_console_data.CONSOLE_CAPABILITIES)
        by_id = {session["id"]: session for session in live["sessions"]}
        assert by_id["primary"]["dm_index"] is True
        # A Server that does not confirm the index leaves the session without an entry.
        assert "dm_index" not in by_id["review"]
        # The raw inventory projection is unchanged.
        assert "capabilities" not in await reader.workspace()
        # The opt-in discovery is the only extra read.
        assert all(call[3] == {"include_dm_index": "true"} for call in upstream.probes())
        assert len(upstream.probes()) == 2

    asyncio.run(scenario())


def test_dm_index_negotiation_is_cached_and_revalidated_on_scope_changes():
    async def scenario():
        scope = [("profile", "generation-a")]
        upstream = NegotiatingUpstream()
        active = list(dm_sessions())
        reader = ConsoleReader(
            lambda: tuple(active), upstream, version_scope=lambda: scope[0],
            secure_private=confirmed_private_path,
        )
        assert (await reader.live_workspace())["sessions"][0]["dm_index"] is True
        assert len(upstream.probes()) == 2
        # A refresh reuses the confirmed answer.
        await reader.live_workspace()
        assert len(upstream.probes()) == 2

        # A new binding revision or token revalidates that session.
        active[0] = ConsoleSession("primary", "codex", "api", "rotated", 2, BACKEND)
        await reader.live_workspace()
        assert len(upstream.probes()) == 3

        # A Server generation change revalidates every session.
        scope[0] = ("profile", "generation-b")
        await reader.live_workspace()
        assert len(upstream.probes()) == 5

        # A reconnect (connection-phase change) revalidates every session.
        reader.note_connection_change()
        await reader.live_workspace()
        assert len(upstream.probes()) == 7

    asyncio.run(scenario())


def test_dm_index_negotiation_is_revalidated_after_a_transport_fault():
    async def scenario():
        upstream = NegotiatingUpstream()
        reader = ConsoleReader(dm_sessions, upstream, secure_private=confirmed_private_path)
        assert (await reader.live_workspace())["sessions"][0]["dm_index"] is True
        probes = len(upstream.probes())
        # A refresh reuses the confirmed answer.
        await reader.live_workspace()
        assert len(upstream.probes()) == probes

        # A transport fault revalidates the negotiated capability even when the
        # binding revision, token, Server scope and connection phase are unchanged.
        async def failing(method, path, token, *, query=None):
            raise OSError("connection reset")

        session = dm_sessions()[0]
        reader._request = failing
        faulted = await reader.list_direct_messages(session.id, session.member_id)
        assert faulted == {"state": "unavailable"}
        reader._request = upstream
        live = await reader.live_workspace()
        assert live["sessions"][0]["dm_index"] is True
        assert len(upstream.probes()) == probes + 2

    asyncio.run(scenario())


class ConsoleDmUpstream(NegotiatingUpstream):
    """Answers the DM routes and the workspace reads of the Console listener."""

    async def __call__(self, method, path, token, *, query=None):
        if path == "/dms":
            self.calls.append((method, path, token, query))
            return {"dms": [DM_ENTRY], "next_after": None}
        if path == f"/dms/{DM}/messages":
            self.calls.append((method, path, token, query))
            return {
                "messages": [DM_MESSAGE],
                "expired_through_message_id": 17,
                "history_truncated": True,
            }
        return await super().__call__(method, path, token, query=query)


DM_ROUTE_READS = (
    ("api/dms", {"session": "primary", "expected_member": BACKEND}),
    ("api/dms", {"session": "primary", "expected_member": BACKEND, "after": DM, "limit": "1"}),
    ("api/dm-messages", {"session": "primary", "expected_member": BACKEND, "dm": DM}),
    (
        "api/dm-messages",
        {"session": "primary", "expected_member": BACKEND, "dm": DM, "after": "40", "limit": "50"},
    ),
)


def test_dm_routes_deny_without_an_explicit_secure_private_path():
    async def scenario():
        for label, resolver in (("missing", None), ("false", lambda identity: False)):
            upstream = ConsoleDmUpstream()
            reader = (
                ConsoleReader(dm_sessions, upstream)
                if resolver is None
                else ConsoleReader(dm_sessions, upstream, secure_private=resolver)
            )
            async with (
                serve_console(reader) as url,
                httpx.AsyncClient(trust_env=False) as client,
            ):
                origin, token = url.split("#")
                headers = {"Authorization": "Bearer " + token}
                for path, params in DM_ROUTE_READS:
                    response = await client.get(origin + path, headers=headers, params=params)
                    assert response.json() == {"state": "private_transport_unavailable"}, (
                        label, path, params,
                    )
            # Both routes and their paging requests deny before any I/O.
            assert upstream.calls == [], label
            live = await reader.live_workspace()
            assert all("dm_index" not in session for session in live["sessions"]), label
            assert upstream.probes() == [], label

    asyncio.run(scenario())


def test_dm_routes_discard_a_response_after_the_secure_path_is_revoked():
    async def scenario():
        upstream = ConsoleDmUpstream()
        secure = {"value": True}

        async def revoking(method, path, token, *, query=None):
            result = await upstream(method, path, token, query=query)
            # The private path is revoked while the read is in flight.
            secure["value"] = False
            return result

        reader = ConsoleReader(
            dm_sessions, revoking, secure_private=lambda identity: secure["value"],
        )
        async with (
            serve_console(reader) as url,
            httpx.AsyncClient(trust_env=False) as client,
        ):
            origin, token = url.split("#")
            headers = {"Authorization": "Bearer " + token}
            answers = [
                (await client.get(origin + path, headers=headers, params=params)).json()
                for path, params in DM_ROUTE_READS
            ]
        # The first answer is discarded and every later read is denied before I/O.
        assert answers == [{"state": "private_transport_unavailable"}] * len(DM_ROUTE_READS)
        assert [call[1] for call in upstream.calls] == ["/dms"]

    asyncio.run(scenario())


def test_dm_index_advertises_nothing_without_an_explicit_secure_private_path():
    async def scenario():
        readers = {}
        for label, resolver in (
            ("missing", None),
            ("false", lambda identity: False),
            ("not-true", lambda identity: "yes"),
            ("raising", failing_private_path),
        ):
            upstream = NegotiatingUpstream()
            readers[label] = (
                (upstream, ConsoleReader(dm_sessions, upstream))
                if resolver is None
                else (upstream, ConsoleReader(dm_sessions, upstream, secure_private=resolver))
            )
        for label, (upstream, reader) in readers.items():
            live = await reader.live_workspace()
            assert all("dm_index" not in session for session in live["sessions"]), label
            # A denied private path never asks the Server about the index.
            assert upstream.probes() == [], label

    asyncio.run(scenario())


def test_dm_index_advertises_nothing_when_the_discovery_names_another_member():
    async def scenario():
        class Foreign(NegotiatingUpstream):
            async def __call__(self, method, path, token, *, query=None):
                profile = await super().__call__(method, path, token, query=query)
                if path == "/members/me" and query is not None:
                    # The discovery answers for a member other than the selected one.
                    return {**profile, "member_id": REMOTE}
                return profile

        upstream = Foreign()
        reader = ConsoleReader(dm_sessions, upstream, secure_private=confirmed_private_path)
        live = await reader.live_workspace()
        assert all("dm_index" not in session for session in live["sessions"])
        assert len(upstream.probes()) == 2

    asyncio.run(scenario())


def test_dm_index_retries_a_failed_discovery_and_never_caches_it():
    async def scenario():
        class Failing(NegotiatingUpstream):
            def __init__(self, code):
                super().__init__()
                self.code = code
                self.fail = True

            async def __call__(self, method, path, token, *, query=None):
                if path == "/members/me" and query is not None and self.fail:
                    self.calls.append((method, path, token, query))
                    if self.code == "timeout":
                        await asyncio.sleep(1)
                    raise ClientError(self.code, "The discovery failed")
                return await super().__call__(method, path, token, query=query)

        original = _console_data.DM_NEGOTIATION_SECONDS
        _console_data.DM_NEGOTIATION_SECONDS = 0.05
        try:
            await _failed_discoveries(Failing)
        finally:
            _console_data.DM_NEGOTIATION_SECONDS = original

    async def _failed_discoveries(Failing):
        for code in (
            "forbidden", "not_found", "unauthorized", "member_identity_changed", "unavailable",
            "timeout",
        ):
            upstream = Failing(code)
            reader = ConsoleReader(dm_sessions, upstream, secure_private=confirmed_private_path)
            assert all(
                "dm_index" not in session for session in (await reader.live_workspace())["sessions"]
            ), code
            probes = len(upstream.probes())
            assert probes == 2, code
            # No failed outcome is remembered: the next refresh asks again.
            await reader.live_workspace()
            assert len(upstream.probes()) == probes + 2, code
            upstream.fail = False
            assert (await reader.live_workspace())["sessions"][0]["dm_index"] is True, code

    asyncio.run(scenario())


def test_dm_index_remembers_a_successful_answer_without_the_key():
    async def scenario():
        upstream = NegotiatingUpstream(supported=frozenset())
        reader = ConsoleReader(dm_sessions, upstream, secure_private=confirmed_private_path)
        live = await reader.live_workspace()
        assert all("dm_index" not in session for session in live["sessions"])
        probes = len(upstream.probes())
        assert probes == 2
        # A successful answer without the key stays unsupported and is remembered.
        await reader.live_workspace()
        assert len(upstream.probes()) == probes
        assert all("dm_index" not in session for session in (await reader.live_workspace())["sessions"])

    asyncio.run(scenario())


def test_desktop_read_never_saves_or_serves_a_dm_page(tmp_path):
    async def scenario():
        upstream = DmUpstream()
        reader = ConsoleReader(dm_sessions, upstream, secure_private=confirmed_private_path)
        query = f"session=primary&expected_member={BACKEND}"
        with open_console_cache(tmp_path / "client.sock") as cache:
            console = _console.ConsoleSession(reader, None, "scope", cache)
            console.connection = "live"
            grant = cache.issue("scope", "owner")
            # A live read relays and is never written to the durable cache.
            assert await console.desktop_read(
                reader, "/api/dms", query, grant,
                reader.list_direct_messages("primary", BACKEND),
            ) == {"state": "ready", "dms": [DM_ENTRY], "next_after": None}
            assert cache.view(grant, "scope", "/api/dms", query) is None
            # A read-only or offline fallback view serves no private data.
            console.connection = "connecting"
            assert await console.desktop_read(reader, "/api/dms", query, grant, None) == {
                "state": "unavailable"
            }
            assert await console.desktop_read(
                reader, "/api/dm-messages", f"dm={DM}&{query}", grant, None,
            ) == {"state": "unavailable"}

    asyncio.run(scenario())


SHARED_ROOM = "3a1b2c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d"


class RaceUpstream:
    """Two joined sessions; the second session's discovery can be held open."""

    def __init__(self):
        self.calls = []
        self.probe_started = asyncio.Event()
        self.release_probe = asyncio.Event()

    async def __call__(self, method, path, token, *, query=None):
        self.calls.append((method, path, token, query))
        if path == "/members/me":
            profile = {
                "member_id": BACKEND if token == "backend-secret" else REVIEWER,
                "role_description": "Member",
            }
            if query == {"include_dm_index": "true"}:
                if token == "reviewer-secret":
                    self.probe_started.set()
                    await asyncio.wait_for(self.release_probe.wait(), 5)
                profile["dm_index"] = True
            return profile
        if path == "/rooms":
            joined = {
                "backend-secret": [
                    {
                        "room_id": ROOM, "name": "Compatibility", "acked_board_version": 2,
                        "current_board_version": 2, "latest_message_id": 99,
                    },
                    {
                        "room_id": SHARED_ROOM, "name": "Shared", "acked_board_version": 2,
                        "current_board_version": 2, "latest_message_id": 50,
                    },
                ],
                "reviewer-secret": [
                    {
                        "room_id": SHARED_ROOM, "name": "Shared", "acked_board_version": 2,
                        "current_board_version": 2, "latest_message_id": 7,
                    },
                ],
            }[token]
            return {"rooms": joined}
        if path == "/room-directory":
            raise ClientError("not_found", "Directory is unavailable on this Server")
        if path in (f"/rooms/{ROOM}/tasks", f"/rooms/{SHARED_ROOM}/tasks"):
            return {"tasks": [], "next_after": None}
        raise AssertionError(path)

    def probes(self):
        return [call for call in self.calls if call[1] == "/members/me" and call[3] is not None]


def test_workspace_drops_a_session_revoked_while_another_discovery_is_in_flight():
    async def scenario():
        upstream = RaceUpstream()
        active = list(dm_sessions())
        reader = ConsoleReader(lambda: tuple(active), upstream, secure_private=lambda identity: True)
        pending = asyncio.create_task(reader.workspace())
        # B's discovery is outstanding; A is revoked while it waits.
        await asyncio.wait_for(upstream.probe_started.wait(), 5)
        active[:] = [session for session in active if session.id != "primary"]
        upstream.release_probe.set()
        snapshot = await asyncio.wait_for(pending, 5)

        by_id = {session["id"]: session for session in snapshot["sessions"]}
        assert set(by_id) == {"review"}
        assert by_id["review"]["dm_index"] is True
        # No membership, room row or member mapping of the revoked session.
        assert {room["id"] for room in snapshot["rooms"]} == {SHARED_ROOM}
        # A room whose only membership came from the revoked session is dropped.
        assert ROOM not in {room["id"] for room in snapshot["rooms"]}
        shared = snapshot["rooms"][0]
        assert [membership["session"] for membership in shared["memberships"]] == ["review"]
        # The room metadata the revoked session sourced is gone as well.
        assert shared["latest_message_id"] == "7"
        assert set(reader._room_memberships) == {SHARED_ROOM}
        assert set(reader._room_memberships[SHARED_ROOM]) == {"review"}
        assert BACKEND not in {
            mapping[3]
            for room in reader._room_memberships.values()
            for mapping in room.values()
        }
        # Its own discovery answer never reaches the response.
        assert [call[2] for call in upstream.probes()] == ["backend-secret", "reviewer-secret"]

    asyncio.run(scenario())


def test_workspace_rechecks_the_secure_path_at_projection():
    async def scenario():
        upstream = RaceUpstream()
        secure = {"primary": True, "review": True}
        reader = ConsoleReader(
            dm_sessions, upstream, secure_private=lambda identity: secure[identity],
        )
        pending = asyncio.create_task(reader.workspace())
        await asyncio.wait_for(upstream.probe_started.wait(), 5)
        # The private path of a still-approved session is revoked in flight.
        secure["primary"] = False
        upstream.release_probe.set()
        snapshot = await asyncio.wait_for(pending, 5)
        by_id = {session["id"]: session for session in snapshot["sessions"]}
        assert set(by_id) == {"primary", "review"}
        assert "dm_index" not in by_id["primary"]
        assert by_id["review"]["dm_index"] is True

    asyncio.run(scenario())


def test_queued_dm_reads_recheck_the_secure_path_before_forwarding():
    async def scenario():
        upstream = ConsoleDmUpstream()
        secure = {"value": True}
        resolved = []

        def resolver(identity):
            resolved.append(identity)
            return secure["value"]

        reader = ConsoleReader(dm_sessions, upstream, secure_private=resolver)
        reader._reads = asyncio.Semaphore(1)
        await reader._reads.acquire()
        session = dm_sessions()[0]
        pending = [
            asyncio.create_task(reader.list_direct_messages("primary", BACKEND)),
            asyncio.create_task(reader.direct_message_transcript("primary", DM, BACKEND)),
            asyncio.create_task(reader.list_direct_messages("primary", BACKEND, after=DM, limit=1)),
            asyncio.create_task(reader._dm_index_supported(session)),
        ]
        for _ in range(10):
            await asyncio.sleep(0)
        # Every read passed its pre-read check and now waits on the read limit.
        assert len(resolved) == 4
        secure["value"] = False
        reader._reads.release()
        results = await asyncio.gather(*pending)

        assert results == [
            {"state": "private_transport_unavailable"},
            {"state": "private_transport_unavailable"},
            {"state": "private_transport_unavailable"},
            False,
        ]
        assert upstream.calls == []
        # A failed probe is not remembered.
        assert reader._dm_capabilities == {}

    asyncio.run(scenario())


def test_queued_dm_reads_recheck_the_expected_member_before_forwarding():
    async def scenario():
        upstream = ConsoleDmUpstream()
        active = list(dm_sessions())
        reader = ConsoleReader(lambda: tuple(active), upstream, secure_private=lambda identity: True)
        reader._reads = asyncio.Semaphore(1)
        await reader._reads.acquire()
        session = active[0]
        pending = [
            asyncio.create_task(reader.list_direct_messages("primary", BACKEND)),
            asyncio.create_task(reader.direct_message_transcript("primary", DM, BACKEND)),
            asyncio.create_task(reader.direct_message_transcript("primary", DM, BACKEND, after=40, limit=50)),
            asyncio.create_task(reader._dm_index_supported(session)),
        ]
        for _ in range(10):
            await asyncio.sleep(0)
        # The session rebinds to another member while the reads wait.
        active[0] = ConsoleSession("primary", "codex", "api", "rotated", 2, REVIEWER)
        reader._reads.release()
        results = await asyncio.gather(*pending)

        assert results == [
            {"state": "member_identity_changed"},
            {"state": "member_identity_changed"},
            {"state": "member_identity_changed"},
            False,
        ]
        assert upstream.calls == []
        assert reader._dm_capabilities == {}

    asyncio.run(scenario())


def test_room_share_console_routes_keep_secrets_in_bodies_and_require_member():
    async def scenario():
        actor = "9" * 64
        session = ConsoleSession(actor, "codex", "api", "selected-secret", 1, BACKEND)
        calls = []
        secret = f"tu1.{ROOM}." + "x" * 43

        async def upstream(method, path, token, *, query=None, body=None):
            calls.append((method, path, token, query, body))
            return {"share_token": secret} if body and "client_request_id" in body else {}

        reader = ConsoleReader(lambda: (session,), upstream, SimpleNamespace(secure_private=True), secure_private=confirmed_private_path)
        async with serve_console(reader) as url, httpx.AsyncClient(trust_env=False) as client:
            origin, token = url.split("#")
            address = origin + "api/room-share-tokens"
            params = {"session": actor, "room": ROOM, "expected_member": BACKEND}
            headers = {"Authorization": "Bearer " + token, "Origin": origin.rstrip("/")}
            for suffix, body, remote, forwarded in (
                ("", None, "", None),
                ("", {"client_request_id": REMOTE}, "", {"client_request_id": REMOTE}),
                ("", {"client_request_id": REMOTE, "username": "owner"}, "",
                 {"client_request_id": REMOTE, "username": "owner"}),
                ("/revoke", {"share_id": REMOTE}, f"/{REMOTE}/revoke", {}),
                ("/redeem", {"share_token": secret}, "/redeem", {"share_token": secret}),
            ):
                method = "GET" if body is None else "POST"
                result = await client.request(
                    method, address + suffix, params=params, headers=headers, json=body,
                )
                assert result.json()["state"] == "ready"
                if body and "client_request_id" in body:
                    assert result.json()["share_token"] == secret
                assert calls.pop() == (
                    method, f"/rooms/{ROOM}/share-tokens{remote}", session.token, None, forwarded,
                )
                for invalid in (
                    {"session": actor, "room": ROOM}, dict(params, share_token=secret),
                ):
                    response = await client.request(
                        method, address + suffix, params=invalid, headers=headers, json=body,
                    )
                    assert response.status_code == 400
                mismatch = await client.request(
                    method, address + suffix, params=dict(params, expected_member=REVIEWER),
                    headers=headers, json=body,
                )
                assert mismatch.json() == {"state": "member_identity_changed"}
            for suffix, body in (
                ("", {"client_request_id": REMOTE, "username": None}),
                ("", {"client_request_id": REMOTE, "username": " "}),
                ("", {"client_request_id": REMOTE, "member_id": BACKEND}),
                ("/redeem", {"share_token": secret.replace(ROOM, REVIEWER)}),
                ("/revoke", {"share_id": "bad"}),
            ):
                response = await client.post(address + suffix, params=params, headers=headers, json=body)
                assert response.status_code == 400
            assert calls == []
        assert "/api/room-share-tokens" not in OFFLINE_VIEWS

    asyncio.run(scenario())


@pytest.mark.parametrize("body", [None, {"client_request_id": REMOTE}, {"share_token": "private"}])
def test_room_shares_fence_private_session_before_and_after_access(body):
    async def scenario():
        session, other = dm_sessions()
        current = session
        private = False
        calls = []

        async def upstream(*args, **kwargs):
            nonlocal current, private
            calls.append(args)
            if len(calls) == 1:
                private = False
            else:
                current = ConsoleSession(session.id, session.harness, "new", "other", 2, other.member_id)
            return {"share_token": "discarded"}

        reader = ConsoleReader(lambda: (current,), upstream, SimpleNamespace(secure_private=True), secure_private=lambda _: private)
        denied = {"state": "private_transport_unavailable"}
        assert await reader.room_shares(session.id, BACKEND, ROOM, body) == denied
        assert calls == []
        private = True
        assert await reader.room_shares(session.id, BACKEND, ROOM, body) == denied
        private = True
        assert await reader.room_shares(session.id, BACKEND, ROOM, body) == {
            "state": "member_identity_changed",
        }
        assert len(calls) == 2

    asyncio.run(scenario())


@pytest.mark.parametrize("profile", [None, SimpleNamespace(), SimpleNamespace(secure_private=1)])
def test_room_share_requires_explicit_profile_permission(profile):
    def unexpected(*args, **kwargs):
        pytest.fail("unconfirmed private path reached a session or upstream")

    reader = ConsoleReader(unexpected, unexpected, profile, secure_private=confirmed_private_path)
    assert asyncio.run(reader.room_shares("primary", BACKEND, ROOM)) == {
        "state": "private_transport_unavailable",
    }


@pytest.mark.parametrize(("profile", "disabled", "share_disabled"), [
    (None, False, True),
    (SimpleNamespace(), False, True),
    (SimpleNamespace(secure_private=True), False, False),
    (SimpleNamespace(secure_private=False), True, True),
    (SimpleNamespace(secure_private=1), True, True),
])
def test_one_answer_says_whether_the_profile_disables_private_operations(
    profile, disabled, share_disabled,
):
    reader = ConsoleReader(tuple, None, profile)
    assert reader.private_operations_disabled() is disabled
    assert reader.private_operations_disabled(explicit=True) is share_disabled


@pytest.mark.parametrize("write", [
    lambda reader: reader.confirm_trusted_pool(ROOM, REMOTE, {"policy_revision": 1}),
    lambda reader: reader.reject_trusted_pool_proposal(ROOM, REMOTE),
    lambda reader: reader.update_trusted_pool(ROOM, {"policy_revision": 1}),
    lambda reader: reader.update_room_visibility(ROOM, {"policy_revision": 1, "visibility": "public"}),
    lambda reader: reader.recover_room_leadership(ROOM, {"member_id": BACKEND}),
    lambda reader: reader.revive_private_room(ROOM, {"member_id": BACKEND}),
    lambda reader: reader.approve_private_retention({"member_id": BACKEND, "policy_digest": "d"}),
])
def test_a_private_disabled_profile_refuses_account_writes_before_the_client_sends_them(write):
    def unexpected(*args, **kwargs):
        pytest.fail("a private-disabled profile reached a session or the Server")

    profile = SimpleNamespace(secure_private=False, console_account_post=unexpected)
    reader = ConsoleReader(unexpected, unexpected, profile)
    assert asyncio.run(write(reader)) == {"state": "private_transport_unavailable"}


def test_room_reads_discard_a_late_response_after_a_session_switch():
    """An account switch must not let the former account's room reach the Console."""

    async def scenario():
        upstream = Upstream()
        active = list(sessions())
        rotations = 0

        async def switched(method, path, token, *, query=None):
            nonlocal rotations
            result = await upstream(method, path, token, query=query)
            if path == "/members":
                # The account switch rebinds the session while the room read's
                # last request is in flight, so only the post-response re-check
                # in ConsoleReader._read can discard the answer.
                rotations += 1
                active[0] = ConsoleSession(
                    "primary",
                    "codex",
                    "api",
                    f"rotated-{rotations}",
                    revision=rotations,
                    member_id=None,
                )
            return result

        reader = ConsoleReader(lambda: tuple(active), switched)
        assert await reader.room("primary", ROOM) == {"state": "not_found"}
        assert rotations == 1
        assert {call[2] for call in upstream.calls} == {"backend-secret"}

    asyncio.run(scenario())
