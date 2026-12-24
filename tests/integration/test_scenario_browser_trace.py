"""What a browser scenario's failure message shows, checked without a browser."""

import sys
from contextlib import nullcontext
from types import ModuleType, SimpleNamespace

import pytest

from tests.scenarios._scenario_browser import browser_page
from tests.scenarios.perf.benchmarks import ran_out_of_time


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


class Request:
    def __init__(self, method, path, failure=None):
        self.method = method
        self.url = "http://127.0.0.1:1" + path
        self.failure = failure


class Context:
    def __init__(self, state):
        self.state = state
        self.opened = None

    def route(self, *_):
        pass

    def on(self, event, handler):
        assert event == "page"
        self.opened = handler

    def new_page(self):
        if self.state.fails:
            raise self.state.fails
        self.state.page = Page()
        self.opened(self.state.page)
        return self.state.page


@pytest.fixture
def browser(monkeypatch):
    """A browser whose last opened page is ``page``. It opens none when ``fails`` is set."""
    state = SimpleNamespace(page=None, context=None, fails=None, closed=False)

    def close():
        state.closed = True

    state.context = Context(state)
    opened = SimpleNamespace(new_context=lambda **_: state.context, close=close)
    playwright = SimpleNamespace(chromium=SimpleNamespace(launch=lambda **_: opened))
    sync_api = ModuleType("playwright.sync_api")
    sync_api.Error = BrowserError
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
        seen["requestfailed"](Request("GET", "/api/me?token=query-secret", "net::ERR_FAILED"))
        seen["response"](SimpleNamespace(
            status=401, url="http://127.0.0.1:1/api/login?token=query-secret",
            request=Request("POST", "/api/login?token=query-secret"),
        ))
        seen["request"](Request("GET", "/api/slow?token=query-secret"))
        seen["console"](SimpleNamespace(type="log", text="x" * 290 + " hunter2"))
        raise error("no button")
    shown = "\n".join([str(failure.value), *getattr(failure.value, "__notes__", ())])
    assert "no button" in shown
    assert "http://127.0.0.1:1/api/rooms?..." in shown
    assert "failed GET /api/me: net::ERR_FAILED" in shown
    assert "401 POST /api/login" in shown
    assert "GET /api/slow" in shown
    for secret in ("query-secret", "stack-secret", "bearer", "hunter2", "hunt"):
        assert secret not in shown


def test_a_failure_shows_every_page_and_only_its_unanswered_requests(browser):
    with (
        pytest.raises(AssertionError) as failure,
        browser_page("http://127.0.0.1:1") as (page, _),
    ):
        browser.context.new_page()
        other = browser.page
        page.handlers["pageerror"]("first page")
        served, refused, hung = (
            Request("GET", "/served"), Request("GET", "/refused", "net::ERR_CONNECTION_REFUSED"),
            Request("GET", "/hung"),
        )
        for request in (served, refused, hung):
            other.handlers["request"](request)
        other.handlers["response"](SimpleNamespace(status=200, url=served.url, request=served))
        other.handlers["requestfailed"](refused)
        raise AssertionError("still connecting")
    first, second = failure.value.__notes__[0].split("Last events of page 2:\n")
    assert first.startswith("Last events of page 1:\n") and "first page" in first
    assert "no answer" not in first
    answered, failed, waiting = second.splitlines()
    assert answered.endswith("200 GET /served")
    assert failed.endswith("failed GET /refused: net::ERR_CONNECTION_REFUSED")
    assert "no answer since" in waiting and waiting.endswith("GET /hung")


def test_a_browser_timeout_is_never_excused_as_slow(browser):
    with pytest.raises(AssertionError) as failure, browser_page("http://127.0.0.1:1"):
        raise BrowserTimeout("no button")
    assert not ran_out_of_time(failure.value)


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
    assert heading == "Last events of page 1:"
    assert [line.split("error: ")[1] for line in shown] == [f"event {n}." for n in range(10, 40)]
