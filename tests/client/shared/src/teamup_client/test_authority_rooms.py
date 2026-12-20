"""Room commands run against an actual designated authority over its local upstream."""

import asyncio
from contextlib import contextmanager
from uuid import uuid4

import pytest
from teamup_client._authority_upstream import LocalAuthorityUpstream
from teamup_client.ipc import ClientError
from teamup_core import Collaboration

KEY = "A" * 43
TOKEN = "B" * 42 + "A"
OTHER = "C" * 42 + "A"


@pytest.fixture
def authority(tmp_path):
    core = Collaboration(tmp_path / "core.db", {"alice": KEY})
    for name, token in (("Alice", TOKEN), ("Bob", OTHER)):
        core.enroll(
            KEY,
            harness_instance_id="fixture",
            session_key=name,
            member_token=token,
            name=name,
            description="Local authority test",
        )
    return core


@contextmanager
def check_error(expected):
    with pytest.raises(ClientError) as failure:
        yield
    assert failure.value.code == expected


def test_authorized_command_paths_and_receipt_retry(authority):
    async def run():
        async def post(path, **body):
            return await local.request("POST", path, TOKEN, body=body)

        async def get(path, **query):
            return await local.request("GET", path, TOKEN, query=query)

        local = LocalAuthorityUpstream(authority)
        user = await get("/members/me")
        generation = (await get("/sync/capabilities"))["server_generation"]
        actor = user["member_id"]

        def command(kind, params, room_id=None):
            return {
                "operation_id": str(uuid4()),
                "server_generation": generation,
                "expected_member_id": actor,
                "room_id": room_id,
                "kind": kind,
                "parameters": params,
            }

        create = command("create_room", {"name": "Test"})
        receipt = await post("/room-commands", **create)
        room = receipt["receipt"]["room_id"]
        base = "/rooms/" + room
        assert await post("/room-commands", **create) == receipt
        with check_error("member_identity_changed"):
            await local.request("POST", "/room-commands", OTHER, body=create)

        member = receipt["receipt"]["membership_id"]
        assert (await get(base + "/membership-state", expected_member_id=actor))[
            "membership_id"
        ] == member
        assert (await get("/room-directory"))["rooms"][0]["room_id"] == room
        assert (await get(base + "/board"))["version"] == 1
        ack = command(
            "acknowledge_board", {"membership_id": member, "version": 1}, room
        )
        assert (await post("/room-commands", **ack))["receipt"]["version"] == 1
        task = command(
            "create_task",
            {
                "membership_id": member,
                "expected_board_version": 1,
                "client_task_id": "one",
                "title": "First",
            },
            room,
        )
        made = await post("/room-commands", **task)
        assert await post("/room-commands", **task) == made
        with check_error("conflict"):
            await post(
                "/room-commands",
                **{**task, "parameters": {**task["parameters"], "title": "Changed"}},
            )
        listing = (await get(base + "/tasks", status="open"))["tasks"]
        assert len(listing) == 1 and listing[0]["task_number"] == 1
        path = base + "/tasks/" + listing[0]["task_id"]
        with check_error("not_found"):
            await local.request("GET", path, OTHER)
        await post(path + "/join")
        await post(path + "/progress", client_progress_id="progress", note="working")
        await post(path + "/finish")
        assert (await get(path))["status"] == "finished"
        assert (await get(path + "/events"))["events"]
        assert (
            await get(base + "/sync", expected_member_id=actor, membership_id=member)
        )["room_id"] == room

    asyncio.run(run())


def test_public_only_and_invalid_room_fields(authority):
    async def run():
        local = LocalAuthorityUpstream(authority, secure_private=False)
        room = (await local.request("POST", "/rooms", TOKEN, body={"name": "Public"}))[
            "room_id"
        ]
        for path in ("/rooms", f"/rooms/{room}/children"):
            with check_error("private_transport_unavailable"):
                await local.request(
                    "POST",
                    path,
                    TOKEN,
                    body={"name": "Private", "visibility": "private"},
                )
        with check_error("private_transport_unavailable"):
            await local.request(
                "POST",
                "/room-commands",
                TOKEN,
                body={
                    "operation_id": str(uuid4()),
                    "server_generation": "x",
                    "expected_member_id": str(uuid4()),
                    "kind": "create_room",
                    "parameters": {"name": "Private", "visibility": "private"},
                },
            )
        for path, body in (
            ("/rooms", {"name": "bad", "token": OTHER}),
            (
                f"/rooms/{room}/tasks",
                {"client_task_id": "fake", "title": "bad", "actor": OTHER},
            ),
            (
                f"/rooms/{room}/board",
                {"version": True, "rules": "bad", "protocol": "bad"},
            ),
            ("/room-commands", {"kind": "submit_room_command"}),
        ):
            with check_error("invalid_request"):
                await local.request("POST", path, TOKEN, body=body)
        assert len((await local.request("GET", "/rooms", TOKEN))["rooms"]) == 1

    asyncio.run(run())


def test_leave_requires_current_membership_and_does_not_accept_arbitrary_fields(
    authority,
):
    async def run():
        local = LocalAuthorityUpstream(authority)
        room = (await local.request("POST", "/rooms", TOKEN, body={"name": "Test"}))[
            "room_id"
        ]
        await local.request("POST", f"/rooms/{room}/join", OTHER)
        path = f"/rooms/{room}/leave"
        rooms = (
            await local.request(
                "GET", "/rooms", OTHER, query={"include_membership": "true"}
            )
        )["rooms"]
        query = {"notify": "true", "membership_id": rooms[0]["membership_id"]}
        with check_error("invalid_request"):
            await local.request("POST", path, OTHER, query={**query, "force": "true"})
        with check_error("invalid_request"):
            await local.request("POST", path, OTHER, body={"actor": "wrong"})
        assert (await local.request("POST", path, OTHER, query=query))[
            "room_id"
        ] == room
        assert (await local.request("GET", "/rooms", OTHER))["rooms"] == []

    asyncio.run(run())


def test_share_routes_fail_before_core_without_private_path(authority, monkeypatch):
    local = LocalAuthorityUpstream(authority, secure_private=False)
    room, share = str(uuid4()), str(uuid4())
    base = f"/rooms/{room}/share-tokens"

    def forbidden_call(*args, **kwargs):
        pytest.fail("private operation reached core")

    for method in ("create_room_share", "list_room_shares", "redeem_room_share", "revoke_room_share"):
        monkeypatch.setattr(authority, method, forbidden_call)

    async def run():
        for method, suffix, body in (
            ("GET", "", {}),
            ("POST", "", {"client_request_id": str(uuid4())}),
            ("POST", "/redeem", {"share_token": f"tu1.{room}." + "a" * 43}),
            ("POST", f"/{share}/revoke", {}),
        ):
            with check_error("private_transport_unavailable"):
                await local.request(method, base + suffix, TOKEN, body=body)
        await local.close()

    asyncio.run(run())


def test_handoff_refusal_reason_survives_local_authority(authority):
    async def run():
        local = LocalAuthorityUpstream(authority)

        async def get(path, **query):
            return await local.request("GET", path, TOKEN, query=query)

        user = await get("/members/me")
        generation = (await get("/sync/capabilities"))["server_generation"]
        actor = user["member_id"]
        create = {
            "operation_id": str(uuid4()),
            "server_generation": generation,
            "expected_member_id": actor,
            "room_id": None,
            "kind": "create_room",
            "parameters": {"name": "Test"},
        }
        receipt = await local.request("POST", "/room-commands", TOKEN, body=create)
        body = {
            "operation_id": str(uuid4()),
            "server_generation": generation,
            "expected_member_id": actor,
            "room_id": receipt["receipt"]["room_id"],
            "kind": "handoff_leadership",
            "parameters": {
                "membership_id": receipt["receipt"]["membership_id"],
                "leadership_epoch": 2,
                "mode": "auto",
            },
        }
        with pytest.raises(ClientError) as failure:
            await local.request("POST", "/room-commands", TOKEN, body=body)
        assert (failure.value.code, failure.value.reason) == (
            "conflict",
            "stale_epoch",
        )

    asyncio.run(run())
