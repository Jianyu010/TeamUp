"""Membership transfer, epoch fencing, and unhandled mention recovery via HTTP."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from teamup_server.collaboration import Collaboration
from teamup_server.gateway import Gateway
from teamup_server.presence import Presence
from test_contract import (
    KEYS,
    auth,
    confirm,
    credential,
    error,
    get,
    join,
    post,
    room,
    send,
)
from test_server_accounts import PASSWORD, bind, login_token

from tests._same_account import answered_no


@pytest.fixture
def deployment(tmp_path):
    db = tmp_path / "team.sqlite"
    now = [datetime(2026, 12, 2, 12, tzinfo=UTC)]
    store = Collaboration(db, KEYS, clock=lambda: now[0])
    for username in ("alice", "bob"):
        store.create_account(username, PASSWORD)
    with TestClient(Gateway(store, Presence(store)).app) as client:
        owner = login_token(client, "alice", PASSWORD)
        other = login_token(client, "bob", PASSWORD)
        member = bind(client, owner, "target").json()["member_id"]
        bind(client, other, "sender").raise_for_status()
        yield client, owner, other, member, now, db


def connect(client, account, member, session, *, owner_action=False, **fields):
    prefix = "/v1/account" if owner_action else "/v1"
    return client.post(
        f"{prefix}/members/{member}/bind",
        headers=auth(account),
        json={
            "member_token": credential(session),
            "harness_instance_id": "replacement",
            "session_key": session,
            **fields,
        },
    )


def release(client, account, member_token):
    return client.post(
        "/v1/members/me/release",
        headers=auth(account),
        json={"member_token": member_token},
    )


def mentions(client, member, count):
    path = room(client)
    join(client, "target", path)
    for name in ("sender", "target"):
        confirm(client, name, path)
    for i in range(count):
        send(client, path, f"ping-{i}", target=member).raise_for_status()
    return path, [
        e["event_id"]
        for e in get(client, "target", "/inbox?kinds=mention").json()["events"]
    ]


def attempt(client, label, event, epoch, action, number=1):
    return post(
        client,
        label,
        f"/inbox/{event}/wake-attempt",
        json={"binding_epoch": epoch, "action": action, "attempt": number},
    )


def wake_batch(client, label, epoch, number, revision, action, events=None):
    payload = {
        "binding_epoch": epoch, "batch_number": number, "revision": revision, "action": action,
    }
    if events is not None:
        payload["event_ids"] = events
    return post(client, label, "/inbox/wake-batch", json=payload)


def test_binding_profile_advertises_wake_batch_capability(deployment):
    client, _, _, _, _, _ = deployment
    assert "wake_batches" not in get(client, "target", "/members/me").json()
    assert "wake_batches" not in get(client, "target", "/members/me?include_binding=true").json()
    assert "wake_batches" not in get(client, "target", "/members/me?include_wake_batches=true").json()
    binding = get(client, "target", "/members/me?include_binding=true&include_wake_batches=true").json()
    assert binding["wake_batches"] is True


def test_member_profile_advertises_dm_index_capability(deployment):
    client, _, _, member, _, _ = deployment
    profile = {
        "member_id": member,
        "role_description": "target",
        "name": "target",
        "description": "Coordinates assigned work.",
        "owner_username": "alice",
    }
    assert get(client, "target", "/members/me").json() == profile
    assert get(client, "target", "/members/me?include_dm_index=false").json() == profile
    opted_in = get(client, "target", "/members/me?include_dm_index=true").json()
    assert opted_in == {**profile, "dm_index": True}
    # The advertised capability is served: this Server implements GET /v1/dms.
    index = get(client, "target", "/dms")
    assert index.status_code == 200
    assert index.json() == {"dms": [], "next_after": None}


def test_older_callers_keep_their_member_profile_shape(deployment):
    client, _, _, member, now, db = deployment
    profile = {
        "member_id": member,
        "role_description": "target",
        "name": "target",
        "description": "Coordinates assigned work.",
        "owner_username": "alice",
    }
    legacy = "/members/me?include_owner=true&include_binding=true&include_wake_batches=true"
    older = get(client, "target", legacy).json()
    assert older == {
        **profile,
        "owner_id": older["owner_id"],
        "bound": True,
        "binding_pinned": False,
        "bound_harness": "shared-harness",
        "bound_session_key": "target",
        "binding_epoch": 1,
        "wake_connected": True,
        "cooldown_until": None,
        "cooldown_remaining_seconds": 0,
        "wake_batches": True,
    }
    assert get(client, "target", f"{legacy}&include_dm_index=true").json() == {
        **older,
        "dm_index": True,
    }
    store = Collaboration(db, KEYS, clock=lambda: now[0])
    assert store.get_member(credential("target")) == profile
    assert store.get_member(credential("target"), include_owner=True) == {
        **profile,
        "owner_id": older["owner_id"],
    }
    assert store.get_member(credential("target"), include_binding=True) == {
        key: value for key, value in older.items() if key not in {"owner_id", "wake_batches"}
    }
    assert store.get_member(credential("target"), include_dm_index=True) == {
        **profile,
        "dm_index": True,
    }


@pytest.mark.parametrize("invalid", [[], [0], [True], ["1"], [2, 1], [1, 1], list(range(1, 66))])
def test_wake_batch_rejects_invalid_manifest(deployment, invalid):
    client, _, _, _, _, _ = deployment
    error(wake_batch(client, "target", 1, 1, 1, "reserve", invalid), 422, "invalid_request")


def test_wake_batch_validates_every_event_before_reserving(deployment):
    client, _, _, member, _, _ = deployment
    _, (first,) = mentions(client, member, 1)
    changed_path = room(client)
    join(client, "target", changed_path)
    for name in ("sender", "target"):
        confirm(client, name, changed_path)
    send(client, changed_path, "ping", target=member).raise_for_status()
    second = get(client, "target", "/inbox?kinds=mention").json()["events"][-1]["event_id"]
    post(
        client,
        "sender",
        f"{changed_path}/board",
        json={"version": 1, "rules": "Updated", "protocol": "Read"},
    ).raise_for_status()
    error(wake_batch(client, "target", 1, 1, 1, "reserve", [first, second]), 409, "board_ack_required")
    error(wake_batch(client, "sender", 1, 1, 1, "reserve", [first]), 404, "not_found")
    error(wake_batch(client, "target", 1, 1, 1, "reserve", [first, second + 100]), 404, "not_found")
    attempt(client, "target", first, 1, "reserve").raise_for_status()
    attempt(client, "target", first, 1, "settle").raise_for_status()
    version = get(client, "target", f"{changed_path}/board").json()["version"]
    post(client, "target", f"{changed_path}/board/ack", json={"version": version}).raise_for_status()
    post(client, "target", f"/inbox/{second}/complete").raise_for_status()
    error(wake_batch(client, "target", 1, 1, 1, "reserve", [first, second]), 404, "not_found")
    assert wake_batch(client, "target", 1, 1, 1, "reserve", [first]).json() == {
        "batch_number": 1, "revision": 1,
    }


def test_wake_batch_revision_fencing_and_idempotency(deployment):
    client, _, _, member, _, _ = deployment
    _, (first, second, third) = mentions(client, member, 3)
    assert wake_batch(client, "target", 1, 1, 3, "finish", []).json() == {
        "batch_number": 1, "revision": 3,
    }
    error(wake_batch(client, "target", 1, 1, 1, "reserve", [first]), 409, "binding_changed")
    for _ in range(2):
        assert wake_batch(client, "target", 1, 2, 1, "reserve", [first]).json() == {
            "batch_number": 2, "revision": 1,
        }
    error(wake_batch(client, "target", 1, 2, 1, "reserve", [second]), 409, "binding_changed")
    error(wake_batch(client, "target", 1, 2, 2, "reserve", [second]), 409, "binding_changed")
    wake_batch(client, "target", 1, 2, 3, "reserve", [first, second]).raise_for_status()
    error(wake_batch(client, "target", 1, 2, 2, "reserve", [first, second]), 409, "binding_changed")
    wake_batch(client, "target", 1, 2, 1, "finish").raise_for_status()
    error(wake_batch(client, "target", 1, 3, 1, "reserve", [third]), 409, "wake_in_flight")
    wake_batch(client, "target", 1, 3, 1, "finish").raise_for_status()
    error(attempt(client, "target", third, 1, "reserve"), 409, "wake_in_flight")
    error(wake_batch(client, "target", 2, 2, 3, "finish"), 409, "binding_changed")
    for _ in range(2):
        wake_batch(client, "target", 1, 2, 4, "finish").raise_for_status()
    for number in (2, 3):
        error(wake_batch(client, "target", 1, number, 4, "reserve", [third]), 409, "binding_changed")
    wake_batch(client, "target", 1, 4, 1, "reserve", [third]).raise_for_status()


def test_higher_wake_batch_revision_can_repeat_an_authorized_manifest(deployment):
    client, _, _, member, _, _ = deployment
    path, ids = mentions(client, member, 2)
    wake_batch(client, "target", 1, 1, 1, "reserve", ids).raise_for_status()
    assert wake_batch(client, "target", 1, 1, 2, "reserve", ids).json() == {
        "batch_number": 1, "revision": 2,
    }
    wake_batch(client, "target", 1, 1, 1, "finish").raise_for_status()
    error(wake_batch(client, "target", 1, 2, 1, "reserve", ids), 409, "wake_in_flight")
    error(wake_batch(client, "target", 1, 1, 3, "reserve", ids[:1]), 409, "binding_changed")
    post(
        client,
        "sender",
        f"{path}/board",
        json={"version": 1, "rules": "Updated", "protocol": "Read"},
    ).raise_for_status()
    error(wake_batch(client, "target", 1, 1, 3, "reserve", ids), 409, "board_ack_required")
    version = get(client, "target", f"{path}/board").json()["version"]
    post(client, "target", f"{path}/board/ack", json={"version": version}).raise_for_status()
    wake_batch(client, "target", 1, 1, 3, "reserve", ids).raise_for_status()


def test_wake_batch_and_legacy_attempt_share_one_slot(deployment):
    client, _, _, member, _, _ = deployment
    path, (first, second) = mentions(client, member, 2)
    with ThreadPoolExecutor(max_workers=2) as pool:
        batch_response = pool.submit(wake_batch, client, "target", 1, 1, 1, "reserve", [first, second])
        legacy_response = pool.submit(attempt, client, "target", first, 1, "reserve")
        batch_result, legacy_result = batch_response.result(), legacy_response.result()
    assert sorted([batch_result.status_code, legacy_result.status_code]) == [200, 409]
    if legacy_result.is_success:
        error(batch_result, 409, "wake_in_flight")
        attempt(client, "target", first, 1, "settle").raise_for_status()
        wake_batch(client, "target", 1, 1, 1, "reserve", [first, second]).raise_for_status()
    else:
        error(legacy_result, 409, "wake_in_flight")
    attempt(client, "target", first, 1, "settle").raise_for_status()
    error(attempt(client, "target", second, 1, "reserve"), 409, "wake_in_flight")
    post(client, "target", f"/inbox/{first}/complete").raise_for_status()
    post(client, "target", f"/inbox/{second}/complete").raise_for_status()
    send(client, path, "new mention", target=member).raise_for_status()
    third = get(client, "target", "/inbox?kinds=mention").json()["events"][-1]["event_id"]
    error(attempt(client, "target", third, 1, "reserve"), 409, "wake_in_flight")
    wake_batch(client, "target", 1, 1, 1, "finish").raise_for_status()
    attempt(client, "target", third, 1, "reserve").raise_for_status()


def test_wake_batch_finish_survives_board_change_and_preserves_unhandled_mentions(deployment):
    client, owner, _, member, _, _ = deployment
    path, ids = mentions(client, member, 2)
    post(client, "target", "/members/me/wake", json={"connected": False}).raise_for_status()
    error(wake_batch(client, "target", 1, 1, 1, "reserve", ids), 409, "binding_changed")
    post(client, "target", "/members/me/wake", json={"connected": True}).raise_for_status()
    wake_batch(client, "target", 1, 1, 1, "reserve", ids).raise_for_status()
    post(
        client,
        "sender",
        f"{path}/board",
        json={"version": 1, "rules": "Updated", "protocol": "Read"},
    ).raise_for_status()
    error(wake_batch(client, "target", 1, 1, 1, "finish", ids), 422, "invalid_request")
    wake_batch(client, "target", 1, 1, 1, "finish").raise_for_status()
    connect(client, owner, member, "new", force=True).raise_for_status()
    version = get(client, "new", f"{path}/board").json()["version"]
    post(client, "new", f"{path}/board/ack", json={"version": version}).raise_for_status()
    events = get(client, "new", "/inbox?unprocessed=true").json()["events"]
    assert [event["event_id"] for event in events] == ids
    assert not any(event.get("wake_ambiguous") for event in events)


def test_rebinding_recovers_all_unhandled_members_of_the_last_possible_batch(deployment):
    client, owner, _, member, _, _ = deployment
    _, (unhandled, handled, extended, unused) = mentions(client, member, 4)
    wake_batch(client, "target", 1, 1, 1, "reserve", [unhandled, handled]).raise_for_status()
    wake_batch(client, "target", 1, 1, 2, "reserve", [unhandled, handled, extended]).raise_for_status()
    post(client, "target", f"/inbox/{handled}/complete").raise_for_status()
    connect(client, owner, member, "new", force=True).raise_for_status()
    error(wake_batch(client, "target", 1, 1, 2, "finish"), 401, "unauthorized")
    error(wake_batch(client, "new", 1, 1, 2, "finish"), 409, "binding_changed")
    events = get(client, "new", "/inbox?unprocessed=true").json()["events"]
    assert [(event["event_id"], event.get("wake_ambiguous", False)) for event in events] == [
        (unhandled, True), (extended, True), (unused, False),
    ]
    wake_batch(client, "new", 2, 1, 1, "reserve", [unhandled, extended]).raise_for_status()


@pytest.mark.parametrize("use_batch", [False, True], ids=["legacy-replay", "batch-replay"])
def test_former_batch_ambiguity_survives_a_finished_replay(deployment, use_batch):
    client, owner, _, member, now, _ = deployment
    _, (event_id,) = mentions(client, member, 1)
    wake_batch(client, "target", 1, 1, 1, "reserve", [event_id]).raise_for_status()
    connect(client, owner, member, "new", force=True).raise_for_status()
    if use_batch:
        wake_batch(client, "new", 2, 1, 1, "reserve", [event_id]).raise_for_status()
        wake_batch(client, "new", 2, 1, 1, "finish").raise_for_status()
    else:
        attempt(client, "new", event_id, 2, "reserve").raise_for_status()
        attempt(client, "new", event_id, 2, "retract").raise_for_status()

    now[0] += timedelta(seconds=60)
    connect(client, owner, member, "third", force=True).raise_for_status()
    (event,) = get(client, "third", "/inbox?unprocessed=true").json()["events"]
    assert event["event_id"] == event_id
    assert event["wake_ambiguous"] is True


def test_schema_v13_outstanding_wake_remains_reserved_on_upgrade(deployment):
    client, _, _, member, _, db = deployment
    _, (first, second) = mentions(client, member, 2)
    attempt(client, "target", first, 1, "reserve", 5).raise_for_status()
    with closing(sqlite3.connect(db)) as con, con:
        con.execute("DROP TABLE wake_batch_slots")
        con.execute("ALTER TABLE inbox_events DROP COLUMN former_batch_ambiguous")
        con.execute("DROP INDEX outstanding_wake")
        con.execute(
            "CREATE UNIQUE INDEX outstanding_wake ON inbox_events (member_id, wake_attempt_epoch) "
            "WHERE wake_attempt_epoch > 0"
        )
        con.execute("PRAGMA user_version = 13")
    upgraded = Collaboration(db, KEYS)
    with closing(sqlite3.connect(db)) as con:
        assert con.execute("PRAGMA user_version").fetchone()[0] == 20
    with TestClient(Gateway(upgraded, Presence(upgraded)).app) as upgraded_client:
        error(wake_batch(upgraded_client, "target", 1, 1, 1, "reserve", [first, second]), 409, "wake_in_flight")
        attempt(upgraded_client, "target", first, 1, "settle", 5).raise_for_status()
        wake_batch(upgraded_client, "target", 1, 1, 1, "reserve", [first, second]).raise_for_status()
        wake_batch(upgraded_client, "target", 1, 1, 1, "finish").raise_for_status()
        error(attempt(upgraded_client, "target", first, 1, "reserve", 5), 409, "binding_changed")


def test_graceful_release_keeps_member_and_requires_two_credentials(deployment):
    client, owner, other, member, _, _ = deployment
    path, _ = mentions(client, member, 1)
    for wrong in (KEYS["alice"], credential("target")):
        error(release(client, wrong, credential("target")), 401, "unauthorized")
        error(connect(client, wrong, member, "new"), 401, "unauthorized")
        error(
            client.get("/v1/account/members", headers=auth(wrong)), 401, "unauthorized"
        )
    error(release(client, other, credential("target")), 401, "unauthorized")
    error(connect(client, other, member, "new", force=True), 404, "not_found")
    error(connect(client, owner, member, "new"), 409, "binding_in_use")
    first = release(client, owner, credential("target"))
    assert first.json() == {"member_id": member, "released": True, "binding_epoch": 2}
    assert release(client, owner, credential("target")).json() == first.json()
    listing = client.get("/v1/account/members", headers=auth(owner))
    assert listing.headers["Cache-Control"] == "no-store"
    (target,) = listing.json()["members"]
    assert (target["bound"], target["wake_connected"], target["bound_session_key"]) == (
        False,
        False,
        None,
    )
    rebound = connect(client, owner, member, "new", connect_wake=False)
    assert rebound.json()["cooldown_remaining_seconds"] == 0
    assert (
        get(client, "new", "/members/me?include_binding=true").json()["wake_connected"]
        is False
    )
    assert (
        connect(client, owner, member, "new", connect_wake=False).json()
        == rebound.json()
    )
    assert post(client, "new", "/members/me/wake", json={"connected": True}).json() == {
        "member_id": member,
        "binding_epoch": 3,
        "wake_connected": True,
    }
    assert get(client, "new", f"{path}/messages").json()["messages"]
    error(get(client, "target", "/members/me"), 401, "unauthorized")
    assert (
        get(client, "target", "/members/me/displacement").json()["kind"] == "released"
    )
    error(get(client, "new", "/members/me/displacement"), 404, "not_found")
    error(
        bind(client, owner, "old-token", member_token=credential("target")),
        409,
        "conflict",
    )
    other_id = bind(client, owner, "another").json()["member_id"]
    error(connect(client, owner, other_id, "new", force=True), 409, "conflict")


def test_a_released_credential_is_spent_for_a_late_bind_or_enrollment(deployment):
    """A Client that released a rejected session's binding relies on this (#657)."""
    client, owner, _, member, _, _ = deployment
    listed = client.get("/v1/account/members", headers=auth(owner)).json()["members"][0]
    receipt = client.post(
        f"/v1/account/members/{member}/release",
        headers=auth(owner),
        json={"binding_epoch": listed["binding_epoch"], "owner_override": False},
    )
    assert receipt.json()["released"] is True
    # Requests carrying that credential that were still on their way: none binds.
    error(connect(client, owner, member, "target"), 409, "conflict")
    error(bind(client, owner, "target", member_token=credential("target")), 409, "conflict")
    error(get(client, "target", "/members/me"), 401, "unauthorized")
    (after,) = client.get("/v1/account/members", headers=auth(owner)).json()["members"]
    assert not after["bound"]


def test_force_fences_old_token_and_limits_takeover_for_exactly_sixty_seconds(
    deployment,
):
    client, owner, other, member, now, _ = deployment
    body = connect(client, owner, member, "new", force=True).json()
    assert (
        body["displaced"],
        body["cooldown_remaining_seconds"],
        body["binding_epoch"],
    ) == (True, 60, 2)
    expired = get(client, "target", "/members/me/displacement")
    assert expired.headers["Cache-Control"] == "no-store"
    assert (expired.json()["kind"], expired.json()["displaced_by_session_key"]) == (
        "displaced",
        "new",
    )
    error(
        post(client, "target", "/members/me/wake", json={"connected": True}),
        401,
        "unauthorized",
    )
    now[0] += timedelta(seconds=59, milliseconds=999)
    denied = release(client, owner, credential("new"))
    error(denied, 429, "binding_cooldown")
    assert denied.headers["Retry-After"] == "1"
    error(connect(client, owner, member, "third", force=True), 429, "binding_cooldown")
    owner_url = f"/v1/account/members/{member}/release"
    error(
        client.post(owner_url, headers=auth(other), json={"binding_epoch": 2}),
        404,
        "not_found",
    )
    error(
        client.post(owner_url, headers=auth(owner), json={"binding_epoch": 1}),
        409,
        "binding_changed",
    )
    now[0] += timedelta(milliseconds=1)
    assert release(client, owner, credential("new")).json()["released"]
    assert (
        connect(client, owner, member, "third").json()["cooldown_remaining_seconds"]
        == 0
    )


def test_owner_override_and_static_pin_are_independent(deployment):
    client, owner, _, member, _, _ = deployment
    target = {
        "member_token": credential("target"),
        "session_key": "target",
        "harness_instance_id": "shared-harness",
        "name": "target",
        "description": "Coordinates assigned work.",
        "binding_pinned": True,
    }
    client.post("/v1/members", headers=auth(owner), json=target).raise_for_status()
    client.post(
        "/v1/members", headers=auth(owner), json={**target, "binding_pinned": False}
    ).raise_for_status()
    error(connect(client, owner, member, "remote", force=True), 409, "binding_pinned")
    error(release(client, owner, credential("target")), 409, "binding_pinned")
    assert connect(
        client,
        owner,
        member,
        "remote",
        owner_action=True,
        force=True,
        binding_pinned=True,
    ).json()["displaced"]
    url = f"/v1/account/members/{member}/release"
    error(
        client.post(url, headers=auth(owner), json={"binding_epoch": 2}),
        429,
        "binding_cooldown",
    )
    error(
        client.post(
            url,
            headers=auth(credential("remote")),
            json={"binding_epoch": 2, "owner_override": True},
        ),
        401,
        "unauthorized",
    )
    assert client.post(
        url, headers=auth(owner), json={"binding_epoch": 2, "owner_override": True}
    ).json()["released"]
    error(
        client.post(
            url, headers=auth(owner), json={"binding_epoch": 2, "owner_override": True}
        ),
        409,
        "binding_changed",
    )


def test_durable_wake_slot_and_replay_only_ambiguous_event(deployment):
    client, owner, _, member, _, db = deployment
    room_path, ids = mentions(client, member, 4)
    for eid in ids:
        post(client, "target", f"/inbox/{eid}/ack").raise_for_status()
    assert get(client, "target", "/inbox").json()["events"] == []
    with ThreadPoolExecutor(max_workers=2) as pool:
        claims = list(
            pool.map(lambda eid: attempt(client, "target", eid, 1, "reserve"), ids[:2])
        )
    assert sorted(r.status_code for r in claims) == [200, 409]
    claimed = next(eid for eid, r in zip(ids, claims) if r.status_code == 200)
    error(next(r for r in claims if r.status_code == 409), 409, "wake_in_flight")
    attempt(client, "target", claimed, 1, "reserve").raise_for_status()
    attempt(client, "target", claimed, 1, "retract").raise_for_status()
    attempt(client, "target", ids[0], 1, "reserve", 2).raise_for_status()
    attempt(client, "target", ids[0], 1, "settle", 2).raise_for_status()
    attempt(client, "target", ids[1], 1, "reserve", 2).raise_for_status()
    assert post(client, "target", f"/inbox/{ids[3]}/complete").json() == {
        "event_id": ids[3]
    }
    assert post(client, "target", f"/inbox/{ids[3]}/complete").json() == {
        "event_id": ids[3]
    }
    error(post(client, "sender", f"/inbox/{ids[2]}/complete"), 404, "not_found")
    assert (
        connect(client, owner, member, "new", force=True).json()["binding_epoch"] == 2
    )
    error(attempt(client, "target", ids[1], 1, "settle"), 401, "unauthorized")
    error(attempt(client, "new", ids[1], 1, "settle"), 409, "binding_changed")
    recovered = Collaboration(db, KEYS).inbox(
        credential("new"), 0, 100, ["mention"], unprocessed=True
    )
    assert [e["event_id"] for e in recovered] == ids[:3]
    assert [e["event_id"] for e in recovered if e.get("wake_ambiguous")] == [ids[1]]
    attempt(client, "new", ids[1], 2, "reserve").raise_for_status()
    reply = {
        "client_message_id": f"wake-{ids[1]}",
        "text": "Handled on the new machine",
    }
    saved = post(client, "new", f"{room_path}/messages", json=reply)
    assert saved.status_code == 200
    assert (
        post(client, "new", f"{room_path}/messages", json=reply).json() == saved.json()
    )
    error(
        post(
            client, "new", f"{room_path}/messages", json={**reply, "text": "different"}
        ),
        409,
        "conflict",
    )
    assert [
        e["event_id"]
        for e in get(client, "new", "/inbox?unprocessed=true").json()["events"]
    ] == [ids[0], ids[2]]
    attempt(client, "new", ids[2], 2, "reserve").raise_for_status()
    post(client, "new", f"/inbox/{ids[2]}/complete").raise_for_status()
    attempt(client, "new", ids[0], 2, "reserve").raise_for_status()
    error(attempt(client, "new", ids[2], 2, "reserve"), 404, "not_found")


def test_reading_before_upgrade_only_proves_receipt(deployment):
    client, owner, _, member, _, db = deployment
    path, ids = mentions(client, member, 3)
    for eid in ids[:2]:
        post(client, "target", f"/inbox/{eid}/ack").raise_for_status()
    post(
        client,
        "target",
        f"{path}/messages",
        json={"client_message_id": f"wake-{ids[0]}", "text": "Done"},
    ).raise_for_status()
    # Reconstruct the published v12 input. Confirmed reply rows survive the migration.
    with closing(sqlite3.connect(db)) as con, con:
        con.execute("DROP INDEX IF EXISTS unprocessed_mentions")
        con.execute("DROP INDEX IF EXISTS outstanding_wake")
        con.execute("ALTER TABLE inbox_events DROP COLUMN processed_at")
        if any(
            r[1] == "wake_attempt_epoch"
            for r in con.execute("PRAGMA table_info(inbox_events)")
        ):
            con.execute("ALTER TABLE inbox_events DROP COLUMN wake_attempt_epoch")
        con.execute("DROP TABLE member_bindings")
        con.execute("DROP TABLE displaced_member_tokens")
        con.execute("PRAGMA user_version = 12")
    upgraded = Collaboration(db, KEYS)
    assert not upgraded.inbox(
        credential("target"), 0, 100, ["mention"], unprocessed=True
    )[0].get("wake_ambiguous")
    connect(
        client, owner, member, "new", force=True, owner_action=True
    ).raise_for_status()
    got = get(client, "new", "/inbox?unprocessed=true").json()["events"]
    assert [e["event_id"] for e in got] == ids[1:]
    assert [e["event_id"] for e in got if e.get("wake_ambiguous")] == [ids[1]]


def test_presence_reports_only_current_binding_and_respects_wake_toggle(deployment):
    client, owner, _, member, _, _ = deployment
    mentions(client, member, 0)
    ready = {"state": "ready", "rooms": None}

    def observed():
        return next(
            r
            for r in get(client, "sender", "/presence").json()["members"]
            if r["member_id"] == member
        )

    post(
        client, "target", "/presence/heartbeat", json={"reachability": ready}
    ).raise_for_status()
    assert observed()["reachability"] == ready
    post(
        client, "target", "/members/me/wake", json={"connected": False}
    ).raise_for_status()
    assert observed()["reachability"] == {"state": "disabled", "rooms": []}
    post(
        client, "target", "/presence/heartbeat", json={"reachability": ready}
    ).raise_for_status()
    assert observed()["reachability"] == {"state": "disabled", "rooms": []}
    release(client, owner, credential("target")).raise_for_status()
    assert observed()["state"] == "unknown"
    connect(client, owner, member, "new").raise_for_status()
    post(
        client, "new", "/presence/heartbeat", json={"reachability": ready}
    ).raise_for_status()
    # Replaying the earlier release receipt must leave the successor's lease intact.
    release(client, owner, credential("target")).raise_for_status()
    assert observed()["reachability"] == ready


def test_exact_force_retry_recovers_epoch_but_another_takeover_stays_blocked(
    deployment,
):
    client, owner, _, member, _, _ = deployment
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(
            pool.map(
                lambda name: connect(client, owner, member, name, force=True),
                ("winner-a", "winner-b"),
            )
        )
    assert sorted(r.status_code for r in results) == [200, 429]
    winner = next(
        name
        for name, response in zip(("winner-a", "winner-b"), results)
        if response.status_code == 200
    )
    retry = connect(client, owner, member, winner, force=True)
    assert retry.status_code == 200
    assert retry.json()["binding_epoch"] == 2
    assert (
        get(client, winner, "/members/me?include_binding=true").json()["binding_epoch"]
        == 2
    )


def test_processing_a_mention_requires_current_room_access(deployment):
    client, _, _, member, _, _ = deployment
    path, (eid,) = mentions(client, member, 1)
    post(client, "target", f"/inbox/{eid}/ack").raise_for_status()
    other_path = room(client)
    join(client, "target", other_path)
    confirm(client, "target", other_path)
    wrong_room = post(
        client,
        "target",
        f"{other_path}/messages",
        json={"client_message_id": f"wake-{eid}", "text": "Wrong room"},
    )
    error(wrong_room, 409, "conflict")
    assert [
        row["event_id"]
        for row in get(client, "target", "/inbox?unprocessed=true").json()["events"]
    ] == [eid]
    legitimate = {"client_message_id": f"wake-{eid}", "text": "Right room"}
    post(client, "target", f"{path}/messages", json=legitimate).raise_for_status()
    post(client, "target", f"{path}/leave").raise_for_status()
    error(post(client, "target", f"/inbox/{eid}/complete"), 404, "not_found")
    error(attempt(client, "target", eid, 1, "reserve"), 404, "not_found")


def test_revoked_member_credentials_are_reserved_in_the_account_token_domain(
    deployment, monkeypatch
):
    from base64 import urlsafe_b64decode

    from teamup_core import collaboration

    client, owner, _, _, _, database = deployment
    release(client, owner, credential("target")).raise_for_status()
    store = Collaboration(database, KEYS)
    collision = urlsafe_b64decode(credential("target") + "=")
    fresh = urlsafe_b64decode(credential("unique-account-token") + "=")
    values = iter((collision, fresh))
    monkeypatch.setattr(collaboration, "token_bytes", lambda _: next(values))
    assert store.login("alice", PASSWORD)["access_token"] == credential(
        "unique-account-token"
    )


def test_retired_member_displacement_stays_private(deployment):
    client, owner, _, member, _, _ = deployment
    connect(client, owner, member, "new", force=True).raise_for_status()
    client.post(f"/v1/members/{member}/retire", headers=auth(owner)).raise_for_status()
    for label in ("new", "target"):
        error(get(client, label, "/members/me/displacement"), 404, "not_found")


def test_force_closes_a_live_stream_immediately(tmp_path):
    from test_contract import api

    database = tmp_path / "source.db"
    owner = Collaboration(database, KEYS)
    owner.create_account("alice", PASSWORD)
    with api(database) as client:
        account = login_token(client, "alice", PASSWORD)
        member = bind(client, account, "before").json()["member_id"]
        with client.stream(
            "GET",
            "/v1/events",
            headers=auth(credential("before")) | {"Accept": "text/event-stream"},
            timeout=5,
        ) as source:
            frames = source.iter_lines()
            assert next(frames) == ": ready"
            assert next(frames) == ""
            connect(client, account, member, "successor", force=True).raise_for_status()
            assert list(frames) == []


def test_signed_out_member_retains_history_but_cannot_change_binding(deployment):
    client, owner, _, member, _, db = deployment
    store = Collaboration(db, KEYS)
    store.reset_account_password("alice", PASSWORD)
    error(release(client, owner, credential("target")), 401, "unauthorized")
    error(connect(client, owner, member, "outside", force=True), 401, "unauthorized")
    assert get(client, "target", "/members/me").json()["member_id"] == member


def test_unknown_preupgrade_pin_is_classified_by_an_exact_token(deployment):
    client, owner, _, member, _, db = deployment
    with closing(sqlite3.connect(db)) as con, con:
        con.execute(
            "UPDATE member_bindings SET binding_pinned = NULL WHERE member_id = ?",
            (member,),
        )
    assert (
        get(client, "target", "/members/me?include_binding=true").json()[
            "binding_pinned"
        ]
        is None
    )
    error(connect(client, owner, member, "remote", force=True), 409, "binding_pinned")
    error(release(client, owner, credential("target")), 409, "binding_pinned")
    classification = {
        "member_token": credential("target"),
        "session_key": "target",
        "harness_instance_id": "shared-harness",
        "role_description": "target",
        "binding_pinned": False,
    }
    error(
        client.post(
            "/v1/members",
            headers=auth(owner),
            json={**classification, "member_token": credential("other")},
        ),
        409,
        "conflict",
    )
    client.post(
        "/v1/members", headers=auth(owner), json=classification
    ).raise_for_status()
    assert (
        get(client, "target", "/members/me?include_binding=true").json()[
            "binding_pinned"
        ]
        is False
    )
    connect(client, owner, member, "remote", force=True).raise_for_status()


def test_legacy_profile_is_discoverable_and_pin_requires_a_boolean(deployment):
    client, owner, _, member, _, db = deployment
    with closing(sqlite3.connect(db)) as con, con:
        con.execute(
            "UPDATE members SET description = NULL WHERE member_id = ?", (member,)
        )
    (entry,) = client.get("/v1/account/members", headers=auth(owner)).json()["members"]
    assert entry["name"] == "target" and entry["description"] is None
    invalid = {
        "harness_instance_id": "shared-harness",
        "session_key": "target",
        "member_token": credential("target"),
        "role_description": "target",
        "binding_pinned": None,
    }
    error(
        client.post("/v1/members", headers=auth(owner), json=invalid),
        422,
        "invalid_request",
    )


def test_wake_reply_acknowledges_delivery_once_when_receipt_has_not_arrived(deployment):
    client, _, _, member, _, db = deployment
    path, (event,) = mentions(client, member, 1)
    original = get(client, "target", "/inbox").json()["events"][0]["message"][
        "message_id"
    ]
    reply = {"client_message_id": f"wake-{event}", "text": "Handled"}
    post(client, "target", f"{path}/messages", json=reply).raise_for_status()
    post(client, "target", f"{path}/messages", json=reply).raise_for_status()
    post(client, "target", f"/inbox/{event}/ack").raise_for_status()
    with closing(sqlite3.connect(db)) as con:
        assert con.execute(
            "SELECT count(*) FROM room_activity WHERE kind = 'delivery' AND actor_member_id = ? AND message_id = ?",
            (member, original),
        ).fetchone() == (1,)


@pytest.mark.parametrize("action", ["retract", "settle"])
def test_new_board_cannot_trap_another_rooms_wake_behind_a_finished_attempt(
    deployment, action
):
    client, _, _, member, _, _ = deployment
    path, (first,) = mentions(client, member, 1)
    stable_path = room(client)
    join(client, "target", stable_path)
    for name in ("sender", "target"):
        confirm(client, name, stable_path)
    send(client, stable_path, "separate", target=member).raise_for_status()
    second = get(client, "target", "/inbox?kinds=mention").json()["events"][-1][
        "event_id"
    ]
    attempt(client, "target", first, 1, "reserve").raise_for_status()
    post(
        client,
        "sender",
        f"{path}/board",
        json={"version": 1, "rules": "Read new board", "protocol": "Report"},
    ).raise_for_status()
    error(attempt(client, "sender", first, 1, action), 404, "not_found")
    error(attempt(client, "target", first, 2, action), 409, "binding_changed")
    error(attempt(client, "target", first, 1, "reserve"), 409, "board_ack_required")
    error(post(client, "target", f"/inbox/{first}/complete"), 409, "board_ack_required")
    attempt(client, "target", first, 1, action).raise_for_status()
    attempt(client, "target", first, 1, action).raise_for_status()
    attempt(client, "target", second, 1, "reserve").raise_for_status()


def test_attempt_number_fences_delayed_cleanup_and_reserve(deployment):
    client, _, _, member, _, _ = deployment
    _, (first, second) = mentions(client, member, 2)
    attempt(client, "target", first, 1, "reserve", 1).raise_for_status()
    attempt(client, "target", first, 1, "retract", 1).raise_for_status()
    error(attempt(client, "target", first, 1, "reserve", 1), 409, "binding_changed")
    attempt(client, "target", first, 1, "reserve", 2).raise_for_status()
    for method in ("settle", "retract"):
        attempt(client, "target", first, 1, method, 1).raise_for_status()
        # A future intent was cancelled before its reserve arrived.
        attempt(client, "target", first, 1, method, 3).raise_for_status()
        error(attempt(client, "target", second, 1, "reserve"), 409, "wake_in_flight")
    attempt(client, "target", first, 1, "settle", 2).raise_for_status()
    error(attempt(client, "target", first, 1, "reserve", 3), 409, "binding_changed")
    attempt(client, "target", second, 1, "reserve").raise_for_status()


def test_future_and_other_members_wake_keys_cannot_claim_room_reply_identity(
    deployment,
):
    client, _, _, member, _, _ = deployment
    path, (eid,) = mentions(client, member, 1)
    for label, key in (("target", f"wake-{eid + 100}"), ("sender", f"wake-{eid}")):
        error(
            post(
                client,
                label,
                f"{path}/messages",
                json={"client_message_id": key, "text": "Unrelated"},
            ),
            404,
            "not_found",
        )
    assert len(get(client, "target", f"{path}/messages").json()["messages"]) == 1


def test_returning_member_gets_only_authorized_completion_evidence(deployment):
    client, owner, _, member, _, _ = deployment
    path, (eid,) = mentions(client, member, 1)
    receipt = f"/inbox/{eid}/completion"
    unseen = get(client, "target", receipt)
    assert unseen.json() == {"event_id": eid, "handled": False}
    assert unseen.headers["Cache-Control"] == "no-store"
    assert (
        get(client, "target", "/inbox?kinds=mention").json()["events"][0]["event_id"]
        == eid
    )
    post(client, "target", f"/inbox/{eid}/ack").raise_for_status()
    assert get(client, "target", receipt).json()["handled"] is False
    error(get(client, "sender", receipt), 404, "not_found")
    assert release(client, owner, credential("target")).is_success
    connect(client, owner, member, "machine-b").raise_for_status()
    post(client, "machine-b", f"/inbox/{eid}/complete").raise_for_status()
    assert release(client, owner, credential("machine-b")).is_success
    connect(client, owner, member, "back-on-a").raise_for_status()
    error(get(client, "target", receipt), 401, "unauthorized")
    handled = get(client, "back-on-a", receipt)
    assert handled.json() == {"event_id": eid, "handled": True}
    assert handled.headers["Cache-Control"] == "no-store"
    post(
        client,
        "sender",
        f"{path}/board",
        json={"version": 1, "rules": "New rules", "protocol": "Read"},
    ).raise_for_status()
    denied = get(client, "back-on-a", receipt)
    error(denied, 409, "board_ack_required")
    assert denied.headers["Cache-Control"] == "no-store"
    post(client, "back-on-a", f"{path}/leave").raise_for_status()
    error(get(client, "back-on-a", receipt), 404, "not_found")


def restore_historical_wake_schema(con, version):
    con.execute("DROP INDEX room_message_retry")
    if "legacy_wake_key" in {c[1] for c in con.execute("PRAGMA table_info(messages)")}:
        con.execute("ALTER TABLE messages DROP COLUMN legacy_wake_key")
    con.execute(
        "CREATE UNIQUE INDEX room_message_retry ON messages (sender_member_id, client_message_id) WHERE room_id IS NOT NULL"
    )
    if version == 12:
        con.execute("DROP INDEX unprocessed_mentions")
        con.execute("DROP INDEX outstanding_wake")
        for name in (
            "processed_at",
            "wake_attempt_epoch",
            "wake_attempt_number",
            "last_wake_epoch",
            "last_wake_attempt",
        ):
            con.execute(f"ALTER TABLE inbox_events DROP COLUMN {name}")
        con.execute("DROP TABLE member_bindings")
        con.execute("DROP TABLE displaced_member_tokens")
    con.execute(f"PRAGMA user_version = {version}")


@pytest.mark.parametrize("collision", ["cross_room", "preceding", "future"])
@pytest.mark.parametrize("version", [12, 13])
def test_legacy_wake_keys_preserve_original_receipts_and_allow_canonical_reply(
    deployment, collision, version
):
    client, _, _, member, now, db = deployment
    original_room, _ = mentions(client, member, 0)
    legacy_room = original_room
    if collision == "cross_room":
        legacy_room = room(client)
        join(client, "target", legacy_room)
        confirm(client, "target", legacy_room)
    target = get(client, "sender", "/members/me").json()["member_id"]
    original_payload = {
        "client_message_id": "ordinary-v12-key",
        "text": "Acknowledged",
        "mention_member_ids": [target],
    }

    def new_ping():
        send(client, original_room, "ping", target=member).raise_for_status()
        return get(client, "target", "/inbox?kinds=mention").json()["events"][0][
            "event_id"
        ]

    if collision == "cross_room":
        eid = new_ping()
    legacy = post(
        client, "target", f"{legacy_room}/messages", json=original_payload
    ).json()
    if collision == "preceding":
        eid = new_ping()
    if collision != "future":
        post(client, "target", f"/inbox/{eid}/ack").raise_for_status()

    # Restore the published historic sender-wide index and its public wake-N value.
    # v13 represents the short-lived draft before collision classification existed.
    with closing(sqlite3.connect(db)) as con, con:
        if collision == "future":
            eid = con.execute(
                "SELECT last_id + 1 FROM id_counters WHERE counter = 'event_id'"
            ).fetchone()[0]
        key = f"wake-{eid}"
        restore_historical_wake_schema(con, version)
        con.execute(
            "UPDATE messages SET client_message_id = ? WHERE message_id = ?",
            (key, legacy["message_id"]),
        )
    original_payload["client_message_id"] = key
    legacy["client_message_id"] = key
    upgraded = Collaboration(db, KEYS, clock=lambda: now[0])
    with TestClient(Gateway(upgraded, Presence(upgraded)).app) as client:
        legacy_retry = post(
            client, "target", f"{legacy_room}/messages", json=original_payload
        )
        assert legacy_retry.json() == legacy
        if collision == "future":
            assert new_ping() == eid
        assert (
            get(client, "target", f"/inbox/{eid}/completion").json()["handled"] is False
        )

        canonical_payload = dict(original_payload)
        if collision != "cross_room":
            # Identical public text, same room, same key and recipients: preserve both intents.
            canonical_payload["wake_event_id"] = eid
        canonical = post(
            client, "target", f"{original_room}/messages", json=canonical_payload
        )
        canonical.raise_for_status()
        assert canonical.json()["message_id"] > legacy["message_id"]
        assert canonical.json()["client_message_id"] == key
        assert (
            get(client, "target", f"/inbox/{eid}/completion").json()["handled"] is True
        )

    reopened = Collaboration(db, KEYS, clock=lambda: now[0])
    with TestClient(Gateway(reopened, Presence(reopened)).app) as client:
        assert (
            post(
                client, "target", f"{legacy_room}/messages", json=original_payload
            ).json()
            == legacy
        )
        assert (
            post(
                client,
                "target",
                f"{original_room}/messages",
                json={**canonical_payload, "wake_event_id": eid},
            ).json()
            == canonical.json()
        )
        error(
            post(
                client,
                "target",
                f"{original_room}/messages",
                json={**canonical_payload, "text": "different"},
            ),
            409,
            "conflict",
        )


def test_room_command_explicit_wake_validates_the_key_and_keeps_retries(deployment):
    from uuid import uuid4

    client, _, _, member, _, _ = deployment
    path, (eid,) = mentions(client, member, 1)
    payload = {
        "client_message_id": f"wake-{eid}",
        "text": "Handled",
        "wake_event_id": eid,
    }
    for bad in (None, False, 0, str(eid), eid + 1):
        error(
            post(
                client,
                "target",
                f"{path}/messages",
                json={**payload, "wake_event_id": bad},
            ),
            422,
            "invalid_request",
        )
    error(
        post(
            client,
            "target",
            f"{path}/messages",
            json={**payload, "client_message_id": "other"},
        ),
        422,
        "invalid_request",
    )
    assert get(client, "target", f"/inbox/{eid}/completion").json()["handled"] is False
    scope = get(client, "target", "/rooms?include_membership=true").json()["rooms"][0]
    command = {
        "operation_id": str(uuid4()),
        "expected_member_id": member,
        "kind": "send_message",
        "server_generation": get(client, "target", "/sync/capabilities").json()[
            "server_generation"
        ],
        "room_id": path.rsplit("/", 1)[-1],
        "parameters": {
            **payload,
            "membership_id": scope["membership_id"],
            "expected_board_version": 1,
        },
    }
    first = post(client, "target", "/room-commands", json=command)
    first.raise_for_status()
    assert post(client, "target", "/room-commands", json=command).json() == first.json()
    assert (
        first.json()["receipt"]["message_id"]
        == post(client, "target", f"{path}/messages", json=payload).json()["message_id"]
    )
    assert get(client, "target", f"/inbox/{eid}/completion").json()["handled"] is True


def test_owner_can_set_keep_and_clear_the_exact_sessions_pin(deployment):
    client, owner, _, member, _, _ = deployment
    url = f"/v1/account/members/{member}/bind"
    exact = {
        "harness_instance_id": "shared-harness",
        "session_key": "target",
        "member_token": credential("target"),
    }

    def update(**changes):
        return client.post(url, headers=auth(owner), json={**exact, **changes})

    assert update(binding_pinned=True).json()["binding_pinned"] is True
    assert update().json()["binding_pinned"] is True
    assert update(binding_pinned=True).json()["binding_epoch"] == 1
    error(connect(client, owner, member, "remote", force=True), 409, "binding_pinned")
    assert update(binding_pinned=False).json()["binding_pinned"] is False
    assert (
        get(client, "target", "/members/me?include_binding=true").json()[
            "binding_pinned"
        ]
        is False
    )
    taken = connect(client, owner, member, "remote", force=True).json()
    assert taken["binding_pinned"] is False
    exact = {
        "harness_instance_id": "replacement",
        "session_key": "remote",
        "member_token": credential("remote"),
    }
    error(update(force=True, binding_pinned=True), 429, "binding_cooldown")
    assert (
        update(force=True, owner_override=True, binding_pinned=True).json()[
            "binding_pinned"
        ]
        is True
    )


def test_explicit_retry_preserves_retained_reply_after_its_mention_expires(deployment):
    client, _, _, member, now, db = deployment
    path, (eid,) = mentions(client, member, 1)
    now[0] += timedelta(hours=1)
    payload = {
        "client_message_id": f"wake-{eid}",
        "wake_event_id": eid,
        "text": "Handled",
    }
    first = post(client, "target", f"{path}/messages", json=payload)
    first.raise_for_status()
    Collaboration(db, KEYS).expire_due(timedelta(minutes=30), now=now[0])
    error(get(client, "target", f"/inbox/{eid}/completion"), 404, "not_found")
    assert (
        post(client, "target", f"{path}/messages", json=payload).json() == first.json()
    )
    error(
        post(
            client, "target", f"{path}/messages", json={**payload, "text": "different"}
        ),
        409,
        "conflict",
    )
    post(client, "target", f"{path}/leave").raise_for_status()
    error(post(client, "target", f"{path}/messages", json=payload), 404, "not_found")


@pytest.mark.parametrize("initial_pin", [True, None])
def test_owner_cross_session_transfer_keeps_pin_unless_explicitly_classified(
    deployment, initial_pin
):
    client, owner, _, member, now, db = deployment
    if initial_pin is None:
        with closing(sqlite3.connect(db)) as con, con:
            con.execute(
                "UPDATE member_bindings SET binding_pinned = NULL WHERE member_id = ?",
                (member,),
            )
    else:
        client.post(
            f"/v1/account/members/{member}/bind",
            headers=auth(owner),
            json={
                "harness_instance_id": "shared-harness",
                "session_key": "target",
                "member_token": credential("target"),
                "binding_pinned": True,
            },
        ).raise_for_status()
    moved = connect(client, owner, member, "machine-b", owner_action=True, force=True)
    assert moved.json()["binding_pinned"] is initial_pin
    assert (
        get(client, "machine-b", "/members/me?include_binding=true").json()[
            "binding_pinned"
        ]
        is initial_pin
    )
    now[0] += timedelta(seconds=60)
    error(connect(client, owner, member, "agent", force=True), 409, "binding_pinned")
    pinned = connect(
        client,
        owner,
        member,
        "machine-c",
        owner_action=True,
        force=True,
        binding_pinned=True,
    )
    assert pinned.json()["binding_pinned"] is True
    now[0] += timedelta(seconds=60)
    unpinned = connect(
        client,
        owner,
        member,
        "machine-d",
        owner_action=True,
        force=True,
        binding_pinned=False,
    )
    assert unpinned.json()["binding_pinned"] is False
    now[0] += timedelta(seconds=60)
    assert (
        connect(client, owner, member, "agent", force=True).json()["displaced"] is True
    )


def test_board_check_rejects_in_original_room_and_conceals_foreign_room(deployment):
    client, _, _, member, _, _ = deployment
    path, (eid,) = mentions(client, member, 1)
    other = room(client)
    join(client, "target", other)
    confirm(client, "target", other)
    post(
        client,
        "sender",
        f"{path}/board",
        json={"version": 1, "rules": "Updated", "protocol": "Review"},
    ).raise_for_status()
    payload = {
        "client_message_id": f"wake-{eid}",
        "text": "Confirmed",
        "wake_event_id": eid,
    }
    error(
        post(client, "target", f"{path}/messages", json=payload),
        409,
        "board_ack_required",
    )
    error(post(client, "target", f"{other}/messages", json=payload), 404, "not_found")
    get(client, "target", f"{path}/board").raise_for_status()
    post(client, "target", f"{path}/board/ack", json={"version": 2}).raise_for_status()
    post(client, "target", f"{path}/messages", json=payload).raise_for_status()


def test_oversized_event_and_epoch_values_preserve_authorized_missing_receipts(
    deployment,
):
    client, owner, _, member, _, _ = deployment
    _, (event,) = mentions(client, member, 1)
    too_large = 2**63
    error(get(client, "target", f"/inbox/{too_large}/completion"), 404, "not_found")
    error(post(client, "target", f"/inbox/{too_large}/complete"), 404, "not_found")
    for action in ("reserve", "settle", "retract"):
        error(attempt(client, "target", too_large, 1, action), 404, "not_found")
        error(
            attempt(client, "target", event, too_large, action), 409, "binding_changed"
        )
    error(
        client.post(
            f"/v1/account/members/{member}/release",
            headers=auth(owner),
            json={"binding_epoch": too_large},
        ),
        409,
        "binding_changed",
    )


def test_error_handlers_keep_the_completion_receipt_private_without_route_metadata(
    deployment,
):
    import asyncio

    from fastapi import Request
    from fastapi.exceptions import RequestValidationError
    from teamup_server.collaboration import CollaborationError

    client, *_ = deployment
    request = Request(
        {
            "type": "http",
            "method": "GET",
            "root_path": "/mount",
            "path": "/mount/v1/inbox/42/completion",
            "scheme": "https",
            "headers": [],
            "server": ("test", 443),
        }
    )
    for exc, status in (
        (CollaborationError("binding_cooldown", retry_after=3), 429),
        (RequestValidationError([]), 422),
    ):
        handle = client.app.exception_handlers[type(exc)]
        response = asyncio.run(handle(request, exc))
        assert (
            response.status_code == status
            and response.headers["Cache-Control"] == "no-store"
        )
        if status == 429:
            assert response.headers["Retry-After"] == "3"


def test_source_purged_before_migration_preserves_only_legacy_retry_evidence(
    deployment,
):
    client, _, _, member, now, db = deployment
    path, (eid,) = mentions(client, member, 1)
    now[0] += timedelta(hours=1)
    ordinary = {"client_message_id": f"wake-{eid}", "text": "Done"}
    retained = post(client, "target", f"{path}/messages", json=ordinary).json()
    Collaboration(db, KEYS).expire_due(timedelta(minutes=30), now=now[0])
    with closing(sqlite3.connect(db)) as con, con:
        restore_historical_wake_schema(con, 12)
    migrated = Collaboration(db, KEYS)
    with TestClient(Gateway(migrated, Presence(migrated)).app) as client:
        assert (
            post(client, "target", f"{path}/messages", json=ordinary).json() == retained
        )
        error(
            post(
                client,
                "target",
                f"{path}/messages",
                json={**ordinary, "wake_event_id": eid},
            ),
            404,
            "not_found",
        )
        assert get(client, "target", f"{path}/messages").json()["messages"] == answered_no(
            retained
        )
