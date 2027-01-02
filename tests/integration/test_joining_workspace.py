"""New chats in Workspace, and removing one there (#983, step 2).

Contract: docs/modules/joining.md, "Seeing who joined, and removing a chat", cases R5 and R6. The Server,
the Client with its Console, its command line and the Codex adapter are real. The requests are those of
the page. What the page does with the answers is in console-new-sessions.test.mjs.
"""

import re
import secrets
import time
from contextlib import contextmanager
from threading import Event
from uuid import uuid4

import httpx
import pytest
from teamup_client.ipc import ClientError
from test_adapter_source import PASSWORD
from test_joining_rights_and_removal import (
    PROFILE,
    Chats,
    Refused,
    eventually,
    running,
)
from test_loop import client_is_ready, process, wait_for_start

from tests._old_release import V0_5_3, client_paths, unpack

REMOVE, RETIRE, SEEN = "/api/sessions/remove", "/api/sessions/retire", "/api/sessions/seen"


@pytest.fixture(scope="module")
def release(tmp_path_factory):
    """The unpacked last release, for the case that goes back to the older Client."""
    return unpack(V0_5_3, tmp_path_factory.mktemp("v0.5.3"))


@contextmanager
def older_client(desk, release):
    """The real older Client on the same profile and socket."""
    with process("teamup_client.main", "client/shared/src", ["serve", "--config", desk.dev.config_path], desk.dev.log,
                 home=desk.dev.config_path.parent, prepend=client_paths(release)) as child:
        wait_for_start(lambda: client_is_ready(desk.dev.socket_path, child), child)
        deadline = time.monotonic() + 15
        while True:
            try:
                desk.owner("server_address")
                break
            except ClientError as error:
                assert error.code == "unavailable" and time.monotonic() < deadline, error
                time.sleep(0.05)
        yield

HOW_IT_JOINED = ("joined_by_itself", "joined_at", "folder", "member_name", "member_description")


class Workspace(Chats):
    """The person's device, whose Client shows the local Console."""

    @contextmanager
    def client(self):
        log = self.dev.log
        began = log.stat().st_size if log.exists() else 0
        with process("teamup_client.main", "client/shared/src", ["serve", "--config", self.dev.config_path, "--console"],
                     log, home=self.dev.config_path.parent) as child:
            found = []

            def launched():
                found[:] = re.findall(rb"(http://127\.0\.0\.1:\d+)/#([\w-]{43})", log.read_bytes()[began:])
                return found

            wait_for_start(launched, child)
            (origin, bearer), = ([part.decode() for part in launch] for launch in found)
            log.write_bytes(log.read_bytes().replace(bearer.encode(), b"[redacted]"))  # A failure prints the log.
            with httpx.Client(base_url=origin, headers={"Authorization": f"Bearer {bearer}"}, timeout=21,
                              trust_env=False) as self.page:
                self.origin = origin
                # The Console asks for the sign-in first. The Client starts its work after it.
                signed_in = self.write("/api/login", json={
                    "username": self.dev.config_path.parent.name, "password": PASSWORD})
                assert signed_in.status_code == 200, signed_in.text
                wait_for_start(lambda: client_is_ready(self.dev.socket_path, child), child)
                eventually(lambda: self.page.get("/api/workspace").status_code == 200, "the Console never got ready")
                yield

    def sessions(self):
        answer = self.page.get("/api/workspace")
        assert answer.status_code == 200, answer.text
        return answer.json()["sessions"]

    def shown(self, member):
        """The chat's ID on the page, once the page shows it."""
        found = []

        def there():
            found[:] = [row["id"] for row in self.sessions() if row.get("member_id") == member]
            return found

        eventually(there, "the page never showed the chat")
        return found[0]

    def write(self, path, *, method="POST", origin=None, headers=None, **sent):
        return self.page.request(method, path, headers={"Origin": origin or self.origin, **(headers or {})}, **sent)

    def removes(self, chat_id, **sent):
        return self.write(REMOVE, params={"session": chat_id}, **sent)

    def sees(self, *chat_ids, **sent):
        """What the page sends when it has shown these new rows."""
        return self.write(SEEN, **{"json": {"sessions": list(chat_ids)}} | sent)

    def new(self):
        """The members whose rows are marked as new."""
        return {row["member_id"] for row in self.sessions() if row["new"]}

    def releases(self):
        """The requests that gave a member back to the account."""
        return [path for path, _ in self.relay.posts if path.endswith("/release")]

    def is_out(self, chat):
        for name, arguments in (("list_rooms", {}), ("register", PROFILE)):
            with pytest.raises(Refused) as refused:
                self.tool(chat, name, **arguments)
            assert refused.value.text.startswith("unauthorized")
        assert self.row(chat)["state"] == "rejected"


@pytest.fixture
def desk():
    with running("alice") as (chats,):
        desk = Workspace(chats.dev, chats.relay, chats.server_port)
        desk.start()
        try:
            yield desk
        finally:
            desk.stop()


def assert_removed(answer):
    assert answer.status_code == 200, answer.text
    body = answer.json()
    assert body["state"] == "rejected"
    assert set(body) == {"state", "server_release"}, "the answer is not the one of decide_session"


# R5: what is new


def test_r5_two_chats_are_new_until_the_list_was_opened(desk):
    place = desk.dev.config_path.parent / "release notes"
    place.mkdir()
    first = str(uuid4())
    desk.hook(first, place)  # Codex reports the folder when the chat starts.
    first_member = desk.tool(first, "register", **PROFILE)["member_id"]
    second, second_member = desk.joins(name="Release Lead", description="Leads the release.")
    _, approved = desk.approved(name="Let In")
    ids = {member: desk.shown(member) for member in (first_member, second_member, approved)}

    rows = {row["member_id"]: row for row in desk.sessions()}
    assert {member: row["new"] for member, row in rows.items()} == {
        first_member: True, second_member: True, approved: False}
    for chat, member in ((first, first_member), (second, second_member)):
        told = desk.row(chat)  # The command line's list says the same.
        assert {name: rows[member][name] for name in HOW_IT_JOINED} == {name: told[name] for name in HOW_IT_JOINED}
        assert rows[member]["joined_by_itself"] is True and rows[member]["joined_at"]
    assert rows[first_member]["folder"] == str(place)
    assert rows[second_member]["folder"] is None
    assert rows[second_member]["member_description"] == "Leads the release."
    assert rows[approved]["joined_by_itself"] is False and rows[approved]["joined_at"] is None

    assert desk.new() == {first_member, second_member}, "reading the list alone marked a chat as seen"
    desk.restart()
    for member in ids:
        desk.shown(member)
    assert desk.new() == {first_member, second_member}, "a restart marked a chat as seen"

    answer = desk.sees(ids[first_member], ids[second_member])
    assert (answer.status_code, answer.json()) == (200, {"state": "ready"})
    assert desk.new() == set()
    desk.restart()
    for member in ids:
        desk.shown(member)
    assert desk.new() == set(), "the chats are new again after a restart"
    assert {row["member_id"] for row in desk.sessions() if row["joined_by_itself"]} == {first_member, second_member}


def test_r5_a_chat_that_the_page_never_showed_stays_new(desk):
    """It joined between the page's reading and its opening of the list."""
    _, member = desk.joins()
    shown = desk.shown(member)
    _, later = desk.joins(name="Release Lead")
    desk.shown(later)
    assert desk.sees(shown).status_code == 200
    assert desk.new() == {later}
    assert desk.sees(shown).status_code == 200
    assert desk.new() == {later}


def test_seen_skips_what_it_does_not_know(desk):
    removed, member = desk.joins()
    gone = desk.shown(member)
    desk.remove(removed)
    _, still = desk.joins(name="Release Lead")
    there = desk.shown(still)
    for ids in ([gone], [secrets.token_hex(32)], ["not-an-id"]):
        answer = desk.sees(*ids)
        assert (answer.status_code, answer.json()) == (200, {"state": "ready"})
        assert desk.new() == {still}
    assert desk.sees(secrets.token_hex(32), there, gone).status_code == 200
    assert desk.new() == set()


def test_a_bad_seen_request_marks_nothing(desk):
    _, member = desk.joins()
    row = desk.shown(member)
    good = {"sessions": [row]}
    got = {
        "another origin": desk.write(SEEN, json=good, origin="https://example.com"),
        "no credential": desk.write(SEEN, json=good, headers={"Authorization": ""}),
        "no body": desk.write(SEEN),
        "no list": desk.write(SEEN, json={}),
        "one ID": desk.write(SEEN, json={"sessions": row}),
        "a number in the list": desk.write(SEEN, json={"sessions": [row, 7]}),
        "a read": desk.write(SEEN, method="GET"),
    }
    assert {name: answer.status_code for name, answer in got.items()} == {
        "another origin": 403, "no credential": 401, "no body": 400, "no list": 400, "one ID": 400,
        "a number in the list": 400, "a read": 404}
    assert desk.new() == {member}


# R6


@pytest.mark.parametrize("came_in", ["by itself", "with an approval"])
def test_r6_remove_ends_the_access_and_frees_the_member(desk, came_in):
    chat, member = desk.joins() if came_in == "by itself" else desk.approved()
    other, other_member = desk.joins(name="Release Lead")
    row = desk.shown(member)
    desk.shown(other_member)

    assert_removed(desk.removes(row))

    desk.is_out(chat)
    assert row not in [session["id"] for session in desk.sessions()], "the page still shows it"
    # Its member is free: another chat of the account takes it.
    eventually(lambda: "server_release" not in desk.row(chat), "the member is still held")
    successor = str(uuid4())
    desk.tool(successor, "connect_binding", member_id=member)
    assert desk.member_of(successor) == member
    # Nobody else lost anything, and a new chat of the same app still joins.
    assert desk.member_of(other) == other_member
    desk.joins(name="Next One")


def test_r6_a_removed_chat_stays_out_after_a_restart(desk):
    chat, member = desk.joins()
    assert_removed(desk.removes(desk.shown(member)))
    desk.restart()
    desk.is_out(chat)
    assert member not in [session.get("member_id") for session in desk.sessions()]


def test_r6_a_removed_chat_stays_out_after_an_update(desk, release):
    """The Client goes back to the last release and is updated again, on the same data."""
    chat, member = desk.joins()
    assert_removed(desk.removes(desk.shown(member)))
    desk.stop()
    try:
        with older_client(desk, release):
            pass
    finally:
        desk.start()
    desk.is_out(chat)


def test_a_chat_without_a_member_is_shown_as_new_and_can_be_removed(desk):
    """It was let in with its first call and hasn't registered. It has access, so the person can end it."""
    assert desk.sessions() == [], "an installation without a chat is shown as one"
    chat = str(uuid4())
    with pytest.raises(Refused, match="not_registered"):
        desk.tool(chat, "list_rooms")
    found = []

    def there():
        found[:] = [row["id"] for row in desk.sessions() if row["member_id"] is None]
        return found

    eventually(there, "the page never showed the chat")
    row, = (row for row in desk.sessions() if row["id"] == found[0])
    assert row["new"] is row["joined_by_itself"] is True
    assert row["member_name"] is row["member_description"] is None
    assert_removed(desk.removes(found[0]))
    desk.is_out(chat)


# The route and its refusals


BAD = {
    "another origin": (403, {"origin": "https://example.com"}),
    "no credential": (401, {"headers": {"Authorization": ""}}),
    "another credential": (401, {"headers": {"Authorization": f"Bearer {secrets.token_urlsafe(32)}"}}),
    "a body": (400, {"json": {}}),
    "a room": (400, {"more": {"room": str(uuid4())}}),
    "no session": (400, {"session": None}),
    "no ID": (400, {"session": "not-an-id"}),
    "another member": (409, {"headers": {"X-TeamUp-Expected-Member": str(uuid4())}}),
    "a read": (404, {"method": "GET"}),
}


def test_the_route_refuses_what_retire_refuses(desk):
    """Each bad request names a chat that is there, and it changes nothing. The good one at the end works."""
    chat, member = desk.joins()
    row = desk.shown(member)
    got = {}
    for name, (_, sent) in BAD.items():
        sent = dict(sent)
        session, more = sent.pop("session", row), sent.pop("more", {})
        params = more | ({"session": session} if session else {})
        answers = [desk.write(path, params=params, **sent) for path in (REMOVE, RETIRE)]
        got[name] = [answer.status_code for answer in answers]
        assert desk.member_of(chat) == member, name
    assert got == {name: [status, status] for name, (status, _) in BAD.items()}
    assert_removed(desk.removes(row, headers={"X-TeamUp-Expected-Member": member}))
    desk.is_out(chat)


def test_the_shown_member_is_checked_for_a_chat_that_left_the_list_without_being_removed(desk):
    """Another chat took its member over. The list leaves it out, and it was never removed."""
    chat, member = desk.joins()
    row = desk.shown(member)
    other, _ = desk.approved(name="Release Lead")
    desk.tool(other, "release_binding")
    desk.tool(other, "connect_binding", member_id=member, force=True)
    eventually(lambda: row not in [session["id"] for session in desk.sessions()], "the chat is still listed")
    assert desk.row(chat)["state"] == "displaced"

    answer = desk.removes(row, headers={"X-TeamUp-Expected-Member": str(uuid4())})
    assert answer.status_code == 409, answer.text
    assert desk.row(chat)["state"] == "displaced"
    assert_removed(desk.removes(row))
    desk.is_out(chat)
    assert desk.member_of(other) == member


def test_only_an_unknown_chat_is_not_found(desk):
    chat, member = desk.joins()
    desk.shown(member)
    unknown = desk.removes(secrets.token_hex(32))
    assert (unknown.status_code, unknown.json()) == (404, {"state": "not_found"})
    assert desk.member_of(chat) == member


def test_a_repeat_gets_the_same_answer_and_releases_nothing_again(desk):
    """The first answer was lost, or the person clicked twice. The chat is out either way."""
    chat, member = desk.joins()
    row = desk.shown(member)
    releases = desk.releases
    assert_removed(desk.removes(row))
    assert_removed(desk.removes(row))
    # The Windows app names the member that it shows. Nothing is left to protect, whichever it names.
    for shown in (member, str(uuid4())):
        assert_removed(desk.removes(row, headers={"X-TeamUp-Expected-Member": shown}))
    assert desk.removes(row, origin="https://example.com").status_code == 403
    eventually(lambda: "server_release" not in desk.row(chat), "the member is still held")
    released = releases()
    assert len(released) == 1
    # By now another chat may have the member. A late repeat doesn't take it away.
    successor = str(uuid4())
    desk.tool(successor, "connect_binding", member_id=member)
    assert_removed(desk.removes(row))
    assert desk.member_of(successor) == member
    desk.restart()  # The Client knows its removed chats after a restart too.
    assert_removed(desk.removes(row))
    assert desk.member_of(successor) == member
    assert releases() == released
    desk.is_out(chat)


@pytest.mark.parametrize("first", ["in Workspace", "at the terminal"])
def test_a_repeat_at_the_terminal_leaves_the_running_release_alone(desk, first):
    """The rule belongs to the decision, not to the route. The Server answers the release slowly."""
    chat, member = desk.joins()
    row = desk.shown(member)
    account = f"/v1/account/members/{member}/release"
    desk.relay.held["POST", account] = answer = Event()
    try:
        if first == "in Workspace":
            assert_removed(desk.removes(row))
        else:
            assert desk.command("reject", "ordinary", chat).returncode == 0
        eventually(lambda: desk.releases(), "the Client never released the member")
        again = desk.command("reject", "ordinary", chat)
        assert again.returncode == 0, again.stderr
    finally:
        answer.set()
    eventually(lambda: "server_release" not in desk.row(chat), "the member is still held")
    assert desk.releases() == [account]
    desk.is_out(chat)
