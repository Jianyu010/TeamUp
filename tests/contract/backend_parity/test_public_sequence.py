"""One public room lifecycle through the Native core methods."""

import asyncio
import secrets

import pytest
from teamup_core import Collaboration, CollaborationError


class Native:
    """Drive the same sequence through the public Native core methods."""

    def __init__(self, path):
        self.db = Collaboration(path / "native.db", {})
        password = secrets.token_urlsafe(32)
        self.db.create_account("owner", password)
        self.account = self.db.login("owner", password)["access_token"]
        self.tokens = {}

    async def execute(self, who, method, args):
        db = self.db
        if method == "register":
            token = self.tokens[who] = secrets.token_urlsafe(32)
            db.enroll(
                self.account,
                harness_instance_id="local",
                session_key=who,
                member_token=token,
                name=who,
                description="owner",
            )
            return db.get_member(token)
        token = self.tokens[who]
        if method == "create_room":
            args.update(rules=None, protocol=None)
        if method == "join_room":
            args.pop("client_request_id", None)
            db.join_room(token, **args)
            return db.list_rooms(token, include_membership=True)[0]
        if method == "handoff_room_leadership":
            db.record_leadership_heartbeat(self.tokens["b"])
        if method == "create_task":
            args.update(description=None, addressed_member_ids=None)
        op = {"get_board": "read_board", "ack_board": "confirm_board"}.get(
            method, method
        )
        return getattr(db, op)(token, **args)


def call(server, method, who="a", **params):
    return server.execute(who, method, params)


async def refused(request, code):
    with pytest.raises(CollaborationError) as err:
        await request
    assert err.value.code == code


async def create(server):
    await call(server, "register")
    return (await call(server, "create_room", name="Demo"))["room_id"]


async def ack(server, room, who="a"):
    board = await call(server, "get_board", who, room_id=room)
    return await call(server, "ack_board", who, room_id=room, version=board["version"])


def message(server, room, text="hi", who="a"):
    return call(
        server, "send_message", who, room_id=room, client_message_id="key", text=text
    )


@pytest.mark.parametrize("provider", ["native"])
def test_public_sequence(tmp_path, provider):
    async def scenario():
        server = Native(tmp_path)
        room = await create(server)
        peer = await call(server, "register", "b")
        joined = await call(
            server, "join_room", "b", room_id=room, client_request_id="join"
        )
        await ack(server, room)
        await ack(server, room, "b")
        draft = {
            "room_id": room,
            "version": 1,
            "rules": "rules",
            "protocol": "protocol",
        }
        await refused(call(server, "publish_board", "b", **draft), "forbidden")
        await call(server, "publish_board", **draft)
        await refused(call(server, "publish_board", **draft), "conflict")
        await ack(server, room)
        await refused(message(server, room, who="b"), "board_ack_required")
        await ack(server, room, "b")
        assert (await message(server, room, who="b"))["message_id"]
        assert (await message(server, room))["message_id"]
        task = await call(
            server, "create_task", room_id=room, client_task_id="t", title="work"
        )
        target = {"room_id": room, "task_id": task["task_id"]}
        await call(server, "join_task", "b", **target)
        await call(
            server,
            "report_progress",
            "b",
            **target,
            client_progress_id="p",
            note="done",
        )
        await call(server, "finish_task", "b", **target)
        transfer = await call(
            server,
            "handoff_room_leadership",
            room_id=room,
            leadership_epoch=1,
            mode="choose",
            member_id=peer["member_id"],
            membership_id=joined["membership_id"],
        )
        await refused(
            call(
                server,
                "confirm_room_leadership",
                "b",
                room_id=room,
                leadership_epoch=transfer["leadership_epoch"],
            ),
            "conflict",
        )
        third = await call(server, "register", "c")
        other = await call(server, "join_room", "c", room_id=room)
        await call(
            server,
            "remove_room_member",
            "b",
            room_id=room,
            member_id=third["member_id"],
            membership_id=other["membership_id"],
        )
        await call(server, "leave_room", room_id=room)
        assert not server.db.list_rooms(server.tokens["a"])

    asyncio.run(scenario())
