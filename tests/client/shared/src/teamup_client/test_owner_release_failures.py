"""What the owner is told when a release gets no decision, or its confirmation has ended (#1020).

Contract: the reasons in mcp-client-v1.md ("Wake delivery progress") and the two session
routes in client-console.md. Each case names its finding from the list in #1020. The Server,
the Codex app-server and the Console's reader are stand-ins; no order depends on a pause.
"""

from __future__ import annotations

import asyncio
import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest
from teamup_client import _console
from teamup_client._console import serve_console
from teamup_client._notices import NoticeStore
from teamup_client.ipc import ClientError
from test_console_owner_release_routes import (
    QUERY,
    RELEASE,
    REVIEW,
    SESSION,
    TOKEN,
    Reader,
    connect,
)
from test_delivery import Rig, codex_turn
from test_delivery import wake_history as _wake_history  # noqa: F401  (registered as a fixture below)
from test_owner_release import (
    ReleaseServer,
    block,
    enabled,
    reason,
    release,
    review,
    slot_gone,
)
from test_owner_release_guards import console_session, coordinator, rpc_for

from tests._env import allow


@pytest.fixture
def harness(_wake_history):  # noqa: F811
    """The fake Codex app-server, driver and binding view of ``test_delivery``."""
    return _wake_history


# --- the reason after a refused release ------------------------------------------------------


class AskedServer(ReleaseServer):
    """``before_answer`` runs when the Server is asked whether a mention is complete."""

    before_answer = staticmethod(lambda: None)

    async def request(self, method, path, token, *, query=None, body=None):
        if path.endswith("/completion"):
            self.before_answer()
        return await super().request(method, path, token, query=query, body=body)


def reviewed_release(harness, case):
    """Run ``case`` with a blocked chat whose review the owner has just opened."""

    async def run():
        now = [1000.0]
        with closing(sqlite3.connect(":memory:")) as db:
            rig = enabled(Rig(
                NoticeStore(db), view=harness.view, queue=harness.driver, server=AskedServer(),
                monotonic=lambda: now[0],
            ))
            await block(rig, harness)
            listed = await review(rig)
            assert listed["state"] == "ready" and reason(rig) == "turn_uncertain"
            rig.server.reads.clear()
            await case(rig, listed["token"], now)
            assert rig.server.actions == [] and not slot_gone(rig, harness)

    asyncio.run(run())


def test_an_expired_confirmation_is_not_reported_as_a_failed_completion(harness):
    """F7: the Client itself refuses after 120 seconds. No completion failed, and the Server
    was not even asked."""

    async def case(rig, token, now):
        now[0] += 120
        assert (await release(rig, token))["state"] == "blocked"
        assert rig.server.reads == []
        assert reason(rig) == "turn_uncertain"

    reviewed_release(harness, case)


def test_a_confirmation_withdrawn_between_two_answers_is_not_reported_as_a_failed_completion(harness):
    """F7: the owner's setting changes while the Server answers for the first of two mentions.
    That answer is good, and the second mention is not asked about."""

    async def case(rig, token, now):
        rig.server.before_answer = rig.manager.invalidate_release_reviews
        assert (await release(rig, token))["state"] == "blocked"
        assert rig.server.reads == ["/inbox/30/completion"]
        assert reason(rig) == "turn_uncertain"

    reviewed_release(harness, case)


def test_an_unanswered_completion_check_is_still_reported_as_unconfirmed(harness):
    """F7, the other side: here the Server was asked and the result is unknown."""

    async def case(rig, token, now):
        def lost():
            raise ConnectionError("planted by the test")

        rig.server.before_answer = lost
        try:
            assert (await release(rig, token))["state"] == "blocked"
        except OSError:
            pass  # the Coordinator turns it into the blocked answer
        assert reason(rig) == "handling_pending"

    reviewed_release(harness, case)


# --- no decision from the release ------------------------------------------------------------


class Undecided(Reader):
    """The account check succeeds. Only the release itself comes to no decision."""

    def __init__(self, answers):
        super().__init__()
        self.setting, self.answers = True, answers
        self.go_on = asyncio.Event()

    async def verify_console_account(self, *, include_session_status=False):
        self.calls.append("account check")

    async def codex_release(self, session_id, expected_member, confirmation=None):
        self.calls.append(confirmation)
        if self.answers:
            raise TimeoutError("planted by the test")
        await self.go_on.wait()
        return {"state": "blocked"}


@pytest.mark.parametrize("answers", [True, False], ids=["raises", "never answers"])
def test_a_release_without_a_decision_is_503_although_the_account_check_succeeds(monkeypatch, answers):
    """F31: this Console checks the account before each write, the check succeeds, and the 503
    comes from the release itself. That holds on both session routes."""
    confirmation = {"token": TOKEN, "no_turn_running": True, "responsibility": True}
    if not answers:
        monkeypatch.setattr(_console, "CONSOLE_REQUEST_SECONDS", allow(1))

    async def scenario():
        reader = Undecided(answers)
        async with serve_console(reader, account_checked=True) as endpoint:
            base, secret, client = connect(endpoint)
            try:
                for path, body in ((REVIEW, {}), (RELEASE, confirmation)):
                    answer = await client.post(
                        path, params=QUERY, json=body, timeout=allow(15),
                        headers={"Authorization": "Bearer " + secret, "Origin": base},
                    )
                    assert (answer.status_code, answer.json()) == (503, {"state": "unavailable"}), path
            finally:
                reader.go_on.set()
                await client.aclose()
        assert reader.calls == ["account check", None, "account check", confirmation]

    asyncio.run(scenario())


# --- a release that the queue blocks ---------------------------------------------------------


class Chat(Reader):
    """The Console's reader in front of the real Coordinator, delivery and store."""

    def __init__(self, real, session):
        super().__init__()
        self.real, self.session = real, session

    async def codex_release(self, session_id, expected_member, confirmation=None):
        if confirmation is None:
            return await self.real.console_release_review(self.session.id)
        return await self.real.console_release_chat(self.session.id, **confirmation)


def released_over_http(harness, case):
    """Give ``case`` a blocked chat and the two session routes of a real Console over it."""

    async def run():
        now = [1000.0]
        with closing(sqlite3.connect(":memory:")) as db:
            rig = enabled(Rig(
                NoticeStore(db), view=harness.view, queue=harness.driver, server=AskedServer(),
                monotonic=lambda: now[0],
            ))
            await block(rig, harness)
            session = SimpleNamespace(**{**vars(console_session(rig)), "id": SESSION})
            real, _ = coordinator(rig, session)
            async with serve_console(Chat(real, session), account_checked=True) as endpoint:
                base, secret, client = connect(endpoint)

                async def post(path, body):
                    answer = await client.post(
                        path, params=QUERY, json=body, timeout=allow(30),
                        headers={"Authorization": "Bearer " + secret, "Origin": base},
                    )
                    return answer.status_code, answer.json()

                async def confirm(token):
                    return await post(RELEASE, {
                        "token": token, "no_turn_running": True, "responsibility": True,
                    })

                try:
                    status, listed = await post(REVIEW, {})
                    assert (status, listed["state"]) == (200, "ready")
                    await case(rig, listed["token"], confirm, now)
                finally:
                    await client.aclose()
            assert not slot_gone(rig, harness)

    asyncio.run(run())


class Queue:
    """The driver's queue check. ``found`` is what it finds at the named check of a release:
    the first comes before the completions and the last after them."""

    def __init__(self, monkeypatch, harness, check, found):
        self.check, self.found, self.rig, self.jumped = check, found, None, 0.0
        monkeypatch.setattr(harness.driver, "inspect_queue", self.inspect)

    def start(self, rig):
        """The review is over. From here on, the loop's clock can jump."""
        self.rig, loop = rig, asyncio.get_running_loop()
        clock = loop.time
        loop.time = lambda: clock() + self.jumped

    async def inspect(self, address):
        if self.rig is None:
            return "empty"
        if self.check != ("last" if self.rig.server.handled == {30, 31} else "first"):
            return "empty"
        if self.found == "no answer":
            self.jumped += 5  # the limit of one queue check, not of the whole request
            await asyncio.Event().wait()
        if isinstance(self.found, Exception):
            raise self.found
        return self.found


@pytest.mark.parametrize("check", ["first", "last"])
@pytest.mark.parametrize("found, named", [
    ("pending", "pending"),
    ("unknown", "unknown"),
    (ConnectionError("planted by the test"), "unknown"),
    ("no answer", "unknown"),
], ids=["waiting work", "incomplete", "failed", "no answer in time"])
def test_a_release_that_the_queue_blocks_names_the_queue(monkeypatch, harness, check, found, named):
    """F8: both queue checks of a release name what they found, just as the review does. The
    comparison is exact, so the answer holds no message text and no names either."""
    queue = Queue(monkeypatch, harness, check, found)

    async def case(rig, token, confirm, now):
        queue.start(rig)
        assert await confirm(token) == (409, {"state": "blocked", "released": False, "queue": named})
        # The completions stand after the last check, and none was sent before the first.
        assert rig.server.handled == ({30, 31} if check == "last" else set())

    released_over_http(harness, case)


@pytest.mark.parametrize("refusal", [
    "another confirmation", "old", "used while the queue was blocked", "completion fails",
    "completion check fails", "a turn is running", "the setting is switched off during the check",
])
def test_every_other_refused_release_names_no_queue(monkeypatch, harness, refusal):
    """F8, the other side: the queue isn't the reason, so the answer doesn't mention it."""

    async def case(rig, token, confirm, now):
        def lost():
            raise ClientError("unavailable", "planted by the test")

        if refusal == "another confirmation":
            token = TOKEN
        elif refusal == "old":
            now[0] += 120
        elif refusal == "used while the queue was blocked":
            # The Client still remembers what that check found, but this refusal has another reason.
            harness.queued.append({"id": "item-1", "input": "later work"})
            assert (await confirm(token))[0] == 409
            assert reason(rig) == "queue_pending"
        elif refusal == "completion fails":
            rig.server.after_completion = lost
        elif refusal == "completion check fails":
            rig.server.before_answer = lost
        elif refusal == "a turn is running":
            running = codex_turn("another turn", client_id="other", status="inProgress")
            rpc_for(monkeypatch, turns=[{**running, "itemsView": "full"}, *harness.turns])
        else:
            rig.server.before_answer = rig.manager.invalidate_release_reviews
        assert await confirm(token) == (409, {"state": "blocked", "released": False})

    released_over_http(harness, case)
