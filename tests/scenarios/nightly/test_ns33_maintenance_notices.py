"""Exercise maintenance notices through real browser Consoles."""

import sys
from datetime import UTC, datetime
from urllib.parse import urlsplit

import pytest

from tests.scenarios._maintenance_notices import (
    IMPACT,
    ROUTE,
    announce,
    maintenance_cli,
    signed_in_consoles,
)
from tests.scenarios._scenario_browser import (
    account_cli,
    browser_page,
    client_console,
    console_login,
)
from tests.scenarios._stack import Server, new_secret, wait_for

BANNER = "#maintenance-notice-banner"
DIALOG = "#maintenance-notice-dialog"
# A Console learns of an outage from its next version poll: up to 5 s until the
# poll, then the Client's VERSION_OBSERVATION_SECONDS, which is 10 s on Windows and
# 2 s elsewhere. Revisit this wait if that budget changes. Windows reports a refused
# loopback connect only after about 2 s, and the Client tries twice, so an answer
# there takes about 4 s.
OUTAGE_SHOWN_MS = 20_000 if sys.platform == "win32" else 8_000


def origin(url):
    target = urlsplit(url)
    return f"{target.scheme}://{target.netloc}"


@pytest.mark.parametrize(
    "outcome, title",
    [
        pytest.param(
            "completed", "Server maintenance completed",
            marks=pytest.mark.scenario("NS-33A", "Planned maintenance completion in open consoles"),
        ),
        pytest.param(
            "rolled_back", "Server update rolled back",
            marks=pytest.mark.scenario("NS-33B", "Planned rollback in open consoles"),
        ),
    ],
)
def test_open_consoles_and_late_reconnect_see_restart_outcome(ws, outcome, title):
    with (
        signed_in_consoles(ws) as (server, (first, first_url), (second, second_url)),
        browser_page(origin(first_url), origin(second_url), redact=(first_url, second_url)) as (page, expect),
    ):
        other = page.context.new_page()
        page.goto(first_url)
        other.goto(second_url)
        expect(page.locator("#stage")).to_be_visible()
        expect(other.locator("#stage")).to_be_visible()
        expect(page.locator(BANNER)).to_be_hidden()
        expect(other.locator(BANNER)).to_be_hidden()

        if outcome == "completed":
            expect(page.locator("#connection")).to_have_text("Live")
            expect(page.locator("#server-version")).not_to_have_text("")
            known_version = page.locator("#server-version").inner_text()
            # A failed /api/versions read is transient: the known version stays visible.
            page.route("**/api/versions", lambda route: route.abort())
            with page.expect_event(
                "requestfailed", lambda request: "/api/versions" in request.url
            ):
                pass
            expect(page.locator("#server-version")).to_have_text(known_version)
            assert page.locator("#connection").inner_text() == "Live"
            page.unroute("**/api/versions")
            # An explicit unavailable answer means no version is confirmed for the current scope.
            page.route(
                "**/api/versions",
                lambda route: route.fulfill(
                    json={"server_state": "unavailable"}, headers={"x-ns33-routed": "1"}
                ),
            )
            with page.expect_response(
                lambda response: "/api/versions" in response.url
                and response.headers.get("x-ns33-routed") == "1"
            ):
                pass
            expect(page.locator("#server-version")).to_have_text("Unavailable")
            page.unroute("**/api/versions")
            expect(page.locator("#server-version")).to_have_text(known_version)
            server.stop()
            expect(other.locator("#connection")).to_have_text(
                "Reconnecting…", timeout=OUTAGE_SHOWN_MS
            )
            expect(other.locator(BANNER)).to_be_hidden()
            expect(other.locator(DIALOG)).to_be_hidden()
            server.start()
            expect(other.locator("#connection")).to_have_text("Client ready")

        pending = announce(server, "deployment")
        for current in (page, other):
            expect(current.locator(DIALOG)).to_be_visible()
            expect(current.locator(DIALOG)).to_contain_text(IMPACT)
            current.locator("#dismiss-maintenance-notice").click()
            expect(current.locator(DIALOG)).to_be_hidden()
            expect(current.locator(BANNER)).to_contain_text(IMPACT)

        starts = datetime.fromisoformat(pending["starts_at"])
        wait_for(
            lambda: datetime.now(UTC) >= starts, server.proc,
            what="announced maintenance start",
        )
        server.stop()
        expect(other.locator("#connection")).to_have_text(
            "Reconnecting…", timeout=OUTAGE_SHOWN_MS
        )
        expect(other.locator(BANNER)).to_be_visible()
        expect(other.locator(DIALOG)).to_be_hidden()
        server.start()
        assert second.get(ROUTE).json()["notice"] == pending

        late = page.context.new_page()
        late.goto(second_url)
        expect(late.locator(DIALOG)).to_be_visible()
        assert second.get(ROUTE).json()["notice"]["outcome"] is None
        server.stop()
        finished = maintenance_cli(server, "finish", "--id", "deployment", "--outcome", outcome)
        server.start()
        for current in (page, other, late):
            expect(current.locator(BANNER)).to_contain_text(title)
            expect(current.locator(DIALOG)).to_be_hidden()

        assert first.get(ROUTE).json()["notice"] == finished
        late.reload()
        expect(late.locator(BANNER)).to_contain_text(title)
        expect(late.locator(DIALOG)).to_be_hidden()


@pytest.mark.scenario("NS-33C", "Workspace disconnect with a healthy version endpoint")
def test_browser_keeps_reconnect_status_when_only_workspace_read_fails(ws):
    password = new_secret()
    server = Server(ws, {})
    account_cli(server, "create", "viewer", password=password)
    server.start()
    with client_console(ws, server, "viewer", bindings=0) as (_, console, url):
        console_login(console, "viewer", password)
        with browser_page(origin(url), redact=(url,)) as (page, expect):
            page.goto(url)
            expect(page.locator("#connection")).to_have_text("Client ready")
            page.route(
                "**/api/workspace",
                lambda route: route.fulfill(status=503, json={"state": "unavailable"}),
            )
            expect(page.locator("#connection")).to_have_text("Reconnecting…")
            page.route(
                "**/api/versions",
                lambda route: route.fulfill(json={"server_state": "ready", "server_version": "9.9.9"}),
            )
            expect(page.locator("#server-version")).to_have_text("9.9.9")
            assert page.locator("#connection").inner_text() == "Reconnecting…"
