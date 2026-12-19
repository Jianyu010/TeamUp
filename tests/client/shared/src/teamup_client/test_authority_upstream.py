"""Local authority integration with real tokens, events, and room receipts."""

import asyncio
from secrets import token_urlsafe
from uuid import uuid4

import pytest
from teamup_client._authority_upstream import LocalAuthorityUpstream
from teamup_client._upstream import console_account_owner
from teamup_client.ipc import ClientError
from teamup_core import Collaboration


@pytest.fixture
def deployment(tmp_path):
    db = tmp_path / "authority.db"
    core = Collaboration(db, {})
    password = token_urlsafe(32)
    core.create_account("owner", password)
    return core, core.login("owner", password)["access_token"]


async def enroll(local, account, name):
    token = token_urlsafe(32)
    profile = await local.request(
        "POST",
        "/members",
        account,
        member_auth=False,
        body={
            "name": name,
            "description": "Checks delivery",
            "member_token": token,
            "harness_instance_id": "test",
            "session_key": name,
            "binding_pinned": False,
        },
    )
    return token, profile["member_id"]


def test_binding_authorization_and_presence(deployment):
    core, account = deployment
    local = LocalAuthorityUpstream(core)

    async def exercise():
        owner = await console_account_owner(local.request, account)
        alice, mid = await enroll(local, account, "Alice")
        profile = await local.request(
            "GET",
            "/members/me",
            alice,
            query={
                "include_binding": "true",
                "include_owner": True,
                "include_wake_batches": "true",
            },
        )
        assert profile["owner_id"] == owner and profile["member_id"] == mid
        assert profile["wake_batches"]
        status = await local.request(
            "GET", "/account/members", account, member_auth=False
        )
        assert status["members"][0]["member_id"] == mid
        await local.request(
            "POST",
            "/presence/heartbeat",
            alice,
            body={"reachability": {"state": "ready", "rooms": None}},
        )
        assert "members" in await local.request("GET", "/presence", alice)
        for method, path, credential, params, code in [
            ("GET", "/members/me", account, {}, "not_registered"),
            ("GET", "/account/members", alice, {"member_auth": False}, "unauthorized"),
            (
                "POST",
                "/members/me/wake",
                alice,
                {"body": {"connected": "true"}},
                "invalid_request",
            ),
            (
                "POST",
                "/members/me/wake",
                alice,
                {"body": {"connected": True, "member_id": mid}},
                "invalid_request",
            ),
            (
                "GET",
                "/members/me",
                alice,
                {"query": {"include_binding": 1}},
                "invalid_request",
            ),
            (
                "GET",
                "/auth/capabilities",
                account,
                {"query": {"member_token": alice}},
                "invalid_request",
            ),
            ("POST", "/console/accounts", account, {}, "not_found"),
        ]:
            with pytest.raises(ClientError) as exc:
                await local.request(method, path, credential, **params)
            assert exc.value.code == code
        assert core.get_member(alice, include_binding=True)["wake_connected"]

    asyncio.run(exercise())


def test_inbox_signal_carries_no_content_and_stops_after_release(deployment):
    core, account = deployment
    local = LocalAuthorityUpstream(core)

    async def exercise():
        alice, _ = await enroll(local, account, "Alice")
        bob, mid = await enroll(local, account, "Bob")
        dm = await local.request("POST", "/dms", alice, body={"member_id": mid})
        async with local.events(bob) as signals:
            assert await anext(signals) == ": ready"
            assert await anext(signals) == ""
            await local.request(
                "POST",
                f"/dms/{dm['dm_id']}/messages",
                alice,
                body={"text": "confidential", "client_message_id": "first"},
            )
            async with asyncio.timeout(3):
                assert [await anext(signals) for _ in range(3)] == [
                    "event: inbox_changed",
                    "data: {}",
                    "",
                ]
            await local.request(
                "POST",
                "/members/me/release",
                account,
                body={"member_token": bob},
                member_auth=False,
            )
            async with asyncio.timeout(3):
                with pytest.raises(ClientError):
                    await anext(signals)

    asyncio.run(exercise())


def test_opt_out_rejects_preexisting_private_rooms(deployment):
    core, account = deployment
    local = LocalAuthorityUpstream(core, secure_private=False)
    assert local.public_rooms_only
    alice, _ = asyncio.run(enroll(local, account, "Alice"))
    core.create_room(
        alice,
        "Private",
        None,
        None,
        visibility="private",
        retention_choice="ordinary_backups",
    )
    with pytest.raises(ClientError) as exc:
        LocalAuthorityUpstream(core, secure_private=False)
    assert exc.value.code == "private_transport_unavailable"


def test_only_committed_mapped_messages_trigger_projection(deployment):
    core, account = deployment

    class Projection:
        calls = 0
        room_id = None

        async def flush(self):
            self.calls += 1
            raise OSError("offline")

    projection = Projection()
    local = LocalAuthorityUpstream(core, projection=projection)

    async def exercise():
        alice, mid = await enroll(local, account, "Alice")
        room = core.create_room(alice, "Public", None, None)["room_id"]
        projection.room_id = room
        core.read_board(alice, room)
        core.confirm_board(alice, room, 1)
        generation = (await local.request("GET", "/sync/capabilities", alice))[
            "server_generation"
        ]
        membership = core.room_membership_state(alice, room, mid)["membership_id"]
        body = {
            "kind": "send_message",
            "room_id": room,
            "operation_id": str(uuid4()),
            "expected_member_id": mid,
            "server_generation": generation,
            "parameters": {
                "text": "hello",
                "client_message_id": "first",
                "membership_id": membership,
                "expected_board_version": 1,
            },
        }
        with pytest.raises(ClientError):
            await local.request("POST", "/room-commands", token_urlsafe(32), body=body)
        assert projection.calls == 0
        receipt = await local.request("POST", "/room-commands", alice, body=body)
        assert projection.calls == 1
        assert receipt["receipt"]["message_id"]
        assert (
            await local.request("POST", "/room-commands", alice, body=body) == receipt
        )
        assert [m["text"] for m in core.history(alice, room, 0, 10)["messages"]] == [
            "hello"
        ]

    asyncio.run(exercise())


def test_workspace_renewal_requires_matching_secret(tmp_path):
    from teamup_client._upstream import WorkspaceRenewal

    core = Collaboration(tmp_path / "authority.db", {})
    password, secret = token_urlsafe(32), token_urlsafe(32)
    core.create_account("local", password)
    token = core.login("local", password, renewal_secret=secret)["access_token"]
    local = LocalAuthorityUpstream(core)

    async def exercise():
        assert await local.request("GET", "/version") == {"version": None}
        await WorkspaceRenewal(local, token, secret, required=True).check()
        with pytest.raises(ClientError) as exc:
            await WorkspaceRenewal(
                local, token, token_urlsafe(32), required=True
            ).check()
        assert exc.value.code == "unauthorized"

    asyncio.run(exercise())


def test_share_failure_never_echoes_secret_or_flushes_projection(deployment, monkeypatch):
    authority, account = deployment
    token, _ = asyncio.run(enroll(LocalAuthorityUpstream(authority), account, "Issuer"))
    room = authority.create_room(token, "Private", None, None, visibility="private")["room_id"]
    share = authority.create_room_share(token, room, str(uuid4()))["share_token"]

    class Projection:
        room_id = room

        async def flush(self):
            pytest.fail("share triggered public projection")

    def failure(actor, room_id, share_token):
        raise OSError(share_token)

    monkeypatch.setattr(authority, "redeem_room_share", failure)

    async def run():
        local = LocalAuthorityUpstream(authority, projection=Projection())
        base = f"/rooms/{room}/share-tokens"
        result = await local.request("POST", base, token, body={"client_request_id": str(uuid4())})
        await local.request("POST", f"{base}/{result['share_id']}/revoke", token)
        with pytest.raises(ClientError) as rejected:
            await local.request("POST", base + "/redeem", token, body={"share_token": share})
        assert rejected.value.code == "unavailable"
        assert share not in str(rejected.value)
        await local.close()

    asyncio.run(run())


def test_designated_removal_keeps_unused_share_valid_for_another_account(deployment):
    authority, owner = deployment
    password = token_urlsafe(32)
    authority.create_account("peer", password)
    peer = authority.login("peer", password)["access_token"]

    async def run():
        local = LocalAuthorityUpstream(authority)
        lead, _ = await enroll(local, owner, "Lead")
        removed, member_id = await enroll(local, peer, "Removed")
        room = authority.create_room(lead, "Private", None, None, visibility="private")["room_id"]
        base = f"/rooms/{room}/share-tokens"

        async def issue():
            return await local.request("POST", base, lead, body={"client_request_id": str(uuid4())})

        async def claim(token, share):
            return await local.request("POST", base + "/redeem", token, body={"share_token": share["share_token"]})

        await claim(removed, await issue())
        unused = await issue()
        membership = authority.list_rooms(removed, include_membership=True)[0]["membership_id"]
        authority.remove_room_member(lead, room, member_id, membership)
        sibling, _ = await enroll(local, peer, "Sibling")
        with pytest.raises(ClientError) as rejected:
            await claim(sibling, unused)
        assert rejected.value.code == "forbidden"
        other, _ = await enroll(local, owner, "Other")
        assert (await claim(other, unused))["room_id"] == room
        await local.close()

    asyncio.run(run())
