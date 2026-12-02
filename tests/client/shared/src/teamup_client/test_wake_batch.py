from teamup_client import _notices, _wake_batch


def render_prefix(mentions):
    builder = _wake_batch.BatchBuilder()
    for item in mentions:
        if not builder.append(item):
            break
    return builder.build()


def mention(event, room, version, body="original", *, replay=False):
    return _wake_batch.WakeMention(
        event,
        event + 100,
        "sender-id",
        "Sender",
        room,
        room,
        version,
        f"{room} rules v{version}",
        f"{room} protocol v{version}",
        body,
        replay,
    )


def test_shared_boards_keep_global_order_and_exact_bodies():
    bodies = ("First\n  indent\n", "第二条", "Third\n", "\nFourth! ")
    batch = render_prefix(
        (
            mention(10, "A", 4, bodies[0]),
            mention(11, "B", 2, bodies[1]),
            mention(12, "A", 4, bodies[2], replay=True),
            mention(13, "A", 5, bodies[3]),
        )
    )
    assert batch.event_ids == (10, 11, 12, 13)
    assert batch.text.count("A rules v4") == 1
    assert batch.text.count("B rules v2") == batch.text.count("A rules v5") == 1
    assert [batch.text.index(body) for body in bodies] == sorted(
        batch.text.index(body) for body in bodies
    )
    assert "wake-12" in batch.text and "Re-delivered" in batch.text
    assert all(f"Event: {event}" in batch.text for event in batch.event_ids)


def test_limits_select_a_prefix_and_send_large_single_message_whole():
    body = "wide" * 10_000
    oversized = render_prefix((mention(1, "A", 1, body), mention(2, "A", 1)))
    assert oversized.event_ids == (1,)
    assert body in oversized.text
    batch = render_prefix(tuple(mention(i, "A", 1) for i in range(1, 70)))
    assert batch.event_ids == tuple(range(1, 65))
    budget_bound = render_prefix(
        tuple(mention(i, "A", 1, "x" * 6400) for i in range(1, 15))
    )
    assert budget_bound.event_ids == (1, 2, 3, 4, 5)


def test_batch_journal_keeps_exact_old_and_new_manifests_across_restart(tmp_path):
    path = tmp_path / "client.sock"
    with _notices.open_store(path) as notices:
        slot = notices.begin_codex_slot(
            "thread", "scope", 2, "mention-batch", 41, True, ((41,), "first")
        )
        assert slot is not None
        slot = notices.confirm_codex_batch("thread", slot, "queued", "submission")
        assert slot is not None
        candidate = notices.stage_codex_batch("thread", slot, (41, 45), "second")
        assert candidate is not None
    with _notices.open_store(path) as notices:
        current = notices.codex_slot("thread")
        assert current is not None and current.batch_revision == 2
        assert current.confirmed == ((41,), "first")
        assert current.candidate == ((41, 45), "second")
        notices.clear_codex_slot("thread", current, "submitted")
        next_slot = notices.begin_codex_slot(
            "thread", "scope", 2, "mention-batch", 45, True, ((45,), "tail")
        )
        assert next_slot is not None and next_slot.attempt == slot.attempt + 1


def test_steer_wins_lost_update_and_only_the_appended_tail_remains_pending(tmp_path):
    import asyncio
    from types import SimpleNamespace

    from teamup_client._binding_types import Lease, WakeTarget
    from teamup_client._delivery import DeliveryManager

    calls = []

    async def request(method, path, token, *, body):
        calls.append((method, path, body))
        return {field: body[field] for field in ("batch_number", "revision")}

    async def inspect(address, marker, submission_id, *, retract):
        return "completed", "old-input", None

    target = WakeTarget(
        ("install", "thread"),
        "member",
        "secret",
        "scope",
        1,
        2,
        True,
        Lease("codex", "thread"),
        "codex",
    )
    with _notices.open_store(tmp_path / "client.sock") as notices:
        for event in (41, 45):
            notices.record(
                "scope",
                {
                    "event_id": event,
                    "room_id": "A",
                    "message_id": event,
                    "sender_member_id": "sender",
                },
                epoch=2,
            )
        slot = notices.begin_codex_slot(
            "thread", "scope", 2, "mention-batch", 41, True, ((41,), "old-input")
        )
        slot = notices.confirm_codex_batch("thread", slot, "queued", "submission")
        slot = notices.stage_codex_batch("thread", slot, (41, 45), "new-input")
        assert notices.mark_codex_batch_writing("thread", slot)
        slot = notices.codex_slot("thread")
        manager = DeliveryManager(
            SimpleNamespace(),
            SimpleNamespace(request=request),
            notices,
            None,
            None,
            {"codex": SimpleNamespace(inspect_batch=inspect)},
        )
        assert not asyncio.run(manager._reconcile_slot(target, slot))
        assert notices.state("scope", 41)["harness_state"] == "submitted"
        assert [
            notice["event_id"] for notice in notices.undecided("scope", epoch=2)
        ] == [45]
        assert calls[0][2] == {
            "binding_epoch": 2,
            "batch_number": 1,
            "revision": 2,
            "action": "finish",
        }


def test_restart_drops_unsent_candidate_but_preserves_its_revision(tmp_path):
    import asyncio
    from types import SimpleNamespace

    from teamup_client._binding_types import Lease, WakeTarget
    from teamup_client._delivery import DeliveryManager

    async def inspect(*args, **kwargs):
        return "queued", "old", "submission"

    target = WakeTarget(
        ("install", "thread"),
        "member",
        "secret",
        "scope",
        1,
        2,
        True,
        Lease("codex", "thread"),
        "codex",
    )
    path = tmp_path / "client.sock"
    with _notices.open_store(path) as notices:
        slot = notices.begin_codex_slot(
            "thread", "scope", 2, "mention-batch", 41, True, ((41,), "old")
        )
        slot = notices.confirm_codex_batch("thread", slot, "queued", "submission")
        notices.stage_codex_batch("thread", slot, (41, 45), "candidate")
    with _notices.open_store(path) as notices:
        manager = DeliveryManager(
            SimpleNamespace(),
            None,
            notices,
            None,
            None,
            {"codex": SimpleNamespace(inspect_batch=inspect)},
        )
        slot = notices.codex_slot("thread")
        assert asyncio.run(manager._reconcile_slot(target, slot))
        current = notices.codex_slot("thread")
        assert current.candidate is None and current.batch_revision == 2
        new_candidate = notices.stage_codex_batch(
            "thread", current, (41, 45), "candidate"
        )
        assert new_candidate is not None and new_candidate.batch_revision == 3


def test_lost_add_receipt_recovers_queue_id_and_exact_batch(tmp_path):
    import asyncio
    from types import SimpleNamespace

    from teamup_client._binding_types import Lease, WakeTarget
    from teamup_client._delivery import DeliveryManager

    async def inspect(*args, **kwargs):
        return "queued", "actual-input", "discovered-submission"

    target = WakeTarget(
        ("install", "thread"),
        "member",
        "secret",
        "scope",
        1,
        2,
        True,
        Lease("codex", "thread"),
        "codex",
    )
    with _notices.open_store(tmp_path / "client.sock") as notices:
        slot = notices.begin_codex_slot(
            "thread", "scope", 2, "mention-batch", 41, True, ((41, 45), "actual-input")
        )
        notices.update_codex_slot("thread", slot, "submitting")
        manager = DeliveryManager(
            SimpleNamespace(),
            None,
            notices,
            None,
            None,
            {"codex": SimpleNamespace(inspect_batch=inspect)},
        )
        assert asyncio.run(
            manager._reconcile_slot(target, notices.codex_slot("thread"))
        )
        recovered = notices.codex_slot("thread")
        assert recovered.confirmed == ((41, 45), "actual-input")
        assert recovered.candidate is None
        assert recovered.submission_id == "discovered-submission"


def test_payload_limit_can_flush_a_partial_geometric_step(tmp_path):
    import asyncio
    from types import SimpleNamespace

    from teamup_client._binding_types import Lease, WakeTarget
    from teamup_client._delivery import DeliveryManager

    lease = Lease("codex", "thread")
    target = WakeTarget(
        ("install", "thread"), "member", "secret", "scope", 1, 2, True, lease, "codex"
    )
    calls = []

    async def request(method, path, token, *, body):
        calls.append(body)
        return {field: body[field] for field in ("batch_number", "revision")}

    async def update(address, marker, submission_id, text, *, permitted):
        assert permitted() and submission_id == "submission"
        assert "Event: 5," in text and "Event: 6," not in text
        return "updated"

    bindings = SimpleNamespace(
        wake_target=lambda _: target, wake_allowed=lambda *_: True
    )
    driver = SimpleNamespace(batch_updates_available=True, update_batch=update)

    with _notices.open_store(tmp_path / "client.sock") as notices:
        rows = []
        for event in range(1, 7):
            row = {
                "event_id": event,
                "room_id": "A",
                "message_id": event,
                "sender_member_id": "sender",
            }
            notices.record("scope", row, epoch=2)
            rows.append(row)
        slot = notices.begin_codex_slot(
            "thread", "scope", 2, "mention-batch", 1, True, ((1, 2, 3, 4), "old")
        )
        notices.confirm_codex_batch("thread", slot, "queued", "submission")
        worker = DeliveryManager(
            bindings,
            SimpleNamespace(request=request),
            notices,
            None,
            None,
            {"codex": driver},
        )

        async def prepare(target, session, notice):
            event = notice["event_id"]
            return "prepared", mention(event, "A", 1, "x" * 6600)

        worker._prepare_mention = prepare
        asyncio.run(worker._grow_queued_batch(SimpleNamespace(), target, rows[4:]))
        assert calls[0]["event_ids"] == [1, 2, 3, 4, 5]
        assert notices.codex_slot("thread").batch_sealed
        assert [n["event_id"] for n in notices.undecided("scope", epoch=2)] == [6]
