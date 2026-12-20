"""Step 5 uses a simulated Slack API. No real credentials or sockets."""

import asyncio
import json
import secrets
import sqlite3
from contextlib import asynccontextmanager
from dataclasses import replace

import httpx
import pytest
from teamup_client._external import Mailbox
from teamup_client._room_backend import RoomBackend
from teamup_client.ipc import ClientError
from teamup_client.providers.slack import Slack
from teamup_core import Collaboration, CollaborationError, envelope


class Simulated:
    def __init__(self, user="U1", history=None, channel="C"):
        self.channel = channel
        self.unordered = self.read_only = False
        self.user = user
        self.history = [] if history is None else history
        self.posts = []
        self.walks = 0
        self.failure = None
        self.proof = True
        self.policy = {}
        self.now = 1

    def add(self, wire, **fields):
        self.now = max(self.now, len(self.history) + 1)
        ts = f"{self.now}.000001"
        self.history.append(
            dict(
                {
                    "ts": ts,
                    "user": self.user,
                    "team": "T",
                    "type": "message",
                    "bot_id": "B",
                    "app_id": "A",
                    "text": wire,
                },
                **fields,
            )
        )
        self.now += 1
        return ts

    async def http(self, request):
        method = request.url.path.rsplit("/", 1)[-1]
        if method == "auth.test":
            return httpx.Response(
                200,
                json={"ok": True, "team_id": "T", "bot_id": "B", "user_id": self.user},
            )
        if method == "conversations.history":
            assert request.url.params["channel"] == self.channel
            self.walks += 1
            await asyncio.sleep(0)
            rows = self.history[::-1]
            if self.unordered:
                rows.reverse()
            latest = request.url.params.get("latest")
            if latest is not None:
                rows = [row for row in rows if float(row["ts"]) <= float(latest)]
            limit = int(request.url.params.get("limit", "100"))
            page = rows[:limit]
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "messages": page,
                    "has_more": len(rows) > len(page),
                },
            )
        assert method == "chat.postMessage"
        body = json.loads(request.content)
        assert body["channel"] == self.channel and "thread_ts" not in body
        self.posts.append(body["text"])
        failure, self.failure = self.failure, None
        if failure == "crash":
            raise InterruptedError
        if failure == "not_sent":
            raise httpx.ConnectTimeout("connection")
        if failure == "rate_limited":
            return httpx.Response(429)
        if failure == "access_denied" or self.read_only:
            return httpx.Response(200, json={"ok": False, "error": "missing_scope"})
        if failure == "outcome_unknown":
            raise httpx.ReadTimeout("reply")
        ts = self.add(body["text"])
        if failure == "lost":
            raise httpx.ReadTimeout("accepted")
        return httpx.Response(200, json={"ok": True, "channel": self.channel, "ts": ts})


@asynccontextmanager
async def backend(path, api, *, real=False, extras=()):
    channels = {item.channel: item for item in (api, *extras)}

    async def dispatch(request):
        if request.url.path.endswith("auth.test"):
            return await api.http(request)
        channel = (
            request.url.params["channel"]
            if request.method == "GET"
            else json.loads(request.content)["channel"]
        )
        return await channels[channel].http(request)

    class Verified(Slack):
        def fold_evidence(self):
            evidence = super().fold_evidence()
            api = channels[self.channel]
            if not api.proof:
                return evidence
            return replace(
                replace(
                    evidence,
                    single_workspace=True,
                    full_history=True,
                    editing_disabled=True,
                    deletion_restricted=True,
                    unique_order=True,
                ),
                **api.policy,
            )

    path.mkdir(exist_ok=True)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(dispatch), trust_env=False
    ) as http:
        adapter = (Slack if real else Verified)(http, "fixture", "T", api.channel)
        adapter.additional = tuple(
            Verified(http, "fixture", "T", x.channel) for x in extras
        )
        mailbox = Mailbox(adapter, path / "mail", "test", api.channel, "pilot")
        server = RoomBackend(mailbox, "key", path, "Example", "scope")
        try:
            yield server
        finally:
            await server.shutdown()
            mailbox.close()


def test_real_adapter_does_not_claim_policy(tmp_path):
    async def scenario():
        api = Simulated()
        async with backend(tmp_path, api, real=True) as server:
            await refused(create(server), "unsupported_capability")
            assert api.posts == []

    asyncio.run(scenario())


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
    if isinstance(server, Native):
        return server.execute(who, method, params)
    session = {"kind": "codex", "id": who}
    if method == "register":
        params.update(name=who, description="test")
    if method == "publish_board":
        return server.publish_board("key", params.pop("room_id"), params, session)
    return server.execute("key", method, params, session)


async def refused(request, code):
    with pytest.raises((ClientError, CollaborationError)) as err:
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


@pytest.mark.parametrize("provider", ["native", "slack"])
def test_public_sequence(tmp_path, provider):
    async def scenario():
        api = Simulated()
        async with backend(tmp_path, api) as server:
            if provider == "native":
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
            if provider == "native":
                assert not server.db.list_rooms(server.tokens["a"])
                return
            assert len({envelope.decode(w)["kind"] for w in api.posts}) == 13
            assert all(w.startswith("teamup-op v1 ") for w in api.posts)
            await refused(
                server.execute("key", "publish_board", draft), "invalid_request"
            )

    asyncio.run(scenario())


def test_rejected_key_advances_only_on_a_later_call(tmp_path):
    async def scenario():
        api = Simulated()
        async with backend(tmp_path, api) as server:
            room = await create(server)
            await call(server, "register", "b")
            await call(server, "join_room", "b", room_id=room)
            count = len(api.posts)
            for i in (1, 2):
                await refused(message(server, room, who="b"), "board_ack_required")
                assert len(api.posts) == count + i
            await ack(server, room, "b")
            api.failure = "lost"
            sent = await message(server, room, who="b")
            assert await message(server, room, who="b") == sent
            await refused(message(server, room, "changed", "b"), "idempotency_conflict")
            assert len(api.posts) == count + 4
        async with backend(tmp_path / "cold", api) as other:
            await call(other, "register", "b")
            assert await message(other, room, who="b") == sent
            assert len(api.posts) == count + 4

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "policy",
    [
        "single_workspace",
        "full_history",
        "unique_order",
        "editing_disabled",
        "deletion_restricted",
    ],
)
def test_unknown_proof_is_only_a_group(tmp_path, policy):
    async def scenario():
        api = Simulated()
        async with backend(tmp_path / "seed", api) as seed:
            await create(seed)
        api.policy[policy] = False
        async with backend(tmp_path, api) as server:
            await call(server, "register")
            room = server.room_id
            await refused(
                call(server, "create_room", name="Demo"), "unsupported_capability"
            )
            await refused(
                call(server, "join_room", room_id=room), "unsupported_capability"
            )
            assert len(api.posts) == 1
            await message(server, room)
            assert api.posts[-1].startswith("[TeamUp pilot")
            assert (await call(server, "read_messages", room_id=room))["messages"][-1][
                "text"
            ] == "hi"

    asyncio.run(scenario())


@pytest.mark.parametrize("lost", [False, True])
def test_sticky_mode_survives_restart(tmp_path, lost):
    async def scenario():
        api = Simulated()
        async with backend(tmp_path, api) as server:
            if lost:
                api.failure = "outcome_unknown"
                await refused(create(server), "outcome_unknown")
            else:
                await create(server)
        api.proof = False
        async with backend(tmp_path, api) as server:
            await refused(message(server, server.room_id), "unsupported_capability")
            assert len(api.posts) == 1

    asyncio.run(scenario())


@pytest.mark.parametrize("error", ["not_sent", "access_denied", "rate_limited"])
def test_only_first_denial_releases(tmp_path, error):
    async def scenario():
        api = Simulated()
        async with backend(tmp_path, api) as server:
            api.failure = error
            await refused(create(server), error)
            assert not server.public.fold.pins_mode()
            room = await create(server)
            await ack(server, room)
            api.failure = "outcome_unknown"
            await refused(message(server, room), "outcome_unknown")
            await refused(message(server, room, "changed"), "idempotency_conflict")
            await refused(call(server, "leave_room", room_id=room), "pending")
            api.failure = error
            await refused(message(server, room), "outcome_unknown")
            await refused(call(server, "leave_room", room_id=room), "pending")
            api.add(api.posts[-1])
            result = await message(server, room)
            assert api.posts[-1] == api.posts[-2]
            assert len(api.posts) == 5
            api.add(api.posts[-1])
            assert await message(server, room) == result
            assert await call(server, "leave_room", room_id=room)
        async with backend(tmp_path / "cold", api) as other:
            await call(other, "register")
            assert await message(other, room) == result

    asyncio.run(scenario())


def test_uncertain_rejection_and_concurrent_next_call(tmp_path):
    async def scenario():
        api = Simulated()
        async with backend(tmp_path, api) as server:
            room = await create(server)
            await call(server, "register", "b")
            await call(server, "join_room", "b", room_id=room)
            api.failure = "outcome_unknown"
            await refused(message(server, room, who="b"), "outcome_unknown")
            api.add(api.posts[-1])
            await refused(message(server, room, who="b"), "board_ack_required")
            assert len(api.posts) == 3
            await ack(server, room, "b")
            results = await asyncio.gather(
                *(message(server, room, who="b") for _ in range(2)),
                return_exceptions=True,
            )
            assert len(api.posts) == 5 and any(isinstance(r, dict) for r in results)
            assert all(
                isinstance(r, dict) or r.code == "outcome_unknown" for r in results
            )
            assert (
                envelope.decode(api.posts[2])["op_id"]
                != envelope.decode(api.posts[-1])["op_id"]
            )

    asyncio.run(scenario())


def test_crash_before_post_and_reopen(tmp_path):
    async def scenario():
        api = Simulated()
        async with backend(tmp_path, api) as server:
            api.failure = "crash"
            with pytest.raises(InterruptedError):
                await create(server)
            assert not api.history
        async with backend(tmp_path, api) as server:
            await refused(create(server), "outcome_unknown")
            assert await create(server)
            assert len(api.posts) == 2 and api.posts[0] == api.posts[1]

    asyncio.run(scenario())


def test_board_binding_and_privacy(tmp_path):
    async def scenario():
        api = Simulated()
        async with backend(tmp_path, api) as server:
            await refused(
                call(server, "create_room", name="secret", visibility="private"),
                "private_transport_unavailable",
            )
            assert api.walks == 0
            room = await create(server)
            draft = {"version": 1, "rules": "r", "protocol": "p"}
            await refused(server.publish_board("bad", room, draft), "unauthorized")
            await refused(server.publish_board("key", room, draft), "not_registered")
            await refused(
                call(server, "publish_board", room_id=room, **draft, member_id=room),
                "invalid_request",
            )
            await refused(
                call(server, "ack_board", room_id=room, version=1),
                "board_read_required",
            )
            await refused(
                call(
                    server,
                    "publish_board",
                    room_id=room,
                    version=1,
                    rules="界" * 8000,
                    protocol="界" * 8000,
                ),
                "too_large",
            )
            assert len(api.posts) == 1

    asyncio.run(scenario())


def test_sender_attribution_and_cold_state(tmp_path):
    async def scenario():
        api = Simulated()
        second = Simulated("U2", api.history)
        async with (
            backend(tmp_path / "a", api) as a,
            backend(tmp_path / "b", second) as b,
        ):
            room = await create(a)
            original = api.posts[0]
            api.add(original, user=None)
            api.add(original, team="foreign")
            api.add(original, thread_ts="1.000001")
            await call(b, "register")
            await call(b, "join_room", room_id=room)
            await call(a, "list_rooms")

            def state(s):
                return s.public.fold.read(readers=(), snapshot_us=0)

            left, right = state(a), state(b)
            assert left == right and set(left["roster"].values()) == {"U1", "U2"}
            assert left["status"] == "ready"
            api.add("erased", edited={})
            await refused(call(a, "leave_room", room_id=room), "diverged")

    asyncio.run(scenario())


def test_lost_database_different_wire_clears_reservation(tmp_path):
    async def scenario():
        api = Simulated()
        async with backend(tmp_path, api) as server:
            room = await create(server)
            await ack(server, room)
            api.failure = "outcome_unknown"
            await refused(message(server, room), "outcome_unknown")
            first = api.posts[-1]
        async with backend(tmp_path / "cold", api) as other:
            await call(other, "register")
            await ack(other, room)
            api.failure = "outcome_unknown"
            await refused(message(other, room), "outcome_unknown")
            second = api.posts[-1]
            assert first != second
            assert envelope.decode(first)["op_id"] == envelope.decode(second)["op_id"]
            api.add(first)
            api.add(second)
            receipt = await message(other, room)
            assert receipt["message_id"]
            assert await call(other, "leave_room", room_id=room)

    asyncio.run(scenario())


def test_reordered_page_and_non_final_row(tmp_path, monkeypatch):
    async def scenario():
        api = Simulated()
        async with backend(tmp_path, api) as server:
            room = await create(server)
            await ack(server, room)
            api.unordered = True
            await refused(message(server, room), "history_gap")
            api.unordered = False
            assert len(api.posts) == 2
            fold = server.public.fold
            monkeypatch.setattr(fold, "_settle", 10)
            await refused(message(server, room), "outcome_unknown")
            await refused(message(server, room), "outcome_unknown")
            assert len(api.posts) == 3

    asyncio.run(scenario())


def test_private_genesis_and_unknown_identity(tmp_path):
    async def scenario():
        api = Simulated()
        async with backend(tmp_path / "seed", api) as seed:
            await create(seed)
        op = envelope.decode(api.posts[0])
        op["args"]["visibility"] = "private"
        api.history[0]["text"] = envelope.encode(op)
        async with backend(tmp_path, api) as server:
            await call(server, "register")
            await refused(call(server, "list_rooms"), "private_transport_unavailable")
            await refused(
                call(server, "create_room", name="x"), "private_transport_unavailable"
            )
            assert len(api.posts) == 1

    asyncio.run(scenario())


def test_earlier_walk_cannot_authorize_repost(tmp_path, monkeypatch):
    async def scenario():
        api = Simulated()
        async with backend(tmp_path, api) as server:
            room = await create(server)
            await ack(server, room)
            api.failure = "outcome_unknown"
            await refused(message(server, room), "outcome_unknown")
            monkeypatch.setattr("teamup_client._fold_writes.monotonic", lambda: 0)
            await refused(message(server, room), "outcome_unknown")
            assert len(api.posts) == 3

    asyncio.run(scenario())


def test_racing_creators_expose_one_folded_id(tmp_path):
    async def scenario():
        api = Simulated()
        second = Simulated("U2", api.history)
        async with (
            backend(tmp_path / "left", api) as a,
            backend(tmp_path / "right", second) as b,
        ):
            await asyncio.gather(call(a, "register"), call(b, "register"))
            results = await asyncio.gather(
                call(a, "create_room", name="A"),
                call(b, "create_room", name="B"),
                return_exceptions=True,
            )
            assert len(api.posts) == len(second.posts) == 1
            (winner,) = [r for r in results if isinstance(r, dict)]
            (loser,) = [r for r in results if isinstance(r, ClientError)]
            assert loser.code == "conflict"
            for server in (a, b):
                assert (await call(server, "list_rooms"))["rooms"][0][
                    "room_id"
                ] == winner["room_id"]

    asyncio.run(scenario())


def test_local_post_policy_never_changes_replica_digest(tmp_path):
    from hashlib import sha256

    async def scenario():
        api = Simulated()
        read_only = Simulated("U2", api.history)
        read_only.read_only = True
        async with (
            backend(tmp_path / "writer", api) as a,
            backend(tmp_path / "reader", read_only) as b,
        ):
            room = await create(a)
            await call(b, "register")
            await refused(call(b, "join_room", room_id=room), "access_denied")

            def digest(server):
                state = server.public.fold.read(readers=(), snapshot_us=0)
                return sha256(json.dumps(state, sort_keys=True).encode()).digest()

            assert digest(a) == digest(b)

    asyncio.run(scenario())


def test_two_denials_then_success_with_fresh_database(tmp_path):
    async def scenario():
        api = Simulated()
        async with backend(tmp_path, api) as server:
            room = await create(server)
            await call(server, "register", "b")
            await call(server, "join_room", "b", room_id=room)
            for _ in range(2):
                await refused(message(server, room, who="b"), "board_ack_required")
            await ack(server, room, "b")
        async with backend(tmp_path / "cold", api) as cold:
            await call(cold, "register", "b")
            result = await message(cold, room, "updated", "b")
            assert result["message_id"]
            assert await message(cold, room, "updated", "b") == result
            assert len(api.posts) == 6
            assert len({envelope.decode(w)["op_id"] for w in api.posts}) == 6

    asyncio.run(scenario())


def test_agent_board_publication_is_absent():
    from pathlib import Path

    tools = json.loads(
        (Path(__file__).parents[1] / "golden" / "mcp_tools.json").read_text(
            encoding="utf-8"
        )
    )["tools"]
    assert "teamup_get_board" in tools and "teamup_publish_board" not in tools


def test_confirmation_requires_a_walk_started_after_post(tmp_path, monkeypatch):
    class Busy(Simulated):
        pause = False

        async def http(self, request):
            if self.pause:
                if request.url.path.endswith("chat.postMessage"):
                    self.posting.set()
                    await asyncio.wait_for(self.reading.wait(), timeout=5)
                    response = await super().http(request)
                    self.pause = False
                    self.committed.set()
                    return response
                if (
                    request.url.path.endswith("conversations.history")
                    and self.posting.is_set()
                ):
                    # B has read the last page just before A's message commits.
                    before = await super().http(request)
                    self.reading.set()
                    await asyncio.wait_for(self.committed.wait(), timeout=5)
                    return before
            return await super().http(request)

    async def scenario():
        api = Busy()
        async with backend(tmp_path, api) as server:
            room = await create(server)
            await ack(server, room)
            await call(server, "register", "b")
            await call(server, "join_room", "b", room_id=room)
            api.posting, api.reading, api.committed = (
                asyncio.Event() for _ in range(3)
            )
            monkeypatch.setattr(server.public.fold, "_timer", lambda: 100)
            monkeypatch.setattr("teamup_client._fold_writes.monotonic", lambda: 100)
            api.pause = True
            before = len(api.posts)
            posted = asyncio.create_task(message(server, room))
            await asyncio.wait_for(api.posting.wait(), timeout=5)
            await call(server, "list_rooms", "b")
            try:
                result = await posted
            except ClientError as exc:
                pytest.fail(
                    f"confirmation returned {exc.code} after {len(api.posts) - before} POSTs"
                )
            assert result["message_id"]
            assert len(api.posts) == before + 1

    asyncio.run(scenario())


def test_long_walk_cannot_settle_an_early_page(tmp_path, monkeypatch):
    class Slow(Simulated):
        now_read = 0

        async def http(self, request):
            result = await super().http(request)
            if request.url.path.endswith("conversations.history"):
                self.now_read += 10
            return result

    async def scenario():
        api = Slow()
        async with backend(tmp_path, api) as server:
            room = await create(server)
            history = server.public
            original = envelope.decode(api.posts[0])
            original["op_id"] = "00000000-0000-0000-0000-000000000123"
            api.add(envelope.encode(original))
            api.now_read = 0
            monkeypatch.setattr(history.fold, "_timer", lambda: api.now_read)
            monkeypatch.setattr(
                "teamup_client._fold_writes.monotonic", lambda: api.now_read
            )
            monkeypatch.setattr(history.fold, "_settle", 5)
            await history.refresh()
            assert history.fold.unsettled()
            api.now_read = 10.1
            await history.refresh()
            assert history.fold.unsettled()
            await history.refresh()
            assert not history.fold.unsettled()
            assert history.fold.public_state() == room

    asyncio.run(scenario())


def test_leave_after_pending_ack_settles(tmp_path):
    async def scenario():
        api = Simulated()
        async with backend(tmp_path, api) as server:
            room = await create(server)
            await call(server, "register", "b")
            await call(server, "join_room", "b", room_id=room)
            api.failure = "outcome_unknown"
            await refused(ack(server, room, "b"), "outcome_unknown")
            api.add(api.posts[-1])
            count = len(api.posts)
            await call(server, "leave_room", "b", room_id=room)
            assert (
                len(api.posts) == count + 1
                and envelope.decode(api.posts[-1])["kind"] == "leave_room"
            )

    asyncio.run(scenario())


def test_missing_user_on_reopen_blocks_plain_sends(tmp_path):
    async def scenario():
        api = Simulated()
        async with backend(tmp_path, api) as server:
            await create(server)
        api.user = None
        async with backend(tmp_path, api, real=True) as server:
            await refused(
                message(server, server.room_id, "text", "new"), "unsupported_capability"
            )
            assert len(api.posts) == 1
        async with backend(tmp_path / "clean", api, real=True) as fresh:
            await call(fresh, "register")
            await message(fresh, fresh.room_id)
            assert api.posts[-1].startswith("[TeamUp ")

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "method,params,code",
    [
        ("create_room", {"name": "Demo"}, "unsupported_capability"),
        ("get_board", {"room_id": "10000000-0000-4000-8000-000000000001"}, "not_found"),
    ],
)
def test_ordinary_offline_checks_are_local(tmp_path, method, params, code):
    class Offline(Simulated):
        async def http(self, request):
            pytest.fail("Unexpected authorization request")

    async def scenario():
        async with backend(tmp_path, Offline(), real=True) as server:
            await refused(call(server, method, **params), code)

    asyncio.run(scenario())


def test_held_post_restarts_wait_on_return_or_cancellation(tmp_path, monkeypatch):
    class Held(Simulated):
        hold = False

        async def http(self, request):
            if self.hold and request.url.path.endswith("chat.postMessage"):
                self.hold = False
                self.posts.append(json.loads(request.content)["text"])
                self.posting.set()
                await self.release.wait()
                raise httpx.ReadTimeout("lost")
            return await super().http(request)

    async def scenario(cancel):
        api = Held()
        async with backend(tmp_path / str(cancel), api) as server:
            room = await create(server)
            await ack(server, room)
            now = 10
            monkeypatch.setattr(server.public.fold, "_timer", lambda: now)
            monkeypatch.setattr(server.public.fold, "_settle", 5)
            monkeypatch.setattr("teamup_client._fold_writes.monotonic", lambda: now)
            api.posting, api.release = asyncio.Event(), asyncio.Event()
            api.hold = True
            first = asyncio.create_task(message(server, room))
            await asyncio.wait_for(api.posting.wait(), timeout=5)
            now = 20
            api.failure = "outcome_unknown"
            await refused(message(server, room), "outcome_unknown")
            assert len(api.posts) == 3
            if cancel:
                first.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await first
            else:
                api.release.set()
                await refused(first, "outcome_unknown")
            now = 24
            await refused(message(server, room), "outcome_unknown")
            assert len(api.posts) == 3
            now = 25
            await refused(message(server, room), "outcome_unknown")
            assert len(api.posts) == 4 and api.posts[-1] == api.posts[-2]

    for cancel in (False, True):
        asyncio.run(scenario(cancel))
        monkeypatch.undo()


def test_publish_after_account_change_never_posts(tmp_path):
    async def scenario():
        api = Simulated()
        async with backend(tmp_path, api) as first:
            room = await create(first)
        replacement = Simulated("U2", api.history)
        async with backend(tmp_path, replacement) as second:
            await refused(
                call(
                    second,
                    "publish_board",
                    room_id=room,
                    version=1,
                    rules="r",
                    protocol="p",
                ),
                "binding_changed",
            )
            assert not replacement.posts

    asyncio.run(scenario())


def test_concurrent_board_writes_have_one_winner(tmp_path):
    async def scenario():
        first = Simulated()
        second = Simulated(first.user, first.history)
        async with (
            backend(tmp_path / "first", first) as a,
            backend(tmp_path / "second", second) as b,
        ):
            room = await create(a)
            await call(b, "register")
            await ack(a, room)
            await ack(b, room)
            results = await asyncio.gather(
                *(
                    call(
                        server,
                        "publish_board",
                        room_id=room,
                        version=1,
                        rules=rules,
                        protocol="p",
                    )
                    for server, rules in ((a, "left"), (b, "right"))
                ),
                return_exceptions=True,
            )
            (winner,) = [i for i, r in enumerate(results) if isinstance(r, dict)]
            (loser,) = [r for r in results if isinstance(r, ClientError)]
            assert loser.code == "conflict"
            assert all(
                envelope.decode(api.posts[-1])["kind"] == "publish_board"
                for api in (first, second)
            )
            for server in (a, b):
                board = await call(server, "get_board", room_id=room)
                assert (
                    board["version"] == 2
                    and board["rules"] == ("left", "right")[winner]
                )

    asyncio.run(scenario())


def test_bounded_absence_and_post_budget_over_100_rows(tmp_path, monkeypatch):
    full = []

    async def scenario():
        api = Simulated()
        for n in range(150):
            api.add(f"chat {n}")
        async with backend(tmp_path, api) as server:
            room = await create(server)
            await call(server, "register", "b")
            await call(server, "join_room", "b", room_id=room)
            await ack(server, room, "b")
            fold = server.public.fold
            refresh = fold.refresh

            def record(*args, **kwargs):
                full.append(kwargs.get("full", True))
                return refresh(*args, **kwargs)

            monkeypatch.setattr(fold, "refresh", record)
            posts = len(api.posts)
            api.walks = 0
            full.clear()
            api.failure = "outcome_unknown"
            with pytest.raises(ClientError) as lost:
                await message(server, room, who="b")
            assert lost.value.code == "outcome_unknown"
            assert api.walks == 2
            assert len(api.posts) == posts + 1
            sent = await message(server, room, who="b")
            assert api.walks == 5
            assert len(api.posts) == posts + 2
            assert api.posts[-1] == api.posts[-2]
            assert sum(row["text"] == api.posts[-1] for row in api.history) == 1
            assert await message(server, room, who="b") == sent
            assert len(api.posts) == posts + 2
            assert full and not any(full)

    asyncio.run(scenario())


async def seed_channel(path, api):
    async with backend(path, api) as other:
        await call(other, "register", "b")
        return (await call(other, "create_room", "b", name="Second"))["room_id"]


def test_public_channels_route_by_folded_id_and_recover_pending(tmp_path):
    async def scenario():
        primary, extra = Simulated(), Simulated(channel="C2")
        second = await seed_channel(tmp_path / "creator", extra)
        path = tmp_path / "profile"
        async with backend(path, primary, extras=[extra]) as server:
            first = await create(server)
            assert first != second
            before = primary.walks, extra.walks
            assert (await call(server, "list_rooms"))["rooms"] == [
                {"channel": "C", "room_id": first}
            ]
            assert (primary.walks, extra.walks) == before
            result = await call(server, "list_joinable_rooms")
            assert result["rooms"] == [{"channel": "C2", "room_id": second}]
            assert primary.walks == before[0] and extra.walks > before[1]
            await call(server, "join_room", room_id=second)
            before = primary.walks, extra.walks
            assert not (await call(server, "list_joinable_rooms"))["rooms"]
            assert len((await call(server, "list_rooms"))["rooms"]) == 2
            assert (primary.walks, extra.walks) == before
            for room in [first, second]:
                await ack(server, room)
            sent = await message(server, first)
            extra.failure = "outcome_unknown"
            await refused(message(server, second), "outcome_unknown")
            frozen = extra.posts[-1]
            member = await call(server, "register")
        async with backend(path, primary) as server:
            assert await call(server, "register") == member
            await refused(message(server, second), "not_found")
            assert await message(server, first) == sent
        async with backend(path, primary, extras=[extra]) as server:
            assert await call(server, "register") == member
            assert len((await call(server, "list_rooms"))["rooms"]) == 2
            # Reopening starts a fresh absence window before an explicit retry.
            await refused(message(server, second), "outcome_unknown")
            assert extra.posts.count(frozen) == 1
            result = await message(server, second)
            assert extra.posts[-2:] == [frozen, frozen]
            assert result["room_id"] == second
            assert await message(server, second) == result
            assert await message(server, first) == sent
            assert primary.posts.count(frozen) == 0
            extra.proof = False
            before = len(primary.posts), len(extra.posts)
            await refused(message(server, second), "unsupported_capability")
            assert (len(primary.posts), len(extra.posts)) == before
            assert (await call(server, "list_joinable_rooms"))["channels"] == [
                {"channel": "C2", "state": "unavailable"}
            ]
            assert await message(server, first) == sent
            primary.proof = False
            assert (await call(server, "list_joinable_rooms"))["channels"] == [
                {"channel": channel, "state": "unavailable"} for channel in ("C", "C2")
            ]
            await refused(message(server, first), "unsupported_capability")
            assert (len(primary.posts), len(extra.posts)) == before

    asyncio.run(scenario())


def test_directory_no_room_then_creation_and_unverified_primary(tmp_path):
    async def scenario():
        first, second = Simulated(), Simulated(channel="C2")
        async with backend(tmp_path, first, extras=[second]) as server:
            await call(server, "register")
            assert (await call(server, "list_joinable_rooms"))["channels"] == [
                {"channel": channel, "state": "no_room"} for channel in ("C", "C2")
            ]
            room = await seed_channel(tmp_path / "remote", second)
            first.proof = False
            answer = await call(server, "list_joinable_rooms")
            assert answer["rooms"] == [{"room_id": room, "channel": "C2"}]
            assert answer["channels"] == [{"channel": "C", "state": "unavailable"}]
            await refused(
                call(server, "create_room", name="A"), "unsupported_capability"
            )
            assert not first.posts
            await call(server, "join_room", room_id=room)
        async with backend(tmp_path, first) as server:
            assert await server._mode() is None
            assert server.public is None

    asyncio.run(scenario())


def test_removed_extra_does_not_pin_an_ordinary_primary(tmp_path):
    async def scenario():
        primary, extra = Simulated(), Simulated(channel="C2")
        await seed_channel(tmp_path / "creator", extra)
        async with backend(tmp_path, primary, extras=[extra]) as server:
            await call(server, "register")
            primary.proof = False
            assert (await call(server, "list_joinable_rooms"))["rooms"]
        # No primary fold was opened. A missing user must still permit the
        # ordinary bot-ID path, even with a retained secondary projection.
        primary.user = None
        async with backend(tmp_path, primary, real=True) as server:
            await call(server, "register", "new")
            await message(server, server.room_id, who="new")
            assert len(primary.posts) == 1 and primary.posts[0].startswith("[TeamUp ")
            assert len(extra.posts) == 1

    asyncio.run(scenario())


def test_directory_pages_known_rooms_without_more_history(tmp_path):
    async def scenario():
        primary, extra = Simulated(), Simulated(channel="C2")
        ids = sorted(
            [
                await seed_channel(tmp_path / "one", primary),
                await seed_channel(tmp_path / "two", extra),
            ]
        )
        async with backend(tmp_path, primary, extras=[extra]) as server:
            await call(server, "register")
            first = await call(server, "list_joinable_rooms", limit=1)
            before = primary.walks, extra.walks
            assert first["next_after"] == first["rooms"][0]["room_id"] == ids[0]
            last = await call(
                server, "list_joinable_rooms", after=first["next_after"], limit=1
            )
            assert last["rooms"][0]["room_id"] == ids[1]
            assert last["next_after"] is None
            assert (primary.walks, extra.walks) == before

    asyncio.run(scenario())


def test_directory_persistent_rate_limit_allows_next_channel(tmp_path):
    class Limited(Simulated):
        async def http(self, request):
            if request.url.path.endswith("history"):
                self.walks += 1
                return httpx.Response(429)
            return await super().http(request)

    async def scenario():
        primary = Simulated()
        limited, healthy = Limited(channel="C2"), Simulated(channel="C3")
        third = await seed_channel(tmp_path / "remote", healthy)
        before = healthy.walks
        async with backend(tmp_path, primary, extras=[limited, healthy]) as server:
            await create(server)
            first = await call(server, "list_joinable_rooms")
            assert first["channels"] == [
                {"channel": "C2", "state": "rate_limited"},
                {"channel": "C3", "state": "unread"},
            ]
            assert limited.walks == 1 and healthy.walks == before
            second = await call(server, "list_joinable_rooms")
            assert second["rooms"] == [{"channel": "C3", "room_id": third}]
            assert second["channels"] == [{"channel": "C2", "state": "rate_limited"}]
            assert limited.walks == 2 and healthy.walks > before

        # Once every channel has had a turn, failed attempts still rotate.
        left, right = Limited(), Limited(channel="C2")
        async with backend(tmp_path / "pair", left, extras=[right]) as server:
            await call(server, "register")
            for expected in [(1, 0), (1, 1), (2, 1), (2, 2)]:
                await call(server, "list_joinable_rooms")
                assert (left.walks, right.walks) == expected

    asyncio.run(scenario())


@pytest.mark.parametrize("failure", ["unsupported_capability", "unavailable"])
def test_unchecked_target_keeps_uncertain_post(tmp_path, monkeypatch, failure):
    def locked():
        raise sqlite3.OperationalError("database is locked")

    async def scenario():
        primary, extra = Simulated(), Simulated(channel="C2")
        second = await seed_channel(tmp_path / "remote", extra)
        async with backend(tmp_path, primary, extras=[extra]) as server:
            first = await create(server)
            await call(server, "list_joinable_rooms")
            await call(server, "join_room", room_id=second)
            await ack(server, second)
            extra.failure = "outcome_unknown"
            await refused(message(server, second), "outcome_unknown")
            wire = extra.posts[-1]
            before = len(primary.posts), len(extra.posts)
            with monkeypatch.context() as patch:
                if failure == "unavailable":
                    patch.setattr(server.multi.bind("C2").fold, "public_state", locked)
                else:
                    patch.setattr(extra, "proof", False)
                await refused(message(server, second), failure)
                await call(server, "get_board", room_id=first)
                extra.add(wire)  # Late delivery while a local lookup is impossible.
            receipt = await message(server, second)
            assert receipt["room_id"] == second
            assert await message(server, second) == receipt
            assert extra.posts.count(wire) == 1
            assert (len(primary.posts), len(extra.posts)) == before
            await refused(message(server, server.room_id), "not_found")

    asyncio.run(scenario())


def test_directory_deadline_rate_limit_and_failures(tmp_path, monkeypatch):
    class Delayed(Simulated):
        async def http(self, request):
            if request.url.path.endswith("history"):
                started.set()
                await release.wait()
                return httpx.Response(429 if self.limited else 403)
            return await super().http(request)

    async def scenario():
        primary = Simulated()
        known = await seed_channel(tmp_path / "other", primary)
        slow, last = Delayed(channel="C2"), Simulated(channel="C3")
        slow.limited = True
        async with backend(tmp_path, primary, extras=[slow, last]) as server:
            await call(server, "register")
            # Prime local state independently of the time budget being tested.
            await server.multi.bind("C").sync()
            monkeypatch.setattr("teamup_client._fold_writes._DIRECTORY_SECONDS", 0.5)
            result = await asyncio.wait_for(call(server, "list_joinable_rooms"), 2)
            assert started.is_set()
            assert result["rooms"] == [{"channel": "C", "room_id": known}]
            assert result["channels"] == [
                {"channel": "C2", "state": "reading"},
                {"channel": "C3", "state": "unread"},
            ]
            release.set()
            result = await call(server, "list_joinable_rooms")
            assert result["channels"][0]["state"] == "rate_limited"
            assert last.walks == 0
            slow.limited = False
            result = await call(server, "list_joinable_rooms")
            assert result["channels"][0]["state"] == "unavailable"
            assert result["rooms"][0]["room_id"] == known
            assert last.walks == 1

    started, release = asyncio.Event(), asyncio.Event()
    asyncio.run(scenario())
