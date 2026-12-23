"""Idle event streams share one authorization read a second (#670)."""

import asyncio
import sqlite3
from contextlib import closing
from threading import Event

import pytest
import teamup_core.collaboration as core
from fastapi.testclient import TestClient
from teamup_server import gateway as gateway_module
from teamup_server.collaboration import Collaboration, CollaborationError
from teamup_server.gateway import Gateway
from teamup_server.presence import Presence
from test_contract import KEYS, auth, credential

PASSWORD = "correct horse battery"


def enroll(store, label, key=KEYS["alice"]):
    token = credential(label)
    store.enroll(
        key, harness_instance_id="harness", session_key=label,
        name=label, description="Coordinates assigned work.", member_token=token,
    )
    return token


@pytest.fixture
def store(tmp_path):
    return Collaboration(tmp_path / "team.db", KEYS)


def retire_outside(store, tokens):
    """Retire members the way another process would: nothing notifies this Server."""
    with closing(sqlite3.connect(store_path(store))) as db, db:
        for token in tokens:
            db.execute(
                "UPDATE members SET retired = 1 WHERE token_digest = ?",
                (core._credential_digest(token),),
            )


def store_path(store):
    with store._transaction() as connection:
        return connection.execute("PRAGMA database_list").fetchone()["file"]


def accepted(store, token):
    try:
        store.get_member(token)
    except CollaborationError as error:
        assert error.code == "unauthorized"
        return False
    return True


def test_the_shared_read_accepts_exactly_what_get_member_accepts(store):
    accounts = {}
    for name in ("active", "disabled", "revoked"):
        store.create_account(name, PASSWORD)
        accounts[name] = store.login(name, PASSWORD)["access_token"]
    tokens = {
        "enrolled": enroll(store, "enrolled"),
        "active account": enroll(store, "active", accounts["active"]),
        "disabled account": enroll(store, "disabled", accounts["disabled"]),
        "revoked account": enroll(store, "revoked", accounts["revoked"]),
        "retired": enroll(store, "retired"),
        "released": enroll(store, "released", accounts["active"]),
        "unknown": credential("unknown"),
        "malformed": "not a token",
        "empty": "",
    }
    store.disable_account("disabled")
    with closing(sqlite3.connect(store_path(store))) as db, db:
        db.execute(
            "INSERT INTO revoked_accounts (username_digest, revoked_at, owner_id) "
            "SELECT ?, '2026-01-01T00:00:00Z', owner_id FROM accounts WHERE username = 'revoked'",
            (core._username_digest("revoked"),),
        )
    store.retire_self(tokens["retired"])
    store.release_member_binding(accounts["active"], tokens["released"])

    expected = {name for name, token in tokens.items() if accepted(store, token)}
    assert expected == {"enrolled", "active account"}
    shared = store.authorized_tokens(tokens.values())
    assert {name for name, token in tokens.items() if token in shared} == expected


def test_both_checks_use_one_rule(store, monkeypatch):
    """A new reason to deny a member cannot reach only one of the two."""
    token = enroll(store, "member")
    rule = core._authorized_members
    monkeypatch.setattr(core, "_authorized_members", lambda *args: rule(*args) + " AND 0")
    assert not accepted(store, token)
    assert store.authorized_tokens([token]) == frozenset()


def test_the_shared_read_covers_more_tokens_than_one_statement_binds(store):
    first, last = enroll(store, "first"), enroll(store, "last")
    unknown = [credential(f"unknown {index}") for index in range(2_100)]
    assert store.authorized_tokens([first, *unknown, last]) == {first, last}
    assert store.authorized_tokens([]) == frozenset()


class Streams:
    """Open streams through the Gateway and count the reads they cause."""

    def __init__(self, store, monkeypatch):
        self.store = store
        self.gateway = Gateway(store, Presence(store))
        self.own, self.shared = [], []
        get_member, authorized_tokens = store.get_member, store.authorized_tokens
        self.shared_read = authorized_tokens

        def own(token, **options):
            self.own.append(token)
            return get_member(token, **options)

        def shared(tokens):
            tokens = list(tokens)
            self.shared.append(tokens)
            return self.shared_read(tokens)

        monkeypatch.setattr(store, "get_member", own)
        monkeypatch.setattr(store, "authorized_tokens", shared)

    async def open(self, token):
        """Return a task that ends when the Server closes this stream."""
        frames = self.gateway._event_frames(self.store, token, self.store.inbox_changes(token))
        assert await anext(frames) == ": ready\n\n"

        async def drain():
            return [frame async for frame in frames]

        return asyncio.create_task(drain())

    async def close(self, tasks):
        self.gateway.stop_streams()
        await asyncio.wait_for(asyncio.gather(*tasks), 10)


async def closes_within(tasks, seconds):
    done, pending = await asyncio.wait(tasks, timeout=seconds)
    assert not pending, f"{len(pending)} stream(s) stayed open"
    return [task.result() for task in done]


def test_idle_streams_share_one_read_and_an_outside_denial_closes_only_its_stream(
    store, monkeypatch
):
    tokens = [enroll(store, f"member {index}") for index in range(256)]

    async def scenario():
        streams = Streams(store, monkeypatch)
        tasks = [await streams.open(token) for token in tokens]
        await asyncio.sleep(1.5)
        streams.own.clear()
        streams.shared.clear()
        await asyncio.sleep(3)
        assert 2 <= len(streams.shared) <= 5
        # One own check per stream and second would be about 768.
        assert len(streams.own) <= 64

        retire_outside(store, tokens[100:101])
        assert await closes_within([tasks[100]], 2.5) == [[]]
        await asyncio.sleep(1.2)
        others = tasks[:100] + tasks[101:]
        assert not any(task.done() for task in others)
        await streams.close(others)

    asyncio.run(scenario())


def test_an_idle_stream_asks_for_itself_within_the_documented_time():
    # client-server-v1.md, GET /v1/events. The other tests allow a second more for slow runners.
    assert gateway_module._STREAM_CHECK_SECONDS + gateway_module._SHARED_CHECK_SECONDS == 1.5


def test_a_failed_shared_read_leaves_each_stream_to_its_own_check(store, monkeypatch):
    tokens = [enroll(store, name) for name in ("denied", "kept")]

    async def scenario():
        streams = Streams(store, monkeypatch)

        def fail(_):
            raise sqlite3.OperationalError("disk I/O error")

        streams.shared_read = fail
        denied, kept = [await streams.open(token) for token in tokens]
        retire_outside(store, tokens[:1])
        await closes_within([denied], 2.5)
        await asyncio.sleep(1.2)
        assert not kept.done()
        await streams.close([kept])

    asyncio.run(scenario())


def test_a_stuck_shared_read_leaves_each_stream_to_its_own_check(store, monkeypatch):
    tokens = [enroll(store, name) for name in ("denied", "kept")]
    release = Event()

    async def scenario():
        streams = Streams(store, monkeypatch)

        def stick(_):
            release.wait(30)
            return frozenset()

        streams.shared_read = stick
        denied, kept = [await streams.open(token) for token in tokens]
        await asyncio.sleep(1.2)
        retire_outside(store, tokens[:1])
        await closes_within([denied], 2.5)
        await asyncio.sleep(2)
        assert not kept.done()
        assert len(streams.shared) == 1  # stuck reads do not pile up
        release.set()
        await streams.close([kept])

    try:
        asyncio.run(scenario())
    finally:
        release.set()


def test_a_notification_does_not_wait_for_a_stuck_shared_read(store, monkeypatch):
    monkeypatch.setattr(gateway_module, "_SHARED_CHECK_SECONDS", 10)
    token = enroll(store, "notified")
    member = store.get_member(token)["member_id"]
    entered, release = Event(), Event()

    async def scenario():
        streams = Streams(store, monkeypatch)

        def stick(_):
            entered.set()
            release.wait(30)
            return frozenset()

        streams.shared_read = stick
        frames = streams.gateway._event_frames(store, token, store.inbox_changes(token))
        assert await anext(frames) == ": ready\n\n"
        notified = asyncio.ensure_future(anext(frames))
        assert await asyncio.to_thread(entered.wait, 10)
        streams.own.clear()
        store._notify([member])
        assert await asyncio.wait_for(notified, 3) == "event: inbox_changed\ndata: {}\n\n"
        assert streams.own == [token]  # the frame still needed the stream's own check
        release.set()
        await frames.aclose()

    try:
        asyncio.run(scenario())
    finally:
        release.set()


def test_a_stream_missing_from_the_shared_answer_checks_itself(store, monkeypatch):
    """A stream that opened after the read began is absent from it, denied or not."""
    tokens = [enroll(store, name) for name in ("denied", "kept")]

    async def scenario():
        streams = Streams(store, monkeypatch)
        streams.shared_read = lambda _: frozenset()
        denied, kept = [await streams.open(token) for token in tokens]
        retire_outside(store, tokens[:1])
        await closes_within([denied], 2.5)
        await asyncio.sleep(1.2)
        assert not kept.done()
        assert streams.own.count(tokens[1]) >= 2
        await streams.close([kept])

    asyncio.run(scenario())


def test_every_frame_still_needs_the_streams_own_check(store, monkeypatch):
    """A recent shared check never lets a notification or keepalive through."""
    monkeypatch.setattr(gateway_module, "_KEEPALIVE_SECONDS", 0.4)
    tokens = [enroll(store, name) for name in ("notified", "idle")]
    member = store.get_member(tokens[0])["member_id"]

    async def scenario():
        streams = Streams(store, monkeypatch)
        tasks = [await streams.open(token) for token in tokens]
        retire_outside(store, tokens)
        store._notify([member])
        assert await closes_within(tasks, 0.9) == [[], []]

    asyncio.run(scenario())


REPORT = {"state": "ready", "rooms": None}


@pytest.fixture
def heartbeats(store):
    token = enroll(store, "member")
    presence = Presence(store)
    with TestClient(Gateway(store, presence).app, raise_server_exceptions=False) as client:
        yield token, presence, lambda: client.post(
            "/v1/presence/heartbeat", headers=auth(token), json={"reachability": REPORT}
        )


def test_a_heartbeat_uses_one_transaction_and_counts_for_the_current_binding(
    store, heartbeats, monkeypatch
):
    token, _, beat = heartbeats
    transaction, opened = store._transaction, []

    def counting(*, write=False, **options):
        opened.append(write)
        return transaction(write=write, **options)

    monkeypatch.setattr(store, "_transaction", counting)
    response = beat()
    assert response.status_code == 200
    assert list(response.json()) == ["observed_at"]
    assert opened == [True]

    # The epoch it reports is the one the separate lookup used to read.
    profile = store.get_member(token, include_binding=True)
    assert store.record_leadership_heartbeat(token, REPORT) == {
        "member_id": profile["member_id"], "binding_epoch": profile["binding_epoch"],
    }


def test_a_heartbeat_that_did_not_commit_is_not_reported(heartbeats, monkeypatch):
    token, presence, beat = heartbeats
    monkeypatch.setattr(
        core, "end_room_change_group",
        lambda _: (_ for _ in ()).throw(sqlite3.OperationalError("database is locked")),
    )
    assert beat().status_code >= 500
    monkeypatch.undo()
    member, = presence.snapshot(token)["members"]
    assert member["state"] == "unknown"

    # The same Presence does report one that commits.
    assert beat().status_code == 200
    member, = presence.snapshot(token)["members"]
    assert member["state"] != "unknown"


def test_a_heartbeat_of_a_retired_member_is_refused(store, heartbeats):
    token, _, beat = heartbeats
    store.retire_self(token)
    assert beat().status_code == 401
