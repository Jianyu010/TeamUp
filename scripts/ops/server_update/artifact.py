"""Verified release feed and offline Server wheel bundle."""

import hashlib
import json
import re
import tarfile
from collections.abc import Iterable
from contextlib import contextmanager
from http.client import HTTPException
from io import BytesIO
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, build_opener

from .core_wheel import CoreWheelCheck

FEED_URL = "https://jianyu010.github.io/TeamUp/releases/v1.json"
PROJECT_RELEASES = "https://github.com/Jianyu010/TeamUp/releases"
ARCHITECTURES = {"arm64", "x86_64"}
VERSION = re.compile(
    r"(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}(?:\.dev[1-9][0-9]*)?"
)
COMMIT = re.compile(r"[0-9a-f]{40}")
SHA256 = re.compile(r"[0-9a-f]{64}")
PYTHON = re.compile(r"3\.[1-9][0-9]*")
WHEEL = re.compile(r"[a-zA-Z0-9_.+-]+\.whl")
IDENTITY_FIELDS = ("version", "commit", "sha256")
ASSET_FIELDS = frozenset(
    (
        *IDENTITY_FIELDS,
        "platform",
        "architecture",
        "url",
        "size_bytes",
        "release_notes_url",
    )
)
MAX_CATALOG_BYTES = 1024 * 1024
MAX_ARTIFACT_BYTES = 256 * 1024 * 1024
MAX_UNPACKED_BYTES = 3 * MAX_ARTIFACT_BYTES
MAX_WHEELS = 256
_DOWNLOAD_HOSTS = frozenset(
    {
        "jianyu010.github.io",
        "github.com",
        "objects.githubusercontent.com",
        "release-assets.githubusercontent.com",
    }
)


class ReleaseRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urlsplit(newurl)
        if (
            target.scheme != "https"
            or target.hostname not in _DOWNLOAD_HOSTS
            or target.username is not None
            or target.password is not None
            or target.port not in (None, 443)
        ):
            raise ValueError("untrusted release download redirect")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def asset_url(version: str, architecture: str) -> str:
    return f"{PROJECT_RELEASES}/download/v{version}/{asset_name(version, architecture)}"


def asset_name(version: str, architecture: str) -> str:
    return f"teamup-server-{version}-linux-{architecture}.tar.gz"


def valid(pattern: re.Pattern, value: object) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def identity(asset: dict) -> dict:
    return {field: asset[field] for field in IDENTITY_FIELDS}


def valid_identity(release: object) -> bool:
    return (
        isinstance(release, dict)
        and set(release) == set(IDENTITY_FIELDS)
        and valid(VERSION, release["version"])
        and valid(COMMIT, release["commit"])
        and valid(SHA256, release["sha256"])
    )


def _valid_asset(asset: object, architecture: str, development: bool) -> bool:
    if not isinstance(asset, dict) or set(asset) != ASSET_FIELDS:
        return False
    if not valid_identity(identity(asset)):
        return False
    version = asset["version"]
    return (
        (".dev" in version) == development
        and asset["platform"] == "linux"
        and asset["architecture"] == architecture
        and asset["url"] == asset_url(version, architecture)
        and asset["release_notes_url"] == f"{PROJECT_RELEASES}/tag/v{version}"
        and type(asset["size_bytes"]) is int
        and 0 < asset["size_bytes"] <= MAX_ARTIFACT_BYTES
    )


class ArtifactTransportError(OSError):
    """The release transport could not provide a valid protocol response."""


@contextmanager
def _remote(url: str, timeout: int):
    try:
        with build_opener(ReleaseRedirect()).open(url, timeout=timeout) as response:
            yield response
    except HTTPException as exc:
        raise ArtifactTransportError("release HTTP transport failed") from exc


def read_catalog(source: str, architecture: str) -> list[dict]:
    with (
        _remote(source, timeout=3) if source == FEED_URL else Path(source).open("rb")
    ) as stream:
        payload = stream.read(MAX_CATALOG_BYTES + 1)
    if len(payload) > MAX_CATALOG_BYTES:
        raise ValueError("release catalog size limit exceeded")
    feed = json.loads(payload)
    if (
        not isinstance(feed, dict)
        or type(feed.get("schema_version")) is not int
        or feed["schema_version"] != 1
    ):
        raise ValueError("unsupported release catalog")
    releases = {}
    conflicting = set()
    for channel in ("stable", "development"):
        items = feed["channels"][channel]["server"]
        if not isinstance(items, list):
            raise TypeError("invalid Server release catalog")
        for asset in items:
            if not _valid_asset(asset, architecture, channel == "development"):
                continue
            version = asset["version"]
            if version in releases and releases[version] != asset:
                conflicting.add(version)
            releases[version] = asset
    return [asset for version, asset in releases.items() if version not in conflicting]


def _download(asset: dict, mirror: Path | None, destination: Path) -> None:
    source = (
        (mirror / asset_name(asset["version"], asset["architecture"])).open("rb")
        if mirror is not None
        else _remote(asset["url"], timeout=15)
    )
    digest = hashlib.sha256()
    expected_size = asset["size_bytes"]
    size = 0
    with source as stream, destination.open("wb") as output:
        while chunk := stream.read(min(1024 * 1024, expected_size - size + 1)):
            size += len(chunk)
            if size > expected_size:
                raise ValueError("release artifact size differs from catalog")
            digest.update(chunk)
            output.write(chunk)
    if size != expected_size:
        raise ValueError("release artifact size differs from catalog")
    if digest.hexdigest() != asset["sha256"]:
        raise ValueError("release artifact digest differs from catalog")


def _read_manifest(tar: tarfile.TarFile, asset: dict, python: str) -> str:
    member = tar.next()
    if (
        member is None
        or member.name != "manifest.json"
        or not member.isfile()
        or member.size > 4096
    ):
        raise ValueError("release archive must start with a small manifest.json")
    with tar.extractfile(member) as stream:
        manifest = json.load(stream)
    if (
        not isinstance(manifest, dict)
        or type(manifest.get("schema_version")) is not int
        or manifest["schema_version"] != 1
    ):
        raise ValueError("unsupported release archive manifest")
    for key in ("version", "commit", "platform", "architecture"):
        if manifest.get(key) != asset[key]:
            raise ValueError("release archive manifest differs from catalog")
    if manifest.get("python") != python:
        raise ValueError("release archive requires a different Python")
    server_wheel = manifest.get("server_wheel")
    if not valid(WHEEL, server_wheel) or not server_wheel.startswith(
        f"teamup_server-{asset['version']}-"
    ):
        raise ValueError("release archive must name its matching Server wheel")
    return server_wheel


def _unpack_wheels(tar: tarfile.TarFile, wheelhouse: Path) -> set[str]:
    wheelhouse.mkdir()
    seen = set()
    unpacked = 0
    while (member := tar.next()) is not None:
        folder, separator, name = member.name.partition("/")
        if not separator and folder == "wheelhouse" and member.isdir():
            continue
        if (
            folder != "wheelhouse"
            or not valid(WHEEL, name)
            or not member.isfile()
            or member.size <= 0
            or name in seen
            or len(seen) >= MAX_WHEELS
        ):
            raise ValueError("invalid release archive wheel entry")
        unpacked += member.size
        if unpacked > MAX_UNPACKED_BYTES:
            raise ValueError("release archive exceeds unpacked size limit")
        with (
            tar.extractfile(member) as source,
            (wheelhouse / name).open("xb") as target,
        ):
            while chunk := source.read(1024 * 1024):
                target.write(chunk)
        seen.add(name)
    return seen


def _check_core_version(server: str, version: str, wheels: Iterable[Path]) -> None:
    check = CoreWheelCheck(server, version)
    for wheel in wheels:
        with wheel.open("rb") as stream:
            check.inspect(wheel.name, stream)
    check.finish()


def verify_and_unpack(
    asset: dict, mirror: Path | None, staging: Path, python: str
) -> Path:
    bundle = staging / "release.tar.gz"
    _download(asset, mirror, bundle)
    wheelhouse = staging / "wheelhouse"
    with tarfile.open(bundle, "r|gz") as tar:
        server_wheel = _read_manifest(tar, asset, python)
        if server_wheel not in _unpack_wheels(tar, wheelhouse):
            raise ValueError("release archive lacks the Server wheel")
    _check_core_version(server_wheel, asset["version"], wheelhouse.glob("*.whl"))
    return wheelhouse / server_wheel


def package(
    version: str,
    commit: str,
    architecture: str,
    python: str,
    server_wheel: Path,
    wheelhouse: Path,
    output_dir: Path,
) -> Path:
    if (
        not valid(VERSION, version)
        or not valid(COMMIT, commit)
        or architecture not in ARCHITECTURES
        or not valid(PYTHON, python)
        or not valid(WHEEL, server_wheel.name)
        or not server_wheel.name.startswith(f"teamup_server-{version}-")
        or not server_wheel.is_file()
        or not wheelhouse.is_dir()
    ):
        raise ValueError("invalid Server wheel or release target")
    wheels = {wheel.name: wheel for wheel in wheelhouse.glob("*.whl")}
    wheels[server_wheel.name] = server_wheel
    if any(
        not valid(WHEEL, name) or not wheel.is_file() for name, wheel in wheels.items()
    ):
        raise ValueError("wheelhouse must contain regular wheel files")
    if (
        len(wheels) > MAX_WHEELS
        or sum(wheel.stat().st_size for wheel in wheels.values()) > MAX_UNPACKED_BYTES
    ):
        raise ValueError("wheelhouse exceeds release archive limits")
    _check_core_version(server_wheel.name, version, wheels.values())
    manifest = json.dumps(
        {
            "schema_version": 1,
            "version": version,
            "commit": commit,
            "platform": "linux",
            "architecture": architecture,
            "python": python,
            "server_wheel": server_wheel.name,
        }
    ).encode()
    output_dir.mkdir(parents=True, exist_ok=True)
    output = output_dir / asset_name(version, architecture)
    with output.open("xb") as archive:
        try:
            with tarfile.open(fileobj=archive, mode="w:gz") as tar:
                entry = tarfile.TarInfo("manifest.json")
                entry.size = len(manifest)
                tar.addfile(entry, BytesIO(manifest))
                for name, wheel in sorted(wheels.items()):
                    with wheel.open("rb") as stream:
                        entry = tarfile.TarInfo(f"wheelhouse/{name}")
                        entry.size = wheel.stat().st_size
                        tar.addfile(entry, stream)
            if archive.tell() > MAX_ARTIFACT_BYTES:
                raise ValueError("Server bundle exceeds release archive size limit")
        except BaseException:
            output.unlink()
            raise
    return output
