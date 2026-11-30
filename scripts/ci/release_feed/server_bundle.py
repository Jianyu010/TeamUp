"""Check the portable Server bundle format without extracting or installing it."""

from __future__ import annotations

import json
import re
import tarfile
from typing import BinaryIO

from scripts.ci.release_feed.catalog import MAX_SERVER_BYTES, Asset, FeedError

MAX_MANIFEST_BYTES = 4096
MAX_WHEEL_BYTES = 3 * MAX_SERVER_BYTES
MAX_WHEELS = 256
PYTHON = re.compile(r"3\.[1-9][0-9]*")
WHEEL_NAME = re.compile(r"[a-zA-Z0-9_.+-]+\.whl")


def _server_wheel(archive: tarfile.TarFile, asset: Asset) -> str:
    entry = archive.next()
    if (
        entry is None
        or entry.name != "manifest.json"
        or not entry.isfile()
        or not 0 < entry.size <= MAX_MANIFEST_BYTES
    ):
        raise FeedError("Server release must start with a bounded manifest.json")
    contents = archive.extractfile(entry)
    if contents is None:
        raise FeedError("cannot open Server release package manifest")
    with contents:
        manifest = json.load(contents)
    if (
        not isinstance(manifest, dict)
        or type(manifest.get("schema_version")) is not int
        or manifest["schema_version"] != 1
    ):
        raise FeedError("unsupported Server release bundle manifest schema")
    for field in ("version", "commit", "platform", "architecture"):
        if manifest.get(field) != getattr(asset, field):
            raise FeedError(
                "Server manifest identity does not match the selected release"
            )
    python = manifest.get("python")
    if not isinstance(python, str) or not PYTHON.fullmatch(python):
        raise FeedError(
            "Server manifest must identify the target CPython major.minor version"
        )
    wheel = manifest.get("server_wheel")
    if (
        not isinstance(wheel, str)
        or not WHEEL_NAME.fullmatch(wheel)
        or not wheel.startswith(f"teamup_server-{asset.version}-")
    ):
        raise FeedError("Server manifest must identify the matching Server wheel")
    return wheel


def verify_server_bundle(package: BinaryIO, asset: Asset) -> None:
    """Verify a hashed archive's target and the wheelhouse layout expected by the host updater."""
    with tarfile.open(fileobj=package, mode="r|gz") as archive:
        expected = _server_wheel(archive, asset)
        seen: set[str] = set()
        wheel_bytes = 0
        while (member := archive.next()) is not None:
            if member.name == "wheelhouse" and member.isdir():
                continue
            folder, _, name = member.name.partition("/")
            if (
                folder != "wheelhouse"
                or not WHEEL_NAME.fullmatch(name)
                or not member.isfile()
                or member.size <= 0
                or name in seen
            ):
                raise FeedError("invalid Server release wheelhouse entry")
            seen.add(name)
            wheel_bytes += member.size
            if len(seen) > MAX_WHEELS or wheel_bytes > MAX_WHEEL_BYTES:
                raise FeedError("Server release wheelhouse exceeds the bundle limits")
        if expected not in seen:
            raise FeedError(
                "Server release wheelhouse does not contain the Server wheel"
            )
