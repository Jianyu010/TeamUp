"""What the owner is told when a release gets no decision, or its confirmation has ended (#1020).

Contract: the reasons in mcp-client-v1.md ("Wake delivery progress") and the two session
routes in client-console.md. Each case names its finding from the list in #1020. The Server,
the Codex app-server and the Console's reader are stand-ins; no order depends on a pause.
"""

from __future__ import annotations

import asyncio
import sqlite3
from contextlib import closing

import pytest
from teamup_client import _console
from teamup_client._console import serve_console
from teamup_client._notices import NoticeStore
from test_console_owner_release_routes import (
    QUERY,
    RELEASE,
    REVIEW,
    TOKEN,
    Reader,
    connect,
)
from test_delivery import Rig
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
