"""The Slack page boundary at the contract boundary (#439).

The fake wire in `authority_peers` serves the provider's own reference shape,
so no fixture in this folder drives the refusal for a page that offers more
rows behind a reference the walk could never send as `latest`. This module
keeps that rule covered here and pins the reference shape the wire serves, so
the walk behind a full page stays exercisable.
"""

import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
import pytest
from teamup_client.communication import ProviderError
from teamup_client.providers.slack import Slack

from .authority_peers import Wire

WORKSPACE = "TTEAMUP"
CHANNEL = "CTEAMUP"
BOT = "BTEAMUP"


def slack_page(rows, **fields):
    """One raw `conversations.history` page of `(ts, text)` rows."""
    payload = {
        "ok": True,
        "messages": [
            {"type": "message", "ts": ref, "bot_id": BOT, "text": text}
            for ref, text in rows
        ],
    }
    payload.update(fields)
    return payload


def test_a_page_offering_more_needs_a_decimal_boundary():
    """A page offering more behind a non-decimal `ts` is a malformed page."""
    requests = []

    async def handler(request):
        requests.append(dict(request.url.params))
        return httpx.Response(
            200,
            json=slack_page(
                [("1700000000.000002", "newest"), ("not-a-ts", "older")],
                has_more=True,
                response_metadata={"next_cursor": "older"},
            ),
        )

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            room = Slack(http, "synthetic", WORKSPACE, CHANNEL)
            with pytest.raises(ProviderError) as refused:
                await room.read_changes(None)
            assert refused.value.code == "invalid_page"

    asyncio.run(exercise())
    # The unvalidated reference is never sent as `latest`, and the walk is by
    # `latest` alone: no request carries a cursor. The refusal happens on the
    # first page, so no second request follows it.
    assert requests
    assert len(requests) == 1
    assert all("latest" not in params for params in requests)
    assert all("cursor" not in params for params in requests)


def test_the_fake_slack_wire_serves_decimal_timestamps():
    """The wire's rows carry a sortable `ts`, so the walk can continue."""
    with TemporaryDirectory() as directory:
        wire = Wire("slack", Path(directory))
        for index in range(101):
            wire.inject(f"row {index}", author="human")

        async def exercise():
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(wire.http)
            ) as http:
                return await wire.transport(http).read_changes(None)

        page = asyncio.run(exercise())
        # Newest first, at the adapter's real page size of 100 rows.
        assert [change.text for change in page.changes] == [
            f"row {index}" for index in range(100, 0, -1)
        ]
        assert page.order == "contract_newest_first"
        # The continuation is the boundary `ts`, and the page offers more.
        assert page.continuation == page.changes[-1].event_id
        assert all(type(change.ordered_at) is int for change in page.changes)
