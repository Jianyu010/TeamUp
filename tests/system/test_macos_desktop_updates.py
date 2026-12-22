"""Drive the signed desktop renderer with a legacy profile and a loopback TLS feed."""

import base64
import hashlib
import http.server
import json
import os
import platform
import plistlib
import shutil
import ssl
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from threading import Thread

import pytest
from _stack import free_port, make_certificate, new_secret, tcp_ready, wait_for
from cryptography import x509
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from tests._env import PROCESS_START_TIMEOUT, minimal_env

pytestmark = [
    pytest.mark.macos,
    pytest.mark.skipif(
        sys.platform != "darwin"
        or os.environ.get("TEAMUP_TEST_DISPOSABLE_MAC") != "1"
        or not os.environ.get("TEAMUP_MACOS_UPDATES_APP"),
        reason="requires a disposable macOS account and TEAMUP_MACOS_UPDATES_APP",
    ),
]

FEED_HOST = "jianyu010.github.io"
FEED_PATH = "/TeamUp/releases/v1.json"
RELEASES = "https://github.com/Jianyu010/TeamUp/releases"
CONSOLE = "teamup://console"


def entry(version):
    architecture, filename_arch = (
        ("arm64", "arm64") if platform.machine() == "arm64" else ("x86_64", "x64")
    )
    return {
        "version": version,
        "commit": "a" * 40,
        "platform": "macos",
        "architecture": architecture,
        "url": f"{RELEASES}/download/v{version}/TeamUp-{version}-macos-{filename_arch}.zip",
        "sha256": "a" * 64,
        "size_bytes": 123,
        "release_notes_url": f"{RELEASES}/tag/v{version}",
    }


@contextmanager
def public_feed(ws, stable, preview):
    feed = {
        "schema_version": 1,
        "channels": {
            "stable": {"client": [entry(stable)], "server": []},
            "development": {"client": [entry(preview)], "server": []},
        },
    }
    body = json.dumps(feed).encode("utf-8")
    certificate = make_certificate(ws.root)
    assert certificate, "OpenSSL could not create the release feed fixture certificate"
    cert, key = certificate
    public_key = x509.load_pem_x509_certificate(cert.read_bytes()).public_key()
    pinned_key = public_key.public_bytes(
        Encoding.DER, PublicFormat.SubjectPublicKeyInfo
    )
    pin = base64.b64encode(hashlib.sha256(pinned_key).digest()).decode("ascii")
    requests = []

    class Feed(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if (
                self.path != FEED_PATH
                or self.headers.get("Authorization")
                or self.headers.get("Cookie")
            ):
                self.send_error(404)
                return
            requests.append(self.path)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), Feed) as server:
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(cert, key)
        server.socket = tls.wrap_socket(server.socket, server_side=True)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield (
                [
                    f"--host-resolver-rules=MAP {FEED_HOST} 127.0.0.1:{server.server_port}",
                    f"--ignore-certificate-errors-spki-list={pin}",
                ],
                requests,
            )
        finally:
            server.shutdown()
            thread.join(timeout=5)


@contextmanager
def unreachable_legacy_profile(ws):
    import pwd

    directory = Path(pwd.getpwuid(os.getuid()).pw_dir) / ".config" / "teamup"
    assert not os.path.lexists(directory), (
        "The disposable account must have no TeamUp profile"
    )
    directory.mkdir(mode=0o700, parents=True)
    try:
        profile = directory / "client.json"
        descriptor = os.open(profile, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w") as handle:
            json.dump(
                {
                    "server_url": "http://127.0.0.1:1",
                    "server_socket": str(ws.path("absent-private-ssh.sock")),
                    "socket_path": str(ws.path("legacy-client.sock")),
                    "enrollment_key": new_secret(),
                    "bindings": [],
                },
                handle,
            )
        yield profile
    finally:
        shutil.rmtree(directory)


def test_packaged_updates_remain_available_when_legacy_client_cannot_start(ws):
    from playwright.sync_api import expect, sync_playwright

    app = Path(os.environ["TEAMUP_MACOS_UPDATES_APP"]).resolve(strict=True)
    contents = app / "Contents"
    assert (contents / "Resources/runtime/bin/teamup-client").is_file()
    subprocess.run(
        ["/usr/bin/codesign", "--verify", "--strict", "--deep", app],
        env=minimal_env(), check=True,
    )
    metadata = plistlib.loads((contents / "Info.plist").read_bytes())
    major = int(metadata["CFBundleShortVersionString"].split(".", 1)[0])
    stable = f"{major + 1}.0.0"
    preview = f"{major + 1}.1.0.dev2"
    port = free_port()

    with (
        unreachable_legacy_profile(ws) as profile,
        public_feed(ws, stable, preview) as feed,
    ):
        initial_profile = profile.read_bytes()
        flags, requests = feed
        process = ws.spawn(
            "packaged-desktop-updates",
            [
                str(contents / "MacOS/TeamUp"),
                f"--remote-debugging-port={port}",
                "--remote-debugging-address=127.0.0.1",
                f"--user-data-dir={ws.path('desktop-profile')}",
                *flags,
            ],
        )
        try:
            wait_for(
                lambda: tcp_ready(port),
                process,
                timeout=PROCESS_START_TIMEOUT,
                what="packaged renderer CDP",
            )
            with sync_playwright() as playwright:
                browser = playwright.chromium.connect_over_cdp(
                    f"http://127.0.0.1:{port}"
                )
                context = browser.contexts[0]
                page = (
                    context.pages[0]
                    if context.pages
                    else context.wait_for_event("page")
                )
                page.wait_for_url(CONSOLE + "/")
                expect(page.locator("#client-startup")).to_be_visible(timeout=30_000)
                badge = page.locator("#desktop-updates")
                expect(badge).to_have_text("NEW")
                badge.click()
                dialog = page.locator("#update-dialog")
                expect(dialog).to_be_visible()
                expect(page.locator("#update-summary")).to_contain_text(stable)
                expect(page.locator("#update-channel")).to_have_value("stable")
                page.locator("#update-channel").select_option("preview")
                expect(page.locator("#update-summary")).to_contain_text(preview)
                dialog.press("Escape")
                expect(dialog).to_be_hidden()
                expect(badge).to_have_text("NEW")
                badge.click()
                with page.expect_response(
                    lambda result: (
                        result.url == CONSOLE + "/api/desktop-updates/download"
                    )
                ) as action:
                    page.locator("#update-download").click()
                response = action.value
                assert response.status == 200
                assert response.request.post_data_json == {"version": preview}
                assert response.json() == {"state": "opened"}
                page.locator("#update-close").click()
                page.locator("#client-startup-retry").click()
                expect(page.locator("#client-startup")).to_be_visible()
                assert process.alive()
                assert len(requests) >= 2
                assert profile.read_bytes() == initial_profile
        finally:
            process.stop()
