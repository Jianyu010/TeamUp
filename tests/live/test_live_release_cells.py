"""The eight RELEASE_V1 cells, both nodes, against a real workspace or tenant.

The case names come from the parity gate, so the live cells and the offline
cells can never drift apart. A cell with no live surface is a recorded gap: it
is skipped with its reason and is never counted as a pass.

A history read walks the provider's room history, and the pacing rule holds
every provider page for one minute, so a busy room makes a reading cell slow.
"""

import asyncio

import pytest

from tests.contract.backend_parity.run_matrix import RELEASE_V1
from tests.live._live_support import compact_stamp, distinct_identity_evidence, scrub

# Cells the live credential path cannot reach. Each one names why.
GAPS = {
    "board_cas": (
        "live gap: the chat path serves no Console, so a board publish has no "
        "live surface"
    ),
    "task_serialization": (
        "live gap: the chat path serves no task tools, so task serialization has "
        "no live surface"
    ),
    "wake_and_invitations": (
        "live gap: wake and invitations need an owner-approved isolated session; "
        "this is the expected gap on Windows (#432) and on macOS unless such a "
        "session exists, and it is never counted as a pass"
    ),
    "secure_private": (
        "live gap: a group-only provider serves no secure private path, so there "
        "is nothing live to read"
    ),
    "migration": (
        "live gap: the chat path holds no authority database, so a migration has "
        "no live surface"
    ),
    "crash_recovery": (
        "live gap: the chat path starts no Client process, so an interrupted run "
        "has no live surface"
    ),
}


async def _identity_and_replay(session, negative):
    """An authenticated post replays once; no send reaches the provider for a forgery.

    The claim is deliberately narrow: no send reaches the provider. The
    Mailbox authorizes before it compares digests, so a forged replay still
    makes an auth call, and this cell claims nothing about provider calls in
    general.
    """
    agent = session.config.agent
    request_id = f"live.replay.{compact_stamp()}"
    if negative:
        first = await session.send(
            target=agent,
            text=f"live harness replay probe {compact_stamp()}",
            request_id=request_id,
        )
        assert "error" not in scrub(first), scrub(first)
        sends = session.recorder.count("send")
        forged = await session.send(
            target=agent,
            text=f"live harness forged probe {compact_stamp()}",
            request_id=request_id,
        )
        assert scrub(forged) == {"error": "conflict"}, scrub(forged)
        # No send reaches the provider: the conflict is decided before any
        # provider send. An auth call is expected and is outside this claim.
        assert session.recorder.count("send") == sends
        return

    text = f"live harness replay probe {compact_stamp()}"
    first = await session.send(target=agent, text=text, request_id=request_id)
    assert "error" not in scrub(first), scrub(first)
    sends = session.recorder.count("send")
    replayed = await session.send(target=agent, text=text, request_id=request_id)
    assert scrub(replayed).get("message_id") == first.get("message_id")
    assert session.recorder.count("send") == sends
    page = await session.read(after=0, limit=25)
    assert "error" not in scrub(page), scrub(page)
    messages = page.get("messages", [])
    row = next((item for item in messages if item.get("text") == text), None)
    assert row is not None, "the provider did not return the probe row"
    assert row.get("claimed_sender") == agent
    author = row.get("provider_author")
    assert isinstance(author, str) and author
    if distinct_identity_evidence(session.state.identity):
        authors = {item.get("provider_author") for item in messages}
        if len(authors) < 2:
            pytest.skip(
                "live gap: authors mode needs two distinct provider authors, and "
                "the credential contract allows exactly one credential variable"
            )


async def _private_denied(session, negative):
    """A private operation is refused, and the refusal reaches no group I/O.

    Admission and direct-message checks are distinct-identity evidence only in
    authors mode; this cell claims nothing about identity in labels mode.
    """
    before = session.recorder.total()
    if not negative:
        probe = await session.send(
            target=session.config.agent,
            text=f"live harness denial probe {compact_stamp()}",
            request_id=f"live.denial.{compact_stamp()}",
        )
        assert "error" not in scrub(probe), scrub(probe)
        before = session.recorder.total()
    refused = await session.operation("open_dm")
    assert scrub(refused) == {"error": "invalid_request"}, scrub(refused)
    assert session.recorder.total() == before


LIVE_CELLS = {
    "identity_and_replay": _identity_and_replay,
    "private_denied": _private_denied,
}


async def _cell(session, case, negative):
    if case in GAPS:
        pytest.skip(GAPS[case])
    await LIVE_CELLS[case](session, negative)


@pytest.mark.parametrize("case", RELEASE_V1)
def test_v1(live_session, case):
    asyncio.run(_cell(live_session, case, negative=False))


@pytest.mark.parametrize("case", RELEASE_V1)
def test_negative(live_session, case):
    asyncio.run(_cell(live_session, case, negative=True))
