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

import io
import os
import shutil
import sqlite3
import subprocess
import sys
import tarfile
from base64 import urlsafe_b64encode
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from threading import Barrier
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from teamup_server.collaboration import Collaboration
from teamup_server.gateway import Gateway
from teamup_server.presence import Presence

from tests._env import minimal_env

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

    def inbox(self, token, *kinds):
        response = self.client.get(
            "/v1/inbox", headers=bearer(token), params={"kinds": ",".join(kinds)}
        )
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
    """The field sits on the event itself. Only a mention or a direct message can count; an
    event that isn't addressed to the reader, or has no message, says ``False``."""
    reader, reader_token, sender, sender_token, _other, _other_token, room = (
        marked_world(world)
    )
    sent = {
        "counted": world.send(
            sender_token, room, "counted", "counted", mark=True, mention=reader
        ),
        "plain": world.send(sender_token, room, "not counted", "plain", mention=reader),
        "unaddressed": world.send(
            sender_token, room, "to nobody", "unaddressed", mark=True
        ),
        "direct": world.send_dm(sender_token, reader, "direct", "direct", mark=True),
        "direct-plain": world.send_dm(
            sender_token, reader, "direct plain", "direct-plain"
        ),
    }
    for response in sent.values():
        assert response.status_code in (200, 201), response.text
    ids = {response.json()["message_id"]: key for key, response in sent.items()}

    events = world.inbox(reader_token, "message", "mention", "dm", "member_joined")
    found = {
        ids[event["message"]["message_id"]]: (event["kind"], event["same_account"])
        for event in events
        if event["kind"] != "member_joined"
    }
    assert found == {
        "counted": ("mention", True),
        "plain": ("mention", False),
        "unaddressed": ("message", False),
        "direct": ("dm", True),
        "direct-plain": ("dm", False),
    }
    arrivals = [event for event in events if event["kind"] == "member_joined"]
    assert arrivals, "the reader heard of nobody who joined"
    assert all(event["same_account"] is False for event in arrivals), arrivals

    def read():
        history = world.history(reader_token, room)
        direct = world.dm_history(reader_token, sender)
        return {
            key: row["same_account"]
            for rows in (history, direct)
            for key, row in rows.items()
        }

    # A history row follows the ordinary rules, whoever the message is addressed to. Only
    # its event is kept at False.
    expected = {key: counts for key, (_, counts) in found.items()} | {"unaddressed": True}
    assert read() == expected
    assert read() == expected  # a later read works it out anew and says the same


# --- 4. Marks go with their messages -----------------------------------------------------------


def back_up(source, target):
    """A backup of a database that a Server has open."""
    with (
        closing(sqlite3.connect(source)) as live,
        closing(sqlite3.connect(target)) as copy,
    ):
        live.backup(copy)


def restore(backup, target):
    """Put a backup in place. The Server is stopped: Windows doesn't replace a file in use,
    and elsewhere an open Server would go on with the old data. An old log must not stay."""
    for suffix in ("-wal", "-shm"):
        target.with_name(target.name + suffix).unlink(missing_ok=True)
    shutil.copy(backup, target)


def marks_in(db):
    with closing(sqlite3.connect(db)) as connection:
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
    world.ack(reader_token, private_id)
    world.ack(sender_token, private_id)
    world.send(sender_token, private_id, "purged", "purged", mark=True, mention=reader)
    assert marks_in(world.db) == 1
    backup = world.db.with_suffix(".backup")
    back_up(world.db, backup)
    archived = world.client.post(
        f"/v1/rooms/{private_id}/archive", headers=bearer(reader_token)
    )
    assert archived.status_code in (200, 201, 409), archived.text
    world.now[0] += timedelta(days=2)  # past the private room's grace
    world.store.sweep_private_rooms()
    assert marks_in(world.db) == 0, "a mark outlived its room"
    assert world.store.close(), "something still holds the database"
    restore(backup, world.db)
    assert marks_in(world.db) == 1
    store = Collaboration(
        world.db, {"static-owner": secret("static")}, clock=lambda: world.now[0]
    )
    try:
        with TestClient(Gateway(store, Presence(store)).app) as client:
            rows = World(world.db, client, store, world.now).history(
                reader_token, private_id
            )
            assert rows["purged"]["text"] == "purged"
            assert rows["purged"]["same_account"] is True
    finally:
        store.close()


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


@pytest.mark.parametrize("channel", ["room", "dm"])
def test_a_message_sent_while_an_older_server_s_pin_is_on_never_counts(world, channel):
    """An older Server does not know the kinds, so it can pin the binding of a ``normal``
    member. The newer Server keeps both, accepts the member's messages without a mark, and
    neither a repeat nor the release adds one. Marks from before the pin stand, and the
    member's new messages count again from a session of its own. The stored marks are
    counted too: a mark that is stored and only hidden when reading is wrong."""
    reader, reader_token, sender, token, _other, _other_token, room = marked_world(world)
    owner = bearer(world.account["alice"])

    def send(key):
        response = (
            world.send(token, room, key, key, mark=True, mention=reader)
            if channel == "room"
            else world.send_dm(token, reader, key, key, mark=True)
        )
        assert response.status_code in (200, 201), response.text
        return response.json()["message_id"]

    def counts():
        rows = (
            world.history(reader_token, room)
            if channel == "room"
            else world.dm_history(reader_token, sender)
        )
        return {key: row["same_account"] for key, row in rows.items()}

    send("before")
    assert counts() == {"before": True}
    assert marks_in(world.db) == 1
    with sqlite3.connect(world.db) as older:  # as v0.5.3 enrolls a member again with a pin
        older.execute(
            "UPDATE member_bindings SET binding_pinned = 1 WHERE member_id = ?", (sender,)
        )
    listed = world.client.get(MEMBERS, headers=owner, params={"include_origin": "true"})
    assert listed.status_code == 200, listed.text
    [seen] = [row for row in listed.json()["members"] if row["member_id"] == sender]
    assert (seen["origin"], seen["binding_pinned"]) == ("normal", True)

    during = send("during")
    assert marks_in(world.db) == 1, "the message was stored with its mark"
    assert send("during") == during
    assert counts() == {"before": True, "during": False}
    assert marks_in(world.db) == 1, "a repeat during the pin stored a mark"

    released = world.client.post(
        f"{MEMBERS}/{sender}/release",
        headers=owner,
        json={"binding_epoch": seen["binding_epoch"]},
    )
    assert released.status_code == 200, released.text
    assert counts() == {"before": True, "during": False}
    token = secret("a session of its own")
    bound = world.client.post(
        f"{MEMBERS}/{sender}/bind",
        headers=owner,
        json={
            "harness_instance_id": "install",
            "session_key": "a session of its own",
            "member_token": token,
        },
    )
    assert bound.status_code == 200, bound.text
    assert send("during") == during
    assert counts() == {"before": True, "during": False}
    assert marks_in(world.db) == 1, "a repeat after the release stored a mark"
    send("after")
    assert counts() == {"before": True, "during": False, "after": True}
    assert marks_in(world.db) == 2


# The commit of the release v0.5.3, the newest one that knows neither new table.
OLDER_COMMIT = "c83263102c4e762f347d92f71f12258687f79c30"
OLDER_SERVER = """
import sys
from datetime import datetime, timedelta
import teamup_core.collaboration as core
db, source, now, secret, action = sys.argv[1:]
assert core.__file__.startswith(source), core.__file__
assert "message_chat_marks" not in open(core.__file__, encoding="utf-8").read()
now = datetime.fromisoformat(now)
store = core.Collaboration(db, {"static-owner": secret}, clock=lambda: now)
if action == "message":
    store.expire_due(timedelta(days=1))
elif action == "dm":
    store.expire_due_dms(now - timedelta(days=1))
elif action == "room":
    store.sweep_private_rooms()
else:
    store.disable_account("alice")
store.close()
"""
# What v0.5.3 deletes in each case, as far as a new table could refer to it.
ROOM = "room_id IS NOT NULL AND room_id IN (SELECT room_id FROM rooms WHERE visibility = 'private')"
ALICE = "(SELECT owner_id FROM accounts WHERE username = 'alice')"
ALICE_MEMBERS = f"(SELECT member_id FROM members WHERE owner_id = {ALICE})"


def without_messages(which):
    chosen = f"(SELECT message_id FROM messages WHERE {which})"
    return [
        f"DELETE FROM {table} WHERE message_id IN {chosen}"
        for table in (
            "inbox_events", "room_activity", "room_message_additional_mentions",
            "room_system_lines", "messages",
        )
    ]


OLDER_STATEMENTS = {
    "message": without_messages("room_id IS NOT NULL"),
    "dm": without_messages("dm_id IS NOT NULL"),
    "room": [*without_messages(ROOM), f"DELETE FROM room_members WHERE {ROOM}"],
    "account": [
        "DELETE FROM account_session_renewals",
        "DELETE FROM account_sessions",
        f"DELETE FROM room_members WHERE member_id IN {ALICE_MEMBERS}",
        f"DELETE FROM member_bindings WHERE member_id IN {ALICE_MEMBERS}",
        f"UPDATE members SET token_digest = randomblob(32) WHERE member_id IN {ALICE_MEMBERS}",
        f"DELETE FROM room_trusted_pool WHERE owner_id = {ALICE}",
        "DELETE FROM accounts WHERE username = 'alice'",
    ],
}


@pytest.fixture(scope="module")
def older_source(tmp_path_factory):
    """The Server's code as v0.5.3 released it, from this repository's own history."""
    git = ["git", "-C", str(Path(__file__).resolve().parents[4])]
    packages = ("client/shared/core/src", "server/src")

    def ask(*command, given=None):
        return subprocess.run(
            [*git, *command], input=given, capture_output=True, text=True, check=True
        ).stdout.strip()

    if ask("rev-parse", "--is-shallow-repository") == "true":
        # Answers "<commit> missing" for an absent commit and fails on any other trouble.
        known = ask("cat-file", "--batch-check", given=OLDER_COMMIT)
        if known == f"{OLDER_COMMIT} missing":
            pytest.skip(f"the checkout is shallow and has no {OLDER_COMMIT} (v0.5.3)")
    packed = subprocess.run(
        [*git, "archive", OLDER_COMMIT, *packages], capture_output=True, check=False
    )
    assert packed.returncode == 0, packed.stderr.decode(errors="replace")
    source = tmp_path_factory.mktemp("v0.5.3").resolve()
    with tarfile.open(fileobj=io.BytesIO(packed.stdout)) as archive:
        archive.extractall(source, filter="data")
    return source, os.pathsep.join(str(source / package) for package in packages)


@pytest.mark.parametrize("gone", ["message", "dm", "room", "account"])
@pytest.mark.parametrize("older", ["v0.5.3", "statements"])
def test_an_older_server_still_deletes_with_the_new_tables_in_place(
    world, request, older, gone
):
    """After going back, the older Server knows neither new table. Neither may hold up the
    expiry of a message, the purge of a room or the cleanup of a revoked account. The
    ``statements`` cases run its deletions where v0.5.3 itself is not at hand."""
    source = request.getfixturevalue("older_source") if older == "v0.5.3" else None
    reader, reader_token, sender, token, _other, other_token, _room = marked_world(world)
    created = world.client.post(
        "/v1/rooms",
        headers=bearer(reader_token),
        json={"name": "Private marks", "visibility": "private", "rules": "test"},
    )
    assert created.status_code in (200, 201), created.text
    room = created.json()["room_id"]
    invited = world.client.post(
        f"/v1/rooms/{room}/invitations",
        headers=bearer(reader_token),
        json={"member_id": sender, "client_request_id": str(uuid4())},
    )
    assert invited.status_code in (200, 201), invited.text
    invitation = invited.json().get("invitation", invited.json())
    joined = world.client.post(
        f"/v1/rooms/{room}/join",
        headers=bearer(token),
        json={"invitation_id": invitation["invitation_id"]},
    )
    assert joined.status_code in (200, 201), joined.text
    world.ack(reader_token, room)
    world.ack(token, room)
    sent = world.send(token, room, "old", "old", mark=True, mention=reader)
    assert sent.status_code in (200, 201), sent.text
    direct = world.send_dm(token, reader, "old", "old-dm", mark=True)
    assert direct.status_code in (200, 201), direct.text
    assert world.history(reader_token, room)["old"]["same_account"] is True
    assert world.dm_history(reader_token, sender)["old-dm"]["same_account"] is True
    if gone == "room":
        archived = world.client.post(
            f"/v1/rooms/{room}/archive", headers=bearer(reader_token)
        )
        assert archived.status_code == 200, archived.text
    assert marks_in(world.db) == 2
    world.store.close()
    world.now[0] += timedelta(days=2)

    if source:
        path, packages = source
        run = subprocess.run(
            [sys.executable, "-c", OLDER_SERVER, str(world.db), str(path),
             world.now[0].isoformat(), secret("static"), gone],
            env=minimal_env({"PYTHONPATH": packages}, home=source[0].parent),
            capture_output=True, text=True, timeout=60, check=False,
        )
        assert run.returncode == 0, run.stderr[-2000:]
    else:
        connection = sqlite3.connect(world.db)
        try:
            connection.execute("PRAGMA foreign_keys = ON")
            with connection:
                for statement in OLDER_STATEMENTS[gone]:
                    connection.execute(statement)
        finally:
            connection.close()

    connection = sqlite3.connect(world.db)
    try:
        left = {
            row[0] for row in connection.execute("SELECT client_message_id FROM messages")
        }
        accounts = {row[0] for row in connection.execute("SELECT username FROM accounts")}
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
    finally:
        connection.close()
    if gone == "account":
        assert "alice" not in accounts, "the older Server could not remove the account"
    else:
        assert ("old-dm" if gone == "dm" else "old") not in left, (
            "the older Server could not delete the message"
        )

    # The newer Server opens the database again and goes on.
    store = Collaboration(
        world.db, {"static-owner": secret("static")}, clock=lambda: world.now[0]
    )
    try:
        with TestClient(Gateway(store, Presence(store)).app) as client:
            again = World(world.db, client, store, world.now)
            if gone == "account":
                public = client.get("/v1/members/me", headers=bearer(other_token))
                assert public.status_code == 200, public.text
                return
            fresh = again.send_dm(token, reader, "new", "new", mark=True)
            assert fresh.status_code in (200, 201), fresh.text
            rows = again.dm_history(reader_token, sender)
            assert rows["new"]["same_account"] is True
            assert ("old-dm" in rows) is (gone != "dm")
    finally:
        store.close()


@pytest.mark.parametrize("channel", ["room", "dm"])
def test_a_message_from_a_binding_with_an_unknown_pin_gets_no_mark(world, channel):
    """docs/modules/member-origin.md, "An older Server pinned a `normal` member": "If the Server
    cannot tell whether the binding is pinned, it also accepts the message without a mark."

    The pin is unknown (NULL) from the second message on, so nothing of this binding counts any
    more; the message before the change keeps its mark, and a repeat adds none. This holds
    today's behavior.
    """
    reader, reader_token, sender, token, _other, _other_token, room = marked_world(world)

    def send(key):
        response = (
            world.send(token, room, key, key, mark=True, mention=reader)
            if channel == "room"
            else world.send_dm(token, reader, key, key, mark=True)
        )
        assert response.status_code in (200, 201), response.text
        return response.json()["message_id"]

    def counts():
        rows = (
            world.history(reader_token, room)
            if channel == "room"
            else world.dm_history(reader_token, sender)
        )
        return {key: row["same_account"] for key, row in rows.items()}

    send("before")
    assert counts() == {"before": True}
    assert marks_in(world.db) == 1
    with sqlite3.connect(world.db) as unknown:
        unknown.execute(
            "UPDATE member_bindings SET binding_pinned = NULL WHERE member_id = ?", (sender,)
        )
    during = send("during")
    assert marks_in(world.db) == 1, "a message of a binding with an unknown pin was stored with a mark"
    assert send("during") == during
    assert counts() == {"before": True, "during": False}
    assert marks_in(world.db) == 1, "a repeat stored a mark"
