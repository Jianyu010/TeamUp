"""The loopback Console uses the real public room path over isolated Slack HTTP."""

import asyncio
import sqlite3
from contextlib import asynccontextmanager
from uuid import uuid4

import httpx
import pytest
from teamup_client import _console

from tests.contract.backend_parity.test_public_writes import (
    Simulated,
    backend,
    call,
    create,
    refused,
    seed_channel,
)

BOARD = "/api/room-board"
DRAFT = {"version": 1, "rules": "rules", "protocol": "protocol"}


@asynccontextmanager
async def console(server):
    async with _console.serve_console(None, projection=server.view) as url:
        origin, token = url.split("/#")
        async with httpx.AsyncClient(
            base_url=origin,
            trust_env=False,
            headers={"Origin": origin, "Authorization": "Bearer " + token},
        ) as client:
            yield client


async def selection(client, room):
    workspace = (await client.get("/api/workspace")).json()
    assert "provider_board" in workspace["capabilities"]
    assert workspace["rooms"][0]["id"] == room
    assert workspace["rooms"][0]["refreshed_at"] > 0
    assert "rules" not in str(workspace) and "protocol" not in str(workspace)
    return {"room": room, "session": workspace["sessions"][0]["id"]}


def test_projection_guards_and_cas(tmp_path):
    async def scenario():
        api = Simulated()
        async with backend(tmp_path, api) as server, console(server) as client:
            room = await create(server)
            walks = api.walks
            for _ in range(3):
                params = await selection(client, room)
            assert api.walks == walks
            post = client.post
            for headers, status in [
                ({"Origin": "https://invalid.example"}, 403),
                ({"Authorization": ""}, 401),
            ]:
                assert (
                    await post(BOARD, params=params, json=DRAFT, headers=headers)
                ).status_code == status
            for path in ["/api/login", "/api/room-members/remove", BOARD + "/"]:
                assert (await post(path, params=params, json=DRAFT)).status_code == 403
            for extra in [
                {"version": True},
                {"version": 0},
                {"rules": " "},
                {"protocol": "x" * 8001},
                {"actor": "a"},
            ]:
                assert (
                    await post(BOARD, params=params, json=DRAFT | extra)
                ).status_code == 400
            assert (
                await client.get(BOARD, params=params | {"extra": "x"})
            ).status_code == 400
            for change, error in [
                ({"session": "fake"}, "not_registered"),
                ({"room": str(uuid4())}, "not_found"),
            ]:
                assert (
                    await post(BOARD, params=params | change, json=DRAFT)
                ).json() == {"state": error}
            assert api.walks == walks and len(api.posts) == 1
            board = (await client.get(BOARD, params=params)).json()["board"]
            assert board["can_edit"] and board["version"] == 1
            await refused(
                call(server, "ack_board", room_id=room, version=1),
                "board_read_required",
            )
            responses = await asyncio.gather(
                *(
                    post(BOARD, params=params, json=DRAFT | {"rules": text})
                    for text in ("one", "two")
                )
            )
            # A simultaneous writer can still see the winner's pending slot.
            states = sorted(r.json()["state"] for r in responses)
            assert states in (["pending", "ready"], ["conflict", "ready"])
            assert (await post(BOARD, params=params, json=DRAFT)).json() == {
                "state": "conflict"
            }
            assert (
                next(r for r in responses if r.is_success).json()["board"]["version"]
                == 2
            )
            await refused(
                call(server, "ack_board", room_id=room, version=2),
                "board_read_required",
            )
            await call(server, "register", "b")
            await call(server, "join_room", "b", room_id=room)
            sessions = (await client.get("/api/workspace")).json()["sessions"]
            params["session"] = sessions[1]["id"]
            assert not (await client.get(BOARD, params=params)).json()["board"][
                "can_edit"
            ]
            assert (
                await post(BOARD, params=params, json=DRAFT | {"version": 2})
            ).json() == {"state": "forbidden"}

    asyncio.run(scenario())


@pytest.mark.parametrize("change_at", ["before", "after"])
def test_session_changed_during_history(tmp_path, change_at):
    async def scenario():
        api = Simulated()
        async with backend(tmp_path, api) as server, console(server) as client:
            room = await create(server)
            params = await selection(client, room)
            http = api.http

            async def change(request):
                response = await http(request)
                if request.method == "GET" and len(api.posts) == (
                    1 if change_at == "before" else 2
                ):
                    with server.db:
                        server.db.execute("UPDATE agents SET author='changed'")
                return response

            api.http = change
            result = await client.post(BOARD, params=params, json=DRAFT)
            assert result.json() == {"state": "member_identity_changed"}
            assert len(api.posts) == (1 if change_at == "before" else 2)
            assert not (await client.get("/api/workspace")).json()["rooms"]

    asyncio.run(scenario())


def test_pending_and_size(tmp_path):
    async def scenario():
        api = Simulated()
        async with backend(tmp_path, api) as server, console(server) as client:
            room = await create(server)
            params = await selection(client, room)

            async def publish(**changes):
                return (
                    await client.post(BOARD, params=params, json=DRAFT | changes)
                ).json()

            large = "\u7532" * 8000
            assert await publish(rules=large, protocol=large) == {"state": "too_large"}
            assert len(api.posts) == 1
            api.failure = "outcome_unknown"
            assert await publish() == {"state": "outcome_unknown"}
            assert await publish(rules="other") == {"state": "pending"}
            assert len(api.posts) == 2
            assert (await publish())["board"]["version"] == 2
            assert len(api.posts) == 3 and api.posts[-1] == api.posts[-2]

    asyncio.run(scenario())


def test_timeout_after_dispatch_is_unknown(tmp_path):
    async def scenario():
        api = Simulated()
        async with backend(tmp_path, api) as server, console(server) as client:
            params = await selection(client, await create(server))
            http = api.http
            posted = asyncio.Event()

            async def slow(request):
                response = await http(request)
                if request.url.path.endswith("chat.postMessage"):
                    posted.set()
                    raise TimeoutError("after dispatch")
                return response

            api.http = slow
            result = await client.post(BOARD, params=params, json=DRAFT)
            assert posted.is_set() and result.json() == {"state": "outcome_unknown"}
            assert (await client.get(BOARD, params=params)).json()["board"][
                "version"
            ] == 2
            assert len(api.posts) == 2

    asyncio.run(scenario())


def test_secondary_board_and_lost_proof(tmp_path):
    async def scenario():
        primary, extra = Simulated(), Simulated(channel="C2")
        second = await seed_channel(tmp_path / "creator", extra)
        async with (
            backend(tmp_path / "profile", primary, extras=[extra]) as server,
            console(server) as client,
        ):
            first = await create(server)
            await call(server, "register", "b")
            await call(server, "list_joinable_rooms")
            workspace = (await client.get("/api/workspace")).json()
            assert {room["id"] for room in workspace["rooms"]} == {first, second}
            other = next(room for room in workspace["rooms"] if room["id"] == second)
            params = {"room": second, "session": other["memberships"][0]["session"]}
            assert (await client.post(BOARD, params=params, json=DRAFT)).json()[
                "board"
            ]["room_id"] == second
            extra.proof = False
            assert (await client.get(BOARD, params=params)).json() == {
                "state": "unsupported_capability"
            }
            workspace = (await client.get("/api/workspace")).json()
            assert [room["id"] for room in workspace["rooms"]] == [first]
            assert not workspace["directory_available"]
            assert len(primary.posts) == 1 and len(extra.posts) == 2

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "failure", [None, sqlite3.OperationalError, OSError, ValueError]
)
def test_publish_confirmation_with_later_traffic_or_local_failure(tmp_path, failure):
    async def scenario():
        api = Simulated()
        async with backend(tmp_path, api) as server, console(server) as client:
            params = await selection(client, await create(server))
            original = api.http
            confirmations = 0

            async def during_confirmation(request):
                nonlocal confirmations
                if request.method == "GET" and len(api.posts) == 2:
                    confirmations += 1
                    if failure:
                        raise failure("local failure")
                    if confirmations == 2:
                        api.add("later ordinary chat")
                return await original(request)

            api.http = during_confirmation
            result = await client.post(BOARD, params=params, json=DRAFT)
            assert len(api.posts) == 2
            if failure:
                assert result.json() == {"state": "outcome_unknown"}
                return
            assert confirmations == 2 and server.public.fold.unsettled()
            assert result.json()["state"] == "ready"
            assert result.json()["board"]["version"] == 2

    asyncio.run(scenario())
