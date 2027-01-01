"""How a member came in: the Server's record (#983, step 1).

Contract: docs/modules/member-origin.md. Every case goes through the HTTP routes. The database is
opened directly only to back it up and to write to it as an older Server does.

An enrollment without ``origin`` never touches a kind and its answer carries it, so ``kind`` reads
the record that way. A refusal is checked beside a call that must succeed: while the routes do not
exist, a 404 from a missing route must not look like the refusal of a foreign member.
"""

import json
import sqlite3
from base64 import urlsafe_b64encode
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from threading import Barrier, Event
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from teamup_server.collaboration import Collaboration
from teamup_server.gateway import Gateway
from teamup_server.presence import Presence
from test_contract import error

from tests.fixtures.room_visibility import make_main_database as old_release

pytestmark = pytest.mark.usefixtures("quick_password_hash")

PASSWORD = "a sufficiently long password"
KINDS = ("normal", "worker")
RECORD_FIELDS = {"origin", "recorded_at", "cutoff_message_id", "requester_member_id"}
MEMBERS = "/v1/account/members"
WITH_KIND = f"{MEMBERS}?include_origin=true"


def secret(label):
    return urlsafe_b64encode(sha256(label.encode()).digest()).decode().rstrip("=")


STATIC_KEY = secret("static enrollment key")


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


def origin(kind, requester=None):
    """The part of a body that names a kind, as the contract requires it for that kind."""
    if kind == "worker":
        return {"origin": kind, "requester_member_id": requester or str(uuid4())}
    return {"origin": kind}


class World:
    """One Server with two accounts, spoken to over HTTP only."""

    def __init__(self, db, client, store, now):
        self.db, self.client, self.store, self.now = db, client, store, now
        self.account = {}
        self.sent = 0

    def login(self, name, purpose=None, password=PASSWORD):
        response = self.client.post(
            "/v1/auth/login",
            json={"username": name, "password": password} | ({"purpose": purpose} if purpose else {}),
        )
        assert response.status_code == 200, response.text
        return response.json()["access_token"]

    def body(self, label, **fields):
        return {
            "harness_instance_id": "desktop", "session_key": label, "member_token": secret(label),
            "name": "Reviewer", "description": "Reviews changes.", **fields,
        }

    def post(self, path, token, body=None):
        return self.client.post(path, headers=bearer(token), json=body)

    def get(self, path, token):
        response = self.client.get(path, headers=bearer(token))
        assert response.status_code == 200, response.text
        return response.json()

    def enroll(self, label, *, account="alice", **fields):
        """Today's enrollment, which every older Client uses."""
        response = self.post("/v1/members", self.account[account], self.body(label, **fields))
        assert response.status_code == 200, response.text
        return response.json()["member_id"]

    def provision(self, label, *, account="alice", **fields):
        return self.post(MEMBERS, self.account[account], self.body(label, **fields))

    def create(self, label, kind, *, account="alice"):
        """A member of this kind. ``unknown`` comes from today's enrollment."""
        if kind == "unknown":
            return self.enroll(label, account=account)
        response = self.provision(label, account=account, **origin(kind))
        assert response.status_code == 200, f"no member can be created with a kind: {response.text}"
        assert response.json()["origin"] == kind
        assert isinstance(response.json()["cutoff_message_id"], int)
        return response.json()["member_id"]

    def point(self, label, **fields):
        """The stored point of a member with a kind, as the owner reads it."""
        response = self.provision(label, **fields)
        assert response.status_code == 200, f"the record cannot be read: {response.text}"
        return response.json()["cutoff_message_id"]

    def kind(self, label, *, account="alice", **fields):
        response = self.provision(label, account=account, **fields)
        assert response.status_code == 200, f"the record cannot be read: {response.text}"
        return response.json()["origin"]

    def record(self, member, kind, *, account="alice", **fields):
        return self.post(f"{MEMBERS}/{member}/origin", self.account[account], origin(kind) | fields)

    def recorded(self, member, kind="normal", *, account="alice"):
        response = self.record(member, kind, account=account)
        assert response.status_code == 200, f"no kind can be recorded: {response.text}"
        answer = response.json()
        assert answer.keys() == {"member_id", "origin", "recorded_at", "cutoff_message_id"}
        assert (answer["member_id"], answer["origin"]) == (member, kind)
        return answer

    def room(self, *labels):
        """A room of the first member, joined by the others."""
        response = self.post("/v1/rooms", secret(labels[0]), {"name": "Review"})
        assert response.status_code == 200, response.text
        path = f"/v1/rooms/{response.json()['room_id']}"
        for label in labels:
            if label != labels[0]:
                assert self.post(f"{path}/join", secret(label)).status_code == 200
            version = self.get(f"{path}/board", secret(label))["version"]
            if version:
                assert self.post(f"{path}/board/ack", secret(label), {"version": version}).status_code == 200
        return path

    def send(self, path, label, target=None):
        self.sent += 1
        response = self.post(f"{path}/messages", secret(label), {
            "client_message_id": f"message-{self.sent}", "text": "Review this change",
            "mention_member_id": target,
        })
        assert response.status_code == 200, response.text
        return response.json()["message_id"]


@contextmanager
def serve(db, now=None):
    now = now or [datetime(2026, 12, 30, 12, tzinfo=UTC)]
    store = Collaboration(db, {"static-owner": STATIC_KEY}, clock=lambda: now[0])
    try:
        with TestClient(Gateway(store, Presence(store)).app) as client:
            yield World(db, client, store, now)
    finally:
        store.close()


@pytest.fixture
def world(tmp_path):
    with serve(tmp_path / "team.sqlite3") as world:
        for name in ("alice", "bob"):
            world.store.create_account(name, PASSWORD)
            world.account[name] = world.login(name)
        yield world


# Creation


def test_a_session_created_as_normal_is_recorded_as_normal(world):
    member = world.create("session", "normal")
    assert world.kind("session") == "normal"
    assert world.get("/v1/members/me", secret("session"))["member_id"] == member


@pytest.mark.parametrize("requester", ["same account", "other account", "nobody"])
def test_a_worker_is_recorded_as_worker_whoever_asked(world, requester):
    """The requester is checked for its form only, and nothing is said about it."""
    asked_by = {
        "same account": lambda: world.enroll("lead"),
        "other account": lambda: world.enroll("lead", account="bob"),
        "nobody": lambda: str(uuid4()),
    }[requester]()
    created = world.provision("worker", **origin("worker", asked_by))
    assert created.status_code == 200, created.text
    assert created.json()["origin"] == "worker"
    assert asked_by not in created.text
    assert world.kind("worker") == "worker"
    late = world.record(world.enroll("late"), "worker", requester_member_id=asked_by)
    assert late.status_code == 200, late.text
    assert asked_by not in late.text
    assert world.kind("late") == "worker"


def test_an_ordinary_enrollment_is_unknown_whatever_it_is_called(world):
    fields = {"name": "Normal session", "description": "origin: normal. The owner's own session."}
    world.enroll("normal", **fields)
    assert world.kind("normal", **fields) == "unknown"
    response = world.provision("other", **fields)
    assert response.status_code == 200, response.text
    assert response.json()["origin"] == "unknown"


def test_a_new_session_key_makes_a_member_with_its_own_record(world):
    first = world.create("first", "normal")
    second = world.enroll("second")
    assert first != second
    assert (world.kind("first"), world.kind("second")) == ("normal", "unknown")


# Who may write it


@pytest.mark.parametrize("credential", ["own member token", "console session", "static key", "no session"])
def test_only_an_enrollment_session_writes_a_kind(world, credential):
    member = world.enroll("member")
    token = {
        "own member token": lambda: secret("member"),
        "console session": lambda: world.login("alice", "console"),
        "static key": lambda: STATIC_KEY,
        "no session": lambda: secret("nobody"),
    }[credential]()
    for kind in KINDS:
        error(world.post(MEMBERS, token, world.body("child", **origin(kind))), 401, "unauthorized")
        # The sign-in comes first: the answer doesn't tell a member from none, or a good body from a bad one.
        for target in (member, str(uuid4())):
            for body in (origin(kind), {"origin": "launched"}):
                error(world.post(f"{MEMBERS}/{target}/origin", token, body), 401, "unauthorized")
        entry = {"member_id": member, **origin(kind)}
        error(world.post(f"{MEMBERS}/origin", token, {"members": [entry]}), 401, "unauthorized")
    # Nothing was written: the member can still get a kind, and the session is still new.
    assert world.kind("member") == "unknown"
    world.recorded(member)
    assert world.create("child", "worker") != member


@pytest.mark.parametrize("credential", ["own member token", "console session"])
def test_todays_enrollment_refuses_a_member_token_and_a_console_session(world, credential):
    world.enroll("member")
    token = secret("member") if credential == "own member token" else world.login("alice", "console")
    error(world.post("/v1/members", token, world.body("child")), 401, "unauthorized")


def test_a_member_from_a_static_key_stays_unknown(world):
    """No account owns it, so no account session can give it a kind."""
    enrolled = world.post("/v1/members", STATIC_KEY, world.body("static"))
    assert enrolled.status_code == 200, enrolled.text
    assert not enrolled.json().keys() & RECORD_FIELDS
    member = enrolled.json()["member_id"]
    for account in world.account:
        error(world.record(member, "normal", account=account), 404, "not_found")
    world.recorded(world.enroll("control"))


# A session that already has a member


@pytest.mark.parametrize("kind", KINDS)
def test_the_same_kind_and_token_give_the_same_profile(world, kind):
    fields = origin(kind)
    first = world.provision("session", **fields)
    assert first.status_code == 200, first.text
    # Messages came after the kind, so a point that was written again would be another one.
    path = world.room("session")
    world.send(path, "session")
    again = world.provision("session", **fields | {"name": "Another name"})
    assert again.status_code == 200, again.text
    assert again.json() == first.json()
    assert world.kind("session") == kind


@pytest.mark.parametrize("kind", KINDS)
def test_the_same_kind_with_another_token_is_a_conflict(world, kind):
    member = world.create("session", kind)
    other = secret("another token")
    error(world.provision("session", **origin(kind), member_token=other), 409, "conflict")
    assert world.get("/v1/members/me", secret("session"))["member_id"] == member
    error(world.client.get("/v1/members/me", headers=bearer(other)), 401, "unauthorized")
    assert world.kind("session") == kind


@pytest.mark.parametrize("recorded, named", [
    ("normal", "worker"), ("worker", "normal"), ("unknown", "normal"), ("unknown", "worker"),
])
def test_enrolling_again_with_another_kind_is_a_conflict(world, recorded, named):
    world.create("session", recorded)
    error(world.provision("session", **origin(named)), 409, "conflict")
    assert world.kind("session") == recorded


@pytest.mark.parametrize("kind", [*KINDS, "unknown"])
def test_enrolling_again_without_a_kind_leaves_it(world, kind):
    member = world.create("session", kind)
    for _ in range(2):
        response = world.provision("session")
        assert response.status_code == 200, response.text
        assert (response.json()["member_id"], response.json()["origin"]) == (member, kind)


def test_an_older_client_reconnects_as_today(world):
    """It holds today: today's body gives the same member and today's profile again."""
    first = world.post("/v1/members", world.account["alice"], world.body("session"))
    again = world.post("/v1/members", world.account["alice"], world.body("session"))
    assert first.status_code == again.status_code == 200
    assert first.json() == again.json()
    assert first.json().keys() == {"member_id", "role_description", "name", "description", "owner_username"}


@pytest.mark.parametrize("kind", KINDS)
def test_an_older_client_leaves_a_kind_that_is_set(world, kind):
    member = world.create("session", kind)
    again = world.post("/v1/members", world.account["alice"], world.body("session"))
    assert again.status_code == 200, again.text
    assert again.json()["member_id"] == member
    assert not again.json().keys() & RECORD_FIELDS
    assert world.kind("session") == kind


def test_a_retired_session_gets_no_new_member(world):
    world.create("session", "normal")
    assert world.post("/v1/members/me/retire", secret("session")).status_code == 200
    for fields in ({}, origin("normal")):
        error(world.provision("session", **fields), 409, "member_retired")


@pytest.mark.parametrize("how", ["force", "release"])
@pytest.mark.parametrize("kind", [*KINDS, "unknown"])
def test_another_client_takes_the_binding_and_the_kind_stays(world, kind, how):
    member = world.create("session", kind)
    if how == "release":
        response = world.post(
            "/v1/members/me/release", world.account["alice"], {"member_token": secret("session")}
        )
        assert response.status_code == 200, response.text
    # The replaced session sits on another installation, with its own key and token.
    replacement = {"harness_instance_id": "second machine", "session_key": "replacement",
                   "member_token": secret("replacement")}
    taken = world.post(f"{MEMBERS}/{member}/bind", world.account["alice"],
                       replacement | {"force": how == "force"})
    assert taken.status_code == 200, taken.text
    response = world.provision("session", **replacement)
    assert response.status_code == 200, response.text
    assert (response.json()["member_id"], response.json()["origin"]) == (member, kind)
    named = "worker" if kind == "normal" else "normal"
    error(world.provision("session", **replacement, **origin(named)), 409, "conflict")
    assert world.kind("session", **replacement) == kind


# The owner's one-time call


@pytest.mark.parametrize("kind", KINDS)
def test_the_one_time_call_records_an_unknown_member(world, kind):
    member = world.enroll("session")
    before = world.get("/v1/members/me", secret("session"))
    answer = world.recorded(member, kind)
    assert world.point("session") == answer["cutoff_message_id"]
    assert datetime.fromisoformat(answer["recorded_at"]) == world.now[0]
    assert world.kind("session") == kind
    assert world.get("/v1/members/me", secret("session")) == before


def test_an_existing_member_is_unknown_until_the_one_time_call(world):
    member = world.enroll("session")
    for _ in range(2):
        assert world.enroll("session") == member
        assert world.kind("session") == "unknown"
    world.recorded(member)
    assert world.kind("session") == "normal"


def test_a_foreign_member_and_none_at_all_get_the_same_answer(world):
    foreign = world.enroll("foreign", account="bob")
    retired = world.enroll("retired", account="bob")
    recorded = world.create("recorded", "normal", account="bob")
    assert world.post("/v1/members/me/retire", secret("retired")).status_code == 200
    for fields in ({}, {"origin": "launched"}, {"requester_member_id": 7}):
        answers = [world.record(member, "normal", **fields)
                   for member in (str(uuid4()), foreign, retired, recorded)]
        for answer in answers:
            error(answer, 404, "not_found")
            assert answer.json() == answers[0].json()
    assert world.kind("foreign", account="bob") == "unknown"
    world.recorded(foreign, account="bob")


def test_a_retired_member_gets_no_kind(world):
    member = world.enroll("retired")
    world.recorded(world.enroll("control"))
    assert world.post("/v1/members/me/retire", secret("retired")).status_code == 200
    for kind in KINDS:
        error(world.record(member, kind), 409, "member_retired")


def test_a_disabled_account_writes_nothing(world):
    member = world.enroll("session")
    world.recorded(world.enroll("control"))
    world.store.disable_account("alice")
    error(world.record(member, "normal"), 401, "unauthorized")
    entry = {"member_id": member, "origin": "normal"}
    error(world.post(f"{MEMBERS}/origin", world.account["alice"], {"members": [entry]}), 401, "unauthorized")
    error(world.provision("new", origin="normal"), 401, "unauthorized")


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("way", ["created", "recorded"])
def test_a_kind_that_is_set_never_changes(world, kind, way):
    if way == "created":
        member = world.create("session", kind)
    else:
        member = world.enroll("session")
        world.recorded(member, kind)
    for named in KINDS:
        error(world.record(member, named), 409, "conflict")
        assert world.kind("session") == kind


def test_of_two_calls_at_once_one_wins(world):
    for number in range(8):
        label = f"session-{number}"
        member = world.enroll(label)
        start = Barrier(2)

        def call(kind, member=member, start=start):
            start.wait(timeout=30)
            return world.record(member, kind)

        with ThreadPoolExecutor(2) as pool:
            answers = dict(zip(KINDS, pool.map(call, KINDS), strict=True))
        won = [kind for kind, answer in answers.items() if answer.status_code == 200]
        assert len(won) == 1, {kind: answer.text for kind, answer in answers.items()}
        lost, = set(KINDS) - set(won)
        error(answers[lost], 409, "conflict")
        assert world.kind(label) == won[0]


MALFORMED = pytest.mark.parametrize("fields", [
    {"origin": "worker"},
    {"origin": "worker", "requester_member_id": ""},
    {"origin": "normal", "requester_member_id": str(uuid4())},
    {"origin": "unknown"},
    {"origin": "launched"},
    {"requester_member_id": str(uuid4())},
], ids=["worker without requester", "worker with empty requester", "normal with requester", "unknown", "launched",
        "requester without a kind"])


@MALFORMED
def test_a_malformed_kind_is_refused(world, fields):
    member = world.enroll("session")
    error(world.provision("new", **fields), 422, "invalid_request")
    error(world.post(f"{MEMBERS}/{member}/origin", world.account["alice"], fields), 422, "invalid_request")
    assert world.kind("session") == "unknown"
    # Neither call left anything behind.
    world.recorded(member)
    world.create("new", "normal")


@MALFORMED
@pytest.mark.parametrize("route", ["one member", "list"])
def test_the_member_is_checked_before_the_form_of_the_body(world, route, fields):
    """Only a member that can still get a kind hears that the body is wrong."""
    members = {
        "foreign": (world.enroll("foreign", account="bob"), 404, "not_found"),
        "retired": (world.enroll("retired"), 409, "member_retired"),
        "normal": (world.create("normal", "normal"), 409, "conflict"),
        "worker": (world.create("worker", "worker"), 409, "conflict"),
        "unknown": (world.enroll("unknown"), 422, "invalid_request"),
    }
    assert world.post("/v1/members/me/retire", secret("retired")).status_code == 200
    if route == "one member":
        for member, status, code in members.values():
            error(world.post(f"{MEMBERS}/{member}/origin", world.account["alice"], fields), status, code)
    else:
        entries = [{"member_id": member, **fields} for member, _, _ in members.values()]
        response = world.post(f"{MEMBERS}/origin", world.account["alice"], {"members": entries})
        assert response.status_code == 200, response.text
        assert [(row["member_id"], row["status"], row["code"]) for row in response.json()["results"]] == [
            (member, "refused", code) for member, _, code in members.values()]
    assert [world.kind(label) for label in ("normal", "worker", "unknown")] == ["normal", "worker", "unknown"]
    assert world.kind("foreign", account="bob") == "unknown"


def test_a_list_records_the_valid_members_and_answers_for_each(world):
    normal, worker, retired = (world.enroll(label) for label in ("normal", "worker", "retired"))
    known = world.create("known", "worker")
    foreign, incomplete = world.enroll("foreign", account="bob"), world.enroll("incomplete")
    absent = str(uuid4())
    assert world.post("/v1/members/me/retire", secret("retired")).status_code == 200
    entries = [{"member_id": member, **origin(kind)} for member, kind in (
        (foreign, "normal"), (normal, "normal"), (retired, "normal"), (absent, "normal"),
        (known, "normal"), (worker, "worker"),
    )]
    entries.insert(2, {"member_id": incomplete, "origin": "worker"})
    response = world.post(f"{MEMBERS}/origin", world.account["alice"], {"members": entries})
    assert response.status_code == 200, response.text
    results = {row["member_id"]: row for row in response.json()["results"]}
    assert len(response.json()["results"]) == len(entries)
    # As on the single route, a foreign member looks like none at all.
    assert {member: (row["status"], row.get("code")) for member, row in results.items()} == {
        normal: ("recorded", None), worker: ("recorded", None),
        foreign: ("refused", "not_found"), absent: ("refused", "not_found"),
        retired: ("refused", "member_retired"), known: ("refused", "conflict"),
        incomplete: ("refused", "invalid_request"),
    }
    assert world.kind("incomplete") == "unknown"
    assert [world.kind(label) for label in ("normal", "worker", "known")] == ["normal", "worker", "worker"]
    assert world.kind("foreign", account="bob") == "unknown"


@pytest.mark.parametrize("frame", ["no list", "not a list", "empty", "too long", "twice"])
def test_a_list_with_a_wrong_frame_writes_nothing(world, frame):
    member = world.enroll("session")
    entry = {"member_id": member, "origin": "normal"}
    others = [{"member_id": str(uuid4()), "origin": "normal"} for _ in range(100)]
    body = {
        "no list": {}, "not a list": {"members": entry}, "empty": {"members": []},
        "too long": {"members": [entry, *others]}, "twice": {"members": [entry, *others[:2], entry]},
    }[frame]
    error(world.post(f"{MEMBERS}/origin", world.account["alice"], body), 422, "invalid_request")
    assert world.kind("session") == "unknown"
    # A hundred are allowed.
    allowed = world.post(f"{MEMBERS}/origin", world.account["alice"], {"members": [entry, *others[:99]]})
    assert allowed.status_code == 200, allowed.text
    assert [row["status"] for row in allowed.json()["results"]].count("recorded") == 1
    assert world.kind("session") == "normal"


# The point from which a kind counts


def test_the_point_is_zero_on_a_server_without_messages(world):
    assert world.recorded(world.enroll("session"))["cutoff_message_id"] == 0


def test_the_point_is_the_last_message_id_of_the_whole_server(world):
    """Not the member's own messages, and not the event counter, which is ahead here."""
    sender, quiet = world.enroll("sender"), world.enroll("quiet")
    readers = [world.enroll(f"reader-{n}", account="bob") for n in range(3)]
    path = world.room("sender", *(f"reader-{n}" for n in range(3)))
    for reader in readers:
        last = world.send(path, "sender", reader)
    events = world.get("/v1/inbox", secret("reader-2"))["events"]
    assert max(event["event_id"] for event in events) > last
    assert world.recorded(quiet)["cutoff_message_id"] == last
    dm = world.post("/v1/dms", secret("sender"), {"member_id": readers[0]})
    assert dm.status_code == 200, dm.text
    private = world.post(f"/v1/dms/{dm.json()['dm_id']}/messages", secret("sender"),
                         {"client_message_id": "private", "text": "Private"})
    assert private.status_code == 200, private.text
    assert world.recorded(sender)["cutoff_message_id"] == private.json()["message_id"] > last


@pytest.mark.parametrize("kind", KINDS)
def test_the_point_of_a_created_member_stays_where_it_was(world, kind):
    world.enroll("sender")
    path = world.room("sender")
    last = world.send(path, "sender")
    member = world.create("session", kind)
    assert world.point("session") == last
    world.send(path, "sender")
    error(world.record(member, kind), 409, "conflict")
    replacement = {"harness_instance_id": "second machine", "session_key": "replacement",
                   "member_token": secret("replacement")}
    taken = world.post(f"{MEMBERS}/{member}/bind", world.account["alice"], replacement | {"force": True})
    assert taken.status_code == 200, taken.text
    assert world.point("session", **replacement) == last
    assert world.point("session", **replacement, **origin(kind)) == last


def test_expired_messages_do_not_lower_the_point(world):
    world.enroll("sender")
    path = world.room("sender")
    last = [world.send(path, "sender") for _ in range(3)][-1]
    world.now[0] += timedelta(days=30)
    while world.store.expire_due(timedelta(hours=1)).more_due:
        pass
    assert world.get(f"{path}/messages", secret("sender"))["messages"] == []
    assert world.recorded(world.enroll("session"))["cutoff_message_id"] == last


def test_messages_sent_during_the_call_fall_on_one_side_of_the_point(world):
    """What was answered before the call is at or below the point, what is sent after it is above."""
    member = world.enroll("session")
    world.enroll("sender", account="bob")
    path = world.room("sender")
    before = world.send(path, "sender")
    running, stop = Event(), Event()

    def talk():
        sent = []
        while not stop.is_set():
            sent.append(world.send(path, "sender"))
            running.set()
        return sent

    with ThreadPoolExecutor(1) as pool:
        talking = pool.submit(talk)
        try:
            assert running.wait(timeout=30)
            cutoff = world.recorded(member)["cutoff_message_id"]
        finally:
            stop.set()
        during = talking.result(timeout=30)
    after = world.send(path, "sender")
    assert before < during[0] <= cutoff < after
    assert cutoff in during


# An upgraded, older or restored database


def test_every_member_of_an_upgraded_database_is_unknown(tmp_path):
    db = tmp_path / "team.sqlite3"
    recorded = old_release.load(db)
    with serve(db) as world:
        for name in ("alice", "bobby"):
            world.account[name] = world.login(name, password=old_release.PASSWORD)
        old = {"harness_instance_id": "h-alice", "session_key": "s-alice",
               "member_token": old_release.member_token("alice")}
        assert world.kind("alice", **old) == "unknown"
        error(world.provision("alice", **old, **origin("normal")), 409, "conflict")
        assert world.recorded(recorded["members"]["alice"])["cutoff_message_id"] > 0
        assert world.kind("alice", **old) == "normal"
        error(world.record(recorded["members"]["alice"], "normal", account="bobby"), 404, "not_found")
        assert world.create("new", "normal", account="bobby")


def enroll_as_an_older_server(db, like, label):
    """The two statements with which the Server of today writes a new member."""
    member = str(uuid4())
    with closing(sqlite3.connect(db)) as connection, connection:
        owner, = connection.execute("SELECT owner_id FROM members WHERE member_id = ?", (like,)).fetchone()
        connection.execute(
            "INSERT INTO members (member_id, owner_id, harness_instance_id, session_key, "
            "role_description, token_digest, description) VALUES (?, ?, 'desktop', ?, 'Reviewer', ?, ?)",
            (member, owner, label, sha256(sha256(label.encode()).digest()).digest(), "Reviews changes."),
        )
        connection.execute(
            "INSERT INTO member_bindings (member_id, bound, binding_pinned, binding_epoch, "
            "wake_connected, updated_at) VALUES (?, 1, 0, 1, 1, '2026-12-30T12:00:00Z')",
            (member,),
        )
    return member


def test_the_record_survives_an_older_server(world):
    """An older Server refuses a newer schema version and writes only the columns it knows."""
    normal = world.create("session", "normal")
    with closing(sqlite3.connect(world.db)) as connection:
        assert connection.execute("PRAGMA user_version").fetchone() == (20,)
    world.store.close()
    between = enroll_as_an_older_server(world.db, normal, "between")
    with serve(world.db) as later:
        later.account["alice"] = later.login("alice")
        assert (later.kind("session"), later.point("session")) == ("normal", 0)
        assert later.kind("between") == "unknown"
        later.recorded(between)


def test_a_restore_brings_back_the_record_of_the_backup(world, tmp_path):
    world.create("normal", "normal")
    point = world.point("normal")
    unknown = world.enroll("unknown")
    path = world.room("normal")
    last = world.send(path, "normal")
    backup = tmp_path / "backup.sqlite3"
    with closing(sqlite3.connect(world.db)) as live, closing(sqlite3.connect(backup)) as copy:
        live.backup(copy)
    world.send(path, "normal")
    world.recorded(unknown)
    world.enroll("late")
    with serve(backup) as restored:
        restored.account["alice"] = restored.login("alice")
        assert (restored.kind("normal"), restored.point("normal")) == ("normal", point)
        assert restored.kind("unknown") == "unknown"
        error(restored.provision("unknown", **origin("normal")), 409, "conflict")
        # The counter came back with the record.
        assert restored.recorded(unknown)["cutoff_message_id"] == last


# A normal member and a pinned binding never go together


def pinned_and_kind(world, member):
    listed = world.get(WITH_KIND, world.account["alice"])["members"]
    row, = (row for row in listed if row["member_id"] == member)
    return row["binding_pinned"], row["origin"]


SHARED = {"harness_instance_id": "static", "session_key": "every chat", "member_token": secret("every chat"),
          "force": True, "owner_override": True}


def test_a_normal_member_cannot_get_a_pinned_binding(world):
    member = world.create("session", "normal")
    before = world.get("/v1/members/me?include_binding=true", secret("session"))
    error(world.post(f"{MEMBERS}/{member}/bind", world.account["alice"], SHARED | {"binding_pinned": True}),
          409, "normal_member_pinned")
    # Nothing was taken from the session that has it.
    assert world.get("/v1/members/me?include_binding=true", secret("session")) == before
    assert pinned_and_kind(world, member) == (False, "normal")
    # The same takeover without the pin is allowed, and so is a pin on any other member.
    taken = world.post(f"{MEMBERS}/{member}/bind", world.account["alice"], SHARED)
    assert taken.status_code == 200, taken.text
    assert pinned_and_kind(world, member) == (False, "normal")


def test_the_same_session_cannot_pin_its_normal_member(world):
    member = world.create("session", "normal")
    same = {"harness_instance_id": world.body("session")["harness_instance_id"],
            "session_key": world.body("session")["session_key"], "member_token": secret("session")}
    before = seen_by_the_owner(world)
    for force in (False, True):
        error(world.post(f"{MEMBERS}/{member}/bind", world.account["alice"],
                         same | {"binding_pinned": True, "force": force}), 409, "normal_member_pinned")
    assert seen_by_the_owner(world) == before


@pytest.mark.parametrize("kind", ["worker", "unknown"])
def test_another_member_can_get_a_pinned_binding(world, kind):
    member = world.create("session", kind)
    taken = world.post(f"{MEMBERS}/{member}/bind", world.account["alice"], SHARED | {"binding_pinned": True})
    assert taken.status_code == 200, taken.text
    assert pinned_and_kind(world, member) == (True, kind)


@pytest.mark.parametrize("route", ["one member", "list"])
def test_a_member_with_a_pinned_binding_is_not_recorded_as_normal(world, route):
    pinned, free = world.enroll("pinned", binding_pinned=True), world.enroll("free")
    if route == "one member":
        error(world.record(pinned, "normal"), 409, "binding_pinned")
        world.recorded(free)
    else:
        entries = [{"member_id": member, "origin": "normal"} for member in (pinned, free)]
        response = world.post(f"{MEMBERS}/origin", world.account["alice"], {"members": entries})
        assert response.status_code == 200, response.text
        results = {row["member_id"]: (row["status"], row.get("code")) for row in response.json()["results"]}
        assert results == {pinned: ("refused", "binding_pinned"), free: ("recorded", None)}
    assert pinned_and_kind(world, pinned) == (True, "unknown")
    assert pinned_and_kind(world, free) == (False, "normal")


@pytest.mark.parametrize("known", [False, True], ids=["new session", "session with a member"])
def test_no_pinned_member_is_created_as_normal(world, known):
    if known:
        world.create("session", "normal")
    before = world.get(WITH_KIND, world.account["alice"])
    error(world.provision("session", binding_pinned=True, **origin("normal")), 409, "binding_pinned")
    assert world.get(WITH_KIND, world.account["alice"]) == before
    member = world.create("another session", "normal")
    assert pinned_and_kind(world, member) == (False, "normal")


def seen_by_the_owner(world):
    return world.get(WITH_KIND, world.account["alice"]), world.get("/v1/members/me", secret("session"))


@pytest.mark.parametrize("path,code", [("/v1/members", "conflict"), (MEMBERS, "normal_member_pinned")])
def test_enrolling_again_cannot_pin_a_normal_member(world, path, code):
    """An enrollment sets the pin of a member that exists, so it is a way in too.

    A released Client does this by itself for a static binding. It goes on after ``conflict``,
    and any other code would stop every call of that binding.
    """
    member = world.create("session", "normal")
    before = seen_by_the_owner(world)
    changed = world.body("session", binding_pinned=True) | {"description": "Shared by every chat."}
    error(world.post(path, world.account["alice"], changed), 409, code)
    # Not the pin, not the kind, not the profile.
    assert seen_by_the_owner(world) == before
    assert pinned_and_kind(world, member) == (False, "normal")


@pytest.mark.parametrize("fields", [{}, {"binding_pinned": False}], ids=["no pin named", "not pinned"])
@pytest.mark.parametrize("path", ["/v1/members", MEMBERS])
def test_enrolling_again_without_a_pin_stays_as_it_is(world, path, fields):
    member = world.create("session", "normal")
    again = world.post(path, world.account["alice"], world.body("session", **fields))
    assert again.status_code == 200, again.text
    assert again.json()["member_id"] == member
    assert pinned_and_kind(world, member) == (False, "normal")


def test_of_a_pin_and_a_kind_at_once_one_wins(world):
    for number in range(8):
        member = world.enroll(f"session-{number}")
        start = Barrier(2)
        shared = SHARED | {"session_key": f"chat-{number}", "member_token": secret(f"chat-{number}"),
                           "binding_pinned": True}

        def pin(member=member, start=start, shared=shared):
            start.wait(timeout=30)
            return world.post(f"{MEMBERS}/{member}/bind", world.account["alice"], shared)

        def record(member=member, start=start):
            start.wait(timeout=30)
            return world.record(member, "normal")

        with ThreadPoolExecutor(2) as pool:
            answers = [future.result() for future in (pool.submit(pin), pool.submit(record))]
        assert sorted(answer.status_code for answer in answers) == [200, 409], [a.text for a in answers]
        won = answers[0].status_code == 200
        error(answers[won], 409, "binding_pinned" if won else "normal_member_pinned")
        assert pinned_and_kind(world, member) == ((True, "unknown") if won else (False, "normal"))


# Only the owner reads it


def fields_of(value):
    if isinstance(value, dict):
        return set(value).union(*map(fields_of, value.values()))
    if isinstance(value, list):
        return set().union(*map(fields_of, value))
    return set()


def everything_readable(world, path, dm, member):
    """What another account and the member itself read about the member."""
    reads = {}
    for label in ("reader", "session"):
        for name, route in {
            "history": f"{path}/messages", "roster": f"{path}/members", "room": path,
            "found": "/v1/members?q=Reviewer", "inbox": "/v1/inbox",
            "private history": f"/v1/dms/{dm}/messages",
            "own profile": "/v1/members/me?include_owner=true&include_binding=true",
        }.items():
            reads[f"{label}: {name}"] = world.get(route, secret(label))
    # A released Client hands the plain list on to every session, so it shows no kind either.
    reads["owner's list"] = world.get(MEMBERS, world.account["alice"])
    assert member in json.dumps(reads["owner's list"])
    others = world.get(WITH_KIND, world.account["bob"])
    assert member not in json.dumps(others)
    # The other owner reads the kind of the own members there, and of nobody else.
    reads["other owner's list"] = [
        {name: value for name, value in row.items() if name != "origin"} for row in others["members"]]
    assert member in json.dumps(reads["reader: roster"])
    assert reads["reader: history"]["messages"] and reads["reader: private history"]["messages"]
    assert reads["reader: inbox"]["events"]
    return reads


@pytest.fixture
def conversation(world):
    member, reader = world.enroll("session"), world.enroll("reader", account="bob")
    path = world.room("session", "reader")
    world.send(path, "session", reader)
    dm = world.post("/v1/dms", secret("session"), {"member_id": reader}).json()["dm_id"]
    sent = world.post(f"/v1/dms/{dm}/messages", secret("session"),
                      {"client_message_id": "private", "text": "Private"})
    assert sent.status_code == 200, sent.text
    return path, dm, member


def test_nobody_reads_the_record_of_an_unknown_member(world, conversation):
    """It holds today, and it has to stay so."""
    for name, answer in everything_readable(world, *conversation).items():
        assert not fields_of(answer) & RECORD_FIELDS, name


@pytest.mark.parametrize("kind", [*KINDS, "unknown"])
def test_the_owner_reads_the_kind_in_the_own_member_list_when_asking(world, kind):
    before = world.enroll("before")
    member = world.create("session", kind)
    plain = world.get(MEMBERS, world.account["alice"])["members"]
    asked = world.get(WITH_KIND, world.account["alice"])["members"]
    assert {row["member_id"]: row["origin"] for row in asked} == {member: kind, before: "unknown"}
    # Today's answer, key for key, and one more field for the one who asks.
    assert plain == [{name: value for name, value in row.items() if name != "origin"} for row in asked]
    assert plain == world.get(f"{MEMBERS}?include_origin=false", world.account["alice"])["members"]
    for row in plain:
        assert row.keys() == {
            "member_id", "role_description", "owner_username", "name", "description", "bound", "binding_pinned",
            "bound_harness", "bound_session_key", "binding_epoch", "wake_connected", "cooldown_until",
            "cooldown_remaining_seconds",
        }
    for token in (secret("session"), world.login("alice", purpose="console")):
        error(world.client.get(WITH_KIND, headers=bearer(token)), 401, "unauthorized")


@pytest.mark.parametrize("kind", KINDS)
def test_nobody_reads_the_record_of_a_known_member(world, conversation, kind):
    before = everything_readable(world, *conversation)
    world.recorded(conversation[2], kind)
    after = everything_readable(world, *conversation)
    assert after == before
    for name, answer in after.items():
        assert not fields_of(answer) & RECORD_FIELDS, name
