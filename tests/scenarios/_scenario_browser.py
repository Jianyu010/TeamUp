"""Run the real Console listeners and, when provisioned, their browser pages."""

import os
import re
import time
from contextlib import contextmanager
from urllib.parse import urlsplit

import httpx
import pytest

from tests._env import PROCESS_START_TIMEOUT
from tests.scenarios._stack import (
    ROOT,
    Developer,
    WaitTimeout,
    allow,
    clean_env,
    command,
    run_process,
    run_with_tty,
    wait_for,
)


def account_cli(server, *args, password=None):
    argv, env = command("server", server.bin_dir)
    argv += ["accounts", "--db", str(server.db), *args]
    if password is not None:
        status, output = run_with_tty(argv, [password, password], env)
        assert status == 0, output.replace(password, "[redacted]")[-1500:]
        return
    result = run_process(
        argv,
        capture_output=True,
        text=True,
        env=clean_env() | env,
        cwd=ROOT,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr


@contextmanager
def client_console(ws, server, username, *, bindings=1):
    developer = Developer(
        ws,
        username,
        server,
        bindings=bindings,
        bin_dir=server.bin_dir,
        credentials=False,
        notify=False,
    )
    with console_listener(developer) as (console, url):
        yield developer, console, url


@contextmanager
def console_listener(developer, *, desktop=False):
    argv, env = command("client", developer.bin_dir)
    proc = developer.ws.spawn(
        f"console-{developer.name}",
        [
            *argv, "serve", "--config", str(developer.config_path),
            "--desktop-console" if desktop else "--console",
        ],
        env,
    )
    try:
        pattern = re.compile(
            r"^(http://127\.0\.0\.1:\d+)/#([A-Za-z0-9_-]+)"
            + (r"\n(/tmp/teamup-console-[^/]+/login\.sock)$" if desktop else "$"),
            re.MULTILINE,
        )
        launch = wait_for(
            lambda: pattern.search(proc.text()), proc, PROCESS_START_TIMEOUT, "Console launch URL"
        )
        origin, bearer, *sock = launch.groups()
        # Process logs are printed on failure. Keep the launch bearer out.
        proc.log.write_text(proc.text().replace(bearer, "[redacted]"))
        with httpx.Client(
            base_url=origin,
            headers={"Authorization": f"Bearer {bearer}"},
            # Match the desktop console's 21s read timeout, which sits above the
            # console's CONSOLE_REQUEST_SECONDS (18s); a 10s client reports a
            # false sign-in failure on a slow runner while the console still works.
            timeout=21,
            trust_env=False,
            transport=httpx.HTTPTransport(uds=sock[0]) if desktop else None,
        ) as console:
            yield console, launch.group()
    finally:
        proc.stop()


def console_login(console, username, password):
    response = console.post(
        "/api/login",
        headers={"Origin": str(console.base_url).rstrip("/")},
        json={"username": username, "password": password},
    )
    assert response.status_code == 200, (
        f"Console sign-in returned HTTP {response.status_code}"
    )
    assert response.json().get("state") == "ready"
    assert set(response.json()) == {"state"}


def _record(page):
    """Keep the page's last events for a failure message: no bodies, headers or queries."""
    events, began = [], time.monotonic()

    def note(text):
        # Chromium puts whole URLs in its own messages, and scripts can log them too.
        text = re.sub(r"[?#][^\s'\"]+", "?...", text)
        events.append(f"  {time.monotonic() - began:.2f}s {text}")
        del events[:-30]

    page.on("console", lambda message: note(f"console {message.type}: {message.text}"))
    page.on("pageerror", lambda error: note(f"page error: {error}"))
    page.on("requestfailed", lambda request: note(
        f"failed {request.method} {urlsplit(request.url).path}: {request.failure}"
    ))
    page.on("response", lambda response: note(
        f"{response.status} {response.request.method} {urlsplit(response.url).path}"
    ))
    return events


@contextmanager
def browser_page(*origins, redact=(), required=False):
    required = required or os.environ.get("TEAMUP_REQUIRE_BROWSER") == "1"
    if required:
        from playwright import sync_api
    else:
        sync_api = pytest.importorskip("playwright.sync_api")

    with sync_api.sync_playwright() as playwright:
        executable = os.environ.get("TEAMUP_CHROMIUM")
        try:
            browser = playwright.chromium.launch(
                executable_path=executable, headless=True, chromium_sandbox=False
            )
        except sync_api.Error as exc:
            if (
                not required
                and not executable
                and "Executable doesn't exist" in str(exc)
            ):
                pytest.skip("Playwright Chromium is not installed")
            raise
        events = ()  # The page may never open.
        try:
            context = browser.new_context(viewport={"width": 1400, "height": 900})
            allowed = tuple(origin.rstrip("/") + "/" for origin in origins)
            context.route(
                "**/*",
                lambda route: (
                    route.continue_()
                    if route.request.url.startswith(allowed)
                    else route.abort()
                ),
            )
            page = context.new_page()
            events = _record(page)
            page.set_default_timeout(allow(8000))
            sync_api.expect.set_options(timeout=allow(8000))
            yield page, sync_api.expect
        except (sync_api.Error, AssertionError) as exc:
            trace = "\n".join(("Last page events:", *events))
            detail = str(exc)
            for value in redact:
                detail = detail.replace(value, "[redacted]")
                trace = trace.replace(value, "[redacted]")
            # Shorten only now, so that no part of a cut secret is left.
            trace = "\n".join(line[:300] for line in trace.splitlines())
            if isinstance(exc, AssertionError):
                exc.add_note(trace)
                raise
            late = isinstance(exc, sync_api.TimeoutError)
            raise (WaitTimeout if late else AssertionError)(f"{detail}\n{trace}") from None
        finally:
            browser.close()
