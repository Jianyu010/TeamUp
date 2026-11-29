"""Reachability reports carried by presence heartbeats (member-liveness.md#reachability)."""

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta

import pytest
from teamup_server import presence
from teamup_server.collaboration import (
    Collaboration,
    _member_online,
    _member_reachable,
    _utc_micros,
)
from teamup_server.presence import _scoped
from test_contract import KEYS, api, credential, enroll, error, get, join, post, room

ROOM_A = "00000000-0000-4000-8000-00000000000a"
ROOM_B = "00000000-0000-4000-8000-00000000000b"


def _stored(db_path, member_id):
    with closing(sqlite3.connect(db_path)) as connection:
        row = connection.execute(
            "SELECT reachability FROM leadership_heartbeats WHERE member_id = ?", (member_id,)
        ).fetchone()
    return row if row is None else (None if row[0] is None else json.loads(row[0]))


def _peer(snapshot, member_id):
    return next(row for row in snapshot["members"] if row["member_id"] == member_id)


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"reachability": None},
        {"reachability": {}},
        {"reachability": {"state": "ready"}},
        {"reachability": {"rooms": None}},
        {"reachability": {"state": "asleep", "rooms": None}},
        {"reachability": {"state": "READY", "rooms": None}},
        {"reachability": {"state": 1, "rooms": None}},
        {"reachability": {"state": "ready", "rooms": None, "reason": "x"}},
        {"reachability": {"state": "ready", "rooms": None}, "member_id": ROOM_A},
        {"reachability": {"state": "ready", "rooms": "all"}},
        {"reachability": {"state": "ready", "rooms": ["room-1"]}},
        {"reachability": {"state": "ready", "rooms": [ROOM_A, ROOM_A.upper()]}},
        {"reachability": {"state": "ready", "rooms": [1]}},
        {
            "reachability": {
                "state": "ready",
                "rooms": [f"00000000-0000-4000-8000-{index:012x}" for index in range(501)],
            }
        },
        [],
        "ready",
    ],
)
def test_malformed_reachability_body_is_rejected_without_a_heartbeat(tmp_path, body):
    db_path = tmp_path / "team.db"
    with api(db_path) as client:
        peer = enroll(client, "peer").json()["member_id"]
        error(post(client, "peer", "/presence/heartbeat", json=body), 422, "invalid_request")
        error(
            post(client, "peer", "/presence/heartbeat", content=b"{not json"),
            422,
            "invalid_request",
        )
        assert _peer(get(client, "peer", "/presence").json(), peer)["state"] == "unknown"
    assert _stored(db_path, peer) is None


def test_heartbeat_reports_reachability_to_presence_and_collaboration(tmp_path):
    db_path = tmp_path / "team.db"
    with api(db_path) as client:
        enroll(client, "sender")
        peer = enroll(client, "peer", owner="bob").json()["member_id"]
        shared = room(client).split("/")[-1]
        join(client, "peer", f"/rooms/{shared}")
        rooms = [shared, *(f"00000000-0000-4000-8000-{index:012x}" for index in range(499))]
        for report in (
            {"state": "ready", "rooms": None},
            {"state": "restricted", "rooms": [ROOM_A.upper()]},
            {"state": "failing", "rooms": rooms},
            {"state": "disabled", "rooms": []},
            {"state": "no_driver", "rooms": None},
        ):
            response = post(client, "peer", "/presence/heartbeat", json={"reachability": report})
            assert response.status_code == 200, response.text
            assert set(response.json()) == {"observed_at"}
            expected = (
                {**report, "rooms": [ROOM_A]} if report["state"] == "restricted" else report
            )
            observed = _peer(get(client, "sender", "/presence").json(), peer)
            assert observed["state"] == "online"
            # Readers see only rooms they share with the member; storage keeps the report.
            visible = None if expected["rooms"] is None else [
                room_id for room_id in expected["rooms"] if room_id == shared
            ]
            assert observed["reachability"] == {**expected, "rooms": visible}
            assert _stored(db_path, peer) == expected
        # A heartbeat without a body leaves the member with no current report.
        assert post(client, "peer", "/presence/heartbeat").status_code == 200
        assert _peer(get(client, "sender", "/presence").json(), peer)["reachability"] is None
    assert _stored(db_path, peer) is None


def test_presence_reachability_expires_with_the_heartbeat(tmp_path, monkeypatch):
    collaboration = Collaboration(tmp_path / "team.db", KEYS)
    token = credential("peer")
    collaboration.enroll(
        KEYS["alice"],
        harness_instance_id="harness",
        session_key="session",
        name="Peer",
        description="Coordinates assigned work.",
        member_token=token,
    )
    observed = presence.Presence(collaboration)
    tick_ns = 10_000_000_000
    monkeypatch.setattr(presence, "monotonic_ns", lambda: tick_ns)
    monkeypatch.setattr(presence, "_utc_now", lambda: "2026-04-01T12:00:00Z")

    def reachability():
        member = observed.snapshot(token)["members"][0]
        return member["state"], member["reachability"]

    assert reachability() == ("unknown", None)
    report = {"state": "disabled", "rooms": []}
    observed.heartbeat(token, report)
    assert reachability() == ("online", report)
    tick_ns += 44_999_000_000
    assert reachability() == ("online", report)
    tick_ns += 1_000_000
    assert reachability() == ("offline", None)
    observed.heartbeat(token)
    assert reachability() == ("online", None)
    ready = {"state": "ready", "rooms": None}
    tick_ns += 1_000_000
    observed.heartbeat(token, ready)
    tick_ns += 1_000_000
    assert reachability() == ("online", ready)
    # An older heartbeat that finishes authorization late keeps the newer report.
    monkeypatch.setattr(presence, "monotonic_ns", lambda: tick_ns - 2_000_000)
    observed.heartbeat(token, report)
    monkeypatch.setattr(presence, "monotonic_ns", lambda: tick_ns)
    assert reachability() == ("online", ready)


def test_collaboration_reachability_helpers_follow_the_latest_fresh_report(tmp_path):
    now = [datetime(2026, 4, 1, 12, tzinfo=UTC)]
    collaboration = Collaboration(tmp_path / "team.db", KEYS, clock=lambda: now[0])
    token = credential("peer")
    member_id = collaboration.enroll(
        KEYS["alice"],
        harness_instance_id="harness",
        session_key="session",
        name="Peer",
        description="Coordinates assigned work.",
        member_token=token,
    )["member_id"]

    def check(seconds_later=0):
        at = _utc_micros(now[0] + timedelta(seconds=seconds_later))
        with collaboration._transaction() as connection:
            return (
                _member_online(connection, member_id, at),
                _member_reachable(connection, member_id, ROOM_A, at),
                _member_reachable(connection, member_id, ROOM_B, at),
            )

    # No heartbeat at all: offline, and reachable because nothing says otherwise.
    assert check() == (False, True, True)
    collaboration.record_leadership_heartbeat(token)
    assert check() == (True, True, True)
    collaboration.record_leadership_heartbeat(token, {"state": "ready", "rooms": None})
    assert check() == (True, True, True)
    collaboration.record_leadership_heartbeat(token, {"state": "ready", "rooms": [ROOM_A]})
    assert check() == (True, True, False)
    at = _utc_micros(now[0])
    with collaboration._transaction() as connection:
        # Room IDs match regardless of case on either side.
        assert _member_reachable(connection, member_id, ROOM_A.upper(), at)
    collaboration.record_leadership_heartbeat(token, {"state": "ready", "rooms": [ROOM_B.upper()]})
    assert check() == (True, False, True)
    for state in ("disabled", "no_driver", "restricted", "failing"):
        collaboration.record_leadership_heartbeat(token, {"state": state, "rooms": None})
        assert check() == (True, False, False), state
    assert check(44.999) == (True, False, False)
    # The report expires together with the heartbeat.
    assert check(45) == (False, True, True)

    # A heartbeat stamped earlier than the stored one cannot replace its report.
    collaboration.record_leadership_heartbeat(token, {"state": "ready", "rooms": [ROOM_B]})
    now[0] -= timedelta(seconds=5)
    collaboration.record_leadership_heartbeat(token, {"state": "disabled", "rooms": []})
    now[0] += timedelta(seconds=5)
    assert check() == (True, False, True)
    collaboration.record_leadership_heartbeat(token)
    assert check() == (True, True, True)


def test_reachability_column_migration_is_idempotent(tmp_path):
    db_path = tmp_path / "team.db"
    collaboration = Collaboration(db_path, KEYS)
    token = credential("peer")
    member_id = collaboration.enroll(
        KEYS["alice"],
        harness_instance_id="harness",
        session_key="session",
        name="Peer",
        description="Coordinates assigned work.",
        member_token=token,
    )["member_id"]
    collaboration.record_leadership_heartbeat(token)
    with closing(sqlite3.connect(db_path)) as connection, connection:
        connection.execute("ALTER TABLE leadership_heartbeats DROP COLUMN reachability")

    def columns():
        with closing(sqlite3.connect(db_path)) as connection:
            return [row[1] for row in connection.execute("PRAGMA table_info(leadership_heartbeats)")]

    assert columns() == ["member_id", "observed_at"]
    for _ in range(2):
        reopened = Collaboration(db_path, KEYS)
        assert columns() == ["member_id", "observed_at", "reachability"]
    assert _stored(db_path, member_id) is None
    reopened.record_leadership_heartbeat(token, {"state": "failing", "rooms": None})
    assert _stored(db_path, member_id) == {"state": "failing", "rooms": None}


def test_presence_never_reveals_rooms_outside_the_requesters_shared_rooms(tmp_path):
    with api(tmp_path / "team.db") as client:
        enroll(client, "sender")
        peer = enroll(client, "peer", owner="bob").json()["member_id"]
        enroll(client, "third", owner="bob")
        shared = room(client).split("/")[-1]
        join(client, "peer", f"/rooms/{shared}")
        # A room the peer and third share, which the sender is not in.
        created = post(client, "third", "/rooms", json={"name": "Private"})
        private = created.json()["room_id"]
        join(client, "peer", f"/rooms/{private}")
        foreign = "00000000-0000-4000-8000-0000000000ff"

        def seen(label):
            return _peer(get(client, label, "/presence").json(), peer)["reachability"]

        report = {"state": "restricted", "rooms": sorted([shared, private, foreign])}
        assert post(client, "peer", "/presence/heartbeat", json={"reachability": report}).status_code == 200
        assert seen("sender") == {"state": "restricted", "rooms": [shared]}
        assert seen("third") == {"state": "restricted", "rooms": [private]}
        assert seen("peer") == {"state": "restricted", "rooms": sorted([shared, private])}
        null_rooms = {"state": "ready", "rooms": None}
        assert post(client, "peer", "/presence/heartbeat", json={"reachability": null_rooms}).status_code == 200
        for label in ("sender", "third", "peer"):
            assert seen(label) == null_rooms
        assert post(client, "peer", "/presence/heartbeat", json={"reachability": report}).status_code == 200
        assert post(client, "peer", f"/rooms/{private}/leave").status_code == 200
        # Third no longer shares a room with the peer, so it sees no entry for it at all.
        assert peer not in {row["member_id"] for row in get(client, "third", "/presence").json()["members"]}
        assert seen("peer") == {"state": "restricted", "rooms": [shared]}
        assert all(
            all(room_id == shared for room_id in (row["reachability"] or {}).get("rooms") or [])
            for row in get(client, "sender", "/presence").json()["members"]
        )


def test_presence_room_scoping_ignores_letter_case():
    upper = ROOM_A.upper()
    report = {"state": "ready", "rooms": [upper, ROOM_B]}
    assert _scoped(report, frozenset({ROOM_A})) == {"state": "ready", "rooms": [upper]}
    assert _scoped(report, frozenset({ROOM_B.upper()})) == {"state": "ready", "rooms": [ROOM_B]}
    assert _scoped({"state": "ready", "rooms": None}, frozenset()) == {"state": "ready", "rooms": None}
    assert _scoped(None, frozenset({ROOM_A})) is None
