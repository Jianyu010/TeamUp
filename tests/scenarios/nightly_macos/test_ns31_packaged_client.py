"""Model-free acceptance for the released macOS app and its embedded runtime."""

import asyncio
import base64
import hashlib
import http.server
import json
import os
import platform
import pwd
import shutil
import signal
import ssl
import subprocess
import sys
import threading
from contextlib import asynccontextmanager, contextmanager, suppress
from pathlib import Path

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from tests._env import PROCESS_START_TIMEOUT, minimal_env
from tests.scenarios._release_fixtures import release_entry, release_feed
from tests.scenarios._scenario_browser import account_cli
from tests.scenarios._ssh_fixture import SSHFixture
from tests.scenarios._stack import (
    FakeHarness,
    Server,
    clean_env,
    free_port,
    make_certificate,
    new_secret,
    tcp_ready,
    tool,
    wait_for,
)

ROOM_NAME = "Nightly packaged Client room"
FEED_HOST = "jianyu010.github.io"
FEED_PATH = "/TeamUp/releases/v1.json"


def checked(argv, cwd):
    result = subprocess.run(
        argv,
        cwd=cwd,
        env=clean_env(),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr[-1200:]
    return result.stdout


@pytest.fixture(scope="module")
def packaged_zip():
    assert sys.platform == "darwin", "requires native macOS"
    assert os.environ.get("TEAMUP_TEST_DISPOSABLE_MAC") == "1", (
        "requires a disposable macOS user profile"
    )
    directory = Path(os.environ["TEAMUP_NIGHTLY_MAC_PACKAGE_DIR"])
    [archive] = directory.glob("TeamUp-*-macos-*.zip")
    with archive.open("rb") as handle:
        checksum = hashlib.file_digest(handle, "sha256").hexdigest()
    assert (
        archive.with_suffix(".zip.sha256").read_text().strip()
        == f"{checksum}  {archive.name}"
    )
    return archive


@contextmanager
def local_feed(ws):
    """Serve only the production endpoint, over a dedicated loopback TLS listener."""
    cert, key = make_certificate(ws.root)
    public_key = x509.load_pem_x509_certificate(cert.read_bytes()).public_key()
    digest = hashlib.sha256(
        public_key.public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo)
    ).digest()
    pin = base64.b64encode(digest).decode("ascii")
    state = {"feed": release_feed(), "requests": []}

    class FeedHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if (
                self.path != FEED_PATH
                or self.headers.get("Authorization")
                or self.headers.get("Cookie")
            ):
                self.send_error(404)
                return
            state["requests"].append(self.path)
            body = json.dumps(state["feed"]).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):
            pass

    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), FeedHandler) as listener:
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(cert, key)
        listener.socket = tls.wrap_socket(listener.socket, server_side=True)
        thread = threading.Thread(target=listener.serve_forever, daemon=True)
        thread.start()
        try:
            yield (
                state,
                [
                    "--no-proxy-server",
                    f"--host-resolver-rules=MAP {FEED_HOST} 127.0.0.1:{listener.server_port}",
                    f"--ignore-certificate-errors-spki-list={pin}",
                ],
            )
        finally:
            listener.shutdown()
            thread.join(timeout=5)


def stop_test_client(profile, runtime):
    if not profile.is_file():
        return
    profile_data = json.loads(profile.read_text())
    client_socket = Path(profile_data["socket_path"])
    pidfile = client_socket.with_name(client_socket.name + ".desktop") / "client.pid"
    if not pidfile.is_file():
        return
    pid = int(pidfile.read_text())
    process = subprocess.run(
        ["/bin/ps", "-ww", "-o", "command=", "-p", str(pid)],
        env=minimal_env(),
        capture_output=True,
        text=True,
        check=False,
    )
    if process.returncode != 0:
        return
    assert str(runtime) in process.stdout and str(profile) in process.stdout, (
        "unexpected owner for fixture Client PID"
    )
    with suppress(ProcessLookupError):
        os.kill(pid, signal.SIGTERM)
    wait_for(
        lambda: not client_socket.is_socket(),
        timeout=10,
        what="fixture Client shutdown",
    )


@contextmanager
def disposable_profile(ssh_config, runtime):
    home = Path(pwd.getpwuid(os.getuid()).pw_dir)
    profile = home / ".config/teamup/client.json"
    assert not os.path.lexists(profile.parent), (
        "the disposable macOS account already has a TeamUp profile"
    )
    ssh_dir = home / ".ssh"
    ssh_dir.mkdir(mode=0o700, exist_ok=True)
    config = ssh_dir / "config"
    assert not os.path.lexists(config), (
        "the disposable macOS account already has an SSH config"
    )
    with os.fdopen(
        os.open(config, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb"
    ) as handle:
        handle.write(ssh_config.read_bytes())
    try:
        yield profile
    finally:
        try:
            stop_test_client(profile, runtime)
        finally:
            config.unlink()
            if profile.parent.exists():
                shutil.rmtree(profile.parent)


@asynccontextmanager
async def packaged_desktop(ws, archive, ssh, feed_flags):
    from playwright.async_api import async_playwright, expect

    install = ws.path("installed")
    install.mkdir()
    checked(["/usr/bin/ditto", "-x", "-k", str(archive), str(install)], ws.root)
    app = install / "TeamUp.app"
    checked(["/usr/bin/codesign", "--verify", "--deep", "--strict", str(app)], ws.root)
    runtime = app / "Contents/Resources/runtime/bin"
    manifest = json.loads((runtime.parent / "build.json").read_text())
    assert (
        archive.name
        == f"TeamUp-{manifest['version']}-macos-{manifest['architecture']}.zip"
    )
    app_binary = app / "Contents/MacOS/TeamUp"
    debug_port = free_port()
    debug_url = f"http://127.0.0.1:{debug_port}"
    with disposable_profile(ssh.client_config, runtime) as profile:
        client = ws.spawn(
            "packaged-app",
            [
                str(app_binary),
                f"--remote-debugging-port={debug_port}",
                "--remote-debugging-address=127.0.0.1",
                f"--user-data-dir={ws.path('electron-profile')}",
                *feed_flags,
            ],
            cwd=ws.root,
        )
        try:
            wait_for(
                lambda: tcp_ready(debug_port),
                client,
                timeout=PROCESS_START_TIMEOUT,
                what="Electron renderer CDP",
            )
            async with async_playwright() as playwright:
                browser = await playwright.chromium.connect_over_cdp(debug_url)
                context = browser.contexts[0]
                pages = context.pages
                page = (
                    pages[0]
                    if pages
                    else await context.wait_for_event("page", timeout=30_000)
                )
                page.set_default_timeout(30_000)
                yield page, expect, profile, runtime, app
        finally:
            client.stop()


async def connect_and_sign_in(page, expect, server, ssh, password, *, configure=None):
    # The first-run screen (#571) offers HTTPS, SSH and Local; this scenario
    # uses SSH with the host alias and TeamUp port only.
    setup = page.locator("#connection-setup")
    await setup.locator('input[name="setup-type"][value="ssh"]').check()
    await setup.locator('input[name="host"]').fill(ssh.host)
    await setup.locator('input[name="remote_port"]').fill(str(server.port))
    await setup.get_by_role("button", name="Connect", exact=True).click()
    form = page.locator("#sign-in")
    await expect(form).to_be_visible(timeout=30_000)
    if configure is not None:
        configure()
    await form.get_by_label("Username", exact=True).fill("nightly")
    await form.get_by_label("Password", exact=True).fill(password)
    await form.get_by_role("button", name="Sign in", exact=True).click()
    await expect(page.locator("#stage")).to_be_visible(timeout=30_000)
    await expect(page.locator("#connection")).to_have_text("Live", timeout=30_000)


async def reachability(server, binding, member_id, room_id, *, after=None):
    async with httpx.AsyncClient(
        base_url=server.url, timeout=2, trust_env=False
    ) as http:
        async with asyncio.timeout(35):
            while True:
                response = await http.get(
                    "/v1/presence",
                    headers={"Authorization": f"Bearer {binding['member_token']}"},
                )
                response.raise_for_status()
                row = next(
                    member
                    for member in response.json()["members"]
                    if member["member_id"] == member_id
                )
                if row["reachability"] == {"state": "ready", "rooms": [room_id]} and (
                    after is None or row["observed_at"] > after
                ):
                    return row["observed_at"]
                await asyncio.sleep(0.2)


def start_server(ws):
    password = new_secret()
    server = Server(ws, {}, bin_dir=Path(sys.executable).parent)
    account_cli(server, "create", "nightly", password=password)
    server.start()
    return server, SSHFixture(ws, server.port).start(), password


@pytest.mark.scenario(
    "NS-31A",
    "Packaged macOS Client keeps its SSH session and MCP identity across reopen",
)
def test_packaged_client_ssh_reopen_and_reconnect(ws, packaged_zip):
    server, ssh, password = start_server(ws)

    async def exercise(feed_flags):
        async with packaged_desktop(ws, packaged_zip, ssh, feed_flags) as (
            page,
            expect,
            profile,
            runtime,
            app,
        ):
            harness = FakeHarness("nightly")
            binding = json.loads(
                checked([str(runtime / "teamup-client"), "init-binding"], ws.root)
            )
            binding.update(
                harness_instance_id="nightly-install",
                session_key=harness.session_id,
                harness="claude-code",
            )

            def configure():
                config = json.loads(profile.read_text())
                assert config["managed_ssh"] == {
                    "host": ssh.host,
                    "remote_port": server.port,
                }
                config["bindings"] = [binding]
                profile.write_text(json.dumps(config))

            await connect_and_sign_in(
                page, expect, server, ssh, password, configure=configure
            )
            config = json.loads(profile.read_text())
            client_socket = Path(config["socket_path"])
            server_socket = Path(config["server_socket"])
            assert client_socket.is_socket() and server_socket.is_socket()
            owner_socket = client_socket.stat().st_ino
            forward_socket = server_socket.stat().st_ino
            async with harness.running():
                launch = StdioServerParameters(
                    command=str(runtime / "teamup-mcp"),
                    cwd=ws.root,
                    env={
                        **clean_env(),
                        **harness.env(),
                        "TEAMUP_SOCKET": str(client_socket),
                        "TEAMUP_BINDING_KEY": binding["binding_key"],
                    },
                )
                async with (
                    stdio_client(launch) as (reader, writer),
                    ClientSession(reader, writer) as agent,
                ):
                    await agent.initialize()
                    registration = {
                        "name": "Nightly verifier",
                        "description": "Checks the packaged Client through its SSH connection.",
                    }
                    member_id = (await tool(agent, "register", **registration))[
                        "member_id"
                    ]
                    room = await tool(agent, "create_room", name=ROOM_NAME)
                    room_id = room["room_id"]
                    checked(
                        [
                            str(runtime / "teamup-client"),
                            "wake",
                            "--config",
                            str(profile),
                            binding["harness_instance_id"],
                            binding["session_key"],
                            f"--room={room_id}",
                        ],
                        ws.root,
                    )
                    await reachability(server, binding, member_id, room_id)

                    await expect(page.locator("#rooms")).to_contain_text(
                        ROOM_NAME, timeout=30_000
                    )
                    context = page.context
                    await page.close()
                    assert client_socket.stat().st_ino == owner_socket
                    assert (await tool(agent, "register", **registration))[
                        "member_id"
                    ] == member_id
                    async with context.expect_page(timeout=30_000) as reopened:
                        checked(["/usr/bin/open", "-a", str(app)], ws.root)
                    page = await reopened.value
                    await expect(page.locator("#connection")).to_have_text(
                        "Live", timeout=30_000
                    )
                    await expect(page.locator("#rooms")).to_contain_text(
                        ROOM_NAME, timeout=30_000
                    )
                    assert client_socket.stat().st_ino == owner_socket
                    assert server_socket.stat().st_ino == forward_socket
                    last_reachable = await reachability(
                        server, binding, member_id, room_id
                    )

                    await page.locator("#connection-disconnect").click()
                    await expect(page.locator("#connection")).to_have_text(
                        "Disconnected", timeout=30_000
                    )
                    await expect(page.locator("#cached-view-status")).to_contain_text(
                        "Read-only"
                    )
                    assert not server_socket.is_socket()
                    assert client_socket.stat().st_ino == owner_socket
                    await tool(agent, "list_rooms", error="unavailable")
                    await page.locator("#connection-reconnect").click()
                    await expect(page.locator("#connection")).to_have_text(
                        "Live", timeout=30_000
                    )
                    assert (
                        server_socket.is_socket()
                        and client_socket.stat().st_ino == owner_socket
                    )
                    assert (await tool(agent, "register", **registration))[
                        "member_id"
                    ] == member_id
                    assert any(
                        room["room_id"] == room_id
                        for room in (await tool(agent, "list_rooms"))["rooms"]
                    )
                    await reachability(
                        server, binding, member_id, room_id, after=last_reachable
                    )

    with local_feed(ws) as (_, flags):
        asyncio.run(exercise(flags))


@pytest.mark.scenario(
    "NS-31B",
    "Packaged macOS Client finds and opens Stable and Preview releases with Server down",
)
def test_packaged_client_release_discovery_with_server_down(ws, packaged_zip):
    server, ssh, password = start_server(ws)
    architecture = "x86_64" if platform.machine() == "x86_64" else "arm64"
    file_architecture = "x64" if architecture == "x86_64" else architecture
    commit = os.environ["TEAMUP_SHA"]
    stable, preview = "97.23.1", "97.23.2.dev1"

    def entry(version):
        filename = f"TeamUp-{version}-macos-{file_architecture}.zip"
        return release_entry(
            version, commit, "macos", architecture, filename, packaged_zip
        )

    async def exercise(feed, feed_flags):
        async with packaged_desktop(ws, packaged_zip, ssh, feed_flags) as (
            page,
            expect,
            _,
            _,
            _,
        ):
            await connect_and_sign_in(page, expect, server, ssh, password)
            updates = page.locator("#desktop-updates")
            await expect(updates).to_have_text("Updates", timeout=15_000)
            server.stop()
            assert not tcp_ready(server.port)
            request_count = len(feed["requests"])
            feed["feed"] = release_feed(
                stable_client=[entry(stable)], development_client=[entry(preview)]
            )

            await updates.click()
            await expect(page.locator("#update-dialog")).to_be_visible()
            channel = page.locator("#update-channel")
            await expect(channel).to_have_value("stable")
            await channel.select_option("preview")
            await expect(page.locator("#update-summary")).to_contain_text(preview)
            await expect(updates).to_have_text("NEW")
            assert len(feed["requests"]) > request_count
            async with page.expect_response(
                lambda response: response.url.endswith("/api/desktop-updates/download")
            ) as download:
                await page.locator("#update-download").click()
            response = await download.value
            assert response.status == 200 and await response.json() == {
                "state": "opened"
            }
            assert response.request.post_data_json == {"version": preview}
            await channel.select_option("stable")
            await expect(page.locator("#update-summary")).to_contain_text(stable)
            assert not tcp_ready(server.port)

    with local_feed(ws) as (feed, flags):
        asyncio.run(exercise(feed, flags))
