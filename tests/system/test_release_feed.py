from __future__ import annotations

import base64
import hashlib
import http.client
import io
import json
import tarfile
import threading
import urllib.request
import zipfile
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from scripts.ci.release_feed.__main__ import main

REPO = "Jianyu010/TeamUp"
RELEASES = f"https://github.com/{REPO}/releases"
FEED_URL = "https://jianyu010.github.io/TeamUp/releases/v1.json"
FEED_PATH = "releases/v1.json"
TEST_TOKEN = "fixture-branch-writer"
SOURCE = "a" * 40
ANNOTATED_TAG = "b" * 40


class ReleaseFixture:
    """Serve public release assets and Pages, with an authenticated Git data API."""

    def __init__(self):
        self.releases: dict[str, dict[str, Any]] = {}
        self.downloads: dict[str, bytes] = {}
        self.redirects: dict[str, str] = {}
        self.annotated_tags: set[str] = set()
        self.blobs: dict[str, bytes] = {"dashboard": b"existing dashboard"}
        self.trees: dict[str, dict[str, str]] = {"root": {"index.html": "dashboard"}}
        self.commits = {"root": {"tree": "root", "parents": []}}
        self.head = "root"
        self.public_requests: list[tuple[str, str | None]] = []
        self.before_ref_update: Callable[[], None] | None = None
        self.collisions = 0

    def release(
        self,
        release_version: str,
        product: str,
        arch: str,
        *,
        missing_wheel: bool = False,
        **manifest_overrides: str,
    ) -> list[str]:
        version = release_version
        tag = f"v{version}"
        platform = "macos" if product == "client" else "linux"
        package = io.BytesIO()
        manifest = {
            "schema_version": 1,
            "version": version,
            "platform": platform,
            "architecture": arch,
            "commit": SOURCE,
            **manifest_overrides,
        }
        if product == "client":
            mac_arch = "arm64" if arch == "arm64" else "x64"
            filename = f"TeamUp-{version}-macos-{mac_arch}.zip"
            manifest["architecture"] = mac_arch
            with zipfile.ZipFile(package, "w") as archive:
                archive.writestr(
                    "TeamUp.app/Contents/Resources/runtime/build.json",
                    json.dumps(manifest),
                )
        else:
            filename = f"teamup-server-{version}-linux-{arch}.tar.gz"
            wheel_name = f"teamup_server-{version}-py3-none-any.whl"
            manifest.setdefault("python", "3.14")
            manifest.setdefault("server_wheel", wheel_name)
            with tarfile.open(fileobj=package, mode="w:gz") as archive:
                contents = json.dumps(manifest).encode()
                member = tarfile.TarInfo("manifest.json")
                member.size = len(contents)
                archive.addfile(member, io.BytesIO(contents))
                if not missing_wheel:
                    wheel = io.BytesIO(b"fixture wheel archive")
                    member = tarfile.TarInfo(f"wheelhouse/{wheel_name}")
                    member.size = len(wheel.getvalue())
                    archive.addfile(member, wheel)
        payload = package.getvalue()
        sha256 = hashlib.sha256(payload).hexdigest()
        url = f"{RELEASES}/download/{tag}/{filename}"
        release = self.releases.setdefault(
            tag,
            {
                "id": len(self.releases) + 1,
                "tag_name": tag,
                "html_url": f"{RELEASES}/tag/{tag}",
                "draft": False,
                "prerelease": ".dev" in tag,
                "assets": [],
            },
        )
        release["assets"].append(
            {
                "name": filename,
                "state": "uploaded",
                "browser_download_url": url,
                "size": len(payload),
                "digest": f"sha256:{sha256}",
            }
        )
        self.downloads[f"/{REPO}/releases/download/{tag}/{filename}"] = payload
        return [
            "--tag",
            tag,
            "--product",
            product,
            "--architecture",
            arch,
            "--sha256",
            sha256,
        ]

    def tree(self, commit: str) -> dict[str, str]:
        return self.trees[self.commits[commit]["tree"]]

    def get_feed(self) -> dict[str, Any]:
        with urllib.request.urlopen(FEED_URL) as response:
            assert response.status == 200
            return json.load(response)

    def respond(
        self, method: str, host: str, path: str, auth: str | None, body: dict
    ) -> tuple[int, bytes | dict | list | str]:
        if (
            path.startswith(f"/{REPO}/releases/download/")
            or path == f"/TeamUp/{FEED_PATH}"
        ):
            self.public_requests.append((path, auth))
            if auth is not None:
                return 401, {}
            if path == f"/TeamUp/{FEED_PATH}":
                return 200, self.blobs[self.tree(self.head)[FEED_PATH]]
            if host == "github.com" and path in self.redirects:
                return 302, self.redirects[path]
            return (200, self.downloads[path]) if path in self.downloads else (404, {})

        assert auth == f"Bearer {TEST_TOKEN}"
        api = path.removeprefix(f"/repos/{REPO}")
        if method == "GET" and api.startswith("/releases/tags/"):
            found = self.releases.get(api.rsplit("/", 1)[1])
            return (200, found) if found else (404, {})
        if method == "GET" and api.startswith("/releases/") and "/assets?" in api:
            release_id = int(api.split("/")[2])
            return 200, next(
                rel["assets"]
                for rel in self.releases.values()
                if rel["id"] == release_id
            )
        if method == "GET" and api.startswith("/git/ref/tags/"):
            tag = api.rsplit("/", 1)[1]
            if tag in self.annotated_tags:
                return 200, {"object": {"type": "tag", "sha": ANNOTATED_TAG}}
            return (
                (200, {"object": {"type": "commit", "sha": SOURCE}})
                if tag in self.releases
                else (404, {})
            )
        if method == "GET" and api == f"/git/tags/{ANNOTATED_TAG}":
            return 200, {"object": {"type": "commit", "sha": SOURCE}}
        if method == "GET" and api == "/git/ref/heads/ci-data":
            return 200, {"object": {"sha": self.head}}
        if method == "GET" and api.startswith("/contents/"):
            filename, revision = api.removeprefix("/contents/").split("?ref=")
            blob = self.tree(revision).get(filename)
            if blob is None:
                return 404, {}
            return 200, {
                "encoding": "base64",
                "content": base64.b64encode(self.blobs[blob]).decode(),
            }
        if method == "GET" and api.startswith("/git/commits/"):
            return 200, {"tree": {"sha": self.commits[api.rsplit("/", 1)[1]]["tree"]}}
        if method == "POST" and api == "/git/blobs":
            sha = f"blob-{len(self.blobs)}"
            self.blobs[sha] = base64.b64decode(body["content"])
            return 201, {"sha": sha}
        if method == "POST" and api == "/git/trees":
            sha = f"tree-{len(self.trees)}"
            self.trees[sha] = {
                **self.trees[body["base_tree"]],
                **{item["path"]: item["sha"] for item in body["tree"]},
            }
            return 201, {"sha": sha}
        if method == "POST" and api == "/git/commits":
            sha = f"commit-{len(self.commits)}"
            self.commits[sha] = body
            return 201, {"sha": sha}
        if method == "PATCH" and api == "/git/refs/heads/ci-data":
            assert body["force"] is False
            if self.before_ref_update:
                contender, self.before_ref_update = self.before_ref_update, None
                contender()
            if self.commits[body["sha"]]["parents"] != [self.head]:
                self.collisions += 1
                return 422, {}
            self.head = body["sha"]
            return 200, {"object": {"sha": self.head}}
        pytest.fail(f"unexpected request {method} {path}")


@pytest.fixture
def releases(monkeypatch: pytest.MonkeyPatch) -> Iterator[ReleaseFixture]:
    fixture = ReleaseFixture()

    class Handler(BaseHTTPRequestHandler):
        def handle_request(self):
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length)) if length else {}
            status, content = fixture.respond(
                self.command,
                self.headers["Host"],
                self.path,
                self.headers.get("Authorization"),
                body,
            )
            payload = (
                content if isinstance(content, bytes) else json.dumps(content).encode()
            )
            self.send_response(status)
            if status == 302:
                self.send_header("Location", content)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        do_GET = do_POST = do_PATCH = handle_request

        def log_message(self, *_args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def https_open(handler, req):
            # Only the transport changes. Production requests, credentials, methods and paths
            # still pass through the actual urllib handlers.
            def connect(_host, **kwargs):
                return http.client.HTTPConnection(*server.server_address, **kwargs)

            return handler.do_open(connect, req)

        monkeypatch.setattr(urllib.request.HTTPSHandler, "https_open", https_open)
        monkeypatch.setenv("no_proxy", "*")
        monkeypatch.setenv("GITHUB_REPOSITORY", REPO)
        monkeypatch.setenv("GITHUB_TOKEN", TEST_TOKEN)
        try:
            yield fixture
        finally:
            server.shutdown()
            thread.join()


def test_publishes_installers_and_bundles_readable_without_credentials(releases):
    client = releases.release("1.2.3", "client", "arm64")
    server = releases.release("1.2.4.dev1", "server", "x86_64")
    releases.annotated_tags.add("v1.2.3")
    client_path = f"/{REPO}/releases/download/v1.2.3/TeamUp-1.2.3-macos-arm64.zip"
    releases.redirects[client_path] = (
        f"https://release-assets.githubusercontent.com{client_path}"
    )
    assert main(client) == main(server) == 0
    current_head = releases.head
    assert main(client) == 0
    assert releases.head == current_head
    feed = releases.get_feed()
    assert feed["schema_version"] == 1
    assert feed["channels"]["stable"]["server"] == []
    assert feed["channels"]["development"]["client"] == []
    for channel, product in [("stable", "client"), ("development", "server")]:
        (entry,) = feed["channels"][channel][product]
        assert entry["commit"] == SOURCE
        assert entry["release_notes_url"] == f"{RELEASES}/tag/v{entry['version']}"
        with urllib.request.urlopen(entry["url"]) as response:
            content = response.read()
        assert len(content) == entry["size_bytes"]
        assert hashlib.sha256(content).hexdigest() == entry["sha256"]
    assert releases.public_requests
    assert all(auth is None for _, auth in releases.public_requests)
    assert releases.tree(releases.head)["index.html"] == "dashboard"


@pytest.mark.parametrize(
    "failure",
    [
        "absent",
        "incomplete",
        "unavailable",
        "tampered",
        "draft",
        "wrong-channel",
        "wrong-manifest",
        "wrong-python-format",
        "missing-server-wheel",
        "untrusted-redirect",
    ],
)
def test_failed_asset_does_not_advance_or_replace_existing_feed(releases, failure):
    assert main(releases.release("1.2.2", "server", "x86_64")) == 0
    previous = releases.get_feed()
    current_head = releases.head
    overrides = {
        "wrong-manifest": {"version": "1.2.9"},
        "wrong-python-format": {"python": "3"},
    }.get(failure, {})
    retry = releases.release(
        "1.2.3",
        "server",
        "x86_64",
        missing_wheel=failure == "missing-server-wheel",
        **overrides,
    )
    release = releases.releases["v1.2.3"]
    path = f"/{REPO}/releases/download/v1.2.3/teamup-server-1.2.3-linux-x86_64.tar.gz"
    if failure == "absent":
        release["assets"].clear()
    elif failure == "incomplete":
        release["assets"][0]["state"] = "starter"
    elif failure == "unavailable":
        del releases.downloads[path]
    elif failure == "tampered":
        payload = releases.downloads[path]
        releases.downloads[path] = bytes([payload[0] ^ 1]) + payload[1:]
    elif failure == "draft":
        release["draft"] = True
    elif failure == "wrong-channel":
        release["prerelease"] = True
    elif failure == "untrusted-redirect":
        releases.redirects[path] = f"https://downloads.invalid{path}"
    assert main(retry) == 1
    assert releases.head == current_head
    assert releases.get_feed() == previous


def test_competing_writer_preserves_newer_asset_and_independent_products(
    releases, monkeypatch
):
    monkeypatch.setattr("scripts.ci.results.time.sleep", lambda _seconds: None)
    previous = releases.release("1.2.2", "client", "arm64")
    older = releases.release("1.2.3", "client", "arm64")
    newer = releases.release("1.2.4", "client", "arm64")
    server = releases.release("1.2.4", "server", "x86_64")
    assert main(previous) == 0

    def publish_contenders():
        assert main(newer) == 0
        assert main(server) == 0

    releases.before_ref_update = publish_contenders
    assert main(older) == 0
    assert releases.collisions == 1
    stable = releases.get_feed()["channels"]["stable"]
    assert [item["version"] for item in stable["client"]] == ["1.2.4"]
    assert [item["version"] for item in stable["server"]] == ["1.2.4"]
    assert releases.tree(releases.head)["index.html"] == "dashboard"
