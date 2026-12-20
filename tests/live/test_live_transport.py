"""Live transport evidence for ``send``, and the recorded gap for ``addressed``.

``send`` is exercised against the real provider the credential variables name.
``addressed`` has no live path yet, so it is recorded as a gap and never as a
pass.
"""

import asyncio

import pytest

from tests.live._live_support import compact_stamp, scrub


@pytest.mark.live
def test_send(live_session):
    """One real send reaches the provider and returns a receipt."""
    agent = live_session.config.agent
    result = asyncio.run(
        live_session.send(
            target=agent,
            text=f"live harness send probe {compact_stamp()}",
            request_id=f"live.send.{compact_stamp()}",
        )
    )
    assert "error" not in scrub(result), scrub(result)
    assert isinstance(result.get("message_id"), str)
    assert live_session.recorder.count("send") == 1
    assert live_session.recorder.stop is None


@pytest.mark.live
def test_addressed(live_session):
    """Addressed delivery cannot be exercised against a real provider yet.

    The chat composition root exposes no addressed send, and every group-only
    provider refuses one before any I/O, so there is nothing live to observe.
    The cell stays a gap until a provider can carry one.
    """
    pytest.skip(
        "live gap: addressed has no live path; the chat composition root exposes "
        "no addressed send and every group-only provider refuses one before any I/O"
    )
