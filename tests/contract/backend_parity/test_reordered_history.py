"""Strict reordered-history regression for the core ordering fix (issue #415, task #30).

This regression joins the gate with the core ordering fix. It must never be
marked skip, xfail or expected-failure.

Evidence. The oracle may derive expected order only from evidence the fixture
itself supplies:

* E1 page position under an explicit newest-first contract flag. The fixture
  declares, per provider, whether the provider contract promises newest-first
  pages. Where the contract is silent, page position is not evidence.
* E2 an explicit provider timestamp, where the provider guarantees one and the
  adapter surfaces it. Slack surfaces `ts` as integer microseconds; a reference
  that is not decimal seconds carries none, so the fixture's synthetic
  references order by E1 alone.
* E3 a continuation boundary: the Mailbox's stored head reference.

Opaque provider references are never compared as timestamps.

Assertions:

* A1 no duplicate rows.
* A2 the head moves only for a row that is newer by the evidence. A row that is
  older by the evidence and arrives after a known boundary is inserted without
  moving the head and is not dropped (late delivery).
* A3 a defined ``history_gap`` or ``invalid_page`` when the evidence is absent
  or contradictory. The row is never silently kept.
* A4 no head regression.

Per provider, what E1 asserts:

* slack: the adapter reads the ``oldest``/``latest`` form, whose contract
  promises newest-first pages, and declares ``contract_newest_first``.
* feishu: the adapter declares ``order none``, so E1 is not evidence. The case
  still holds because the Mailbox stores a row it has already read behind the
  stored head without moving that head, which is the documented best-effort
  behaviour of ``order none``.
* native: the adapter declares ``order none``; the Native cell (issue #459)
  asserts event-ID monotonicity directly on ``NativeInbox.read_changes``, not
  Mailbox ordering evidence.

A2 needs a negative twin, so the case runs both:

* (a) a row that is older by the evidence and arrives after a known boundary.
  It must be inserted without moving the head and must not be dropped.
* (b) a row whose ordering evidence is absent entirely. It must raise the
  defined ``history_gap`` or ``invalid_page`` and must not be silently kept.

The Native variant (`native-reordered_history`, issue #459) is a direct
``NativeInbox.read_changes`` supporting cell, not a Mailbox case: an ascending
page is returned in event-ID order with ``order none`` and no ``ordered_at``; a
reordered or repeated event ID is refused with ``unavailable`` and no partial
changes, and no acknowledgment is sent. It asserts Native event-ID monotonicity,
not ``history_gap`` or ``invalid_page``, and adds no native ordering evidence
kind.
"""

import asyncio
import json
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

import httpx
import pytest
from teamup_client._external import Mailbox
from teamup_client.communication import ProviderError
from teamup_client.providers.feishu import Feishu
from teamup_client.providers.slack import Slack

from .run_matrix import ORDERING_PROVIDERS

CASE = "reordered_history"

ROOM = "bound-room"
SECRET = "synthetic-credential"
AGENT = "pilot"
AUTHOR_A = "00000000-0000-4000-8000-00000000000a"
AUTHOR_B = "00000000-0000-4000-8000-00000000000b"
FEISHU_TOKEN = "/open-apis/auth/v3/tenant_access_token/internal"

# The fixture's own declaration of E1. Where a provider contract is silent, the
# entry stays false and page position is not ordering evidence.
NEWEST_FIRST = {"slack": True, "feishu": False}

BOUNDARY = "b"
LATE = "l"
UNORDERED = "u"


def wire_text(sender, target, body):
    return f"[TeamUp {sender} -> {target}]\n{body}"


def page_rows(provider, rows):
    if provider == "slack":
        return [
            {"type": "message", "ts": ref, "text": text, "bot_id": author}
            for ref, author, text in rows
        ]
    return [
        {
            "message_id": ref,
            "chat_id": ROOM,
            "sender": {"id": author},
            "msg_type": "text",
            "body": {"content": json.dumps({"text": text})},
        }
        for ref, author, text in rows
    ]


def auth_response(provider):
    if provider == "slack":
        return httpx.Response(
            200, json={"ok": True, "team_id": "workspace", "bot_id": "B1"}
        )
    return httpx.Response(
        200, json={"code": 0, "tenant_access_token": "tenant", "expire": 900}
    )


def is_auth_path(provider, path):
    if provider == "slack":
        return path == "/api/auth.test"
    return path == FEISHU_TOKEN


@asynccontextmanager
async def boundary(provider, handler):
    mock = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=mock) as http:
        adapter = (
            Slack(http, SECRET, "workspace", ROOM)
            if provider == "slack"
            else Feishu(http, SECRET, "workspace", ROOM)
        )
        yield SimpleNamespace(room=adapter, room_id=ROOM)


class Pages:
    """Serve one prepared page per read, in order, with no continuation."""

    def __init__(self, provider, pages):
        self.provider = provider
        self.pages = pages
        self.reads = 0

    async def http(self, request):
        path = request.url.path
        if is_auth_path(self.provider, path):
            return auth_response(self.provider)
        page = self.pages[min(self.reads, len(self.pages) - 1)]
        self.reads += 1
        if self.provider == "slack":
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "messages": page,
                    "response_metadata": {"next_cursor": ""},
                },
            )
        return httpx.Response(
            200,
            json={
                "code": 0,
                "data": {"items": page, "has_more": False, "page_token": ""},
            },
        )


def refs_of(mail):
    return [row[1] for row in mail.timeline(limit=50)]


def seq_of(mail, ref):
    return mail.timeline(ref=ref)[0][0]


def head_of(mail):
    row = mail.db.execute("SELECT ref FROM timeline_progress").fetchone()
    return row[0] if row else None


async def check_reordered_history(provider):
    boundary_ref, late_ref, unordered_ref = BOUNDARY, LATE, UNORDERED
    assert NEWEST_FIRST[provider] or provider == "feishu", (
        "E1 is only evidence while the provider contract promises newest-first"
    )

    # (a) Late delivery: the boundary is replayed and an older row follows it.
    pages = Pages(
        provider,
        [
            page_rows(
                provider,
                [(boundary_ref, AUTHOR_A, wire_text("peer", AGENT, "boundary"))],
            ),
            page_rows(
                provider,
                [
                    (boundary_ref, AUTHOR_A, wire_text("peer", AGENT, "boundary")),
                    (late_ref, AUTHOR_B, wire_text("peer", AGENT, "late")),
                ],
            ),
        ],
    )
    async with boundary(provider, pages.http) as at:
        with TemporaryDirectory() as directory:
            mail = Mailbox(
                at.room, Path(directory) / "history", "scope", at.room_id, AGENT
            )
            try:
                await mail.synchronize()
                assert refs_of(mail) == [str(boundary_ref)]
                assert head_of(mail) == str(boundary_ref)

                await mail.synchronize()
                # A1: no duplicate rows.
                assert len(refs_of(mail)) == len(set(refs_of(mail)))
                # A2: the late row is inserted and is not dropped.
                assert str(late_ref) in refs_of(mail)
                # A2: the head moves only for a row that is newer by the evidence.
                assert head_of(mail) == str(boundary_ref)
                # A4: the local sequence is arrival order, not chronological, so
                # the late row's local sequence is greater than the head row's.
                assert seq_of(mail, str(late_ref)) > seq_of(mail, str(boundary_ref))
            finally:
                mail.close()

    # (b) Negative twin: a row whose ordering evidence is absent entirely.
    unordered = Pages(
        provider,
        [
            page_rows(
                provider,
                [(boundary_ref, AUTHOR_A, wire_text("peer", AGENT, "boundary"))],
            ),
            page_rows(
                provider,
                [(unordered_ref, AUTHOR_B, wire_text("peer", AGENT, "unordered"))],
            ),
        ],
    )
    async with boundary(provider, unordered.http) as at:
        with TemporaryDirectory() as directory:
            mail = Mailbox(
                at.room, Path(directory) / "history", "scope", at.room_id, AGENT
            )
            try:
                await mail.synchronize()
                before = refs_of(mail)
                head = head_of(mail)
                with pytest.raises(ProviderError) as refused:
                    await mail.synchronize()
                # A3: a defined refusal, never a silent keep.
                assert refused.value.code in ("history_gap", "invalid_page")
                assert refs_of(mail) == before
                assert head_of(mail) == head
            finally:
                mail.close()


async def exercise(provider, case):
    assert case == CASE
    await check_reordered_history(provider)


@pytest.mark.parametrize("case", [CASE])
@pytest.mark.parametrize("provider", ORDERING_PROVIDERS)
def test_v1(provider, case):
    asyncio.run(exercise(provider, case))
