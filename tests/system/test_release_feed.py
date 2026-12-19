from __future__ import annotations

import base64
import hashlib
import http.client
import io
import json
import plistlib
import stat
import struct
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
MAIN = "c" * 40
OFF_MAIN = "d" * 40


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
        self.pages_head = "root"
        self.automatic_pages = True
        self.pages_request_status = 201
        self.deploy_on_request = True
        self.build_requests = 0
        self.tag_commits: dict[str, str] = {}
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
        requires_core: bool = False,
        core_version: str | None = None,
        invalid_wheel: bool = False,
        server_command: str | None = "teamup_server.main:main",
        dependency: tuple[str, str] | None = None,
        missing_client_file: bool = False,
        missing_commit: bool = False,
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
            if missing_commit:
                manifest.pop("commit")
            app = "TeamUp.app/Contents"
            cpu = 0x0100000C if arch == "arm64" else 0x01000007
            macho = struct.pack("<8I", 0xFEEDFACF, cpu, 0, 2, 0, 0, 0, 0)
            asar_index = json.dumps(
                {
                    "files": {
                        "package.json": {"size": 1, "offset": "0"},
                        "main.cjs": {"size": 1, "offset": "1"},
                    }
                }
            ).encode()
            padding = b"\x00" * (-len(asar_index) % 4)
            asar = (
                struct.pack(
                    "<4I",
                    4,
                    8 + len(asar_index) + len(padding),
                    4 + len(asar_index) + len(padding),
                    len(asar_index),
                )
                + asar_index
                + padding
                + b"{}"
            )
            files = {
                f"{app}/Info.plist": (
                    plistlib.dumps(
                        {"CFBundleExecutable": "TeamUp", "CFBundlePackageType": "APPL"}
                    ),
                    0o644,
                ),
                f"{app}/Resources/app.asar": (asar, 0o644),
                f"{app}/Resources/runtime/bin/python": (macho, 0o755),
                f"{app}/Resources/runtime/bin/teamup-client": (b"#!/bin/sh\n", 0o755),
                f"{app}/Resources/runtime/bin/teamup-mcp": (b"#!/bin/sh\n", 0o755),
                f"{app}/Resources/runtime/build.json": (
                    json.dumps(manifest).encode(),
                    0o644,
                ),
            }
            if not missing_client_file:
                files[f"{app}/MacOS/TeamUp"] = (macho, 0o755)
            with zipfile.ZipFile(package, "w") as archive:
                for name, (content, permissions) in files.items():
                    entry = zipfile.ZipInfo(name)
                    entry.create_system = 3
                    entry.external_attr = (stat.S_IFREG | permissions) << 16
                    archive.writestr(entry, content)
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
                    wheel = io.BytesIO()
                    if invalid_wheel:
                        wheel.write(b"fixture wheel is invalid")
                    else:
                        dist = f"teamup_server-{version}.dist-info"
                        files = {
                            "teamup_server/__init__.py": b"",
                            "teamup_server/main.py": b"def main(): pass\n",
                            f"{dist}/METADATA": f"Metadata-Version: 2.4\nName: teamup-server\nVersion: {version}\n\n".encode(),
                            f"{dist}/WHEEL": b"Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n\n",
                        }
                        if requires_core:
                            files[f"{dist}/METADATA"] = (
                                files[f"{dist}/METADATA"].rstrip()
                                + b"\nRequires-Dist: teamup-core\n\n"
                            )
                        if server_command is not None:
                            files[f"{dist}/entry_points.txt"] = (
                                f"[console_scripts]\nteamup-server = {server_command}\n".encode()
                            )
                        record = f"{dist}/RECORD"
                        with zipfile.ZipFile(wheel, "w") as dist_archive:
                            for name, data in files.items():
                                dist_archive.writestr(name, data)
                            dist_archive.writestr(
                                record,
                                "".join(f"{name},,\n" for name in (*files, record)),
                            )
                    wheel.seek(0)
                    member = tarfile.TarInfo(f"wheelhouse/{wheel_name}")
                    member.size = len(wheel.getvalue())
                    archive.addfile(member, wheel)
                if core_version:
                    core_wheel = io.BytesIO()
                    dist = f"teamup_core-{core_version}.dist-info"
                    with zipfile.ZipFile(core_wheel, "w") as core_archive:
                        core_archive.writestr(
                            f"{dist}/WHEEL", "Wheel-Version: 1.0\nTag: py3-none-any\n\n",
                        )
                        core_archive.writestr(
                            f"{dist}/METADATA", f"Name: teamup-core\nVersion: {core_version}\n\n",
                        )
                    member = tarfile.TarInfo(f"wheelhouse/teamup_core-{core_version}-py3-none-any.whl")
                    member.size = len(core_wheel.getvalue())
                    core_wheel.seek(0)
                    archive.addfile(member, core_wheel)
                if dependency:
                    filename_in_bundle, declared_tag = dependency
                    dependency_wheel = io.BytesIO()
                    path = "dep-1.0.dist-info/WHEEL"
                    with zipfile.ZipFile(dependency_wheel, "w") as dep_archive:
                        dep_archive.writestr(
                            path,
                            f"Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: {declared_tag}\n\n",
                        )
                    metadata = dependency_wheel.getvalue()
                    member = tarfile.TarInfo(f"wheelhouse/{filename_in_bundle}")
                    member.size = len(metadata)
                    archive.addfile(member, io.BytesIO(metadata))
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
        public_path = path.split("?", 1)[0]
        if (
            path.startswith(f"/{REPO}/releases/download/")
            or public_path == f"/TeamUp/{FEED_PATH}"
        ):
            self.public_requests.append((path, auth))
            if auth is not None:
                return 401, {}
            if public_path == f"/TeamUp/{FEED_PATH}":
                blob = self.tree(self.pages_head).get(FEED_PATH)
                return (200, self.blobs[blob]) if blob else (404, {})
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
                (
                    200,
                    {
                        "object": {
                            "type": "commit",
                            "sha": self.tag_commits.get(tag, SOURCE),
                        }
                    },
                )
                if tag in self.releases
                else (404, {})
            )
        if method == "GET" and api == f"/git/tags/{ANNOTATED_TAG}":
            return 200, {"object": {"type": "commit", "sha": SOURCE}}
        if method == "GET" and api == "/git/ref/heads/main":
            return 200, {"object": {"type": "commit", "sha": MAIN}}
        if method == "GET" and api.startswith("/compare/"):
            commit, main_commit = (
                api.removeprefix("/compare/").split("?")[0].split("...")
            )
            assert main_commit == MAIN
            return 200, {
                "status": "diverged" if commit == OFF_MAIN else "ahead",
                "merge_base_commit": {"sha": SOURCE},
            }
        if method == "POST" and api == "/pages/builds":
            self.build_requests += 1
            if self.pages_request_status != 201:
                return self.pages_request_status, {}
            if self.deploy_on_request:
                self.pages_head = self.head
            return 201, {
                "url": f"https://api.github.com/repos/{REPO}/pages/builds/latest",
                "status": "queued",
            }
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
            if self.automatic_pages:
                self.pages_head = self.head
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
        "wrong-python-pilot",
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
        "wrong-python-pilot": {"python": "3.12"},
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


@pytest.mark.parametrize(
    "failure",
    [
        "missing-commit",
        "off-main",
        pytest.param("missing-executable", marks=pytest.mark.macos),
        "invalid-wheel",
    ],
)
def test_rejects_untrusted_source_or_incomplete_archive(releases, failure):
    assert main(releases.release("1.2.2", "client", "arm64")) == 0
    current_head = releases.head
    package = releases.release(
        "1.2.3",
        "server" if failure == "invalid-wheel" else "client",
        "arm64",
        missing_commit=failure == "missing-commit",
        missing_client_file=failure == "missing-executable",
        invalid_wheel=failure == "invalid-wheel",
        **({"commit": OFF_MAIN} if failure == "off-main" else {}),
    )
    if failure == "off-main":
        releases.tag_commits["v1.2.3"] = OFF_MAIN
    assert main(package) == 1
    assert releases.head == current_head
    assert releases.get_feed()["channels"]["stable"]["client"][0]["version"] == "1.2.2"


def test_requests_pages_build_for_a_stale_public_feed(releases):
    releases.automatic_pages = False
    assert main(releases.release("1.2.3", "client", "arm64")) == 0
    assert releases.build_requests == 1
    assert releases.get_feed()["channels"]["stable"]["client"][0]["version"] == "1.2.3"


def test_failed_pages_build_request_can_reconcile_without_another_branch_commit(
    releases,
):
    releases.automatic_pages = False
    releases.pages_request_status = 403
    package = releases.release("1.2.3", "client", "arm64")
    assert main(package) == 1
    waiting_commit = releases.head
    assert waiting_commit != releases.pages_head
    releases.pages_request_status = 201
    assert main(package) == 0
    assert releases.head == releases.pages_head == waiting_commit
    assert releases.build_requests == 2


def test_queued_pages_build_without_updated_public_bytes_times_out(
    releases, monkeypatch, capsys
):
    monkeypatch.setattr("scripts.ci.release_feed.pages.PAGES_WAIT_SECONDS", 0.25)
    monkeypatch.setattr("scripts.ci.release_feed.pages.PAGES_POLL_SECONDS", 0.01)
    assert main(releases.release("1.2.2", "client", "arm64")) == 0
    previous = releases.pages_head
    releases.automatic_pages = False
    releases.deploy_on_request = False
    assert main(releases.release("1.2.3", "client", "arm64")) == 1
    assert releases.head != previous
    assert releases.pages_head == previous
    assert releases.build_requests == 1
    assert "did not serve the current feed" in capsys.readouterr().err


@pytest.mark.parametrize("server_command", [None, "teamup_server.main:other"])
def test_server_wheel_must_declare_the_correct_console_script(releases, server_command):
    previous = releases.release("1.2.2", "server", "x86_64")
    assert main(previous) == 0
    head = releases.head
    candidate = releases.release(
        "1.2.3", "server", "x86_64", server_command=server_command
    )
    assert main(candidate) == 1
    assert releases.head == head


@pytest.mark.parametrize(
    ("filename_tag", "declared_tag"),
    [
        ("cp313-cp313-manylinux_2_28_x86_64", "cp313-cp313-manylinux_2_28_x86_64"),
        ("cp314-cp314t-manylinux_2_28_x86_64", "cp314-cp314t-manylinux_2_28_x86_64"),
        ("cp314-cp314-manylinux_2_28_aarch64", "cp314-cp314-manylinux_2_28_aarch64"),
        ("cp314-cp314-win_amd64", "cp314-cp314-win_amd64"),
        ("cp314-cp314-musllinux_1_2_x86_64", "cp314-cp314-musllinux_1_2_x86_64"),
        ("cp314-cp314-manylinux_2_28_x86_64", "cp313-cp313-manylinux_2_28_x86_64"),
    ],
)
def test_incompatible_dependency_wheel_does_not_replace_prior_server_offer(
    releases, filename_tag, declared_tag
):
    assert main(releases.release("1.2.2", "server", "x86_64")) == 0
    head = releases.head
    package = releases.release(
        "1.2.3",
        "server",
        "x86_64",
        dependency=(f"dep-1.0-{filename_tag}.whl", declared_tag),
    )
    assert main(package) == 1
    assert releases.head == head
    assert releases.get_feed()["channels"]["stable"]["server"][0]["version"] == "1.2.2"


@pytest.mark.parametrize(
    ("architecture", "filename_tag", "declared_tag"),
    [
        (
            "x86_64",
            "cp314-cp314-manylinux_2_28_x86_64",
            "cp314-cp314-manylinux_2_28_x86_64",
        ),
        (
            "arm64",
            "cp39-abi3-manylinux_2_28_aarch64",
            "cp39-abi3-manylinux_2_28_aarch64",
        ),
        ("arm64", "py2.py3-none-any", "py3-none-any"),
    ],
)
def test_publishes_server_dependencies_for_the_pilot_target(
    releases, architecture, filename_tag, declared_tag
):
    package = releases.release(
        "1.2.3",
        "server",
        architecture,
        dependency=(f"dep-1.0-{filename_tag}.whl", declared_tag),
    )
    assert main(package) == 0
    assert (
        releases.get_feed()["channels"]["stable"]["server"][0]["architecture"]
        == architecture
    )

@pytest.mark.parametrize("core_version", [None, "1.2.2", "1.2.3"])
def test_feed_requires_matching_core_for_new_servers(releases, core_version):
    assert main(releases.release("1.2.2", "server", "x86_64")) == 0
    head = releases.head
    release = releases.release(
        "1.2.3", "server", "x86_64", requires_core=True, core_version=core_version
    )
    if core_version == "1.2.3":
        assert main(release) == 0
    else:
        assert main(release) == 1
        assert releases.head == head
