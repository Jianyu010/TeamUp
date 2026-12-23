"""What a browser scenario's failure message shows, checked without a browser."""

import sys
from contextlib import nullcontext
from types import ModuleType, SimpleNamespace

import pytest

from tests.scenarios._scenario_browser import browser_page
from tests.scenarios._stack import WaitTimeout


class BrowserError(Exception):
    """Stands in for ``playwright.sync_api.Error``."""


class BrowserTimeout(BrowserError):
    """Stands in for ``playwright.sync_api.TimeoutError``."""


class Page:
    def __init__(self):
        self.handlers = {}

    def on(self, event, handler):
        self.handlers[event] = handler

    def set_default_timeout(self, timeout):
        pass


@pytest.fixture
def browser(monkeypatch):
    """A browser that opens ``page``, or fails to when ``fails`` is set."""
    state = SimpleNamespace(page=Page(), fails=None, closed=False)

    def new_page():
        if state.fails:
            raise state.fails
        return state.page

    def close():
        state.closed = True

    context = SimpleNamespace(route=lambda *_: None, new_page=new_page)
    opened = SimpleNamespace(new_context=lambda **_: context, close=close)
    playwright = SimpleNamespace(chromium=SimpleNamespace(launch=lambda **_: opened))
    sync_api = ModuleType("playwright.sync_api")
    sync_api.Error = BrowserError
    sync_api.TimeoutError = BrowserTimeout
    sync_api.sync_playwright = lambda: nullcontext(playwright)
    sync_api.expect = SimpleNamespace(set_options=lambda **_: None)
    package = ModuleType("playwright")
    package.sync_api = sync_api
    monkeypatch.setitem(sys.modules, "playwright", package)
    monkeypatch.setitem(sys.modules, "playwright.sync_api", sync_api)
    return state


def test_a_page_that_never_opens_reports_its_own_redacted_error(browser):
    browser.fails = BrowserError("could not open the page for hunter2")
    with (
        pytest.raises(AssertionError) as failure,
        browser_page("http://127.0.0.1:1", redact=("hunter2",)),
    ):
        pytest.fail("the page opened")
    assert "could not open the page for [redacted]" in str(failure.value)
    assert "hunter2" not in str(failure.value)
    assert browser.closed


@pytest.mark.parametrize("error", [BrowserError, AssertionError])
def test_a_failure_shows_page_events_without_queries_or_secrets(browser, error):
    with (
        pytest.raises(AssertionError) as failure,
        browser_page("http://127.0.0.1:1", redact=("hunter2",)),
    ):
        seen = browser.page.handlers
        seen["console"](SimpleNamespace(
            type="error",
            text="Failed to load http://127.0.0.1:1/api/rooms?token=query-secret (http://127.0.0.1:1/#bearer)",
        ))
        seen["pageerror"]("Error: no\n    at http://127.0.0.1:1/app.js?key=stack-secret:3:7")
        seen["requestfailed"](SimpleNamespace(
            method="GET", url="http://127.0.0.1:1/api/me?token=query-secret", failure="net::ERR_FAILED",
        ))
        seen["response"](SimpleNamespace(
            status=401, url="http://127.0.0.1:1/api/login?token=query-secret",
            request=SimpleNamespace(method="POST"),
        ))
        seen["console"](SimpleNamespace(type="log", text="x" * 290 + " hunter2"))
        raise error("no button")
    shown = "\n".join([str(failure.value), *getattr(failure.value, "__notes__", ())])
    assert "no button" in shown
    assert "http://127.0.0.1:1/api/rooms?..." in shown
    assert "failed GET /api/me: net::ERR_FAILED" in shown
    assert "401 POST /api/login" in shown
    for secret in ("query-secret", "stack-secret", "bearer", "hunter2", "hunt"):
        assert secret not in shown


@pytest.mark.parametrize(
    ("error", "kind"), [(BrowserTimeout, WaitTimeout), (BrowserError, AssertionError)]
)
def test_only_a_browser_timeout_is_a_wait_that_ran_out(browser, error, kind):
    with pytest.raises(AssertionError) as failure, browser_page("http://127.0.0.1:1"):
        raise error("no button")
    assert type(failure.value) is kind


def test_a_pass_shows_nothing(browser, capsys):
    with browser_page("http://127.0.0.1:1") as (page, _):
        page.handlers["console"](SimpleNamespace(type="log", text="hello"))
    assert capsys.readouterr() == ("", "")
    assert browser.closed


def test_a_failure_keeps_only_the_last_events(browser):
    with (
        pytest.raises(AssertionError) as failure,
        browser_page("http://127.0.0.1:1"),
    ):
        for number in range(40):
            browser.page.handlers["pageerror"](f"event {number}.")
        raise AssertionError("no button")
    heading, *shown = failure.value.__notes__[0].splitlines()
    assert heading == "Last page events:"
    assert [line.split("error: ")[1] for line in shown] == [f"event {n}." for n in range(10, 40)]
