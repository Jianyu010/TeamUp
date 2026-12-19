"""Identical mailbox scenarios over simulated Slack and Feishu HTTPS APIs."""

import asyncio
import json

import httpx
import pytest
from teamup_client._external import Mailbox
from teamup_client.communication import ProviderError
from teamup_client.providers.feishu import Feishu
from teamup_client.providers.slack import Slack, _microseconds

ROOM = "private-test"


class Workspace:
    def __init__(self, provider):
        self.provider = provider
        self.rows = []
        self.denied = self.timeout = self.limited = self.loop = False
        self.posts = 0
        self.offline = False

    def handle(self, request):
        slack = self.provider is Slack
        path = request.url.path
        assert request.url.host == ("slack.com" if slack else "open.feishu.cn")
        if path == "/open-apis/auth/v3/tenant_access_token/internal":
            assert json.loads(request.content) == {
                "app_id": "workspace",
                "app_secret": "secret",
            }
            return httpx.Response(
                200, json={"code": 0, "tenant_access_token": "tenant", "expire": 3600}
            )
        assert request.headers["Authorization"] == (
            "Bearer secret" if slack else "Bearer tenant"
        )
        if path == "/api/auth.test":
            assert request.method == "POST"
            return httpx.Response(
                200, json={"ok": True, "team_id": "workspace", "bot_id": "B1"}
            )
        if self.denied:
            return httpx.Response(
                200,
                json={"ok": False, "error": "not_in_channel"}
                if slack
                else {"code": 230002},
            )
        if self.limited:
            return httpx.Response(429)
        if request.method == "POST":
            if self.offline:
                raise httpx.ConnectError("not connected")
            self.posts += 1
            body = json.loads(request.content)
            ref = str(self.posts)
            if slack:
                assert path == "/api/chat.postMessage" and body["channel"] == ROOM
                assert not body["mrkdwn"] and not body["unfurl_links"]
                self.rows.insert(
                    0,
                    {
                        "type": "message",
                        "ts": ref,
                        "text": body["text"],
                        "bot_id": "B1",
                    },
                )
                result = {"ok": True, "channel": ROOM, "ts": ref}
            else:
                assert (
                    path == "/open-apis/im/v1/messages" and body["receive_id"] == ROOM
                )
                assert (
                    request.url.params["receive_id_type"] == "chat_id" and body["uuid"]
                )
                self.rows.insert(
                    0,
                    {
                        "msg_type": "text",
                        "message_id": ref,
                        "chat_id": ROOM,
                        "body": {"content": body["content"]},
                        "sender": {"id": "B1"},
                    },
                )
                result = {"code": 0, "data": {"chat_id": ROOM, "message_id": ref}}
            if self.timeout:
                raise httpx.ReadTimeout("reply lost after commit")
            return httpx.Response(200, json=result)
        query = request.url.params
        assert query["channel" if slack else "container_id"] == ROOM
        assert path == (
            "/api/conversations.history" if slack else "/open-apis/im/v1/messages"
        )
        if slack:
            # Slack walks by `latest` alone and never sends a cursor.
            assert "cursor" not in query
            latest = query.get("latest")
            if self.loop:
                # The repeat mode answers with the boundary row alone.
                page = [row for row in self.rows if row["ts"] == latest] or self.rows[:1]
                cursor = "1"
            else:
                behind = (
                    self.rows
                    if latest is None
                    else [
                        row
                        for row in self.rows
                        if _microseconds(row["ts"]) < _microseconds(latest)
                    ]
                )
                page = behind[:1]
                cursor = "next" if len(behind) > 1 else ""
        else:
            offset = int(query.get("page_token", "0"))
            page = self.rows[offset : offset + 1]
            cursor = (
                "1"
                if self.loop
                else str(offset + 1)
                if len(self.rows) > offset + 1
                else ""
            )
        return httpx.Response(
            200,
            json={
                "ok": True,
                "messages": page,
                "response_metadata": {"next_cursor": cursor},
            }
            if slack
            else {
                "code": 0,
                "data": {"items": page, "page_token": cursor, "has_more": bool(cursor)},
            },
        )


@pytest.fixture(params=[Slack, Feishu], ids=["slack", "feishu"])
def workspace(request):
    return Workspace(request.param)


def run_case(workspace, tmp_path, test):
    async def run():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(workspace.handle)
        ) as client:
            boxes = []

            def open_box(name):
                box = Mailbox(
                    workspace.provider(client, "secret", "workspace", ROOM),
                    tmp_path / f"{name}.sqlite3",
                    name,
                    ROOM,
                    name,
                )
                boxes.append(box)
                return box

            try:
                await test(open_box)
            finally:
                for box in boxes:
                    box.close()

    asyncio.run(run())


def test_addressed_exchange_restart_and_paging(workspace, tmp_path):
    async def case(open_box):
        a, b = open_box("alice"), open_box("bob")
        assert (await b.read())["messages"] == []
        receipt = await a.send("bob", "你好 🌍", "r1")
        assert await a.send("bob", "你好 🌍", "r1") == receipt
        with pytest.raises(ProviderError, match="conflict"):
            await a.send("bob", "changed", "r1")
        assert workspace.posts == 1
        await a.send("carol", "elsewhere", "r2")
        await a.send("bob", "second", "r3")
        page = await b.read(limit=1)
        assert page["messages"] == [
            {
                "sequence": 1,
                "message_id": "1",
                "provider_author": "B1",
                "claimed_sender": "alice",
                "text": "你好 🌍",
            }
        ]
        b.close()
        b = open_box("bob")
        assert (await b.read(page["after"]))["messages"][0]["text"] == "second"
        assert (await b.read(2))["messages"] == []
        await b.send("alice", "done", "r1")
        assert (await a.read())["messages"][0]["text"] == "done"
        workspace.denied = True
        with pytest.raises(ProviderError, match="access_denied"):
            await b.read()

    run_case(workspace, tmp_path, case)


def test_lost_response_does_not_resend_after_restart(workspace, tmp_path):
    async def case(open_box):
        workspace.timeout = True
        for _ in range(2):
            with pytest.raises(ProviderError, match="outcome_unknown"):
                await open_box("alice").send("bob", "once", "id")
        assert workspace.posts == 1
        assert len((await open_box("bob").read())["messages"]) == 1

    run_case(workspace, tmp_path, case)


def test_quota_and_incomplete_history(workspace, tmp_path):
    async def case(open_box):
        a, b = open_box("alice"), open_box("bob")
        workspace.limited = True
        with pytest.raises(ProviderError, match="rate_limited"):
            await a.send("bob", "test", "r")
        workspace.limited = False
        await a.send("bob", "test", "r")
        workspace.loop = True
        with pytest.raises(ProviderError, match="history_gap"):
            await b.read()
        # The stored refusal gates every sync until the owner's single action
        # clears it, so the same code repeats without a provider read.
        with pytest.raises(ProviderError, match="history_gap"):
            await b.read()
        workspace.loop = False
        await b.rebaseline()
        assert (await b.read())["after"] == 1
        workspace.rows.clear()
        with pytest.raises(ProviderError, match="history_gap"):
            await b.read()

    run_case(workspace, tmp_path, case)


def test_known_connect_failure_allows_retry(workspace, tmp_path):
    async def case(open_box):
        a = open_box("alice")
        workspace.offline = True
        with pytest.raises(ProviderError, match="not_sent"):
            await a.send("bob", "hello", "r")
        workspace.offline = False
        assert await a.send("bob", "hello", "r") == {"message_id": "1"}
        assert workspace.posts == 1

    run_case(workspace, tmp_path, case)


@pytest.mark.parametrize("more", [False, True])
def test_slack_null_cursor_never_vetoes_has_more(more):
    """A null cursor is an unusable hint, never a refusal.

    The empty page is refused because it gives no boundary to walk from, not
    because the cursor is null: the same null cursor on a page that carries a
    boundary continues the walk.
    """

    def respond(rows, has_more):
        def handle(request):
            assert request.url.path == "/api/conversations.history"
            # The walk is by `latest` alone: no request ever carries a cursor.
            assert "cursor" not in request.url.params
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "messages": rows,
                    "has_more": has_more,
                    "response_metadata": {"next_cursor": None},
                },
            )

        return handle

    async def case():
        empty = httpx.MockTransport(respond([], more))
        async with httpx.AsyncClient(transport=empty) as http:
            room = Slack(http, "secret", "workspace", ROOM)
            if more:
                # An empty page that advertises more has no boundary to walk
                # from, which is the refusal: the null cursor is not.
                with pytest.raises(ProviderError, match="history_gap"):
                    await room.read_changes(None)
            else:
                assert (await room.read_changes(None)).continuation is None

        boundary = "1700000000.000200"
        rows = [{"type": "message", "ts": boundary, "text": "", "bot_id": "B1"}]
        carried = httpx.MockTransport(respond(rows, True))
        async with httpx.AsyncClient(transport=carried) as http:
            room = Slack(http, "secret", "workspace", ROOM)
            page = await room.read_changes(None)
            # The null cursor never vetoes `has_more` true.
            assert [change.event_id for change in page.changes] == [boundary]
            assert page.continuation == boundary

    asyncio.run(case())


@pytest.mark.parametrize(
    "tag",
    ['<at user_id="all">everyone</at>', "<AT\nuser_id='all'>", "<at\tuser_id='x'>"],
)
def test_feishu_rejects_mentions_before_transport(tag):
    from teamup_client.communication import TextMessage

    def deny(request):
        pytest.fail("mention reached the provider")

    async def case():
        async with httpx.AsyncClient(transport=httpx.MockTransport(deny)) as http:
            room = Feishu(http, "secret", "cli_test", ROOM)
            with pytest.raises(ProviderError, match="invalid_request"):
                await room.send_message(TextMessage(ROOM, "id", tag))

    asyncio.run(case())


@pytest.mark.parametrize(
    "status,code,expected",
    [
        (200, 10003, "invalid_configuration"),
        (400, 10003, "invalid_configuration"),
        (400, 99991400, "rate_limited"),
        (403, 1, "access_denied"),
        (429, 1, "rate_limited"),
        (500, 1, "unavailable"),
    ],
)
def test_feishu_token_rejection_is_distinct_from_outage(status, code, expected):
    def respond(request):
        return httpx.Response(status, json={"code": code})

    async def case():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
            room = Feishu(http, "secret", "cli_test", ROOM)
            with pytest.raises(ProviderError, match=expected):
                await room.authorize()

    asyncio.run(case())


def test_ordinary_comparison_is_not_a_mention(workspace, tmp_path):
    async def case(open_box):
        await open_box("alice").send("bob", "value <at least 2", "compare")
        assert workspace.posts == 1

    run_case(workspace, tmp_path, case)


def test_unexpected_response_decoding_error_keeps_reservation(workspace, tmp_path):
    async def case(open_box):
        box = open_box("alice")
        attempts = 0

        async def malformed(message):
            nonlocal attempts
            attempts += 1
            raise ValueError("unrecognized provider response")

        box.provider.send_message = malformed
        for _ in range(2):
            with pytest.raises(ProviderError, match="outcome_unknown"):
                await box.send("bob", "hello", "r")
        assert attempts == 1

    run_case(workspace, tmp_path, case)


def test_slack_cli_requires_the_paired_app_and_workspace():
    from teamup_client.providers.slack import SlackCLI

    calls = []

    async def run(app, workspace, room, args):
        assert (app, workspace, room) == ("A123456", "T1", "C1")
        assert "--app=A123456" in args and "--token" not in args
        calls.append(args[1])
        return 0, b'{"ok":true,"team_id":"T2","bot_id":"B1"}'

    async def case():
        provider = SlackCLI(run, "A123456", "T1", "C1")
        with pytest.raises(ProviderError, match="access_denied"):
            await provider.authorize()

    asyncio.run(case())
    assert calls == ["auth.test"]


class HistoryWire:
    """Serve prepared provider pages, one per read, over the real adapter."""

    def __init__(self, provider, pages):
        self.provider = provider
        self.pages = pages
        self.reads = 0
        self.requests = []

    def handle(self, request):
        slack = self.provider is Slack
        path = request.url.path
        self.requests.append((request.method, path, dict(request.url.params)))
        if path == "/open-apis/auth/v3/tenant_access_token/internal":
            return httpx.Response(
                200, json={"code": 0, "tenant_access_token": "tenant", "expire": 3600}
            )
        if path == "/api/auth.test":
            return httpx.Response(
                200, json={"ok": True, "team_id": "workspace", "bot_id": "B1"}
            )
        rows, more = self.pages[min(self.reads, len(self.pages) - 1)]
        self.reads += 1
        if slack:
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "messages": rows,
                    "response_metadata": {"next_cursor": "next" if more else ""},
                },
            )
        return httpx.Response(
            200,
            json={
                "code": 0,
                "data": {
                    "items": rows,
                    "page_token": "next" if more else "",
                    "has_more": more,
                },
            },
        )


def provider_rows(provider, rows):
    if provider is Slack:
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


def test_feishu_declares_no_ordering_evidence(tmp_path):
    wire = HistoryWire(
        Feishu, [(provider_rows(Feishu, [("1", "B1", "hello")]), False)]
    )

    async def case():
        async with httpx.AsyncClient(transport=httpx.MockTransport(wire.handle)) as http:
            room = Feishu(http, "secret", "workspace", ROOM)
            page = await room.read_changes(None)
            assert page.order == "none"
            assert [change.ordered_at for change in page.changes] == [None]
            mail = Mailbox(room, tmp_path / "history", "scope", ROOM, "pilot")
            try:
                await mail.synchronize()
                assert mail.status()["ordering"] == "unsupported"
            finally:
                mail.close()

    asyncio.run(case())


def test_slack_reads_the_time_range_form_and_declares_newest_first(tmp_path):
    wire = HistoryWire(
        Slack,
        [(provider_rows(Slack, [("1700000000.000001", "B1", "hello")]), False)],
    )

    async def case():
        async with httpx.AsyncClient(transport=httpx.MockTransport(wire.handle)) as http:
            room = Slack(http, "secret", "workspace", ROOM)
            page = await room.read_changes(None)
            assert page.order == "contract_newest_first"
            assert room.lookback_window == 100
            # Only the `oldest`/`latest` form contracts newest-first pages. The
            # first page omits `latest` and lets Slack apply its own default.
            _, path, params = wire.requests[-1]
            assert path == "/api/conversations.history"
            assert params["oldest"] == "0"
            assert params["inclusive"] == "true"
            assert "latest" not in params
            assert "cursor" not in params
            mail = Mailbox(room, tmp_path / "history", "scope", ROOM, "pilot")
            try:
                await mail.synchronize()
                assert mail.status()["ordering"] == "contract_newest_first"
            finally:
                mail.close()

    asyncio.run(case())


def test_slack_ts_values_that_differ_only_in_the_last_digit_order_as_integers(
    tmp_path,
):
    first, second = "1700000000.000001", "1700000000.000002"
    wire = HistoryWire(
        Slack,
        [
            (
                provider_rows(
                    Slack,
                    [
                        (second, "B1", "[TeamUp other -> pilot]\nsecond"),
                        (first, "B1", "[TeamUp other -> pilot]\nfirst"),
                    ],
                ),
                False,
            )
        ],
    )

    async def case():
        async with httpx.AsyncClient(transport=httpx.MockTransport(wire.handle)) as http:
            room = Slack(http, "secret", "workspace", ROOM)
            page = await room.read_changes(None)
            # Integer microseconds, never a float and never the reference text.
            assert [type(change.ordered_at) for change in page.changes] == [int, int]
            assert [change.ordered_at for change in page.changes] == [
                1700000000000002,
                1700000000000001,
            ]
            mail = Mailbox(room, tmp_path / "history", "scope", ROOM, "pilot")
            try:
                await mail.synchronize()
                assert mail.status()["head"] == second
                assert [row[1] for row in mail.timeline(limit=10)] == [first, second]
            finally:
                mail.close()

    asyncio.run(case())


def test_slack_row_without_a_decimal_ts_carries_no_timestamp(tmp_path):
    wire = HistoryWire(
        Slack, [(provider_rows(Slack, [("not-a-ts", "B1", "hello")]), False)]
    )

    async def case():
        async with httpx.AsyncClient(transport=httpx.MockTransport(wire.handle)) as http:
            room = Slack(http, "secret", "workspace", ROOM)
            page = await room.read_changes(None)
            assert page.order == "contract_newest_first"
            assert [change.ordered_at for change in page.changes] == [None]
            mail = Mailbox(room, tmp_path / "history", "scope", ROOM, "pilot")
            try:
                # A missing timestamp is not an error.
                await mail.synchronize()
                assert mail.status()["refusal"] is None
                assert mail.status()["head"] == "not-a-ts"
            finally:
                mail.close()

    asyncio.run(case())


class BoundaryWire:
    """The Slack inclusive boundary: `latest` at the stored head, `inclusive` true.

    With `latest` set at the stored head and `inclusive` true the provider
    returns the head row itself, which is what the vendor page shows.
    """

    def __init__(self, head, older):
        self.head = head
        self.older = older
        self.requests = []

    def handle(self, request):
        path = request.url.path
        params = dict(request.url.params)
        self.requests.append((request.method, path, params))
        if path == "/api/auth.test":
            return httpx.Response(
                200, json={"ok": True, "team_id": "workspace", "bot_id": "B1"}
            )
        assert path == "/api/conversations.history"
        assert params["oldest"] == "0" and params["inclusive"] == "true"
        # The walk is by `latest` alone: no request carries a cursor.
        assert "cursor" not in params
        continuation = params.get("latest") == self.head
        rows = [
            {"type": "message", "ts": ref, "text": text, "bot_id": "B1"}
            for ref, text in (
                [(self.head, "[TeamUp other -> pilot]\nhead")]
                if not continuation
                else [
                    (self.head, "[TeamUp other -> pilot]\nhead"),
                    (self.older, "[TeamUp other -> pilot]\nolder"),
                ]
            )
        ]
        return httpx.Response(
            200,
            json={
                "ok": True,
                "messages": rows,
                "response_metadata": {
                    "next_cursor": "next" if not continuation else ""
                },
            },
        )


def test_slack_inclusive_boundary_drops_the_head_row(tmp_path):
    head, older = "1700000000.000200", "1700000000.000100"
    wire = BoundaryWire(head, older)

    async def case():
        async with httpx.AsyncClient(transport=httpx.MockTransport(wire.handle)) as http:
            room = Slack(http, "secret", "workspace", ROOM)
            first = await room.read_changes(None)
            assert [change.event_id for change in first.changes] == [head]
            assert "latest" not in wire.requests[-1][2]
            # The continuation read carries `latest` at the boundary the first
            # page ended on, and the provider answers with that row again.
            second = await room.read_changes(first.continuation)
            assert wire.requests[-1][2]["latest"] == head
            assert "cursor" not in wire.requests[-1][2]
            # The adapter drops the boundary row it already delivered.
            assert [change.event_id for change in second.changes] == [older]

            mail = Mailbox(room, tmp_path / "history", "scope", ROOM, "pilot")
            try:
                await mail.synchronize()
                await mail.synchronize()
                refs = [row[1] for row in mail.timeline(limit=10)]
                # The head row is not inserted twice and the head does not move.
                assert refs == [older, head]
                assert refs.count(head) == 1
                assert mail.status()["head"] == head
                assert mail.status()["refusal"] is None
            finally:
                mail.close()

    asyncio.run(case())


def test_slack_walks_three_pages_without_a_cursor(tmp_path):
    """Three pages walked by `latest` alone, with the exact query per page."""
    rows = provider_rows(
        Slack,
        [
            ("1700000000.000300", "B1", "[TeamUp other -> pilot]\nnewest"),
            ("1700000000.000200", "B1", "[TeamUp other -> pilot]\nmiddle"),
            ("1700000000.000100", "B1", "[TeamUp other -> pilot]\noldest"),
        ],
    )

    class Walk:
        """Answer each page by walking `latest`, refusing any cursor."""

        def __init__(self):
            self.queries = []

        def handle(self, request):
            path = request.url.path
            params = dict(request.url.params)
            if path == "/api/auth.test":
                return httpx.Response(
                    200, json={"ok": True, "team_id": "workspace", "bot_id": "B1"}
                )
            assert path == "/api/conversations.history"
            assert "cursor" not in params, "the adapter must never send a cursor"
            self.queries.append(params)
            latest = params.get("latest")
            behind = [
                row
                for row in rows
                if latest is None or _microseconds(row["ts"]) < _microseconds(latest)
            ]
            page = behind[:1]
            # The provider answers inclusively: it returns the boundary row too.
            if latest is not None:
                page = [row for row in rows if row["ts"] == latest] + page
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "messages": page,
                    "has_more": len(behind) > 1,
                    "response_metadata": {"next_cursor": "next" if len(behind) > 1 else ""},
                },
            )

    wire = Walk()

    async def case():
        async with httpx.AsyncClient(transport=httpx.MockTransport(wire.handle)) as http:
            room = Slack(http, "secret", "workspace", ROOM)
            mail = Mailbox(room, tmp_path / "history", "scope", ROOM, "pilot")
            try:
                await mail.synchronize()
                # No gap: the walk read all three pages.
                assert mail.status()["refusal"] is None
                assert [row[1] for row in mail.timeline(limit=10)] == [
                    "1700000000.000100",
                    "1700000000.000200",
                    "1700000000.000300",
                ]
                assert mail.status()["head"] == "1700000000.000300"
            finally:
                mail.close()

            # The exact query per page.
            assert len(wire.queries) == 3
            assert wire.queries[0] == {
                "channel": ROOM,
                "limit": "100",
                "oldest": "0",
                "inclusive": "true",
            }
            for query, boundary in zip(
                wire.queries[1:],
                ["1700000000.000300", "1700000000.000200"],
            ):
                assert query == {
                    "channel": ROOM,
                    "limit": "100",
                    "oldest": "0",
                    "inclusive": "true",
                    "latest": boundary,
                }

    asyncio.run(case())


def test_slack_refuses_a_boundary_only_page_that_makes_no_progress():
    """A page holding only the boundary row cannot continue the walk."""
    boundary = "1700000000.000200"

    def respond(request):
        path = request.url.path
        params = dict(request.url.params)
        if path == "/api/auth.test":
            return httpx.Response(
                200, json={"ok": True, "team_id": "workspace", "bot_id": "B1"}
            )
        assert path == "/api/conversations.history"
        assert "cursor" not in params
        return httpx.Response(
            200,
            json={
                "ok": True,
                "messages": [
                    {"type": "message", "ts": boundary, "text": "", "bot_id": "B1"}
                ],
                "has_more": True,
                "response_metadata": {"next_cursor": "next"},
            },
        )

    async def case():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
            room = Slack(http, "secret", "workspace", ROOM)
            first = await room.read_changes(None)
            assert [change.event_id for change in first.changes] == [boundary]
            # The continuation asks for the rows behind the boundary and the
            # provider answers with the boundary row alone: no progress.
            with pytest.raises(ProviderError, match="history_gap"):
                await room.read_changes(first.continuation)

    asyncio.run(case())


def test_slack_ends_the_walk_on_the_last_page():
    """The last page drops the boundary row and offers no continuation."""
    boundary, older = "1700000000.000200", "1700000000.000100"

    def respond(request):
        path = request.url.path
        params = dict(request.url.params)
        if path == "/api/auth.test":
            return httpx.Response(
                200, json={"ok": True, "team_id": "workspace", "bot_id": "B1"}
            )
        assert path == "/api/conversations.history"
        assert "cursor" not in params
        latest = params.get("latest")
        rows = []
        if latest:
            rows.append(
                {"type": "message", "ts": latest, "text": "", "bot_id": "B1"}
            )
            rows.append({"type": "message", "ts": older, "text": "", "bot_id": "B1"})
        else:
            rows.append(
                {"type": "message", "ts": boundary, "text": "", "bot_id": "B1"}
            )
        return httpx.Response(
            200,
            json={
                "ok": True,
                "messages": rows,
                "has_more": latest is None,
                "response_metadata": {"next_cursor": "next" if latest is None else ""},
            },
        )

    async def case():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
            room = Slack(http, "secret", "workspace", ROOM)
            first = await room.read_changes(None)
            assert [change.event_id for change in first.changes] == [boundary]
            assert first.continuation == boundary
            last = await room.read_changes(first.continuation)
            # The boundary row is dropped and the last page ends the walk.
            assert [change.event_id for change in last.changes] == [older]
            assert last.continuation is None

    asyncio.run(case())


@pytest.mark.parametrize("provider", [Slack, Feishu], ids=["slack", "feishu"])
def test_duplicate_reference_with_a_different_author_rolls_back_the_page(
    tmp_path, provider
):
    hello = "[TeamUp other -> pilot]\nhello"
    wire = HistoryWire(
        provider,
        [
            (provider_rows(provider, [("1", "B1", hello)]), False),
            (
                provider_rows(
                    provider,
                    [("1", "B1", hello), ("1", "B2", hello), ("0", "B1", hello)],
                ),
                False,
            ),
        ],
    )

    async def case():
        async with httpx.AsyncClient(transport=httpx.MockTransport(wire.handle)) as http:
            mail = Mailbox(
                provider(http, "secret", "workspace", ROOM),
                tmp_path / "history",
                "scope",
                ROOM,
                "pilot",
            )
            try:
                await mail.synchronize()
                assert [row[1] for row in mail.timeline(limit=10)] == ["1"]
                with pytest.raises(ProviderError) as refused:
                    await mail.synchronize()
                assert refused.value.code == "duplicate_reference"
                # The whole page rolled back and the cursor is unchanged.
                assert [row[1] for row in mail.timeline(limit=10)] == ["1"]
                assert mail.status()["head"] == "1"
                refusal = mail.status()["refusal"]
                assert refusal["code"] == "duplicate_reference"
                assert refusal["reference"] == "1"
            finally:
                mail.close()

    asyncio.run(case())


@pytest.mark.parametrize("provider", [Slack, Feishu], ids=["slack", "feishu"])
def test_a_page_token_appears_only_on_a_continuation_read(provider):
    """The first read of a scan carries no page token."""
    token = "cursor" if provider is Slack else "page_token"
    wire = HistoryWire(
        provider,
        [
            (provider_rows(provider, [("1700000000.000200", "B1", "newest")]), True),
            (provider_rows(provider, [("1700000000.000100", "B1", "older")]), False),
        ],
    )

    async def case():
        async with httpx.AsyncClient(transport=httpx.MockTransport(wire.handle)) as http:
            room = provider(http, "secret", "workspace", ROOM)
            page = await room.read_changes(None)
            assert token not in wire.requests[-1][2]
            assert [change.event_id for change in page.changes] == [
                "1700000000.000200"
            ]
            continuation = await room.read_changes(page.continuation)
            if provider is Feishu:
                # Feishu still pages by its provider token.
                assert wire.requests[-1][2][token] == "next"
            else:
                # Slack walks by `latest` alone: no request carries a cursor.
                assert token not in wire.requests[-1][2]
                assert wire.requests[-1][2]["latest"] == "1700000000.000200"
            assert [change.event_id for change in continuation.changes] == [
                "1700000000.000100"
            ]

    asyncio.run(case())


# The Slack page decision table of issue #439. Every case runs the real adapter
# over an injected transport boundary and, where the refusal or the head
# matters, the real `Mailbox`.

HEAD = "1700000000.000200"
NEWER = "1700000000.000300"
OLDER = "1700000000.000100"
OLDEST = "1700000000.000050"


def envelope(body):
    """The header the Mailbox needs to store a row."""
    return f"[TeamUp other -> pilot]\n{body}"


def slack_rows(rows):
    """(reference, body) pairs shaped the way Slack returns them."""
    return provider_rows(Slack, [(ref, "B1", envelope(body)) for ref, body in rows])


def slack_payload(rows, **fields):
    """One raw `conversations.history` payload over the given rows."""
    payload = {"ok": True, "messages": slack_rows(rows)}
    payload.update(fields)
    return payload


def full_page(rows=100, start=900):
    """A newest-first page of `rows` rows with strictly decreasing references."""
    return [(f"1700000000.{start - index:06d}", f"row {index}") for index in range(rows)]


class ScriptWire:
    """Serve the scripted raw Slack payloads in read order, repeating the last."""

    def __init__(self, pages):
        self.pages = pages
        self.reads = 0
        self.requests = []

    def handle(self, request):
        path = request.url.path
        params = dict(request.url.params)
        self.requests.append((request.method, path, params))
        if path == "/api/auth.test":
            return httpx.Response(
                200, json={"ok": True, "team_id": "workspace", "bot_id": "B1"}
            )
        assert path == "/api/conversations.history"
        # The walk is by `latest` alone: no request ever carries a cursor.
        assert "cursor" not in params
        payload = self.pages[min(self.reads, len(self.pages) - 1)]
        self.reads += 1
        return httpx.Response(200, json=payload)


async def with_slack(wire, case):
    async with httpx.AsyncClient(transport=httpx.MockTransport(wire.handle)) as http:
        await case(Slack(http, "secret", "workspace", ROOM))


async def with_mailbox(wire, directory, case):
    async with httpx.AsyncClient(transport=httpx.MockTransport(wire.handle)) as http:
        room = Slack(http, "secret", "workspace", ROOM)
        mail = Mailbox(room, directory / "history", "scope", ROOM, "pilot")
        try:
            await case(mail)
        finally:
            mail.close()


def refs_of(mail):
    return [row[1] for row in mail.timeline(limit=500)]


PAGE_SIGNALS = [
    (
        "has_more true with an empty cursor",
        {"has_more": True, "response_metadata": {"next_cursor": ""}},
        "continues",
    ),
    (
        "has_more true with an absent response_metadata",
        {"has_more": True},
        "continues",
    ),
    (
        "has_more true with a null response_metadata",
        {"has_more": True, "response_metadata": None},
        "continues",
    ),
    (
        "has_more true with a non-object response_metadata",
        {"has_more": True, "response_metadata": "not-an-object"},
        "continues",
    ),
    (
        "has_more true with a non-string cursor",
        {"has_more": True, "response_metadata": {"next_cursor": 12345}},
        "continues",
    ),
    (
        "has_more true with a null cursor",
        {"has_more": True, "response_metadata": {"next_cursor": None}},
        "continues",
    ),
    (
        "has_more absent with a cursor hint",
        {"response_metadata": {"next_cursor": "next"}},
        "continues",
    ),
    (
        "has_more null with a cursor hint",
        {"has_more": None, "response_metadata": {"next_cursor": "next"}},
        "continues",
    ),
    (
        "has_more false with a non-empty cursor",
        {"has_more": False, "response_metadata": {"next_cursor": "next"}},
        "ends",
    ),
    (
        "has_more false with an absent response_metadata",
        {"has_more": False},
        "ends",
    ),
    (
        "has_more absent with an empty cursor",
        {"response_metadata": {"next_cursor": ""}},
        "ends",
    ),
    (
        "has_more absent with a null cursor",
        {"response_metadata": {"next_cursor": None}},
        "ends",
    ),
    (
        "has_more absent with a non-string cursor",
        {"response_metadata": {"next_cursor": 12345}},
        "ends",
    ),
    (
        "has_more absent with a blank cursor",
        {"response_metadata": {"next_cursor": "   "}},
        "ends",
    ),
    (
        "has_more absent with no response_metadata",
        {},
        "ends",
    ),
    (
        "has_more null with a null response_metadata",
        {"has_more": None, "response_metadata": None},
        "ends",
    ),
    (
        "has_more is the string true",
        {"has_more": "true"},
        "invalid_page",
    ),
    (
        "has_more is the integer 1",
        {"has_more": 1},
        "invalid_page",
    ),
    (
        "has_more is the integer 0",
        {"has_more": 0},
        "invalid_page",
    ),
    (
        "has_more is the string false",
        {"has_more": "false"},
        "invalid_page",
    ),
]


@pytest.mark.parametrize(
    "label,fields,outcome",
    PAGE_SIGNALS,
    ids=[label for label, _, _ in PAGE_SIGNALS],
)
def test_slack_page_signals_decide_the_walk(label, fields, outcome):
    """The metadata matrix: `has_more` decides, the hints only hint."""
    wire = ScriptWire([slack_payload([(NEWER, "newest"), (HEAD, "head")], **fields)])

    async def case(room):
        if outcome == "invalid_page":
            with pytest.raises(ProviderError) as refused:
                await room.read_changes(None)
            assert refused.value.code == "invalid_page"
            return
        page = await room.read_changes(None)
        assert [change.event_id for change in page.changes] == [NEWER, HEAD]
        assert page.order == "contract_newest_first"
        # The continuation token stays the boundary `ts`, never a cursor.
        assert page.continuation == (HEAD if outcome == "continues" else None)
        # No request ever carries a cursor.
        assert "cursor" not in wire.requests[-1][2]

    asyncio.run(with_slack(wire, case))


def test_slack_full_raw_page_without_signals_continues():
    """A full raw page at the requested limit is treated as more."""
    rows = full_page(100)
    wire = ScriptWire([slack_payload(rows)])

    async def case(room):
        page = await room.read_changes(None)
        assert len(page.changes) == 100
        assert page.continuation == rows[-1][0]
        assert "cursor" not in wire.requests[-1][2]

    asyncio.run(with_slack(wire, case))


def test_slack_short_page_without_signals_ends_the_walk():
    rows = full_page(99)
    wire = ScriptWire([slack_payload(rows)])

    async def case(room):
        page = await room.read_changes(None)
        assert len(page.changes) == 99
        assert page.continuation is None

    asyncio.run(with_slack(wire, case))


def test_slack_cursor_hint_is_never_sent():
    """The cursor-only hint continues the walk and is never stored or sent."""
    wire = ScriptWire(
        [
            slack_payload(
                [(NEWER, "newest"), (HEAD, "head")],
                response_metadata={"next_cursor": "provider-cursor"},
            ),
            slack_payload(
                [(HEAD, "head"), (OLDER, "older")],
                response_metadata={"next_cursor": ""},
            ),
        ]
    )

    async def case(room):
        first = await room.read_changes(None)
        assert first.continuation == HEAD
        second = await room.read_changes(first.continuation)
        # The boundary row the provider returned again is dropped.
        assert [change.event_id for change in second.changes] == [OLDER]
        assert second.continuation is None
        # The continuation read carries the boundary `ts` and no cursor.
        assert wire.requests[-1][2]["latest"] == HEAD
        assert all("cursor" not in params for _, _, params in wire.requests)

    asyncio.run(with_slack(wire, case))


def test_slack_page_advertising_more_needs_a_decimal_boundary():
    """A page advertising more whose last `ts` is not decimal seconds."""
    wire = ScriptWire(
        [
            {
                "ok": True,
                "messages": [
                    {
                        "type": "message",
                        "ts": NEWER,
                        "text": envelope("newest"),
                        "bot_id": "B1",
                    },
                    {
                        "type": "message",
                        "ts": "not-a-ts",
                        "text": envelope("older"),
                        "bot_id": "B1",
                    },
                ],
                "has_more": True,
            }
        ]
    )

    async def case(room):
        with pytest.raises(ProviderError) as refused:
            await room.read_changes(None)
        assert refused.value.code == "invalid_page"
        # The unvalidated reference is never sent as `latest`.
        assert all("latest" not in params for _, _, params in wire.requests)

    asyncio.run(with_slack(wire, case))


def test_slack_terminal_non_decimal_row_is_not_a_refusal():
    """No continuation is required, so the row only carries no timestamp."""
    wire = ScriptWire(
        [
            {
                "ok": True,
                "messages": [
                    {
                        "type": "message",
                        "ts": "not-a-ts",
                        "text": envelope("only"),
                        "bot_id": "B1",
                    }
                ],
                "has_more": False,
            }
        ]
    )

    async def case(room):
        page = await room.read_changes(None)
        assert [change.ordered_at for change in page.changes] == [None]
        assert page.continuation is None

    asyncio.run(with_slack(wire, case))


def test_slack_refuses_an_unvalidated_latest_before_the_request():
    wire = ScriptWire([slack_payload([(NEWER, "newest")])])

    async def case(room):
        with pytest.raises(ProviderError) as refused:
            await room.read_changes("not-a-ts")
        assert refused.value.code == "invalid_page"
        # No request was sent with the unvalidated reference.
        assert wire.requests == []

    asyncio.run(with_slack(wire, case))


def test_slack_walked_ts_that_does_not_advance_is_a_gap():
    wire = ScriptWire(
        [
            slack_payload([(HEAD, "head")], has_more=True),
            slack_payload([(HEAD, "head"), (NEWER, "newer")], has_more=True),
        ]
    )

    async def case(room):
        first = await room.read_changes(None)
        assert first.continuation == HEAD
        # The walked `ts` is not strictly older than the asked boundary.
        with pytest.raises(ProviderError) as refused:
            await room.read_changes(first.continuation)
        assert refused.value.code == "history_gap"

    asyncio.run(with_slack(wire, case))


def test_slack_terminal_page_holding_only_the_boundary_row_ends_the_walk():
    """(c1) The full page continues; the boundary-only page ends the walk."""
    page_one = full_page(99) + [(HEAD, "head")]
    assert len(page_one) == 100
    wire = ScriptWire([slack_payload(page_one), slack_payload([(HEAD, "head")])])

    async def case(room):
        first = await room.read_changes(None)
        assert len(first.changes) == 100
        # The full raw page carries no `has_more` and no cursor hint.
        assert first.continuation == HEAD
        second = await room.read_changes(first.continuation)
        # The repeated boundary row is dropped and the short page ends the walk.
        assert list(second.changes) == []
        assert second.continuation is None
        assert wire.requests[-1][2]["latest"] == HEAD
        assert "cursor" not in wire.requests[-1][2]

    asyncio.run(with_slack(wire, case))


@pytest.mark.parametrize(
    "fields", [{}, {"has_more": False}], ids=["no-signals", "has-more-false"]
)
def test_slack_d1_early_end_without_the_head_is_a_gap(tmp_path, fields):
    """(a) Not more, and the stored head was not seen: `history_gap`."""
    wire = ScriptWire(
        [
            slack_payload([(HEAD, "head")]),
            slack_payload([(NEWER, "newer"), (OLDER, "older")], **fields),
        ]
    )

    async def case(mail):
        await mail.synchronize()
        assert refs_of(mail) == [HEAD]
        with pytest.raises(ProviderError) as refused:
            await mail.synchronize()
        assert refused.value.code == "history_gap"
        # The head and the rows are unchanged: nothing was applied.
        assert refs_of(mail) == [HEAD]
        assert mail.status()["head"] == HEAD
        refusal = mail.status()["refusal"]
        assert refusal["code"] == "history_gap"
        assert refusal["reference"] == HEAD

    asyncio.run(with_mailbox(wire, tmp_path, case))


def test_slack_d1_full_page_without_signals_reaches_the_head(tmp_path):
    """(b) A full page with no signals continues and reaches the head."""
    page_one = full_page(100)
    boundary = page_one[-1][0]
    wire = ScriptWire(
        [
            slack_payload([(HEAD, "head")]),
            slack_payload(page_one),
            slack_payload([(boundary, "boundary"), (HEAD, "head")]),
        ]
    )

    async def case(mail):
        await mail.synchronize()
        assert refs_of(mail) == [HEAD]
        await mail.synchronize()
        assert mail.status()["refusal"] is None
        refs = refs_of(mail)
        assert len(refs) == 101
        assert len(set(refs)) == 101
        assert refs.count(HEAD) == 1
        assert mail.status()["head"] == page_one[0][0]

    asyncio.run(with_mailbox(wire, tmp_path, case))


def test_slack_d1_terminal_boundary_only_page_after_a_full_page(tmp_path):
    """(c1) The walk ends on the boundary-only page and the head was seen."""
    page_one = full_page(99) + [(HEAD, "head")]
    wire = ScriptWire(
        [
            slack_payload([(HEAD, "head")]),
            slack_payload(page_one),
            slack_payload([(HEAD, "head")]),
        ]
    )

    async def case(mail):
        await mail.synchronize()
        assert refs_of(mail) == [HEAD]
        await mail.synchronize()
        assert mail.status()["refusal"] is None
        refs = refs_of(mail)
        assert len(refs) == 100
        assert len(set(refs)) == 100
        # The boundary row the provider returned again is not stored twice.
        assert refs.count(HEAD) == 1
        assert mail.status()["head"] == page_one[0][0]

    asyncio.run(with_mailbox(wire, tmp_path, case))


def test_slack_d1_terminal_boundary_only_page_without_the_head_is_a_gap(tmp_path):
    """(c1) The same terminal page with the stored head never seen."""
    page_one = full_page(100)
    boundary = page_one[-1][0]
    wire = ScriptWire(
        [
            slack_payload([(HEAD, "head")]),
            slack_payload(page_one),
            slack_payload([(boundary, "boundary")]),
        ]
    )

    async def case(mail):
        await mail.synchronize()
        before = refs_of(mail)
        assert before == [HEAD]
        with pytest.raises(ProviderError) as refused:
            await mail.synchronize()
        assert refused.value.code == "history_gap"
        # The head and the rows are unchanged: no partial insert.
        assert refs_of(mail) == before
        assert mail.status()["head"] == HEAD
        assert mail.status()["refusal"]["reference"] == HEAD

    asyncio.run(with_mailbox(wire, tmp_path, case))


def test_slack_boundary_only_page_at_the_limit_is_no_progress(monkeypatch):
    """(c2) at the adapter: the full-page inference calls the page more.

    A raw page at the requested limit holding only the repeated boundary row is
    a boundary-only page advertising more, so it is no progress and never a
    silent continuation.
    """
    monkeypatch.setattr("teamup_client.providers.slack._LIMIT", 1)
    wire = ScriptWire([slack_payload([(NEWER, "newer")])])

    async def case(room):
        first = await room.read_changes(None)
        assert first.continuation == NEWER
        with pytest.raises(ProviderError) as refused:
            await room.read_changes(first.continuation)
        assert refused.value.code == "history_gap"
        # The fixture really ran at a requested limit of one row.
        assert wire.requests[-1][2]["limit"] == "1"

    asyncio.run(with_slack(wire, case))


def test_slack_d1_boundary_only_page_at_the_limit_is_no_progress(tmp_path, monkeypatch):
    """(c2) A raw page at the requested limit holding only the boundary row.

    The full-page inference calls it more, so the case pins that it never
    becomes a silent continuation: it is a boundary-only page advertising more,
    which is no progress.
    """
    monkeypatch.setattr("teamup_client.providers.slack._LIMIT", 1)
    wire = ScriptWire(
        [
            slack_payload([(HEAD, "head")]),
            slack_payload([]),
            slack_payload([(NEWER, "newer")]),
            slack_payload([(NEWER, "newer")]),
        ]
    )

    async def case(mail):
        await mail.synchronize()
        assert refs_of(mail) == [HEAD]
        with pytest.raises(ProviderError) as refused:
            await mail.synchronize()
        assert refused.value.code == "history_gap"
        # The head and the rows are unchanged and nothing was partially applied.
        assert refs_of(mail) == [HEAD]
        assert mail.status()["head"] == HEAD
        refusal = mail.status()["refusal"]
        assert refusal["code"] == "history_gap"
        # The fixture really ran at a requested limit of one row.
        assert wire.requests[-1][2]["limit"] == "1"

    asyncio.run(with_mailbox(wire, tmp_path, case))


def test_slack_page_two_drops_the_repeated_boundary_row(tmp_path):
    wire = ScriptWire(
        [
            slack_payload([(NEWER, "newest"), (HEAD, "head")], has_more=True),
            slack_payload(
                [(HEAD, "head"), (OLDER, "older"), (OLDEST, "oldest")], has_more=False
            ),
        ]
    )

    async def case(mail):
        await mail.synchronize()
        refs = refs_of(mail)
        # The boundary row the provider returned again is dropped, so it is
        # stored exactly once and the rows behind it are stored once each.
        assert refs == [OLDEST, OLDER, HEAD, NEWER]
        assert refs.count(HEAD) == 1
        assert mail.status()["refusal"] is None

    asyncio.run(with_mailbox(wire, tmp_path, case))


def test_slack_failure_leaves_the_head_and_the_rows_unchanged(tmp_path):
    wire = ScriptWire(
        [
            slack_payload([(HEAD, "head")]),
            slack_payload([(NEWER, "newer")], has_more="true"),
        ]
    )

    async def case(mail):
        await mail.synchronize()
        before = refs_of(mail)
        assert before == [HEAD]
        with pytest.raises(ProviderError) as refused:
            await mail.synchronize()
        assert refused.value.code == "invalid_page"
        # Nothing was applied and the head did not move.
        assert refs_of(mail) == before
        assert mail.status()["head"] == HEAD
        assert mail.status()["refusal"]["code"] == "invalid_page"

    asyncio.run(with_mailbox(wire, tmp_path, case))
