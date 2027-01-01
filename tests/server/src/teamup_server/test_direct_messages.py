import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from hashlib import sha256
from queue import Empty, Queue
from threading import Event, Thread
from urllib.parse import quote
from uuid import UUID, uuid4

import httpx
import pytest
from _command import admin, enter_password
from teamup_server.collaboration import Collaboration
from test_contract import (
    GRACEFUL_EXIT_CODES,
    KEYS,
    api,
    assert_utc_timestamp,
    auth,
    confirm,
    credential,
    enroll,
    error,
    find,
    get,
    join,
    live_server,
    member,
    post,
    room,
    send,
    server_stderr,
    stop_server,
)
from test_server_accounts import PASSWORD, bind, login_token

from tests._same_account import answered_no

OWNERS = {"sender": "alice", "target": "bob", "reader": "bob"}


def enroll_team(client, labels=("sender", "target", "reader")):
    for label in labels:
        assert enroll(client, label, owner=OWNERS[label]).status_code == 200


def open_dm(client, label, member_id):
    return post(client, label, "/dms", json={"member_id": member_id})


def dm_send(client, label, dm_id, key, text="private hello"):
    return post(
        client,
        label,
        f"/dms/{dm_id}/messages",
        json={"client_message_id": key, "text": text},
    )


def dm_read(client, label, dm_id, query=""):
    return get(client, label, f"/dms/{dm_id}/messages{query}")


def dm_events(client, label, kinds="message,mention,dm"):
    query = "" if kinds is None else f"?kinds={quote(kinds)}"
    response = get(client, label, f"/inbox{query}")
    assert response.status_code == 200
    return response.json()["events"]


_INDEX_FIELDS = {
    "dm_id",
    "peer_member_id",
    "retained_message_count",
    "latest_message_id",
    "latest_message_at",
    "expired_through_message_id",
}

# Reading the index may not touch a conversation, a message, a delivery, a
# notice, an allocated ID or any Board receipt.
_INDEX_TABLES = (
    "dms",
    "messages",
    "inbox_events",
    "room_control_notices",
    "id_counters",
    "room_members",
    "rooms",
)


def dm_index(client, label, query=""):
    return get(client, label, f"/dms{query}")


def stored_state(db_path):
    with closing(sqlite3.connect(db_path)) as connection:
        return {
            table: connection.execute(f"SELECT * FROM {table}").fetchall()
            for table in _INDEX_TABLES
        }


def committed_index(db_path, member_id):
    """The index one participant must see, computed from the committed rows."""
    with closing(sqlite3.connect(db_path)) as connection:
        conversations = connection.execute(
            "SELECT dm_id, member_low, member_high, expired_through_message_id FROM dms"
        ).fetchall()
        messages = connection.execute(
            "SELECT dm_id, message_id, created_at FROM messages WHERE dm_id IS NOT NULL"
        ).fetchall()
    retained: dict[str, list[tuple[int, str | None]]] = {}
    for dm_id, message_id, created_at in messages:
        retained.setdefault(dm_id, []).append((message_id, created_at))
    index = {}
    for dm_id, member_low, member_high, watermark in conversations:
        if member_id not in (member_low, member_high):
            continue
        rows = sorted(retained.get(dm_id, []))
        index[dm_id] = {
            "dm_id": dm_id,
            "peer_member_id": member_high if member_low == member_id else member_low,
            "retained_message_count": len(rows),
            "latest_message_id": rows[-1][0] if rows else None,
            "latest_message_at": rows[-1][1] if rows else None,
            "expired_through_message_id": watermark,
        }
    return index


class HeldIndexRead(Collaboration):
    """A test double that keeps one index read transaction open until released.

    The index must never hold the write lock, so a cleanup batch has to commit
    while a page read is still open. The double signals once the read body has
    run inside its transaction and then waits, which lets the test time the
    competing cleanup write against a read that is provably still open.
    """

    def __init__(self, db_path, keys):
        self.inside = Event()
        self.release = Event()
        self.hold = False
        super().__init__(db_path, keys)

    @contextmanager
    def _transaction(self, *, write=False):
        with super()._transaction(write=write) as connection:
            yield connection
            if self.hold and not write:
                self.inside.set()
                assert self.release.wait(timeout=30)


def test_open_dm_is_idempotent_symmetric_and_stores_one_row(tmp_path):
    db_path = tmp_path / "team.sqlite3"
    with api(db_path) as client:
        enroll_team(client)
        sender = member(client, "sender")
        target = member(client, "target")
        reader = member(client, "reader")

        first = open_dm(client, "sender", target)
        assert first.status_code == 200, first.text
        dm = first.json()
        UUID(dm["dm_id"])
        assert dm == {"dm_id": dm["dm_id"], "peer_member_id": target}
        assert open_dm(client, "sender", target).json() == dm
        assert open_dm(client, "target", sender).json() == {
            "dm_id": dm["dm_id"],
            "peer_member_id": sender,
        }
        other = open_dm(client, "sender", reader)
        assert other.status_code == 200
        assert other.json()["dm_id"] != dm["dm_id"]

        with ThreadPoolExecutor(max_workers=12) as workers:
            responses = list(
                workers.map(
                    lambda pair: open_dm(client, *pair),
                    [("sender", target)] * 6 + [("target", sender)] * 6,
                )
            )
        assert all(response.status_code == 200 for response in responses)
        assert {response.json()["dm_id"] for response in responses} == {dm["dm_id"]}

        error(open_dm(client, "sender", sender), 422, "invalid_peer")
        error(open_dm(client, "sender", str(uuid4())), 422, "invalid_peer")
        error(post(client, "sender", "/dms", json={}), 422, "invalid_request")
        error(
            post(client, "sender", "/dms", json={"member_id": "not-a-uuid"}),
            422,
            "invalid_request",
        )
        error(
            post(
                client, "sender", "/dms", json={"member_id": target, "room_id": reader}
            ),
            422,
            "invalid_request",
        )
        error(client.post("/v1/dms", json={"member_id": target}), 401, "unauthorized")

        with closing(sqlite3.connect(db_path)) as connection:
            pairs = connection.execute(
                """
                SELECT member_low, member_high, COUNT(*) FROM dms
                GROUP BY member_low, member_high
                """
            ).fetchall()
        assert sorted(pairs) == sorted(
            [
                (min(sender, target), max(sender, target), 1),
                (min(sender, reader), max(sender, reader), 1),
            ]
        )


def test_dm_send_retry_is_concurrent_idempotent_and_family_scoped(tmp_path):
    db_path = tmp_path / "team.sqlite3"
    with api(db_path) as client:
        enroll_team(client)
        sender = member(client, "sender")
        target = member(client, "target")
        reader = member(client, "reader")
        dm_id = open_dm(client, "sender", target).json()["dm_id"]

        error(dm_send(client, "sender", dm_id, "blank", " \n "), 422, "invalid_request")
        error(
            dm_send(client, "sender", dm_id, "long", "x" * 8001), 422, "invalid_request"
        )
        error(dm_send(client, "sender", dm_id, "x" * 129, "hi"), 422, "invalid_request")
        error(dm_send(client, "sender", dm_id, "", "hi"), 422, "invalid_request")
        error(
            post(
                client,
                "sender",
                f"/dms/{dm_id}/messages",
                json={
                    "client_message_id": "k",
                    "text": "hi",
                    "mention_member_id": target,
                },
            ),
            422,
            "invalid_request",
        )
        error(
            get(client, "sender", f"/dms/{dm_id}/messages?limit=101"),
            422,
            "invalid_request",
        )
        error(
            get(client, "sender", f"/dms/{dm_id}/messages?after=-1"),
            422,
            "invalid_request",
        )
        error(get(client, "sender", "/dms/not-a-uuid/messages"), 422, "invalid_request")
        error(
            client.post(
                f"/v1/dms/{dm_id}/messages",
                json={"client_message_id": "k", "text": "hi"},
            ),
            401,
            "unauthorized",
        )

        with ThreadPoolExecutor(max_workers=12) as workers:
            responses = list(
                workers.map(
                    lambda _: dm_send(client, "sender", dm_id, "same", "retry me"),
                    range(12),
                )
            )
        assert all(response.status_code == 200 for response in responses)
        message = responses[0].json()
        assert all(response.json() == message for response in responses)
        assert set(message) == {
            "message_id",
            "dm_id",
            "sender_member_id",
            "client_message_id",
            "text",
            "created_at",
        }
        assert message["dm_id"] == dm_id
        assert message["sender_member_id"] == sender
        assert message["client_message_id"] == "same"
        assert message["text"] == "retry me"
        assert_utc_timestamp(message["created_at"])

        error(dm_send(client, "sender", dm_id, "same", "changed"), 409, "conflict")
        reply = dm_send(client, "target", dm_id, "same", "retry me")
        assert reply.status_code == 200
        assert reply.json()["message_id"] > message["message_id"]

        other_dm = open_dm(client, "sender", reader).json()["dm_id"]
        assert (
            dm_send(client, "sender", other_dm, "same", "retry me").status_code == 200
        )

        room_path = room(client)
        confirm(client, "sender", room_path)
        assert send(client, room_path, "same", text="retry me").status_code == 200
        another_room = room(client)
        confirm(client, "sender", another_room)
        error(send(client, another_room, "same", text="retry me"), 409, "conflict")

        target_events = dm_events(client, "target", kinds="dm")
        assert [event["message"] for event in target_events] == [message]
        sender_events = dm_events(client, "sender", kinds="dm")
        assert [event["message"] for event in sender_events] == [reply.json()]

        with closing(sqlite3.connect(db_path)) as connection:
            stored = connection.execute(
                "SELECT COUNT(*) FROM messages WHERE dm_id IS NOT NULL"
            ).fetchone()[0]
            deliveries = connection.execute(
                "SELECT COUNT(*) FROM inbox_events WHERE kind = 'dm' AND message_id = ?",
                (message["message_id"],),
            ).fetchone()[0]
        assert stored == 3
        assert deliveries == 1


def test_dm_history_pages_stably_for_both_participants(tmp_path):
    db_path = tmp_path / "team.sqlite3"
    with api(db_path) as client:
        enroll_team(client, labels=("sender", "target"))
        sender = member(client, "sender")
        target = member(client, "target")
        dm_id = open_dm(client, "sender", target).json()["dm_id"]
        first = dm_send(client, "sender", dm_id, "one", "first private").json()
        second = dm_send(client, "target", dm_id, "two", "second private").json()
        assert first["message_id"] < second["message_id"]
        assert first["dm_id"] == second["dm_id"] == dm_id
        assert first["sender_member_id"] == sender
        assert second["sender_member_id"] == target

        assert dm_read(client, "sender", dm_id).json() == {"messages": answered_no(first, second)}
        assert dm_read(client, "target", dm_id).json() == {"messages": answered_no(first, second)}
        assert dm_read(
            client, "sender", dm_id, f"?after={first['message_id']}"
        ).json() == {"messages": answered_no(second)}
        assert dm_read(client, "target", dm_id, "?limit=1").json() == {
            "messages": answered_no(first)
        }
        assert dm_read(
            client, "sender", dm_id, f"?after={second['message_id']}"
        ).json() == {"messages": []}


def test_dm_privacy_is_indistinguishable_and_leaks_no_existence(tmp_path):
    db_path = tmp_path / "team.sqlite3"
    with api(db_path) as client:
        enroll_team(client)
        sender = member(client, "sender")
        target = member(client, "target")
        dm_id = open_dm(client, "sender", target).json()["dm_id"]
        dm_send(client, "sender", dm_id, "dm-1", "a private line").json()
        event_id = dm_events(client, "target", kinds="dm")[0]["event_id"]

        unknown_dm = str(uuid4())
        blocked_read = get(client, "reader", f"/dms/{dm_id}/messages")
        missing_read = get(client, "reader", f"/dms/{unknown_dm}/messages")
        error(blocked_read, 404, "not_found")
        error(missing_read, 404, "not_found")
        assert blocked_read.json() == missing_read.json()
        blocked_send = post(
            client,
            "reader",
            f"/dms/{dm_id}/messages",
            json={"client_message_id": "peek", "text": "let me in"},
        )
        missing_send = post(
            client,
            "reader",
            f"/dms/{unknown_dm}/messages",
            json={"client_message_id": "peek", "text": "let me in"},
        )
        error(blocked_send, 404, "not_found")
        error(missing_send, 404, "not_found")
        assert blocked_send.json() == missing_send.json()

        error(post(client, "reader", f"/inbox/{event_id}/ack"), 404, "not_found")
        error(post(client, "sender", f"/inbox/{event_id}/ack"), 404, "not_found")
        assert post(client, "target", f"/inbox/{event_id}/ack").json() == {
            "event_id": event_id
        }
        assert post(client, "target", f"/inbox/{event_id}/ack").json() == {
            "event_id": event_id
        }
        assert get(client, "target", "/inbox?kinds=dm").json() == {"events": []}

        assert get(client, "reader", "/inbox").json() == {"events": []}
        assert dm_events(client, "reader") == []
        profiles = get(client, "reader", "/members").json()["members"]
        assert {record["member_id"] for record in profiles} >= {sender, target}


def test_inbox_rechecks_dm_membership_for_misaddressed_events(tmp_path):
    db_path = tmp_path / "team.sqlite3"
    with api(db_path) as client:
        enroll_team(client)
        target = member(client, "target")
        reader = member(client, "reader")
        dm_id = open_dm(client, "sender", target).json()["dm_id"]

        # The valid recipient claims and acknowledges the event; repeat acks stay
        # idempotent and the canonical history read keeps working for participants.
        private = dm_send(client, "sender", dm_id, "dm-1", "a private line").json()
        claimed = dm_events(client, "target", kinds="dm")
        assert [event["message"] for event in claimed] == [private]
        event_id = claimed[0]["event_id"]
        assert post(client, "target", f"/inbox/{event_id}/ack").json() == {
            "event_id": event_id
        }
        assert post(client, "target", f"/inbox/{event_id}/ack").json() == {
            "event_id": event_id
        }

        # A mismatched historical event: the persisted row claims an outsider as
        # the recipient of the participants' DM message.
        second = dm_send(client, "sender", dm_id, "dm-2", "second private line").json()
        misaddressed = dm_events(client, "target", kinds="dm")[0]["event_id"]
        with closing(sqlite3.connect(db_path)) as connection, connection:
            connection.execute(
                "UPDATE inbox_events SET member_id = ? WHERE event_id = ?",
                (reader, misaddressed),
            )

        for kinds in ("dm", "message,mention,dm"):
            assert dm_events(client, "reader", kinds=kinds) == []
        assert get(client, "reader", "/inbox").json() == {"events": []}

        blocked = post(client, "reader", f"/inbox/{misaddressed}/ack")
        missing = post(client, "reader", f"/inbox/{misaddressed + 1000}/ack")
        error(blocked, 404, "not_found")
        error(missing, 404, "not_found")
        assert blocked.json() == missing.json()

        with closing(sqlite3.connect(db_path)) as connection:
            state = connection.execute(
                "SELECT member_id, acknowledged FROM inbox_events WHERE event_id = ?",
                (misaddressed,),
            ).fetchone()
        assert tuple(state) == (reader, 0)
        assert dm_read(client, "target", dm_id).json() == {
            "messages": answered_no(private, second)
        }
        assert dm_read(client, "sender", dm_id).json() == {
            "messages": answered_no(private, second)
        }


def test_authorized_room_search_never_returns_dm_phrases(tmp_path):
    db_path = tmp_path / "team.sqlite3"
    with api(db_path) as client:
        enroll_team(client, labels=("sender", "target"))
        target = member(client, "target")
        room_path = room(client)
        join(client, "target", room_path)
        confirm(client, "sender", room_path)
        confirm(client, "target", room_path)
        room_message = send(
            client, room_path, "room-1", text="the room keeps its own words"
        ).json()
        dm_id = open_dm(client, "sender", target).json()["dm_id"]
        dm_message = dm_send(
            client, "sender", dm_id, "dm-search", "zephyr-veil passphrase 7f3d"
        ).json()
        assert dm_message["text"] == "zephyr-veil passphrase 7f3d"

        # Both participants are authorized to search the room, yet the unique DM
        # phrase stays absent from every result; the room's own text still matches.
        for label in ("sender", "target"):
            assert find(client, label, room_path, "zephyr-veil") == []
            assert find(client, label, room_path, "passphrase 7f3d") == []
            assert find(client, label, room_path, "ZEPHYR-VEIL PASSPHRASE 7F3D") == []
            assert [
                match["message_id"]
                for match in find(client, label, room_path, "its own words")
            ] == [room_message["message_id"]]

        # The phrase remains readable only through the DM's own history.
        assert dm_read(client, "target", dm_id).json() == {"messages": answered_no(dm_message)}
        assert dm_read(client, "sender", dm_id).json() == {"messages": answered_no(dm_message)}


def test_dm_works_without_any_board_flow(tmp_path):
    db_path = tmp_path / "team.sqlite3"
    with api(db_path) as client:
        enroll_team(client, labels=("sender", "target"))
        target = member(client, "target")
        room_path = room(client)
        join(client, "target", room_path)
        error(send(client, room_path, "blocked"), 409, "board_ack_required")
        error(get(client, "target", f"{room_path}/messages"), 409, "board_ack_required")

        dm_id = open_dm(client, "sender", target).json()["dm_id"]
        sent = dm_send(client, "sender", dm_id, "dm-1", "no board needed")
        assert sent.status_code == 200
        assert dm_read(client, "target", dm_id).json() == {"messages": answered_no(sent.json())}
        assert dm_read(client, "sender", dm_id).status_code == 200

        unjoined_room = room(client)
        error(get(client, "target", f"{unjoined_room}/messages"), 404, "not_found")
        error(
            post(
                client,
                "target",
                f"{unjoined_room}/messages",
                json={"client_message_id": "peek", "text": "let me read"},
            ),
            404,
            "not_found",
        )


def test_inbox_kinds_validate_subsets_and_keep_legacy_paging(tmp_path):
    db_path = tmp_path / "team.sqlite3"
    with api(db_path) as client:
        enroll_team(client, labels=("sender", "target"))
        target = member(client, "target")
        room_path = room(client)
        join(client, "target", room_path)
        confirm(client, "sender", room_path)
        confirm(client, "target", room_path)
        plain = send(client, room_path, "plain", text="plain room note").json()
        dm_id = open_dm(client, "sender", target).json()["dm_id"]
        private = dm_send(client, "sender", dm_id, "dm", "private line").json()
        at = send(client, room_path, "at", text="at you", target=target).json()

        events = dm_events(client, "target")
        assert [event["kind"] for event in events] == ["message", "dm", "mention"]
        assert events[0]["event_id"] < events[1]["event_id"] < events[2]["event_id"]
        assert events[0]["message"] == plain
        assert events[2]["message"] == at
        assert events[1] == {
            "event_id": events[1]["event_id"],
            "kind": "dm",
            "message": private, "same_account": False,
        }
        assert dm_events(client, "sender") == []

        assert [event["kind"] for event in dm_events(client, "target", kinds=None)] == [
            "message",
            "mention",
        ]
        first_page = get(client, "target", "/inbox?limit=1").json()["events"]
        assert [event["kind"] for event in first_page] == ["message"]
        after_first = first_page[0]["event_id"]
        second_page = get(
            client, "target", f"/inbox?after={after_first}&limit=1"
        ).json()["events"]
        assert [event["kind"] for event in second_page] == ["mention"]
        assert second_page[0]["event_id"] == events[2]["event_id"]
        dm_page = get(
            client, "target", f"/inbox?after={after_first}&kinds=dm&limit=1"
        ).json()["events"]
        assert [event["kind"] for event in dm_page] == ["dm"]
        assert dm_page[0]["event_id"] == events[1]["event_id"]

        assert [
            event["kind"] for event in dm_events(client, "target", kinds="message")
        ] == ["message"]
        assert [
            event["kind"] for event in dm_events(client, "target", kinds="mention")
        ] == ["mention"]
        assert [event["kind"] for event in dm_events(client, "target", kinds="dm")] == [
            "dm"
        ]
        assert [
            event["kind"] for event in dm_events(client, "target", kinds="dm,message")
        ] == [
            "message",
            "dm",
        ]

        assert get(client, "sender", f"{room_path}/messages").json() == {
            "messages": answered_no(plain, at)
        }

        assert dm_events(client, "target", kinds="message,mention,dm,member_joined") == events
        for kinds in (
            "",
            "dmx",
            "message,",
            ",dm",
            "message,message",
            " message",
            "message, dm",
            "DM",
            "message;mention",
            "message,mention,dm,invalid_kind",
        ):
            error(
                get(client, "target", f"/inbox?kinds={quote(kinds)}"),
                422,
                "invalid_request",
            )

        error(client.get("/v1/inbox?kinds=dm"), 401, "unauthorized")
        error(client.get(f"/v1/dms/{dm_id}/messages"), 401, "unauthorized")
        error(
            client.post(f"/v1/inbox/{events[0]['event_id']}/ack"), 401, "unauthorized"
        )


def test_disabled_peer_blocks_new_sends_and_open_but_keeps_history(tmp_path):
    db_path = tmp_path / "team.sqlite3"
    enter_password(db_path, "create", "alice", PASSWORD)
    enter_password(db_path, "create", "bob", PASSWORD)
    with api(db_path) as client:
        target = bind(client, login_token(client, "bob", PASSWORD), "target")
        assert target.status_code == 200, target.text
        target_id = target.json()["member_id"]
        assert enroll(client, "sender").status_code == 200

        dm = open_dm(client, "sender", target_id)
        assert dm.status_code == 200, dm.text
        dm_id = dm.json()["dm_id"]
        sent = dm_send(client, "sender", dm_id, "kept", "kept private").json()
        assert dm_read(client, "target", dm_id).json() == {"messages": answered_no(sent)}

        admin(db_path, "disable", "bob")
        error(get(client, "target", "/members/me"), 401, "unauthorized")
        error(get(client, "target", f"/dms/{dm_id}/messages"), 401, "unauthorized")
        error(open_dm(client, "sender", target_id), 422, "invalid_peer")
        error(open_dm(client, "sender", str(uuid4())), 422, "invalid_peer")
        error(
            dm_send(client, "sender", dm_id, "blocked", "no delivery"), 404, "not_found"
        )
        assert dm_send(client, "sender", dm_id, "kept", "kept private").json() == sent
        assert dm_read(client, "sender", dm_id).json() == {"messages": answered_no(sent)}


def test_dm_sse_notifies_recipient_only_after_commit(tmp_path):
    db_path = tmp_path / "team.sqlite3"
    with live_server(db_path) as (client, process):
        enroll_team(client, labels=("sender", "target"))
        sender = member(client, "sender")
        target = member(client, "target")
        dm_id = open_dm(client, "sender", target).json()["dm_id"]
        lines = Queue()

        def read_stream():
            try:
                with client.stream(
                    "GET",
                    "/v1/events",
                    headers={
                        **auth(credential("target")),
                        "Accept": "text/event-stream",
                    },
                ) as response:
                    assert response.status_code == 200
                    for line in response.iter_lines():
                        if line:
                            lines.put(line)
            except (AssertionError, httpx.HTTPError) as exc:
                lines.put(exc)
            finally:
                lines.put(None)

        reader = Thread(target=read_stream, daemon=True)
        reader.start()
        assert lines.get(timeout=3).startswith(":")
        assert dm_events(client, "target") == []
        open_dm(client, "target", sender)
        with pytest.raises(Empty):
            lines.get(timeout=0.15)

        sent = dm_send(client, "sender", dm_id, "dm-1", "wake up quietly")
        assert sent.status_code == 200
        assert lines.get(timeout=3) == "event: inbox_changed"
        assert lines.get(timeout=3) == "data: {}"
        events = get(client, "target", "/inbox?kinds=dm").json()["events"]
        assert events[0]["kind"] == "dm"
        assert events[0]["message"]["text"] == "wake up quietly"

        assert (
            dm_send(client, "sender", dm_id, "dm-1", "wake up quietly").json()
            == events[0]["message"]
        )
        with pytest.raises(Empty):
            lines.get(timeout=0.15)

        stop_server(process)
        assert lines.get(timeout=3) is None
        reader.join(timeout=3)
        assert process.wait(timeout=3) in GRACEFUL_EXIT_CODES
        stderr = server_stderr(process)
        assert "ERROR:" not in stderr
        assert "wake up quietly" not in stderr


_V3_DATABASE = """
    PRAGMA user_version = 3;
    CREATE TABLE members (
        member_id TEXT PRIMARY KEY,
        owner_id TEXT NOT NULL,
        harness_instance_id TEXT NOT NULL,
        session_key TEXT NOT NULL,
        role_description TEXT NOT NULL,
        token_digest BLOB NOT NULL UNIQUE,
        UNIQUE (owner_id, harness_instance_id, session_key)
    );
    CREATE TABLE rooms (
        room_id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        version INTEGER NOT NULL CHECK (version > 0),
        rules TEXT NOT NULL,
        protocol TEXT NOT NULL,
        history_policy TEXT NOT NULL DEFAULT 'since_joining'
            CHECK (history_policy IN ('retained', 'since_joining'))
    );
    CREATE TABLE room_members (
        room_id TEXT NOT NULL REFERENCES rooms(room_id),
        member_id TEXT NOT NULL REFERENCES members(member_id),
        joined_after INTEGER NOT NULL,
        read_board_version INTEGER,
        acked_board_version INTEGER,
        PRIMARY KEY (room_id, member_id)
    );
    CREATE TABLE messages (
        message_id INTEGER PRIMARY KEY,
        room_id TEXT NOT NULL REFERENCES rooms(room_id),
        sender_member_id TEXT NOT NULL REFERENCES members(member_id),
        client_message_id TEXT NOT NULL,
        text TEXT NOT NULL,
        mention_member_id TEXT REFERENCES members(member_id),
        created_at TEXT,
        UNIQUE (sender_member_id, client_message_id)
    );
    CREATE INDEX room_history ON messages (room_id, message_id);
    CREATE TABLE inbox_events (
        event_id INTEGER PRIMARY KEY,
        member_id TEXT NOT NULL REFERENCES members(member_id),
        message_id INTEGER NOT NULL REFERENCES messages(message_id),
        kind TEXT NOT NULL CHECK (kind IN ('message', 'mention')),
        acknowledged INTEGER NOT NULL DEFAULT 0 CHECK (acknowledged IN (0, 1)),
        UNIQUE (member_id, message_id)
    );
    CREATE INDEX pending_inbox ON inbox_events (member_id, event_id)
        WHERE acknowledged = 0;
    CREATE TABLE accounts (
        owner_id TEXT NOT NULL PRIMARY KEY,
        username TEXT NOT NULL UNIQUE,
        password_digest TEXT NOT NULL,
        disabled INTEGER NOT NULL DEFAULT 0 CHECK (disabled IN (0, 1))
    );
    CREATE TABLE account_sessions (
        token_digest BLOB NOT NULL PRIMARY KEY,
        owner_id TEXT NOT NULL REFERENCES accounts(owner_id),
        expires_at INTEGER NOT NULL
    );
    CREATE INDEX account_sessions_owner ON account_sessions (owner_id);
    CREATE TABLE id_counters (
        counter TEXT PRIMARY KEY CHECK (counter IN ('message_id', 'event_id')),
        last_id INTEGER NOT NULL CHECK (last_id >= 0)
    );
"""


def test_v3_upgrade_keeps_room_state_and_shares_allocators_with_dm(tmp_path):
    db_path = tmp_path / "team.sqlite3"
    room_id = "3cb9cbf2-aaf5-459b-a69f-4e256c300454"
    old_member = "c876568e-8819-40fe-a5f9-da904dcb45a3"
    late_member = "6f6d3b93-2c2e-4d5f-9a54-6d0f4f65ab21"
    with closing(sqlite3.connect(db_path)) as connection, connection:
        connection.executescript(_V3_DATABASE)
        for member_id, session, role, seed in (
            (old_member, "old-session", "Old role", b"old"),
            (late_member, "late-session", "Late role", b"late"),
        ):
            connection.execute(
                "INSERT INTO members VALUES (?, 'legacy-owner', 'old-harness', "
                "?, ?, ?)",
                (member_id, session, role, sha256(sha256(seed).digest()).digest()),
            )
        connection.execute(
            "INSERT INTO rooms VALUES (?, 'Legacy room', 1, 'Rules', 'Protocol', 'retained')",
            (room_id,),
        )
        connection.execute(
            "INSERT INTO room_members VALUES (?, ?, 0, 1, 1)", (room_id, old_member)
        )
        connection.execute(
            "INSERT INTO room_members VALUES (?, ?, 41, 1, 1)", (room_id, late_member)
        )
        connection.execute(
            "INSERT INTO messages VALUES (41, ?, ?, 'old-key', 'Old text', NULL, NULL)",
            (room_id, old_member),
        )
        connection.execute(
            "INSERT INTO messages VALUES (42, ?, ?, 'old-2', 'Second old', NULL, NULL)",
            (room_id, old_member),
        )
        connection.execute(
            "INSERT INTO inbox_events VALUES (17, ?, 42, 'message', 0)", (late_member,)
        )
        connection.execute(
            "INSERT INTO id_counters VALUES ('message_id', 42), ('event_id', 17)"
        )

    room_path = f"/rooms/{room_id}"
    with api(db_path) as client:
        history = get(client, "old", f"{room_path}/messages").json()["messages"]
        assert [message["message_id"] for message in history] == [41, 42]
        assert [message["created_at"] for message in history] == [None, None]
        resent = post(
            client,
            "old",
            f"{room_path}/messages",
            json={"client_message_id": "old-key", "text": "Old text"},
        )
        assert resent.status_code == 200, resent.text
        assert resent.json()["message_id"] == 41
        room_event = get(client, "late", "/inbox").json()["events"]
        assert [event["event_id"] for event in room_event] == [17]

        dm = open_dm(client, "old", late_member)
        assert dm.status_code == 200, dm.text
        assert dm.json() == {"dm_id": dm.json()["dm_id"], "peer_member_id": late_member}
        dm_id = dm.json()["dm_id"]
        private = dm_send(
            client, "old", dm_id, "old-key", "same key, other family"
        ).json()
        assert private["message_id"] == 43
        assert private["client_message_id"] == "old-key"
        assert_utc_timestamp(private["created_at"])

        dm_events_after = get(client, "late", "/inbox?kinds=dm").json()["events"]
        assert [event["event_id"] for event in dm_events_after] == [18]
        assert dm_events_after[0]["message"] == private
        assert get(client, "late", "/inbox").json()["events"] == room_event

        room_next = post(
            client,
            "old",
            f"{room_path}/messages",
            json={"client_message_id": "old-3", "text": "Fresh room text"},
        )
        assert room_next.status_code == 200, room_next.text
        assert room_next.json()["message_id"] == 44
        assert_utc_timestamp(room_next.json()["created_at"])

        assert post(client, "late", "/inbox/17/ack").json() == {"event_id": 17}
        assert post(client, "late", "/inbox/18/ack").json() == {"event_id": 18}
        room_new_events = get(client, "late", "/inbox").json()["events"]
        assert [event["event_id"] for event in room_new_events] == [19]
        assert room_new_events[0]["message"] == room_next.json()
        assert post(client, "late", "/inbox/19/ack").json() == {"event_id": 19}
        assert dm_events(client, "late") == []
        assert get(client, "late", f"{room_path}/messages").json() == {
            "messages": [*history, *answered_no(room_next.json())]
        }


def test_dm_index_lists_only_the_callers_own_conversations(tmp_path):
    db_path = tmp_path / "team.sqlite3"
    with api(db_path) as client:
        enroll_team(client)
        assert enroll(client, "outsider").status_code == 200
        sender = member(client, "sender")
        target = member(client, "target")
        reader = member(client, "reader")

        first = open_dm(client, "sender", target).json()["dm_id"]
        second = open_dm(client, "target", reader).json()["dm_id"]
        sent = dm_send(client, "sender", first, "dm-1", "first private").json()
        reply = dm_send(client, "target", first, "dm-2", "second private").json()
        assert sent["message_id"] < reply["message_id"]
        before = stored_state(db_path)

        listed = dm_index(client, "sender")
        assert listed.status_code == 200, listed.text
        assert listed.headers["cache-control"] == "no-store"
        assert listed.json() == {
            "dms": [
                {
                    "dm_id": first,
                    "peer_member_id": target,
                    "retained_message_count": 2,
                    "latest_message_id": reply["message_id"],
                    "latest_message_at": reply["created_at"],
                    "expired_through_message_id": None,
                }
            ],
            "next_after": None,
        }
        assert_utc_timestamp(reply["created_at"])

        by_dm = {
            entry["dm_id"]: entry
            for entry in dm_index(client, "target", "?limit=100").json()["dms"]
        }
        assert set(by_dm) == {first, second}
        assert by_dm[first] == {
            "dm_id": first,
            "peer_member_id": sender,
            "retained_message_count": 2,
            "latest_message_id": reply["message_id"],
            "latest_message_at": reply["created_at"],
            "expired_through_message_id": None,
        }
        assert by_dm[second] == {
            "dm_id": second,
            "peer_member_id": reader,
            "retained_message_count": 0,
            "latest_message_id": None,
            "latest_message_at": None,
            "expired_through_message_id": None,
        }
        assert [
            entry["dm_id"] for entry in dm_index(client, "reader").json()["dms"]
        ] == [second]

        # A member with no conversation gets an empty list, never a 404.
        empty = dm_index(client, "outsider")
        assert empty.status_code == 200, empty.text
        assert empty.headers["cache-control"] == "no-store"
        assert empty.json() == {"dms": [], "next_after": None}

        # A third member, a random conversation and a foreign cursor are one 404.
        foreign = dm_index(client, "reader", f"?after={first}")
        unknown = dm_index(client, "reader", f"?after={uuid4()}")
        error(foreign, 404, "not_found")
        error(unknown, 404, "not_found")
        assert foreign.json() == unknown.json()
        blocked = dm_read(client, "reader", first)
        missing = dm_read(client, "reader", str(uuid4()))
        error(blocked, 404, "not_found")
        error(missing, 404, "not_found")
        assert blocked.json() == missing.json() == foreign.json()
        # A participant cannot page from a conversation it does not own either.
        own_foreign = dm_index(client, "sender", f"?after={second}")
        own_unknown = dm_index(client, "sender", f"?after={uuid4()}")
        error(own_foreign, 404, "not_found")
        error(own_unknown, 404, "not_found")
        assert own_foreign.json() == own_unknown.json() == foreign.json()

        # A request body is rejected and an anonymous caller is unauthorized.
        error(
            client.request(
                "GET", "/v1/dms", headers=auth(credential("sender")), content=b"{}"
            ),
            422,
            "invalid_request",
        )
        error(client.get("/v1/dms"), 401, "unauthorized")

        # The reads created no conversation, message, event, notice or receipt.
        assert stored_state(db_path) == before
        with closing(sqlite3.connect(db_path)) as connection:
            pairs = connection.execute(
                "SELECT member_low, member_high FROM dms"
            ).fetchall()
        assert sorted(pairs) == sorted(
            [
                (min(sender, target), max(sender, target)),
                (min(target, reader), max(target, reader)),
            ]
        )


def test_dm_index_validates_the_cursor_and_the_limit(tmp_path):
    db_path = tmp_path / "team.sqlite3"
    with api(db_path) as client:
        enroll_team(client, labels=("sender", "target"))
        target = member(client, "target")
        dm_id = open_dm(client, "sender", target).json()["dm_id"]
        entry = {
            "dm_id": dm_id,
            "peer_member_id": target,
            "retained_message_count": 0,
            "latest_message_id": None,
            "latest_message_at": None,
            "expired_through_message_id": None,
        }

        for query in (
            "?after=not-a-uuid",
            f"?after={dm_id[:-1]}",
            "?after=0",
            "?limit=0",
            "?limit=101",
            "?limit=-1",
            "?limit=abc",
        ):
            error(dm_index(client, "sender", query), 422, "invalid_request")

        # Callers omit absent parameters; the cursor is an exclusive lower bound
        # and the existing UUID validator normalizes the hyphenated form.
        assert dm_index(client, "sender").json() == {"dms": [entry], "next_after": None}
        assert dm_index(client, "sender", "?limit=1").json() == {
            "dms": [entry],
            "next_after": None,
        }
        assert dm_index(client, "sender", f"?after={dm_id}").json() == {
            "dms": [],
            "next_after": None,
        }
        assert dm_index(client, "sender", f"?after={dm_id.upper()}").json() == {
            "dms": [],
            "next_after": None,
        }


def test_dm_index_pages_without_gaps_or_duplicates_and_reauthorizes_each_page(tmp_path):
    db_path = tmp_path / "team.sqlite3"
    with api(db_path) as client:
        enroll_team(client)
        peers = []
        for number in range(101):
            label = f"peer-{number:03d}"
            assert enroll(client, label, owner="bob").status_code == 200
            peers.append(member(client, label))
        opened = [open_dm(client, "sender", peer).json()["dm_id"] for peer in peers]
        assert len(set(opened)) == 101
        ordered = sorted(opened)

        # The default page holds 50 conversations and the maximum holds 100.
        default_page = dm_index(client, "sender")
        assert default_page.status_code == 200, default_page.text
        assert [entry["dm_id"] for entry in default_page.json()["dms"]] == ordered[:50]
        assert default_page.json()["next_after"] == ordered[49]
        largest = dm_index(client, "sender", "?limit=100").json()
        assert [entry["dm_id"] for entry in largest["dms"]] == ordered[:100]
        assert largest["next_after"] == ordered[99]
        error(dm_index(client, "sender", "?limit=101"), 422, "invalid_request")
        error(dm_index(client, "sender", "?limit=0"), 422, "invalid_request")

        walked, cursor = [], None
        while True:
            query = "?limit=25" if cursor is None else f"?after={cursor}&limit=25"
            page = dm_index(client, "sender", query)
            assert page.status_code == 200, page.text
            body = page.json()
            ids = [entry["dm_id"] for entry in body["dms"]]
            assert ids == sorted(ids)
            for entry in body["dms"]:
                assert set(entry) == _INDEX_FIELDS
                assert entry["peer_member_id"] in peers
                assert entry["retained_message_count"] == 0
                assert entry["latest_message_id"] is None
                assert entry["latest_message_at"] is None
                assert entry["expired_through_message_id"] is None
            if cursor is not None:
                # Every page re-runs the participation check for its own cursor.
                error(dm_index(client, "reader", query), 404, "not_found")
            walked.extend(ids)
            if body["next_after"] is None:
                break
            assert body["next_after"] == ids[-1]
            cursor = body["next_after"]
        assert walked == ordered
        assert len(set(walked)) == len(walked)


def test_dm_index_fails_closed_when_the_caller_loses_access(tmp_path):
    db_path = tmp_path / "team.sqlite3"
    with api(db_path) as client:
        enroll_team(client)
        reader = member(client, "reader")
        first = open_dm(client, "sender", member(client, "target")).json()["dm_id"]
        other = open_dm(client, "sender", reader).json()["dm_id"]
        kept = dm_send(client, "sender", first, "dm-1", "kept private").json()

        # A retired caller loses the index, its own cursor and the direct read.
        assert post(client, "reader", "/members/me/retire").status_code == 200
        error(dm_index(client, "reader"), 401, "unauthorized")
        error(dm_index(client, "reader", f"?after={other}"), 401, "unauthorized")
        error(dm_read(client, "reader", other), 401, "unauthorized")

        # A retired or disabled peer never hides the stored conversation.
        admin(db_path, "disable", "bob")
        error(dm_index(client, "target"), 401, "unauthorized")
        still = {
            entry["dm_id"]: entry
            for entry in dm_index(client, "sender", "?limit=100").json()["dms"]
        }
        assert set(still) == {first, other}
        assert still[first]["retained_message_count"] == 1
        assert still[first]["latest_message_id"] == kept["message_id"]
        assert still[first]["latest_message_at"] == kept["created_at"]
        assert still[other]["peer_member_id"] == reader

        # A disabled account fails closed for the same cursor and a direct read.
        admin(db_path, "disable", "alice")
        error(dm_index(client, "sender"), 401, "unauthorized")
        error(dm_index(client, "sender", f"?after={first}"), 401, "unauthorized")
        error(dm_read(client, "sender", first), 401, "unauthorized")


def test_dm_index_reports_retained_rows_and_legacy_watermarks(tmp_path):
    db_path = tmp_path / "team.sqlite3"
    with api(db_path) as client:
        enroll_team(client)
        sender = member(client, "sender")
        peers = {}
        for label in ("target", "reader", "outsider", "fourth", "fifth"):
            if label not in ("target", "reader"):
                assert enroll(client, label, owner="bob").status_code == 200
            peers[label] = member(client, label)
        expired = open_dm(client, "sender", peers["target"]).json()["dm_id"]
        partly = open_dm(client, "sender", peers["reader"]).json()["dm_id"]
        gone = open_dm(client, "sender", peers["outsider"]).json()["dm_id"]
        untouched = open_dm(client, "sender", peers["fourth"]).json()["dm_id"]
        silent = open_dm(client, "sender", peers["fifth"]).json()["dm_id"]

        old = dm_send(client, "sender", expired, "old", "expired private").json()
        kept = dm_send(client, "target", expired, "kept", "retained private").json()
        dropped = dm_send(client, "sender", partly, "dropped", "dropped private").json()
        survivor = dm_send(client, "reader", partly, "survivor", "kept too").json()
        only = dm_send(client, "sender", gone, "only", "only private").json()
        fresh = dm_send(client, "sender", untouched, "fresh", "never expired").json()
        stored_ids = [
            message["message_id"]
            for message in (old, kept, dropped, survivor, only, fresh)
        ]
        legacy_id = max(stored_ids) + 1

    # A legacy retention state: the expired rows are gone, each watermark
    # records the highest deleted ID, and one retained row has no timestamp.
    with closing(sqlite3.connect(db_path)) as connection, connection:
        expired_ids = (old["message_id"], dropped["message_id"], only["message_id"])
        connection.execute(
            f"DELETE FROM inbox_events WHERE message_id IN ({','.join('?' * 3)})",
            expired_ids,
        )
        connection.execute(
            f"DELETE FROM messages WHERE message_id IN ({','.join('?' * 3)})",
            expired_ids,
        )
        connection.executemany(
            "UPDATE dms SET expired_through_message_id = ? WHERE dm_id = ?",
            [
                (old["message_id"], expired),
                (dropped["message_id"], partly),
                (only["message_id"], gone),
            ],
        )
        connection.execute(
            """
            INSERT INTO messages (
                message_id, room_id, dm_id, sender_member_id, client_message_id,
                text, mention_member_id, created_at
            ) VALUES (?, NULL, ?, ?, 'legacy-null', 'no timestamp', NULL, NULL)
            """,
            (legacy_id, expired, sender),
        )
        connection.execute(
            "UPDATE id_counters SET last_id = ? WHERE counter = 'message_id'",
            (legacy_id,),
        )

    with api(db_path) as client:
        listed = {
            entry["dm_id"]: entry
            for entry in dm_index(client, "sender", "?limit=100").json()["dms"]
        }
        assert listed == {
            expired: {
                "dm_id": expired,
                "peer_member_id": peers["target"],
                "retained_message_count": 2,
                "latest_message_id": legacy_id,
                "latest_message_at": None,
                "expired_through_message_id": old["message_id"],
            },
            partly: {
                "dm_id": partly,
                "peer_member_id": peers["reader"],
                "retained_message_count": 1,
                "latest_message_id": survivor["message_id"],
                "latest_message_at": survivor["created_at"],
                "expired_through_message_id": dropped["message_id"],
            },
            gone: {
                "dm_id": gone,
                "peer_member_id": peers["outsider"],
                "retained_message_count": 0,
                "latest_message_id": None,
                "latest_message_at": None,
                "expired_through_message_id": only["message_id"],
            },
            untouched: {
                "dm_id": untouched,
                "peer_member_id": peers["fourth"],
                "retained_message_count": 1,
                "latest_message_id": fresh["message_id"],
                "latest_message_at": fresh["created_at"],
                "expired_through_message_id": None,
            },
            silent: {
                "dm_id": silent,
                "peer_member_id": peers["fifth"],
                "retained_message_count": 0,
                "latest_message_id": None,
                "latest_message_at": None,
                "expired_through_message_id": None,
            },
        }
        page = dm_index(client, "sender").json()["dms"]
        assert [entry["dm_id"] for entry in page] == sorted(listed)
        # The entry describes retained rows only, exactly like the direct read.
        history = dm_read(client, "sender", expired).json()
        assert [message["message_id"] for message in history["messages"]] == [
            kept["message_id"],
            legacy_id,
        ]
        assert history["expired_through_message_id"] == old["message_id"]
        assert history["messages"][-1]["created_at"] is None
        assert dm_read(client, "sender", gone).json() == {
            "messages": [],
            "expired_through_message_id": only["message_id"],
            "history_truncated": True,
        }
        assert listed == committed_index(db_path, sender)


def test_dm_index_stays_consistent_while_sends_opens_and_cleanup_interleave(tmp_path):
    db_path = tmp_path / "team.sqlite3"
    with api(db_path) as client:
        enroll_team(client)
        sender = member(client, "sender")
        target = member(client, "target")
        reader = member(client, "reader")
        extra = []
        for number in range(4):
            label = f"peer-{number}"
            assert enroll(client, label, owner="bob").status_code == 200
            extra.append(member(client, label))
        main_dm = open_dm(client, "sender", target).json()["dm_id"]
        side_dm = open_dm(client, "sender", reader).json()["dm_id"]
        aged = [
            dm_send(client, "sender", main_dm, "aged-main", "aged private").json(),
            dm_send(client, "target", main_dm, "aged-reply", "aged reply").json(),
            dm_send(client, "sender", side_dm, "aged-side", "aged side").json(),
        ]
    # Only the aged rows are due, so the cleanup batch deletes exactly those.
    with closing(sqlite3.connect(db_path)) as connection, connection:
        connection.execute(
            "UPDATE messages SET created_at = '2020-01-01T00:00:00Z' "
            "WHERE dm_id IS NOT NULL"
        )
    cutoff = datetime(2020, 1, 2, tzinfo=UTC)

    with api(db_path) as client:
        cleaner = Collaboration(db_path, KEYS)
        failures = []

        def send_live():
            sent_ids = []
            for number in range(12):
                response = dm_send(
                    client, "sender", main_dm, f"live-{number}", f"live {number}"
                )
                if response.status_code != 200:
                    failures.append(response.text)
                    continue
                sent_ids.append(response.json()["message_id"])
            return sent_ids

        def open_live():
            opened = []
            for peer in extra:
                response = open_dm(client, "sender", peer)
                if response.status_code != 200:
                    failures.append(response.text)
                    continue
                opened.append(response.json()["dm_id"])
            return opened

        def clean():
            deleted = 0
            for _ in range(8):
                count, more = cleaner.expire_due_dms(cutoff)
                deleted += count
                if not more:
                    break
            return deleted

        def page():
            for _ in range(6):
                cursor, walked = None, []
                while True:
                    query = "?limit=2" if cursor is None else f"?after={cursor}&limit=2"
                    response = dm_index(client, "sender", query)
                    assert response.status_code == 200, response.text
                    body = response.json()
                    ids = [entry["dm_id"] for entry in body["dms"]]
                    assert ids == sorted(ids)
                    assert len(set(ids)) == len(ids)
                    for entry in body["dms"]:
                        assert set(entry) == _INDEX_FIELDS
                        latest = entry["latest_message_id"]
                        watermark = entry["expired_through_message_id"]
                        if entry["retained_message_count"] == 0:
                            assert latest is None
                            assert entry["latest_message_at"] is None
                        else:
                            assert latest is not None
                            assert entry["latest_message_at"] is not None
                        if latest is not None and watermark is not None:
                            assert latest > watermark
                    walked.extend(ids)
                    if body["next_after"] is None:
                        break
                    assert body["next_after"] == ids[-1]
                    cursor = body["next_after"]
                assert walked == sorted(set(walked))

        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = [
                pool.submit(send_live),
                pool.submit(open_live),
                pool.submit(clean),
                pool.submit(page),
            ]
            sent_ids, opened, deleted, _ = [
                future.result(timeout=60) for future in futures
            ]
        assert failures == []
        assert deleted == len(aged)
        assert len(opened) == len(extra)

    # After a restart the values match the committed rows.
    with api(db_path) as client:
        listed = {}
        cursor = None
        while True:
            query = "?limit=100" if cursor is None else f"?after={cursor}&limit=100"
            body = dm_index(client, "sender", query).json()
            listed.update({entry["dm_id"]: entry for entry in body["dms"]})
            if body["next_after"] is None:
                break
            cursor = body["next_after"]
        assert set(listed) == {main_dm, side_dm, *opened}
        assert listed == committed_index(db_path, sender)
        assert listed[main_dm]["retained_message_count"] == len(sent_ids)
        assert listed[main_dm]["latest_message_id"] == max(sent_ids)
        assert listed[main_dm]["expired_through_message_id"] == max(
            aged[0]["message_id"], aged[1]["message_id"]
        )
        assert listed[side_dm] == {
            "dm_id": side_dm,
            "peer_member_id": reader,
            "retained_message_count": 0,
            "latest_message_id": None,
            "latest_message_at": None,
            "expired_through_message_id": aged[2]["message_id"],
        }


def test_dm_index_reads_never_block_the_cleanup_write(tmp_path):
    db_path = tmp_path / "team.sqlite3"
    with api(db_path) as client:
        enroll_team(client, labels=("sender", "target"))
        sender = member(client, "sender")
        target = member(client, "target")
        dm_id = open_dm(client, "sender", target).json()["dm_id"]
        aged = dm_send(client, "sender", dm_id, "aged", "aged private").json()
    with closing(sqlite3.connect(db_path)) as connection, connection:
        connection.execute(
            "UPDATE messages SET created_at = '2020-01-01T00:00:00Z' "
            "WHERE dm_id IS NOT NULL"
        )
    cutoff = datetime(2020, 1, 2, tzinfo=UTC)

    cleaner = Collaboration(db_path, KEYS)
    holder = HeldIndexRead(db_path, KEYS)
    holder.hold = True
    page = {}

    def read_page():
        page["index"] = holder.list_dms(credential("sender"), None, 50)

    reader = Thread(target=read_page, daemon=True)
    reader.start()
    assert holder.inside.wait(timeout=30)
    with ThreadPoolExecutor(max_workers=1) as pool:
        # The cleanup write commits while the index read is still open.
        assert pool.submit(cleaner.expire_due_dms, cutoff).result(timeout=30) == (
            1,
            False,
        )
    holder.release.set()
    reader.join(timeout=30)
    assert not reader.is_alive()
    # The page keeps the snapshot it read and reports the pre-cleanup state.
    assert page["index"] == {
        "dms": [
            {
                "dm_id": dm_id,
                "peer_member_id": target,
                "retained_message_count": 1,
                "latest_message_id": aged["message_id"],
                "latest_message_at": "2020-01-01T00:00:00Z",
                "expired_through_message_id": None,
            }
        ],
        "next_after": None,
    }
    assert committed_index(db_path, sender)[dm_id] == {
        "dm_id": dm_id,
        "peer_member_id": target,
        "retained_message_count": 0,
        "latest_message_id": None,
        "latest_message_at": None,
        "expired_through_message_id": aged["message_id"],
    }
