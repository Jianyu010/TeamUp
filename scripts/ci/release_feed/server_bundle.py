"""Check the portable Server bundle format without extracting or installing it."""

from __future__ import annotations

import csv
import io
import json
import re
import shutil
import stat
import tarfile
import tempfile
import zipfile
from email.parser import BytesHeaderParser
from typing import BinaryIO

from scripts.ci.release_feed.catalog import MAX_SERVER_BYTES, Asset, FeedError

MAX_MANIFEST_BYTES = 4096
MAX_WHEEL_BYTES = 3 * MAX_SERVER_BYTES
MAX_WHEELS = 256
PILOT_PYTHON = "3.14"
MAX_WHEEL_METADATA_BYTES = 1024 * 1024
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
    if manifest.get("python") != PILOT_PYTHON:
        raise FeedError(f"Server release must target pilot CPython {PILOT_PYTHON}")
    wheel = manifest.get("server_wheel")
    if (
        not isinstance(wheel, str)
        or not WHEEL_NAME.fullmatch(wheel)
        or not wheel.startswith(f"teamup_server-{asset.version}-")
    ):
        raise FeedError("Server manifest must identify the matching Server wheel")
    return wheel


def _verify_wheel(package: BinaryIO, version: str) -> None:
    dist_info = f"teamup_server-{version}.dist-info"
    metadata_path = f"{dist_info}/METADATA"
    wheel_path = f"{dist_info}/WHEEL"
    record_path = f"{dist_info}/RECORD"
    required = {
        metadata_path,
        wheel_path,
        record_path,
        "teamup_server/__init__.py",
        "teamup_server/main.py",
    }
    with zipfile.ZipFile(package) as wheel:
        names = wheel.namelist()
        if len(names) != len(set(names)) or not required.issubset(names):
            raise FeedError(
                "Server wheel is missing required package files or metadata"
            )
        for path in required:
            file_type = stat.S_IFMT(wheel.getinfo(path).external_attr >> 16)
            if file_type not in (0, stat.S_IFREG):
                raise FeedError(
                    "Server wheel metadata and package files must be regular files"
                )
        for path in (metadata_path, wheel_path, record_path):
            if not 0 < wheel.getinfo(path).file_size <= MAX_WHEEL_METADATA_BYTES:
                raise FeedError("Server wheel metadata has invalid size")
        parser = BytesHeaderParser()
        metadata = parser.parsebytes(wheel.read(metadata_path))
        name = re.sub(r"[-_.]+", "-", metadata.get("Name", "")).lower()
        if name != "teamup-server" or metadata.get_all("Version") != [version]:
            raise FeedError("Server wheel metadata does not match the selected release")
        info = parser.parsebytes(wheel.read(wheel_path))
        if info.get("Wheel-Version") != "1.0" or not info.get_all("Tag"):
            raise FeedError("Server wheel has invalid WHEEL metadata")
        records = csv.reader(
            io.StringIO(wheel.read(record_path).decode("utf-8")), strict=True
        )
        try:
            listed = {path for path, _hash, _size in records}
        except (ValueError, csv.Error) as exc:
            raise FeedError("Server wheel has invalid RECORD metadata") from exc
        if not required.issubset(listed):
            raise FeedError("Server wheel RECORD does not identify expected files")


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
            if name == expected:
                contents = archive.extractfile(member)
                if contents is None:
                    raise FeedError(
                        "cannot open the Server wheel in the release bundle"
                    )
                with contents, tempfile.TemporaryFile() as wheel:
                    shutil.copyfileobj(contents, wheel)
                    wheel.seek(0)
                    _verify_wheel(wheel, asset.version)
        if expected not in seen:
            raise FeedError(
                "Server release wheelhouse does not contain the Server wheel"
            )
