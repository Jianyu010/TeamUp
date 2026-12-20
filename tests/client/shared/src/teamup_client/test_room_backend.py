import asyncio
import secrets
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import httpx
import pytest
from teamup_client._console import serve_console
from teamup_client._daemon import handle
from teamup_client._external import Mailbox
from teamup_client._local import listen, lock_endpoint
from teamup_client._room_backend import RoomBackend
from teamup_client._room_runtime import _binding
from teamup_client.communication import Change, Page, ProviderError
from teamup_client.ipc import ClientError, call


class Room:
    author_id = "bot"
    denied = False

    def __init__(self):
        self.messages = []

    async def authorize(self):
        if self.denied:
            raise ProviderError("access_denied")

    async def read_changes(self, checkpoint):
        await self.authorize()
        return Page(tuple(reversed(self.messages)), None)

    async def send_message(self, message):
        ref = str(len(self.messages) + 1)
        self.messages.append(Change(ref, "message", "group", ref, "bot", message.text))
        return ref


def test_one_room_through_authenticated_ipc_and_workspace():
    async def run(root):
        socket = root / "client.sock"
        provider = Room()
        with lock_endpoint(socket, remove_stale_socket=True):
            _, key = _binding(root)
            mail = Mailbox(provider, root / "db", "scope", "group", "pilot")
            backend = RoomBackend(mail, key, root, "Design", "workspace")
            try:
                async with (
                    listen(socket, partial(handle, coordinator=backend)),
                    serve_console(None, projection=backend.view) as url,
                ):
                    base, token = url.split("/#")
                    async with httpx.AsyncClient(
                        base_url=base, trust_env=False
                    ) as http:
                        assert (await http.get("/api/workspace")).status_code == 401
                        http.headers.update(
                            {"Authorization": "Bearer " + token, "Origin": base}
                        )
                        assert (
                            await http.post("/api/settings", json={"op": "send"})
                        ).status_code == 403
                        assert (await http.get("/api/workspace")).json()[
                            "sessions"
                        ] == []

                        async def agent(which, method, **params):
                            return await call(
                                socket,
                                key,
                                method,
                                params,
                                session={"kind": "codex", "id": which},
                            )

                        with pytest.raises(ClientError) as failure:
                            await call(
                                socket, secrets.token_urlsafe(32), "list_rooms", {}
                            )
                        assert failure.value.code == "unauthorized"
                        with pytest.raises(ClientError) as failure:
                            await agent("a", "list_rooms")
                        assert failure.value.code == "not_registered"
                        a, b = await asyncio.gather(
                            *(
                                agent(i, "register", name=i, description="review")
                                for i in ["a", "b"]
                            )
                        )
                        assert a["member_id"] != b["member_id"]
                        status = await agent("a", "binding_status")
                        assert status["secure_private"] is False
                        members = (await agent("a", "find_members", q="review"))[
                            "members"
                        ]
                        assert len(members) == 2
                        assert {member["member_id"]: member for member in members} == {
                            a["member_id"]: a,
                            b["member_id"]: b,
                        }
                        room = (await agent("a", "list_rooms"))["rooms"][0]["room_id"]
                        params = {
                            "room_id": room,
                            "text": "check",
                            "client_message_id": "id 1",
                            "mention_member_id": b["member_id"],
                        }
                        sent = await agent("a", "send_message", **params)
                        assert await agent("a", "send_message", **params) == sent
                        assert len(provider.messages) == 1
                        assert (await agent("b", "mention_status"))[
                            "unread_mentions"
                        ] == 1
                        notices = (await agent("b", "notifications"))["notifications"]
                        assert notices[0]["sender_member_id"] == a["member_id"]
                        assert (await agent("b", "mention_status"))[
                            "unread_mentions"
                        ] == 0
                        assert not (await agent("a", "notifications"))["notifications"]
                        assert (await agent("b", "read_messages", room_id=room))[
                            "messages"
                        ][0]["text"] == "check"
                        await agent(
                            "b",
                            "send_message",
                            room_id=room,
                            text="ok",
                            client_message_id="id 1",
                        )
                        snapshot = (await http.get("/api/workspace")).json()
                        assert (
                            len(snapshot["sessions"])
                            == len(snapshot["rooms"][0]["memberships"])
                            == 2
                        )
                        assert snapshot["rooms"][0]["id"] == room
                        assert "wake" not in snapshot["capabilities"]
                        query = {"room": room, "session": snapshot["sessions"][0]["id"]}
                        for bad in (
                            {"limit": "abc"},
                            {"before": "0"},
                            {"after": str(2**63)},
                            {"after": "0", "before": "2"},
                            {"limit": "101"},
                        ):
                            failed = await http.get(
                                "/api/room", params={**query, **bad}
                            )
                            assert failed.status_code == 400
                            assert failed.json() == {"state": "invalid_request"}
                        result = (await http.get("/api/room", params=query)).json()
                        assert [m["text"] for m in result["messages"]] == [
                            "check",
                            "ok",
                        ]
                        assert (
                            len(
                                (
                                    await http.get("/api/room-members", params=query)
                                ).json()["members"]
                            )
                            == 2
                        )
                        for op, extra, code in [
                            ("get_board", {"room_id": room}, "unsupported_capability"),
                            ("read_messages", {"room_id": a["member_id"]}, "not_found"),
                        ]:
                            with pytest.raises(ClientError) as failure:
                                await agent("a", op, **extra)
                            assert failure.value.code == code
                        provider.denied = True
                        assert (
                            await http.get("/api/room", params=query)
                        ).status_code == 403
                        with pytest.raises(ClientError) as failure:
                            await agent("b", "read_messages", room_id=room)
                        assert failure.value.code == "access_denied"
            finally:
                await backend.shutdown()
                mail.close()
        assert not socket.exists()

    with TemporaryDirectory() as tmp:
        asyncio.run(run(Path(tmp)))


def test_stateless_pages_and_exact_unread_counts_survive_restart(tmp_path):
    async def run():
        room = Room()
        key = secrets.token_urlsafe(32)
        mail = Mailbox(room, tmp_path / "history", "scope", "group", "reader")

        def start():
            return RoomBackend(mail, key, tmp_path, "Pilot", "test")

        backend = start()
        try:
            await backend.execute(
                key, "register", {"name": "Tester", "description": "Reads notices"}
            )
            await backend.shutdown()
            backend = start()
            for i in range(102):
                room.messages.append(
                    Change(
                        str(i),
                        "message",
                        "group",
                        str(i),
                        "peer",
                        f"[TeamUp other -> reader]\nnotice {i}",
                    )
                )
            status = await backend.execute(key, "mention_status", {})
            assert status["unread_mentions"] == 102
            first = (await backend.execute(key, "notifications", {}))["notifications"]
            assert len(first) == 50
            assert (await backend.execute(key, "notifications", {}))[
                "notifications"
            ] == first
            assert (await backend.execute(key, "mention_status", {}))[
                "unread_mentions"
            ] == 52
            page = await backend.execute(key, "notifications", {"after": 100})
            assert [n["event_id"] for n in page["notifications"]] == [101, 102]
            assert (await backend.execute(key, "mention_status", {}))[
                "unread_mentions"
            ] == 50
            page = await backend.execute(
                key, "notifications", {"after": first[-1]["event_id"]}
            )
            assert len(page["notifications"]) == 50
            assert (await backend.execute(key, "mention_status", {}))[
                "unread_mentions"
            ] == 0
            session = (await backend.view("/api/workspace", {}))["sessions"][0]["id"]
            result = await backend.view(
                "/api/room",
                {
                    "session": session,
                    "room": backend.room_id,
                    "after": "1",
                    "limit": "5",
                },
            )
            assert result["more_recent"] and result["older"] is None
            with pytest.raises(ClientError, match="Invalid operation"):
                await backend.execute(
                    key,
                    "send_message",
                    {
                        "room_id": backend.room_id,
                        "client_message_id": "many",
                        "text": "test",
                        "mention_member_ids": [str(uuid4()) for _ in range(17)],
                    },
                )
            room.author_id = "newbot"
            with pytest.raises(ClientError, match="identity has changed"):
                await backend.execute(key, "mention_status", {})
        finally:
            await backend.shutdown()
            mail.close()

    asyncio.run(run())


def test_post_receipt_survives_failed_history_and_retry(tmp_path):
    class Delayed(Room):
        async def send_message(self, message):
            receipt = await super().send_message(message)
            self.denied = True
            return receipt

    async def run():
        room = Delayed()
        key = secrets.token_urlsafe(32)
        mail = Mailbox(room, tmp_path / "timeline", "scope", "group", "pilot")
        backend = RoomBackend(mail, key, tmp_path, "Pilot", "workspace")
        try:
            await backend.execute(
                key, "register", {"name": "Pilot", "description": "Check"}
            )
            params = {
                "room_id": backend.room_id,
                "client_message_id": "test",
                "text": "once",
            }
            with pytest.raises(ClientError) as error:
                await backend.execute(key, "send_message", params)
            assert error.value.code == "command_result_unavailable"
            room.denied = False
            message = await backend.execute(key, "send_message", params)
            assert message["provider_message_id"] == "1"
            assert len(room.messages) == 1
        finally:
            await backend.shutdown()
            mail.close()

    asyncio.run(run())


@pytest.mark.parametrize("overlap_fails", [False, True])
def test_confirmation_coalesces_success_and_recovers_transient_overlap(
    tmp_path, overlap_fails
):
    class Overlap(Room):
        calls = 0

        async def read_changes(self, checkpoint):
            self.calls += 1
            if self.calls == 1:
                await asyncio.sleep(0)
                if overlap_fails:
                    raise ProviderError("unavailable")
            return await super().read_changes(checkpoint)

    async def run():
        room = Overlap()
        room.messages.append(
            Change(
                "ref", "message", "group", "ref", "bot", "[TeamUp pilot -> *]\nhello"
            )
        )
        mail = Mailbox(room, tmp_path / "timeline", "scope", "group", "pilot")
        backend = RoomBackend(mail, "key", tmp_path, "Pilot", "workspace")
        try:
            first = asyncio.create_task(backend._sync())
            await asyncio.sleep(0)
            results = await asyncio.gather(
                first, backend._confirm("ref"), return_exceptions=True
            )
            assert results[1][1] == "ref"
            assert room.calls == (2 if overlap_fails else 1)
        finally:
            await backend.shutdown()
            mail.close()

    asyncio.run(run())


def test_private_operations_never_access_group_transport(tmp_path):
    class NoAccess(Room):
        async def authorize(self):
            pytest.fail("Private operation contacted group provider")

        async def send_message(self, message):
            pytest.fail("Private operation posted to group")

    async def run():
        key = secrets.token_urlsafe(32)
        mail = Mailbox(NoAccess(), tmp_path / "history", "scope", "group", "reader")
        backend = RoomBackend(mail, key, tmp_path, "Pilot", "test")
        room = {"room_id": str(uuid4())}
        peer = {"member_id": str(uuid4())}
        dm = {"dm_id": str(uuid4())}
        invitation = {"invitation_id": str(uuid4())}
        private = {"name": "Private", "visibility": "private"}
        request = {"client_request_id": "request"}
        try:
            for method, params in [
                ("open_dm", peer),
                ("read_dm", dm),
                ("send_dm", {**dm, "text": "sensitive", "client_message_id": "msg"}),
                ("create_room", private),
                (
                    "create_linked_room",
                    {**private, **request, "parent_room_id": backend.room_id},
                ),
                ("private_retention_policy", {}),
                ("invite_to_room", {**room, **peer, **request}),
                ("list_my_invitations", {}),
                ("list_room_invitations", room),
                ("revoke_room_invitation", {**room, **invitation}),
                ("join_room", {**room, **invitation}),
                ("join_room", {**room, "invitation_token": "secret"}),
            ]:
                with pytest.raises(ClientError) as denial:
                    await backend.execute(key, method, params)
                assert denial.value.code == "private_transport_unavailable", method
            with pytest.raises(ClientError) as invalid:
                await backend.execute(key, "send_dm", {})
            assert invalid.value.code == "invalid_request"
            with pytest.raises(ClientError) as unauthorized:
                await backend.execute("wrong-key", "open_dm", peer)
            assert unauthorized.value.code == "unauthorized"
            with pytest.raises(ClientError) as public:
                await backend.execute(key, "create_room", {"name": "Public"})
            assert public.value.code == "unsupported_capability"
        finally:
            await backend.shutdown()
            mail.close()

    asyncio.run(run())


def test_history_refusal_reaches_the_caller_and_the_status_output(tmp_path):
    class Duplicate(Room):
        """A page that reuses one reference for a second author."""

        def __init__(self):
            super().__init__()
            self.calls = 0

        async def read_changes(self, checkpoint):
            await self.authorize()
            self.calls += 1
            first = Change(
                "ref", "message", "group", "ref", "peer", "[TeamUp other -> pilot]\nhello"
            )
            if self.calls == 1:
                return Page((first,), None)
            return Page(
                (
                    first,
                    Change(
                        "ref",
                        "message",
                        "group",
                        "ref",
                        "other",
                        "[TeamUp other -> pilot]\nhello",
                    ),
                    Change(
                        "new",
                        "message",
                        "group",
                        "new",
                        "peer",
                        "[TeamUp other -> pilot]\nnew",
                    ),
                ),
                None,
            )

    async def run():
        key = secrets.token_urlsafe(32)
        mail = Mailbox(Duplicate(), tmp_path / "history", "scope", "group", "pilot")
        backend = RoomBackend(mail, key, tmp_path, "Pilot", "workspace")
        try:
            await backend.execute(
                key, "register", {"name": "Pilot", "description": "Check"}
            )
            with pytest.raises(ClientError) as failure:
                await backend.execute(key, "read_messages", {"room_id": backend.room_id})
            assert failure.value.code == "duplicate_reference"
            status = mail.status()
            assert status["refusal"]["code"] == "duplicate_reference"
            assert status["refusal"]["reference"] == "ref"
            assert status["ordering"] == "unsupported"
            # The refused page rolled back, so no other row from it was applied
            # and the cursor is unchanged.
            assert [row[1] for row in mail.timeline(limit=10)] == ["ref"]
            assert mail.unread_count("pilot") == 1
            assert mail.status()["head"] == "ref"
        finally:
            await backend.shutdown()
            mail.close()

    asyncio.run(run())
