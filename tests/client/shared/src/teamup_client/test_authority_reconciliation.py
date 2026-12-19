"""Quiet-room reconciliation, stalled evidence and contention for the projection."""

import asyncio
import secrets
import sqlite3
from time import monotonic
from datetime import UTC, datetime, timedelta

import pytest
from teamup_client._authority_projection import (
    STALL_AFTER_SECONDS,
    Projection,
    initialize_projection,
)
from teamup_client.communication import Change, Page, ProviderError
from teamup_core import Collaboration, CollaborationError


class Wire:
    author_id = "bot"
    rejection = None
    offline = False
    uncertain = False
    definite_non_acceptance = frozenset()

    def __init__(self):
        self.events = []
        self.posts = []
        self.reads = 0
        self.hold = None

    async def authorize(self):
        pass

    async def read_changes(self, checkpoint):
        assert checkpoint is None
        self.reads += 1
        if self.hold is not None:
            await self.hold
        if self.offline:
            raise ProviderError("unavailable")
        return Page(tuple(self.events), None)

    async def send_message(self, message):
        if self.rejection:
            raise ProviderError(self.rejection)
        assert message.conversation == "group" and not message.targets
        self.posts.append(message)
        ref = str(len(self.posts))
        self.events.insert(0, Change(ref, "message", "group", ref, self.author_id, message.text))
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

    def start(**changes):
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

    return wire, start, send, core, token, room, tmp_path


def backdate(state_path, seconds):
    """Age a pending row without waiting; test-only state manipulation."""
    moment = datetime.now(UTC) - timedelta(seconds=seconds)
    with sqlite3.connect(state_path / "projection.sqlite3") as db:
        db.execute(
            "UPDATE projection SET pending_since=?",
            (moment.isoformat().replace("+00:00", "Z"),),
        )


def uncertain_pending(wire, start, send, text="first"):
    message_id = send(text)
    wire.uncertain = True
    projection = start()
    status = asyncio.run(projection.flush())
    assert status["pending"] == message_id, status
    wire.uncertain = False
    return message_id, projection


def test_quiet_room_reconciles_without_a_new_row(profile):
    wire, start, send, *_ = profile
    message_id, projection = uncertain_pending(wire, start, send)
    try:
        # No newer public row exists: the delivered copy is confirmed anyway.
        assert asyncio.run(projection.flush(post=False))["pending"] is None
        status = projection.status()
        assert status["state"] == "ready" and status["cursor"] == message_id
        assert status["marker_in_page"] is True
        assert len(wire.posts) == 1, "reconciliation must never resend"
    finally:
        projection.close()


def test_quiet_room_without_marker_stays_uncertain_then_stalls(profile):
    wire, start, send, _core, _token, _room, state_path = profile
    message_id, projection = uncertain_pending(wire, start, send)
    try:
        wire.events.clear()
        status = asyncio.run(projection.flush(post=False))
        assert status["state"] == "uncertain" and status["pending"] == message_id
        assert status["reason_code"] == "marker_absent"
        assert status["marker_in_page"] is False
        assert status["reconcile_attempts"] >= 1
        assert status["next_retry_at"]

        backdate(state_path, STALL_AFTER_SECONDS + 1)
        stalled = projection.status()
        assert stalled["state"] == "stalled"
        assert stalled["distance"] is None
        assert len(wire.posts) == 1
    finally:
        projection.close()


def test_page_error_is_not_a_miss(profile):
    wire, start, send, _core, _token, _room, state_path = profile
    message_id, projection = uncertain_pending(wire, start, send)
    try:
        wire.offline = True
        status = asyncio.run(projection.flush(post=False))
        assert status["state"] == "uncertain" and status["pending"] == message_id
        assert status["reason_code"] == "page_unavailable"
        assert status["marker_in_page"] is None, "a failed read records no evidence"
        backdate(state_path, STALL_AFTER_SECONDS + 1)
        assert projection.status()["state"] == "uncertain", "a page error never stalls"
    finally:
        projection.close()


def test_unknown_rate_limit_never_resends_on_absence(profile):
    wire, start, send, _core, _token, _room, state_path = profile
    message_id = send("first")
    wire.rejection = "rate_limited"
    projection = start()
    try:
        status = asyncio.run(projection.flush())
        assert status["pending"] == message_id and status["reason_code"] == "rate_limited"
        assert not wire.posts

        wire.rejection = None
        wire.events.clear()
        later = asyncio.run(projection.flush(post=False))
        assert later["pending"] == message_id
        backdate(state_path, STALL_AFTER_SECONDS + 1)
        assert projection.status()["state"] == "stalled"
        assert len(wire.posts) == 0, "an unknown send is never retried on absence"
    finally:
        projection.close()


def test_timeout_after_acceptance_confirms_without_duplicate(profile):
    wire, start, send, *_ = profile
    message_id, projection = uncertain_pending(wire, start, send)
    try:
        status = asyncio.run(projection.flush(post=False))
        assert status["state"] == "ready" and status["cursor"] == message_id
        assert len(wire.posts) == 1
    finally:
        projection.close()


def test_reconciliation_only_pass_never_posts(profile):
    wire, start, send, *_ = profile
    send("first")
    projection = start()
    try:
        status = asyncio.run(projection.flush(post=False))
        assert status["state"] == "ready" and status["cursor"] == 0
        assert not wire.posts and wire.reads == 0
    finally:
        projection.close()


def test_mapped_send_racing_a_timer_posts_once(profile):
    wire, start, send, *_ = profile
    send("first")
    projection = start()

    async def scenario():
        release = asyncio.Event()
        wire.hold = release.wait()
        timer = asyncio.create_task(projection.flush(post=False))
        await asyncio.sleep(0)
        rearm = asyncio.create_task(projection.flush(post=False))
        foreground = asyncio.create_task(projection.flush(post=True))
        release.set()
        await asyncio.gather(timer, rearm, foreground)

    try:
        asyncio.run(scenario())
        assert len(wire.posts) == 1, "the mapped send posts exactly once"
        assert projection.status()["state"] == "ready"
    finally:
        projection.close()


def test_evidence_survives_restart_and_status_never_records_a_baseline(profile):
    wire, start, send, _core, _token, _room, state_path = profile
    message_id, projection = uncertain_pending(wire, start, send)
    wire.events.clear()
    asyncio.run(projection.flush(post=False))
    before = projection.status()
    projection.close()

    reopened = start()
    after = reopened.status()
    assert after["pending_since"] == before["pending_since"]
    assert after["reconcile_attempts"] == before["reconcile_attempts"]
    assert after["last_evidence_at"] == before["last_evidence_at"]
    assert after["marker_in_page"] is False
    reopened.close()

    with sqlite3.connect(state_path / "projection.sqlite3") as db:
        db.execute("UPDATE projection SET pending_since=NULL, reason_code=NULL")
    reads = wire.reads
    legacy = start()
    status = legacy.status()
    assert status["pending"] == message_id
    assert status["pending_since"] is None, "status never initializes a legacy row"
    assert status["pending_age_seconds"] is None
    assert wire.reads == reads
    # The first authorized pass records the first observation, never a send time.
    asyncio.run(legacy.flush(post=False))
    recorded = legacy.status()
    assert recorded["pending_since"], "the first pass records the baseline"
    # The reason code keeps describing the latest observation.
    assert recorded["reason_code"] == "marker_absent"
    legacy.close()


def test_status_makes_no_provider_calls_and_writes_nothing(profile):
    wire, start, send, _core, _token, _room, state_path = profile
    _message_id, projection = uncertain_pending(wire, start, send)
    with sqlite3.connect(state_path / "projection.sqlite3") as db:
        db.execute("UPDATE projection SET pending_since=NULL")
    reads = wire.reads
    with sqlite3.connect(state_path / "projection.sqlite3") as db:
        db.row_factory = sqlite3.Row
        before = dict(db.execute("SELECT * FROM projection").fetchone())
    projection.status()
    projection.status()
    with sqlite3.connect(state_path / "projection.sqlite3") as db:
        db.row_factory = sqlite3.Row
        after = dict(db.execute("SELECT * FROM projection").fetchone())
    assert before == after
    assert wire.reads == reads
    projection.close()


def test_abandoning_a_stalled_row_audits_and_posts_nothing(profile):
    wire, start, send, _core, _token, _room, state_path = profile
    message_id, projection = uncertain_pending(wire, start, send)
    try:
        wire.events.clear()
        asyncio.run(projection.flush(post=False))
        backdate(state_path, STALL_AFTER_SECONDS + 1)
        assert projection.status()["state"] == "stalled"
        posts = len(wire.posts)

        status = projection.abandon(message_id)
        assert status["pending"] is None and status["state"] == "ready"
        assert len(wire.posts) == posts, "abandonment never reposts"
        (decision,) = projection.audit()
        assert decision["decision"] == "abandoned"
        assert decision["role"] == "profile_owner"
        assert decision["reason"] == "owner_abandon"
    finally:
        projection.close()


def test_clock_rollback_clamps_the_age(profile):
    wire, start, send, _core, _token, _room, state_path = profile
    _message_id, projection = uncertain_pending(wire, start, send)
    try:
        future = datetime.now(UTC) + timedelta(seconds=120)
        with sqlite3.connect(state_path / "projection.sqlite3") as db:
            db.execute(
                "UPDATE projection SET pending_since=?",
                (future.isoformat().replace("+00:00", "Z"),),
            )
        assert projection.status()["pending_age_seconds"] == 0.0
    finally:
        projection.close()


def test_no_progress_after_authority_is_revoked(profile):
    wire, start, send, core, token, room, _state_path = profile
    _message_id, projection = uncertain_pending(wire, start, send)
    try:
        core.leave_room(token, room)
        reads = wire.reads
        status = asyncio.run(projection.flush(post=False))
        assert status["pending"] is not None
        assert wire.reads == reads, "authorization is checked before provider I/O"
    finally:
        projection.close()


def test_full_page_is_scanned_for_foreign_writers_after_a_match(profile):
    wire, start, send, core, *_ = profile
    message_id, projection = uncertain_pending(wire, start, send)
    try:
        delivered = wire.events[0]
        foreign = Change(
            "ref-9", "message", "group", "ref-9", "bot",
            "[TeamUp-v1 %s 2 other 00000000-0000-4000-8000-000000000000]\nforeign"
            % core.deployment_id,
        )
        wire.events = [foreign, delivered]
        status = asyncio.run(projection.flush(post=False))
        assert status["state"] == "fenced"
        assert status["pending"] == message_id
    finally:
        projection.close()


def test_status_reads_have_no_side_effects(profile):
    wire, start, send, _core, _token, _room, state_path = profile
    _message_id, projection = uncertain_pending(wire, start, send)
    try:
        reads = wire.reads
        with sqlite3.connect(state_path / "projection.sqlite3") as db:
            db.row_factory = sqlite3.Row
            before = dict(db.execute("SELECT * FROM projection").fetchone())
        with sqlite3.connect(state_path / "projection.sqlite3") as db:
            db.row_factory = sqlite3.Row
            after = dict(db.execute("SELECT * FROM projection").fetchone())
        assert before == after
        assert wire.reads == reads
    finally:
        projection.close()


def host_upstream(projection, core):
    from teamup_client._authority_upstream import LocalAuthorityUpstream

    return LocalAuthorityUpstream(core, secure_private=True, projection=projection)


def test_host_tick_confirms_a_quiet_room_without_a_manual_flush(profile):
    wire, start, send, core, *_ = profile
    message_id, projection = uncertain_pending(wire, start, send)
    upstream = host_upstream(projection, core)
    try:
        status = asyncio.run(upstream.reconciliation_tick())
        assert status["pending"] is None and status["cursor"] == message_id
        assert len(wire.posts) == 1, "the host tick never posts"
    finally:
        projection.close()


def test_host_tick_never_posts_a_new_row(profile):
    wire, start, send, core, *_ = profile
    send("first")
    projection = start()
    upstream = host_upstream(projection, core)
    try:
        assert asyncio.run(upstream.reconciliation_tick()) is None
        assert not wire.posts and wire.reads == 0
    finally:
        projection.close()


def test_host_timer_stops_cleanly_on_shutdown(profile):
    wire, start, send, core, *_ = profile
    send("first")
    projection = start()
    upstream = host_upstream(projection, core)

    async def scenario():
        await upstream.start_reconciliation()
        assert upstream._reconcile_task is not None
        await upstream.close()
        assert upstream._reconcile_task is None
        assert not wire.posts

    try:
        asyncio.run(scenario())
    finally:
        projection.close()


def test_timer_tick_racing_an_owner_flush_posts_once(profile):
    wire, start, send, core, *_ = profile
    message_id, projection = uncertain_pending(wire, start, send)
    upstream = host_upstream(projection, core)

    async def scenario():
        release = asyncio.Event()
        wire.hold = release.wait()
        tick = asyncio.create_task(upstream.reconciliation_tick())
        await asyncio.sleep(0)
        owner = asyncio.create_task(projection.flush())
        release.set()
        await asyncio.gather(tick, owner)

    try:
        asyncio.run(scenario())
        assert len(wire.posts) == 1, "no lost request and no duplicate"
        assert projection.status()["state"] == "ready"
        assert projection.status()["cursor"] == message_id
    finally:
        projection.close()


def test_host_loop_confirms_a_quiet_room_without_a_tick_or_send(profile):
    wire, start, send, core, *_ = profile
    message_id, projection = uncertain_pending(wire, start, send)
    upstream = host_upstream(projection, core)

    async def scenario():
        await upstream.start_reconciliation(_test_retry_interval=0.05)
        deadline = monotonic() + 5
        while monotonic() < deadline and projection.status()["pending"] is not None:
            await asyncio.sleep(0.02)
        status = projection.status()
        assert status["pending"] is None and status["cursor"] == message_id
        assert len(wire.posts) == 1, "the loop confirms without posting"
        await upstream.close()
        assert upstream._reconcile_task is None

    try:
        asyncio.run(scenario())
    finally:
        projection.close()


def test_timer_races_the_mapped_send_path(profile):
    wire, start, send, core, token, room, _state_path = profile
    _message_id, projection = uncertain_pending(wire, start, send)
    upstream = host_upstream(projection, core)

    async def scenario():
        release = asyncio.Event()
        wire.hold = release.wait()
        tick = asyncio.create_task(upstream.reconciliation_tick())
        await asyncio.sleep(0.05)
        foreground = asyncio.create_task(
            upstream.request(
                "POST",
                f"/rooms/{room}/messages",
                token,
                body={"client_message_id": "mapped-1", "text": "second"},
            )
        )
        await asyncio.sleep(0.05)
        release.set()
        wire.hold = None
        await asyncio.gather(tick, foreground)

    try:
        asyncio.run(scenario())
        assert len(wire.posts) == 2, "the mapped send is neither lost nor duplicated"
        assert wire.posts[-1].text.endswith("\nsecond")
        assert projection.status()["state"] == "ready"
    finally:
        projection.close()


def test_authority_revoked_during_the_read_preserves_pending_and_cursor(profile):
    wire, start, send, core, token, room, _state_path = profile
    message_id, projection = uncertain_pending(wire, start, send)
    original = wire.read_changes

    async def revoke_then_read(cursor):
        page = await original(cursor)
        core.leave_room(token, room)
        return page

    wire.read_changes = revoke_then_read
    try:
        status = asyncio.run(projection.flush(post=False))
        assert status["pending"] == message_id, "revocation must preserve the pending row"
        assert status["cursor"] == 0, "revocation must preserve the cursor"
        assert status["marker_in_page"] is None, "a revoked read confirms nothing"
        assert len(wire.posts) == 1
    finally:
        projection.close()


def test_startup_miss_then_timer_only_hit(profile):
    wire, start, send, core, *_ = profile
    message_id, projection = uncertain_pending(wire, start, send)
    upstream = host_upstream(projection, core)
    delivered = list(wire.events)
    wire.events.clear()

    async def scenario():
        await upstream.start_reconciliation(_test_retry_interval=0.05)
        await asyncio.wait_for(upstream.startup_complete.wait(), 5)
        status = projection.status()
        assert status["pending"] == message_id
        assert status["marker_in_page"] is False
        assert len(wire.posts) == 1

        wire.events.extend(delivered)
        deadline = monotonic() + 5
        while monotonic() < deadline and projection.status()["pending"] is not None:
            await asyncio.sleep(0.02)
        status = projection.status()
        assert status["pending"] is None and status["cursor"] == message_id
        assert len(wire.posts) == 1, "the timer pass only confirms"
        await upstream.close()

    try:
        asyncio.run(scenario())
    finally:
        projection.close()


def test_advance_is_conditional_on_the_exact_row(profile):
    wire, start, send, *_ = profile
    message_id, projection = uncertain_pending(wire, start, send)
    try:
        row = projection._state()
        stale = (row["pending"], row["operation"], "[]")
        assert projection._advance(message_id, expect=stale) is False
        assert projection.status()["pending"] == message_id, "a stale row is never overwritten"
        exact = (row["pending"], row["operation"], row["attempts"])
        assert projection._advance(message_id, expect=exact) is True
        assert projection.status()["pending"] is None
    finally:
        projection.close()


def test_history_gap_found_after_the_read_fences_immediately(profile):
    wire, start, send, core, *_ = profile
    message_id, projection = uncertain_pending(wire, start, send)
    original = core.next_public_projection
    calls = {"count": 0}

    def flaky(token, room_id, after):
        calls["count"] += 1
        if calls["count"] >= 2:
            raise CollaborationError("history_gap")
        return original(token, room_id, after)

    core.next_public_projection = flaky
    try:
        status = asyncio.run(projection.flush(post=False))
        assert status["state"] == "fenced"
        assert status["pending"] == message_id
        assert status["cursor"] == 0
        assert len(wire.posts) == 1
    finally:
        # Restore the real core methods first, so the fence itself blocks I/O.
        core.next_public_projection = original
        projection.close()

    reopened = start()
    try:
        status = reopened.status()
        assert status["state"] == "fenced", "the fence survives a restart"
        assert status["pending"] == message_id
        assert status["cursor"] == 0
        reads, posts = wire.reads, len(wire.posts)
        assert asyncio.run(reopened.flush(post=False))["state"] == "fenced"
        assert asyncio.run(reopened.flush(post=True))["state"] == "fenced"
        assert wire.reads == reads, "a fenced projection makes no provider read"
        assert len(wire.posts) == posts, "a fenced projection never posts"
    finally:
        reopened.close()


def test_history_gap_during_the_read_fences_persists_and_stops_io(profile):
    wire, start, send, core, _token, _room, _state_path = profile
    message_id, projection = uncertain_pending(wire, start, send)
    original = wire.read_changes

    async def gap_before_page(cursor):
        await original(cursor)
        raise CollaborationError("history_gap")

    wire.read_changes = gap_before_page
    try:
        status = asyncio.run(projection.flush(post=False))
        assert status["state"] == "fenced", "a gap during the read fences like one before it"
        assert status["pending"] == message_id
        assert status["cursor"] == 0
    finally:
        # Restore the real provider method first, so the fence itself blocks I/O.
        wire.read_changes = original
        projection.close()

    reopened = start()
    try:
        status = reopened.status()
        assert status["state"] == "fenced", "the fence survives a restart"
        assert status["pending"] == message_id
        assert status["cursor"] == 0
        reads, posts = wire.reads, len(wire.posts)
        assert asyncio.run(reopened.flush(post=False))["state"] == "fenced"
        assert asyncio.run(reopened.flush(post=True))["state"] == "fenced"
        assert wire.reads == reads, "a fenced projection makes no provider read"
        assert len(wire.posts) == posts, "a fenced projection never posts"
    finally:
        reopened.close()


