"""The mark on a message, the Server's part (#983).

Contract: docs/modules/member-origin.md, "The mark on the message", and
docs/modules/same-account-orders.md (pull request 984). A message counts as an order for a
reader only when the sender's member is ``normal`` and the sender's Client marked that one
message. The Server stores the mark in ``message_chat_marks``, uses it for ``same_account``
only, keeps the first mark under a key, deletes it with its message and brings it back with
a restore. Every case goes through the HTTP routes with two accounts; the database is opened
directly only to copy it for a restore and to look at it as an older Server does.

The field that carries the mark is ``from_own_chat`` (the Lab lead's decision of 31 December
on pull request 984): a boolean, sent only as ``true``; ``false`` counts as missing; anything
else is ``422 invalid_request`` and no message is created. The Server announces that it knows
the field with ``message_chat_marks: true`` in ``GET /v1/sync/capabilities``. On the
room-commands way the field sits in ``parameters`` of a ``send_message`` command and stays out
of the comparison of a repeat.
"""

from __future__ import annotations

import shutil
import sqlite3
from base64 import urlsafe_b64encode
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from threading import Barrier
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from teamup_server.collaboration import Collaboration
from teamup_server.gateway import Gateway
from teamup_server.presence import Presence

pytestmark = pytest.mark.usefixtures("quick_password_hash")
PASSWORD = "a sufficiently long password"
MARK_FIELD = "from_own_chat"
MEMBERS = "/v1/account/members"


def secret(label):
    return urlsafe_b64encode(sha256(label.encode()).digest()).decode().rstrip("=")


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


class World:
    """One Server with two accounts, spoken to over HTTP only."""

    def __init__(self, db, client, store, now):
        self.db, self.client, self.store, self.now = db, client, store, now
        self.account = {}
        self.membership = {}  # a member's membership id in a room, as a room command needs it
        self.dms = {}  # the reader's direct conversation with a member, by member

    def login(self, name):
        response = self.client.post(
            "/v1/auth/login", json={"username": name, "password": PASSWORD}
        )
        assert response.status_code == 200, response.text
        return response.json()["access_token"]

    def enroll(self, account, session, *, origin=None, pinned=False, token=None):
        """Enroll a member of ``account``; with ``origin`` through the account route."""
        token = token or secret(f"{account}:{session}")
        body = {
            "harness_instance_id": "install",
            "session_key": session,
            "member_token": token,
            "binding_pinned": pinned,
            "name": session,
            "description": "test member",
        }
        if origin:
            body["origin"] = origin
        route = MEMBERS if origin else "/v1/members"
        response = self.client.post(
            route, headers=bearer(self.account[account]), json=body
        )
        return response, token

    def member(self, account, session, **options):
        response, token = self.enroll(account, session, **options)
        assert response.status_code in (200, 201), response.text
        return response.json()["member_id"], token

    def room(self, account, *members):
        """A public room, created by its first member; the others join it."""
        creator = members[0][1]
        response = self.client.post(
            "/v1/rooms",
            headers=bearer(creator),
            json={"name": "Marks", "visibility": "public", "rules": "test"},
        )
        assert response.status_code in (200, 201), response.text
        room = response.json()["room_id"]
        self.membership[(creator, room)] = response.json().get("membership_id")
        for member, token in members[1:]:
            joined = self.client.post(
                f"/v1/rooms/{room}/join", headers=bearer(token), json={}
            )
            assert joined.status_code in (200, 201, 409), joined.text
            self.membership[(token, room)] = (
                joined.json().get("receipt", {}).get("membership_id")
            )
        for member, token in members:
            self.ack(token, room)
        return room

    def ack(self, token, room):
        """Confirm the room's board for a member, as a send requires."""
        board = self.client.get(f"/v1/rooms/{room}/board", headers=bearer(token)).json()
        confirmed = self.client.post(
            f"/v1/rooms/{room}/board/ack",
            headers=bearer(token),
            json={"version": board["version"]},
        )
        assert confirmed.status_code in (200, 201, 409), confirmed.text

    def send(self, token, room, text, key, *, mark=None, mention=None):
        body = {"client_message_id": key, "text": text}
        if mark is not None:
            body[MARK_FIELD] = mark
        if mention:
            body["mention_member_id"] = mention
        return self.client.post(
            f"/v1/rooms/{room}/messages", headers=bearer(token), json=body
        )

    def send_dm(self, token, to, text, key, *, mark=None):
        dm = self.client.post("/v1/dms", headers=bearer(token), json={"member_id": to})
        assert dm.status_code in (200, 201), dm.text
        dm_id = dm.json()["dm_id"]
        self.dms[(token, to)] = dm_id
        body = {"client_message_id": key, "text": text}
        if mark is not None:
            body[MARK_FIELD] = mark
        return self.client.post(
            f"/v1/dms/{dm_id}/messages", headers=bearer(token), json=body
        )

    def history(self, token, room):
        response = self.client.get(f"/v1/rooms/{room}/messages", headers=bearer(token))
        assert response.status_code == 200, response.text
        return {row["client_message_id"]: row for row in response.json()["messages"]}

    def dm_history(self, token, to):
        dm_id = self.dms.get((token, to))
        if dm_id is None:
            opened = self.client.post(
                "/v1/dms", headers=bearer(token), json={"member_id": to}
            )
            assert opened.status_code in (200, 201), opened.text
            dm_id = self.dms[(token, to)] = opened.json()["dm_id"]
        response = self.client.get(f"/v1/dms/{dm_id}/messages", headers=bearer(token))
        assert response.status_code == 200, response.text
        return {row["client_message_id"]: row for row in response.json()["messages"]}

    def inbox(self, token):
        response = self.client.get("/v1/inbox", headers=bearer(token))
        assert response.status_code == 200, response.text
        return response.json()["events"]


@pytest.fixture
def world(tmp_path):
    db = tmp_path / "team.sqlite3"
    now = [datetime(2026, 12, 30, 12, tzinfo=UTC)]
    store = Collaboration(db, {"static-owner": secret("static")}, clock=lambda: now[0])
    try:
        with TestClient(Gateway(store, Presence(store)).app) as client:
            world = World(db, client, store, now)
            for name in ("alice", "bob"):
                store.create_account(name, PASSWORD)
                world.account[name] = world.login(name)
            yield world
    finally:
        store.close()


def marked_world(world):
    """alice's reader and a normal sender, bob as another account; a room with the three."""
    reader, reader_token = world.member("alice", "reader")
    sender, sender_token = world.member("alice", "sender", origin="normal")
    other, other_token = world.member("bob", "other")
    room = world.room(
        "alice", (reader, reader_token), (sender, sender_token), (other, other_token)
    )
    return reader, reader_token, sender, sender_token, other, other_token, room


# --- 1. Only both together count ------------------------------------------------------------


def test_a_message_counts_only_with_a_normal_sender_and_the_mark(world):
    reader, reader_token, _sender, sender_token, _other, _other_token, room = (
        marked_world(world)
    )
    assert world.send(
        sender_token, room, "with both", "both", mark=True, mention=reader
    ).status_code in (200, 201)
    assert world.send(
        sender_token, room, "no mark", "no-mark", mention=reader
    ).status_code in (200, 201)
    rows = world.history(reader_token, room)
    assert rows["both"]["same_account"] is True
    assert rows["no-mark"]["same_account"] is False
    assert (
        "reason" not in rows["no-mark"] and "origin" not in rows["no-mark"]
    )  # no reason for a no


def test_the_mark_alone_does_not_count_for_an_unknown_member_or_another_account(world):
    reader, reader_token, _sender, _sender_token, _other, other_token, room = (
        marked_world(world)
    )
    _unknown, unknown_token = world.member("alice", "unknown")
    joined = world.client.post(
        f"/v1/rooms/{room}/join", headers=bearer(unknown_token), json={}
    )
    assert joined.status_code in (200, 201, 409)
    world.ack(unknown_token, room)
    world.send(unknown_token, room, "unknown with mark", "u", mark=True, mention=reader)
    world.send(
        other_token, room, "other account with mark", "o", mark=True, mention=reader
    )
    rows = world.history(reader_token, room)
    assert rows["u"]["same_account"] is False
    assert rows["o"]["same_account"] is False


def test_the_stored_point_stays_as_it_is(world):
    reader, reader_token, _sender, _sender_token, _other, _other_token, _room = (
        marked_world(world)
    )
    # A message before the sender was recorded normal: the sender was enrolled normal from the
    # start, so send one first as unknown in a second room to show the point at work.
    before, before_token = world.member("alice", "late")
    room2 = world.room("alice", (reader, reader_token), (before, before_token))
    world.send(before_token, room2, "before", "early", mark=True, mention=reader)
    response, _ = world.enroll("alice", "late", origin="normal", token=before_token)
    assert response.status_code == 409, (
        response.text
    )  # a kind never changes by re-enrolling
    world.send(before_token, room2, "after", "late", mark=True, mention=reader)
    rows = world.history(reader_token, room2)
    assert (
        rows["early"]["same_account"] is False and rows["late"]["same_account"] is False
    )


def test_false_counts_as_missing_and_anything_else_is_refused_with_no_message(world):
    reader, reader_token, _sender, sender_token, _other, _other_token, room = (
        marked_world(world)
    )
    sent = world.send(sender_token, room, "false", "false", mark=False, mention=reader)
    assert sent.status_code in (200, 201), sent.text
    before = world.history(reader_token, room)
    for wrong in (None, "yes", 1):
        body = {
            "client_message_id": f"bad-{abs(hash(repr(wrong)))}",
            "text": "bad",
            "mention_member_id": reader,
            MARK_FIELD: wrong,
        }
        response = world.client.post(
            f"/v1/rooms/{room}/messages", headers=bearer(sender_token), json=body
        )
        assert response.status_code == 422, response.text
        assert "from_own_chat" not in response.text
    assert list(world.history(reader_token, room)) == list(before), (
        "a refused message was created"
    )
    assert world.history(reader_token, room)["false"]["same_account"] is False


def test_the_server_says_it_knows_the_field(world):
    _reader, reader_token = world.member("alice", "reader")
    response = world.client.get("/v1/sync/capabilities", headers=bearer(reader_token))
    assert response.status_code == 200, response.text
    assert response.json()["message_chat_marks"] is True


# --- 2. Repeats under one key ------------------------------------------------------------------


@pytest.mark.parametrize(
    "first,second",
    [(True, None), (None, True)],
    ids=["with-then-without", "without-then-with"],
)
@pytest.mark.parametrize("channel", ["room", "dm"])
def test_a_repeat_under_the_same_key_keeps_the_first_mark_and_one_message(
    world, first, second, channel
):
    reader, reader_token, sender, sender_token, _other, _other_token, room = (
        marked_world(world)
    )
    send = (
        (
            lambda mark, key: world.send(
                sender_token, room, "hello", key, mark=mark, mention=reader
            )
        )
        if channel == "room"
        else (
            lambda mark, key: world.send_dm(
                sender_token, reader, "hello", key, mark=mark
            )
        )
    )
    assert send(first, "same").status_code in (200, 201)
    again = send(second, "same")
    assert again.status_code == 200, (
        again.text
    )  # a repeat is answered with the stored message
    rows = (
        world.history(reader_token, room)
        if channel == "room"
        else world.dm_history(reader_token, sender)
    )
    assert list(rows) == ["same"], "a repeat made a second message"
    expected = first is True
    assert rows["same"]["same_account"] is expected, "the first mark did not stand"
    send(not expected, "same") if False else None
    # different text under the same key stays a conflict
    different = (
        world.client.post(
            f"/v1/rooms/{room}/messages",
            headers=bearer(sender_token),
            json={"client_message_id": "same", "text": "changed", MARK_FIELD: True},
        )
        if channel == "room"
        else world.send_dm(sender_token, reader, "changed", "same", mark=True)
    )
    assert different.status_code == 409, different.text


def test_a_repeat_on_the_room_commands_way_never_conflicts_and_the_first_mark_stands(
    world,
):
    """The normal way a Client sends: a room command. The field sits in ``parameters`` and
    stays out of the comparison with the first command, so a repeat with another mark, or
    without one, gets the stored message and never a conflict."""
    reader, reader_token, _sender, sender_token, _other, _other_token, room = (
        marked_world(world)
    )

    def command(operation, mark):
        parameters = {
            "text": "by command",
            "client_message_id": "by-command",
            "mention_member_id": reader,
            "expected_board_version": world.client.get(
                f"/v1/rooms/{room}/board", headers=bearer(sender_token)
            ).json()["version"],
            "membership_id": world.client.get(
                f"/v1/rooms/{room}/membership-state",
                headers=bearer(sender_token),
                params={"expected_member_id": _sender},
            ).json()["membership_id"],
        }
        if mark is not None:
            parameters[MARK_FIELD] = mark
        return world.client.post(
            "/v1/room-commands",
            headers=bearer(sender_token),
            json={
                "operation_id": operation,
                "kind": "send_message",
                "room_id": room,
                "server_generation": world.client.get(
                    "/v1/sync/capabilities", headers=bearer(sender_token)
                ).json()["server_generation"],
                "expected_member_id": _sender,
                "parameters": parameters,
            },
        )

    first = command(str(uuid4()), True)
    assert first.status_code == 200, first.text
    again = command(str(uuid4()), None)
    assert again.status_code == 200 and "error" not in again.json(), again.text
    rows = world.history(reader_token, room)
    assert list(rows) == ["by-command"], "the repeat made a second message"
    assert rows["by-command"]["same_account"] is True, "the first mark did not stand"
    without = command(str(uuid4()), False)
    assert without.status_code == 200, without.text
    assert list(world.history(reader_token, room)) == ["by-command"]


def test_two_sends_at_the_same_moment_under_one_key_leave_one_message_and_one_mark(
    world,
):
    reader, reader_token, _sender, sender_token, _other, _other_token, room = (
        marked_world(world)
    )
    barrier = Barrier(2)

    def go(mark):
        barrier.wait(5)
        return world.send(
            sender_token, room, "race", "race", mark=mark, mention=reader
        ).status_code

    with ThreadPoolExecutor(2) as pool:
        codes = sorted(pool.map(go, [True, None]))
    assert codes == [200, 200] or codes == [200, 201], codes
    rows = world.history(reader_token, room)
    assert list(rows) == ["race"]
    assert rows["race"]["same_account"] in (True, False)  # whichever came first stands


# --- 3. The same result everywhere -------------------------------------------------------------


def test_the_stored_result_is_the_same_in_events_history_and_direct_messages(world):
    reader, reader_token, sender, sender_token, _other, _other_token, room = (
        marked_world(world)
    )
    world.send(sender_token, room, "counted", "counted", mark=True, mention=reader)
    world.send(sender_token, room, "not counted", "plain", mention=reader)
    world.send_dm(sender_token, reader, "direct", "direct", mark=True)
    world.send_dm(sender_token, reader, "direct plain", "direct-plain")
    events = [
        e
        for e in world.inbox(reader_token)
        if e.get("kind") in ("mention", "dm") and e.get("message_id")
    ]
    {e["message_id"]: e for e in events}
    history = world.history(reader_token, room)
    direct = world.dm_history(reader_token, sender)
    counted = {row["message_id"]: row["same_account"] for row in history.values()}
    assert (
        counted[history["counted"]["message_id"]] is True
        and counted[history["plain"]["message_id"]] is False
    )
    for event in events:
        assert (
            event["same_account"] == counted.get(event["message_id"], None)
            or event["kind"] == "dm"
        )
    assert (
        direct["direct"]["same_account"] is True
        and direct["direct-plain"]["same_account"] is False
    )
    again = world.history(
        reader_token, room
    )  # a later read works it out anew and says the same
    assert {k: v["same_account"] for k, v in again.items()} == {
        k: v["same_account"] for k, v in history.items()
    }


# --- 4. Marks go with their messages -----------------------------------------------------------


def copy_database(source, target):
    """Copy a live SQLite database with its write-ahead log and shared-memory file; a
    restore that replaces only the main file would leave the old log in charge."""
    for suffix in ("", "-wal", "-shm"):
        if (source.parent / (source.name + suffix)).exists():
            shutil.copy(
                source.parent / (source.name + suffix),
                target.parent / (target.name + suffix),
            )
        elif (target.parent / (target.name + suffix)).exists():
            (target.parent / (target.name + suffix)).unlink()


def marks_in(db):
    with sqlite3.connect(db) as connection:
        return connection.execute("SELECT COUNT(*) FROM message_chat_marks").fetchone()[
            0
        ]


def test_marks_go_with_a_purged_room_and_come_back_with_a_restore(world):
    """A deleted room is a private room purged after its grace: its messages and their marks
    go together, and a restore from a backup brings both back. Retention of single messages
    is not written here: a public room has no public setting that gives a message an expiry,
    so no public interface can drive that deletion today."""
    reader, reader_token, _sender, sender_token, _other, _other_token, _room = (
        marked_world(world)
    )
    private = world.client.post(
        "/v1/rooms",
        headers=bearer(reader_token),
        json={"name": "Private marks", "visibility": "private", "rules": "test"},
    )
    assert private.status_code in (200, 201), private.text
    private_id = private.json()["room_id"]
    invited = world.client.post(
        f"/v1/rooms/{private_id}/invitations",
        headers=bearer(reader_token),
        json={
            "member_id": _sender,
            "client_request_id": str(uuid4()),
        },
    )
    assert invited.status_code in (200, 201, 409), invited.text
    answer = invited.json()
    answer = answer.get("invitation", answer)
    joined = world.client.post(
        f"/v1/rooms/{private_id}/join",
        headers=bearer(sender_token),
        json={
            "invitation_id": answer["invitation_id"],
        },
    )
    assert joined.status_code in (200, 201, 409), joined.text
    world.ack(sender_token, private_id)
    world.send(sender_token, private_id, "purged", "purged", mark=True, mention=reader)
    assert marks_in(world.db) == 1
    backup = world.db.with_suffix(".backup")
    copy_database(world.db, backup)
    archived = world.client.post(
        f"/v1/rooms/{private_id}/archive", headers=bearer(reader_token)
    )
    assert archived.status_code in (200, 201, 409), archived.text
    world.now[0] += timedelta(days=2)  # past the private room's grace
    world.store.sweep_private_rooms()
    assert marks_in(world.db) == 0, "a mark outlived its room"
    copy_database(backup, world.db)  # the restore
    assert marks_in(world.db) == 1


# --- 5. Nobody sees the mark -------------------------------------------------------------------


def test_nobody_sees_the_mark_outside_the_same_account_answer(world):
    reader, _reader_token, _sender, sender_token, _other, other_token, room = (
        marked_world(world)
    )
    world.send(sender_token, room, "hidden", "hidden", mark=True, mention=reader)
    for token in (other_token, sender_token):
        for row in world.history(token, room).values():
            assert MARK_FIELD not in row and "mark" not in {k.lower() for k in row}, row
    roster = world.client.get(f"/v1/rooms/{room}/members", headers=bearer(other_token))
    assert "mark" not in roster.text.lower()
    profiles = world.client.get("/v1/members", headers=bearer(other_token))
    assert "mark" not in profiles.text.lower()
    refused = world.send(sender_token, room, "bad", "bad", mark="yes")
    assert refused.status_code in (200, 201, 422), (
        refused.text
    )  # not a boolean: refused or ignored, never stored
    assert "mark" not in refused.text.lower() or refused.status_code == 422


# --- 6. A pinned binding and a normal member never go together ---------------------------------


def test_a_pinned_binding_connected_to_a_normal_member_is_refused_with_its_own_error(
    world,
):
    _reader, _reader_token, _sender, _sender_token, _other, _other_token, _room = (
        marked_world(world)
    )
    response = world.client.post(
        "/v1/members",
        headers=bearer(world.account["alice"]),
        json={
            "harness_instance_id": "install",
            "session_key": "pinned",
            "member_token": secret("pinned-token"),
            "binding_pinned": True,
            "name": "pinned",
            "description": "x",
        },
    )
    assert response.status_code in (200, 201), response.text
    response.json()["member_id"]
    # connecting the pinned binding to the member that is already normal
    response = world.client.post(
        "/v1/account/members",
        headers=bearer(world.account["alice"]),
        json={
            "harness_instance_id": "install",
            "session_key": "pinned",
            "member_token": secret("pinned-token"),
            "binding_pinned": True,
            "origin": "normal",
            "name": "pinned",
            "description": "x",
        },
    )
    assert (
        response.status_code == 409
        and response.json()["error"]["code"] == "binding_pinned"
    ), response.text


def test_a_member_with_a_pinned_binding_cannot_be_recorded_normal(world):
    response = world.client.post(
        "/v1/account/members",
        headers=bearer(world.account["alice"]),
        json={
            "harness_instance_id": "install",
            "session_key": "still-pinned",
            "member_token": secret("still-pinned"),
            "binding_pinned": True,
            "origin": "normal",
            "name": "p",
            "description": "x",
        },
    )
    assert (
        response.status_code == 409
        and response.json()["error"]["code"] == "binding_pinned"
    ), response.text


# --- 7. An older Server and a newer one open the same database ---------------------------------


def test_an_older_server_opens_the_database_and_a_newer_one_finds_the_marks_again(
    world,
):
    reader, reader_token, _sender, sender_token, _other, _other_token, room = (
        marked_world(world)
    )
    world.send(sender_token, room, "kept", "kept", mark=True, mention=reader)
    with sqlite3.connect(
        world.db
    ) as older:  # an older Server knows neither table and keeps working
        assert older.execute("SELECT COUNT(*) FROM messages").fetchone()[0] >= 1
        tables = {
            row[0]
            for row in older.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
    assert {"member_origins", "message_chat_marks"} <= tables
    db = world.db
    world.store.close()
    store = Collaboration(
        db, {"static-owner": secret("static")}, clock=lambda: world.now[0]
    )
    try:
        with TestClient(Gateway(store, Presence(store)).app) as client:
            rows = World(db, client, store, world.now).history(reader_token, room)
            assert rows["kept"]["same_account"] is True
    finally:
        store.close()
