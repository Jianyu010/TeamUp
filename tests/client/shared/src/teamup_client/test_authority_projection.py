"""Public projection crash fences over a real authority and a recording wire."""

import asyncio
import secrets
from dataclasses import replace

import pytest
from teamup_client._authority_projection import Projection, initialize_projection
from teamup_client.communication import Change, Page, ProviderError
from teamup_core import Collaboration


def brief(status):
    """The three fields the older assertions compare; status() now carries evidence."""
    return {key: status[key] for key in ("state", "cursor", "pending")}


class Wire:
    author_id = "bot"
    rejection = None
    offline = False
    uncertain = False

    def __init__(self):
        self.events = []
        self.posts = []
        self.reads = 0

    async def authorize(self):
        pass

    async def read_changes(self, checkpoint):
        assert checkpoint is None
        self.reads += 1
        if self.offline:
            raise ProviderError("unavailable")
        return Page(tuple(self.events), None)

    async def send_message(self, message):
        if self.rejection:
            raise ProviderError(self.rejection)
        assert message.conversation == "group" and not message.targets
        self.posts.append(message)
        ref = str(len(self.posts))
        event = Change(ref, "message", "group", ref, self.author_id, message.text)
        self.events.insert(0, event)
        if self.uncertain:
            raise ProviderError("outcome_unknown")
        return ref


@pytest.fixture
def profile(tmp_path):
    tmp_path.chmod(0o700)
    enrollment, token = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    core = Collaboration(tmp_path / "core.sqlite3", {"owner": enrollment})
    password = secrets.token_urlsafe(32)
    core.create_account("owner", password)
    core.enroll(
        core.login("owner", password)["access_token"],
        harness_instance_id="h",
        session_key="s",
        member_token=token,
        name="Projection",
        description="Read public messages",
    )
    room = core.create_room(token, "Shared", "Rules", "Protocol")["room_id"]
    core.read_board(token, room)
    core.confirm_board(token, room, 1)
    wire = Wire()
    projection_id = initialize_projection(tmp_path)
    wire.projection_id = projection_id

    def open_projection(**changes):
        args = {
            "room_id": room,
            "group_id": "group",
            "deployment": core.deployment_id,
            "epoch": 1,
            "writer": "one",
            "author_id": "bot",
            "token": token,
            "projection_id": projection_id,
        }
        return Projection(core, wire, tmp_path, **{**args, **changes})

    def send(text):
        return core.send_message(token, room, text, text)["message_id"]

    return wire, open_projection, send, core, token, room


def test_recover_only_from_exact_authenticated_observation(profile):
    wire, start, send, core, token, room = profile
    first, second = send("first"), send("second")
    wire.uncertain = True
    p = start()
    assert brief(asyncio.run(p.flush())) == {
        "state": "uncertain",
        "cursor": 0,
        "pending": first,
    }
    p.close()
    p = start()
    wire.uncertain = False
    actual = wire.events.pop()
    for bad in (
        [],
        [replace(actual, author="human")],
        [replace(actual, conversation="elsewhere")],
    ):
        wire.events = bad
        assert asyncio.run(p.flush())["pending"] == first
    wire.offline = True
    assert asyncio.run(p.flush())["pending"] == first
    assert len(wire.posts) == 1
    wire.offline = False
    wire.events = [actual, actual]
    assert brief(asyncio.run(p.flush())) == {
        "state": "ready",
        "cursor": second,
        "pending": None,
    }
    assert [m.text.split("\n", 1)[1] for m in wire.posts] == ["first", "second"]
    assert len(core.history(token, room, 0, 50)["messages"]) == 2
    assert all(token not in m.text for m in wire.posts)
    p.close()
    with pytest.raises(ProviderError, match="pin_mismatch"):
        start(writer="other")


@pytest.mark.parametrize(
    "old,new", [(" one ", " other "), (" 1 ", " 2 "), ("body", "changed")]
)
def test_foreign_or_conflicting_marker_fences_even_after_restart(profile, old, new):
    wire, start, send, *_ = profile
    first = send("body")
    p = start()
    wire.uncertain = True
    asyncio.run(p.flush())
    event = wire.events[0]
    wire.events.append(replace(event, text=event.text.replace(old, new)))
    assert asyncio.run(p.flush())["state"] == "fenced"
    p.close()
    wire.events.clear()
    p = start()
    assert asyncio.run(p.flush())["state"] == "fenced"
    with pytest.raises(ValueError):
        p.abandon(first)
    assert len(wire.posts) == 1
    p.close()


def test_owner_resolution_and_definite_failure(profile):
    wire, start, send, *_ = profile
    first, second = send("one"), send("two")

    # Unknown by default: a generic send failure keeps the fence and never retries.
    p = start()
    wire.rejection = "not_sent"
    assert brief(asyncio.run(p.flush())) == {
        "state": "uncertain",
        "cursor": 0,
        "pending": first,
    }
    assert not wire.posts
    with pytest.raises(ValueError):
        p.abandon(second)
    assert p.abandon(first)["cursor"] == first
    p.close()

    # Synthetic declaration only: this adapter proves the provider did not accept it.
    wire.definite_non_acceptance = frozenset({"not_sent"})
    p = start()
    wire.rejection = "not_sent"
    status = asyncio.run(p.flush())
    assert status["pending"] is None and status["cursor"] == first
    assert not wire.posts
    wire.rejection = None
    wire.events.clear()
    assert asyncio.run(p.flush())["cursor"] == second
    assert len(wire.posts) == 1
    p.close()


def test_private_room_never_publishes(profile):
    wire, start, _send, core, token, _room = profile
    private = core.create_room(token, "Private", None, None, visibility="private")[
        "room_id"
    ]
    p = start(room_id=private)
    assert asyncio.run(p.flush())["state"] == "unavailable"
    assert not wire.posts and not wire.reads
    p.close()


def test_read_access_rechecked_after_lookup(profile):
    wire, start, send, core, token, room = profile
    send("blocked")
    p = start()
    original = wire.read_changes

    async def change_board(cursor):
        core.publish_board(token, room, 1, "changed", "Protocol")
        return await original(cursor)

    wire.read_changes = change_board
    assert asyncio.run(p.flush())["state"] == "unavailable"
    assert not wire.posts
    p.close()


def _crash_worker(root, room, token, checkpoint, projection_id):
    import os
    from pathlib import Path

    class CrashWire(Wire):
        async def read_changes(self, cursor):
            if checkpoint == "before_fence":
                os._exit(21)
            return await super().read_changes(cursor)

        async def send_message(self, message):
            if checkpoint == "before_post":
                os._exit(21)
            # The provider accepted it, but the process dies before returning the receipt.
            Path(root, "published").write_text(message.text, encoding="utf-8")
            os._exit(21)

    core = Collaboration(root / "core.sqlite3", {})
    p = Projection(
        core,
        CrashWire(),
        root,
        room_id=room,
        group_id="group",
        deployment=core.deployment_id,
        epoch=1,
        writer="one",
        author_id="bot",
        token=token,
        projection_id=projection_id,
    )
    asyncio.run(p.flush())


@pytest.mark.parametrize("checkpoint", ["before_fence", "before_post", "after_post"])
def test_projection_recovers_after_process_exit(profile, checkpoint, tmp_path):
    import multiprocessing

    wire, start, send, _core, token, room = profile
    message_id = send("public")
    child = multiprocessing.get_context("spawn").Process(
        target=_crash_worker,
        args=(tmp_path, room, token, checkpoint, wire.projection_id),
    )
    child.start()
    try:
        child.join(15)
        assert child.exitcode == 21
    finally:
        if child.is_alive():
            child.kill()
            child.join()
    published = tmp_path / "published"
    if checkpoint == "after_post":
        text = published.read_text(encoding="utf-8")
        wire.events.append(Change("ref", "message", "group", "ref", "bot", text))
    p = start()
    try:
        status = asyncio.run(p.flush())
        if checkpoint == "before_post":
            assert brief(status) == {"state": "uncertain", "pending": message_id, "cursor": 0}
            assert not wire.posts
        else:
            assert brief(status) == {"state": "ready", "pending": None, "cursor": message_id}
            assert int(published.exists()) + len(wire.posts) == 1
    finally:
        p.close()


def test_cancellation_cannot_bypass_fence(profile):
    wire, start, send, *_ = profile
    message_id = send("first")

    async def scenario():
        submitted = asyncio.Event()
        original = wire.send_message

        async def wait(message):
            await original(message)
            submitted.set()
            await asyncio.Event().wait()

        wire.send_message = wait
        p = start()
        try:
            active = asyncio.create_task(p.flush())
            await asyncio.wait_for(submitted.wait(), timeout=3)
            with pytest.raises(ValueError):
                p.abandon(message_id)
            active.cancel()
            with pytest.raises(asyncio.CancelledError):
                await active
            assert p.status()["pending"] == message_id
            assert (await p.flush())["cursor"] == message_id
            assert len(wire.posts) == 1
        finally:
            p.close()

    asyncio.run(scenario())


def test_rejected_copies_are_audited_without_stalling_public_sends(profile):
    wire, start, send, core, token, room = profile
    first = send("<!channel>")
    second = core.send_message(token, room, "big", "x" * 3000)["message_id"]
    p = start()
    try:
        assert brief(asyncio.run(p.flush())) == {
            "state": "ready",
            "cursor": second,
            "pending": None,
        }
        assert not wire.posts and not wire.reads
        third = send("safe")
        assert asyncio.run(p.flush())["cursor"] == third
        assert len(wire.posts) == 1
        assert wire.posts[0].text.endswith("\nsafe")
        reads = wire.reads
        assert asyncio.run(p.flush())["cursor"] == third
        assert wire.reads == reads
    finally:
        p.close()
    p = start()
    try:
        with pytest.raises(ValueError):
            p.audit(after=2**63)
        decisions = p.audit()
        assert p.audit(after=first) == decisions[1:]
        assert p.audit(limit=1) == decisions[:1]
        assert [x["message_id"] for x in decisions] == [first, second]
        assert [x["reason"] for x in decisions] == ["unsafe_mention", "oversized"]
        for row in decisions:
            assert set(row) == {
                "message_id",
                "decision",
                "role",
                "reason",
                "recorded_at",
            }
            assert row["decision"] == "rejected" and row["role"] == "projector"
            assert row["recorded_at"].endswith("Z")
    finally:
        p.close()


def test_real_assignment_is_skipped_but_ordinary_retry_keys_still_project(profile):
    wire, start, _, core, token, room = profile
    password = secrets.token_urlsafe(32)
    core.create_account("peer", password)
    peer = secrets.token_urlsafe(32)
    member = core.enroll(
        core.login("peer", password)["access_token"],
        harness_instance_id="h",
        session_key="s2",
        member_token=peer,
        name="Peer",
        description="Receiver",
    )["member_id"]
    core.join_room(peer, room)
    ordinary = core.send_message(token, room, "task-assignment-ordinary", "legitimate")
    task = core.create_task(
        token, room, "task-1", "Work", None, [member], {"closing_criteria": "done"}
    )
    assignment = core.history(token, room, ordinary["message_id"], 1)["messages"][0]
    assert assignment["text"].startswith("Task #")
    row = core.next_public_projection(token, room, ordinary["message_id"])
    assert row == {"message_id": assignment["message_id"], "text": None}
    key = "task-assignment-" + task["task_id"] + "-00000000-1111-2222-3333-444444444444"
    last = core.send_message(token, room, key, "also legitimate")
    p = start()
    try:
        assert asyncio.run(p.flush())["cursor"] == last["message_id"]
        assert [m.text.split("\n", 1)[1] for m in wire.posts] == [
            "legitimate",
            "also legitimate",
        ]
    finally:
        p.close()


def test_owner_abandonment_is_audited_after_restart(profile):
    wire, start, send, *_ = profile
    first = send("uncertain")
    wire.uncertain = True
    p = start()
    asyncio.run(p.flush())
    p.abandon(first)
    p.close()
    p = start()
    try:
        (decision,) = p.audit()
        assert decision["decision"] == "abandoned"
        assert decision["role"] == "profile_owner"
        assert decision["message_id"] == first
        assert decision["reason"] == "owner_abandon"
        assert decision["recorded_at"].endswith("Z")
    finally:
        p.close()


def test_authority_cannot_change_projection_room_visibility(tmp_path):
    from teamup_client._designated import locked_installation, provision
    from teamup_core import CollaborationError
    from teamup_core.reconciliation_ledger import (
        ReconciliationLedger,
        ReconciliationLedgerError,
    )

    root = tmp_path / "designated"
    provision(
        root,
        provider="slack",
        fields={"workspace": "test", "room": "group"},
        author_id="bot",
    )
    with locked_installation(root) as installed:
        core = installed.core
        room = installed.profile["room_id"]
        ledger = tmp_path / "conflicting.jsonl"
        ReconciliationLedger(ledger, core.deployment_id).append(
            "private_room_closed",
            {
                "room_id": room,
                "archived_at": "2026-01-01T00:00:00Z",
                "archive_reason": "manual",
                "production_expires_us": 0,
            },
            "2026-01-01T00:00:00Z",
        )
        with pytest.raises(ReconciliationLedgerError, match="projection"):
            core.reconcile_restored_database(ledger_path=ledger)
        assert (
            core.room_detail(installed.profile["projection_token"], room)["visibility"]
            == "public"
        )

    # The guard applies even to an otherwise authorized owner of a public room.
    path = tmp_path / "state.sqlite3"
    core = Collaboration(path, {})
    password, token = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    core.create_account("owner", password)
    account = core.login("owner", password)["access_token"]
    core.enroll(
        account,
        harness_instance_id="test",
        session_key="a",
        member_token=token,
        name="Lead",
        description="Lead",
    )
    mapped = core.create_room(token, "Mapped", None, None)["room_id"]
    other = core.create_room(token, "Other", None, None)["room_id"]
    pinned = Collaboration(path, {}, projection_room_id=mapped)
    with pytest.raises(CollaborationError, match="forbidden"):
        pinned.update_room_visibility(account, mapped, 1, "private")
    assert pinned.room_detail(token, mapped)["visibility"] == "public"
    pinned.update_room_visibility(account, other, 1, "private")
    assert pinned.room_detail(token, other)["visibility"] == "private"
