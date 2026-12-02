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

    from teamup_server import collaboration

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
