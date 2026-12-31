"""Compare the local console's transcript with the Server's member history."""

import stat
import sys
from contextlib import closing
from datetime import datetime, timedelta

import httpx
import pytest
from _stack import (
    Api,
    Developer,
    Server,
    _endpoint_stamp,
    _wait_for_windows_client,
    command,
    new_secret,
    wait_for,
)
from teamup_server.collaboration import Collaboration

from tests._env import PROCESS_START_TIMEOUT
from tests._same_account import answered_no

PAGE_SIZE = 30
SIGNED_OUT = {"state": "sign_in_required", "reason": "session_revoked"}


@pytest.fixture
def transcript(ws):
    server = Server(ws, {"test-owner": new_secret()})
    # The Server owner creates and revokes Carol's account through its public
    # port. The two other members keep an independent enrollment identity.
    owner = Collaboration(server.db, server.keys)
    password = new_secret()
    owner.create_account("carol", password)
    server.start()
    developer = Developer(ws, "carol", server, credentials=False, notify=False)
    binding = developer.bindings[0]
    with closing(Api(server.url, trust_env=False)) as api:
        key = server.keys["test-owner"]
        alice = api.enroll(key, "Alice", session="alice")
        bob = api.enroll(key, "Bob", session="bob")
        login = api.call(
            "POST", "/v1/auth/login", json={"username": "carol", "password": password}
        )
        carol = api.enroll(
            login["access_token"],
            "Carol",
            harness=binding["harness_instance_id"],
            session=binding["session_key"],
            token=binding["member_token"],
        )

        argv, env = command("client")
        proc = ws.spawn(
            "console",
            [*argv, "serve", "--config", str(developer.config_path), "--console"],
            env,
        )

        def console_url():
            return next(
                (
                    line
                    for line in proc.text().splitlines()
                    if line.startswith("http://")
                ),
                None,
            )

        url = wait_for(console_url, proc, what="console loopback URL")
        origin, credential = url.split("#")
        previous_endpoint = _endpoint_stamp(developer.socket_path)
        with httpx.Client(
            base_url=origin,
            headers={"Authorization": f"Bearer {credential}"},
            # Above the console's CONSOLE_REQUEST_SECONDS (18s) and the desktop
            # console's 21s read timeout, so a slow runner does not report a
            # false sign-in failure while the console is still answering.
            timeout=21,
            trust_env=False,
        ) as console:
            assert not developer.socket_path.exists()
            original = developer.config_path.read_bytes()
            assert console.get("/api/login").json() == {"state": "sign_in_required"}
            assert console.get("/api/workspace").status_code == 409
            assert console.get("/api/wake-settings").status_code == 409
            endpoint = "/api/login"
            headers = {"Origin": origin.rstrip("/")}
            credentials = {"username": "carol", "password": password}
            assert console.post(endpoint, json=credentials).status_code == 403
            assert (
                console.post(
                    endpoint, headers={**headers, "Authorization": ""}, json=credentials
                ).status_code
                == 401
            )
            failures = (
                {"username": "unknown", "password": password},
                {"username": "carol", "password": new_secret()},
                {"username": "carol", "password": "short"},
            )
            for attempt in failures:
                error = console.post(endpoint, headers=headers, json=attempt)
                assert error.status_code == 401
                assert error.json() == {"state": "wrong_credentials"}
            assert developer.config_path.read_bytes() == original
            assert not developer.socket_path.exists()

            # Local edits between attempts should survive and remain usable.
            developer.config_path.write_bytes(original + b"\n")
            response = console.post(endpoint, headers=headers, json=credentials)
            assert response.status_code == 200
            assert response.json() == {"state": "ready"}
            if sys.platform == "win32":
                _wait_for_windows_client(
                    developer.socket_path,
                    previous_endpoint,
                    proc,
                    developer.binding_key,
                    PROCESS_START_TIMEOUT,
                )
            else:
                assert developer.socket_path.is_socket()
                assert stat.S_IMODE(developer.config_path.stat().st_mode) == 0o600
            updated = developer.config_path.read_bytes()
            assert b"account_token" in updated
            assert password.encode() not in updated
            assert console.post(endpoint, headers=headers, json=failures[0]).json() == {
                "state": "ready"
            }
            assert developer.config_path.read_bytes() == updated
            wake = "/api/wake-settings"
            assert console.get(wake).json() == {"state": "ready", "enabled": True}
            assert console.post(wake, json={"enabled": False}).status_code == 403
            assert (
                console.post(
                    wake, headers=headers, json={"enabled": "false"}
                ).status_code
                == 400
            )
            assert console.post(
                wake, headers=headers, json={"enabled": False}
            ).json() == {"state": "ready", "enabled": False}
            assert console.get(wake).json() == {"state": "ready", "enabled": False}
            assert console.post(
                wake, headers=headers, json={"enabled": True}
            ).json() == {"state": "ready", "enabled": True}
            response = console.get("/api/workspace")
            response.raise_for_status()
            (session,) = response.json()["sessions"]
            assert session["member_id"] == carol.member_id
            yield owner, api, (alice, bob, carol), console, session["id"]


def console_page(console, session, room, **cursor):
    response = console.get(
        "/api/room", params={"session": session, "room": room, **cursor}
    )
    response.raise_for_status()
    return response.json()


def server_page(api, member, room, **cursor):
    return api.call(
        "GET",
        f"/v1/rooms/{room}/messages",
        member.token,
        params={"limit": PAGE_SIZE, **cursor},
    )


def assert_same_page(console_result, server_result, expected):
    assert console_result["state"] == "ready"
    assert server_result["messages"] == answered_no(*expected)
    assert [(row["id"], row["text"]) for row in console_result["messages"]] == [
        (str(row["message_id"]), row["text"]) for row in expected
    ]


def test_workspace_discovers_a_teammates_room_before_joining(transcript):
    owner, api, (alice, _, carol), console, session = transcript
    assert console.get("/api/workspace").json()["rooms"] == []
    room = api.create_room(alice, "Teammate review", history_policy="retained")
    api.read_and_ack_board(alice, room)
    first = api.send(alice, room, "Only room members can read this")

    response = console.get("/api/workspace")
    response.raise_for_status()
    workspace = response.json()
    assert workspace["rooms"] == [
        {
            "id": room,
            "name": "Teammate review",
            "history_policy": "retained",
            "visibility": "public",
            "latest_message_id": None,
            "memberships": [],
        }
    ]
    assert workspace["directory_available"] is True
    assert console_page(console, session, room) == {"state": "not_found"}
    assert api.call("GET", "/v1/rooms", carol.token) == {"rooms": []}

    api.join(carol, room)
    (joined,) = console.get("/api/workspace").json()["rooms"]
    assert joined["id"] == room
    assert [item["session"] for item in joined["memberships"]] == [session]
    assert console_page(console, session, room)["state"] == "board_ack_required"
    api.read_and_ack_board(carol, room)
    assert console_page(console, session, room)["messages"][0]["id"] == str(
        first["message_id"]
    )

    owner.disable_account("carol")
    assert (
        api.call("GET", "/v1/room-directory", carol.token, error="unauthorized") == 401
    )
    assert console.get("/api/workspace").json()["rooms"] == []


def test_bystander_reads_the_canonical_room_transcript_across_pages(transcript):
    owner, api, (alice, bob, carol), console, session = transcript
    room = api.create_room(alice, "Review", history_policy="retained")
    api.join(bob, room)
    api.read_and_ack_board(alice, room)
    api.read_and_ack_board(bob, room)
    prejoin = api.send(
        alice, room, "Review request before Carol joined", mention=bob.member_id
    )
    api.join(carol, room)

    history_path = f"/v1/rooms/{room}/messages"
    assert api.call("GET", history_path, carol.token, error="board_ack_required") == 409
    blocked = console_page(console, session, room)
    assert blocked["state"] == "board_ack_required"
    assert blocked["messages"] == []
    api.read_and_ack_board(carol, room)

    other_room = api.create_room(alice, "Outside Carol's rooms")
    api.read_and_ack_board(alice, other_room)
    between = api.send(alice, other_room, "Other room message")
    reply = api.send(bob, room, "Reply to Alice", mention=alice.member_id)
    expected = [prejoin, reply]
    expected.extend(
        api.send(alice, room, f"Broadcast {i}") for i in range(PAGE_SIZE - 1)
    )
    expected.append(api.send(carol, room, "Carol's own message"))
    assert prejoin["message_id"] < between["message_id"] < reply["message_id"]
    assert (
        api.call(
            "GET", f"/v1/rooms/{other_room}/messages", carol.token, error="not_found"
        )
        == 404
    )
    assert console_page(console, session, other_room)["state"] == "not_found"

    latest = console_page(console, session, room)
    assert_same_page(
        latest,
        server_page(api, carol, room, before=expected[-1]["message_id"] + 1),
        expected[-PAGE_SIZE:],
    )
    assert latest["older"] == str(expected[-PAGE_SIZE]["message_id"])
    older = console_page(console, session, room, before=latest["older"])
    assert_same_page(
        older,
        server_page(api, carol, room, before=latest["older"]),
        expected[:-PAGE_SIZE],
    )
    assert older["older"] is None

    missed = api.send(alice, room, "Follow-up for Bob", mention=bob.member_id)
    broadcast = api.send(bob, room, "Follow-up to everyone")
    cursor = latest["messages"][-1]["id"]
    catchup = console_page(console, session, room, after=cursor)
    assert_same_page(
        catchup, server_page(api, carol, room, after=cursor), [missed, broadcast]
    )
    assert catchup["more_recent"] is False

    owner.disable_account("carol")
    assert (
        api.call(
            "GET",
            history_path,
            carol.token,
            params={"after": cursor},
            error="unauthorized",
        )
        == 401
    )
    # One read, no waiting: a refusal is never reported as an outage (#743). The
    # Console may already have ended its own sign-in, which it answers with 409.
    response = console.get(
        "/api/room", params={"session": session, "room": room, "after": cursor}
    )
    revoked = response.json()
    if response.status_code == 409:
        assert revoked == SIGNED_OUT
    else:
        assert response.status_code == 200
        assert revoked["state"] in {"unauthorized", "not_registered", "not_found"}
        assert not revoked.get("messages")
    workspace = console.get("/api/workspace").json()
    assert workspace == SIGNED_OUT or not any(
        row["id"] == session and row["state"] == "ready"
        for row in workspace["sessions"]
    )


def test_default_history_begins_at_the_readers_join_boundary(transcript):
    _, api, (alice, bob, carol), console, session = transcript
    room = api.create_room(alice, "Since joining")
    api.join(bob, room)
    api.read_and_ack_board(alice, room)
    api.read_and_ack_board(bob, room)
    prejoin = api.send(alice, room, "A pre-join mention for Bob", mention=bob.member_id)
    api.join(carol, room)
    api.read_and_ack_board(carol, room)
    postjoin = api.send(
        alice, room, "A post-join mention for Bob", mention=bob.member_id
    )

    assert api.history(alice, room) == answered_no(prejoin, postjoin)
    latest = console_page(console, session, room)
    assert_same_page(
        latest,
        server_page(api, carol, room, before=postjoin["message_id"] + 1),
        [postjoin],
    )
    before = postjoin["message_id"]
    assert_same_page(
        console_page(console, session, room, before=before),
        server_page(api, carol, room, before=before),
        [],
    )


def test_expired_transcript_reports_the_server_resume_boundary(transcript):
    owner, api, (alice, bob, carol), console, session = transcript
    room = api.create_room(alice, "Retained", history_policy="retained")
    for member in (alice, bob, carol):
        api.join(member, room)
        api.read_and_ack_board(member, room)
    expired = api.send(alice, room, "This message will expire", mention=bob.member_id)
    before_expiry = console_page(console, session, room)
    assert "expired_through_message_id" not in before_expiry
    assert "history_truncated" not in before_expiry

    age = timedelta(hours=1)
    owner.expire_due(age, now=datetime.fromisoformat(expired["created_at"]) + age)
    watermark = expired["message_id"]
    server_result = server_page(api, carol, room, after=0)
    assert server_result == {
        "messages": [],
        "expired_through_message_id": watermark,
        "history_truncated": True,
    }
    latest = console_page(console, session, room)
    assert_same_page(latest, server_result, [])
    assert latest.get("expired_through_message_id") == str(watermark)
    assert latest.get("history_truncated") is True

    kept = api.send(bob, room, "A later message")
    assert kept["message_id"] > watermark
    still_covered = console_page(console, session, room, after=watermark)
    server_result = server_page(api, carol, room, after=watermark)
    assert_same_page(still_covered, server_result, [kept])
    assert server_result["history_truncated"] is False
    assert still_covered.get("expired_through_message_id") == str(watermark)
    assert still_covered.get("history_truncated") is False


def test_console_board_view_and_publish_use_the_local_member(transcript):
    _, api, (alice, _, carol), console, session = transcript
    room = api.create_room(carol, "Review Board", rules="Share the diff.")
    api.join(alice, room)
    api.read_and_ack_board(alice, room)
    board_path = f"/v1/rooms/{room}/board"
    params = {"session": session, "room": room}
    result = console.get("/api/room-board", params=params)
    assert result.status_code == 200
    original = result.json()["board"]
    assert original["rules"] == "Share the diff."
    assert original["can_edit"] is True
    api.call(
        "POST",
        f"{board_path}/ack",
        carol.token,
        error="board_read_required",
        json={"version": original["version"]},
    )

    update = {
        "version": original["version"],
        "rules": "Post the diff.",
        "protocol": "Summarize tests.",
    }
    origin = str(console.base_url).rstrip("/")
    assert (
        console.post("/api/room-board", params=params, json=update).status_code == 403
    )
    rejected = console.post(
        "/api/room-board",
        params={**params, "session": "unapproved"},
        json=update,
        headers={"Origin": origin},
    )
    assert rejected.status_code == 404
    response = console.post(
        "/api/room-board", params=params, json=update, headers={"Origin": origin}
    )
    assert response.status_code == 200, response.text
    assert response.json() == {
        "state": "ready",
        "board": {**update, "version": 2, "room_id": room, "can_edit": True},
    }
    stale = console.post(
        "/api/room-board", params=params, json=update, headers={"Origin": origin}
    )
    assert stale.status_code == 409
    assert stale.json() == {
        "state": "conflict",
        "disposition": {
            "state": "refused", "reason": "server_conflict", "holds_slot": False, "can_retry": False,
            "can_withdraw": False, "can_stop_trying": False,
        },
    }
    api.call(
        "GET", f"/v1/rooms/{room}/messages", alice.token, error="board_ack_required"
    )
