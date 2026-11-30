"""Validate the macOS Client bundle's identity and expected application files."""

from __future__ import annotations

import json
import plistlib
import stat
import struct
import zipfile
from typing import BinaryIO

from scripts.ci.release_feed.catalog import MAC_ARCHITECTURES, Asset, FeedError

APP = "TeamUp.app/Contents"
RESOURCES = f"{APP}/Resources"
RUNTIME = f"{RESOURCES}/runtime"
MAX_MANIFEST_BYTES = 64 * 1024
MAX_ASAR_HEADER_BYTES = 1024 * 1024
MACHO_CPU = {"arm64": 0x0100000C, "x86_64": 0x01000007}


def _entry(
    archive: zipfile.ZipFile, name: str, *, executable: bool = False
) -> zipfile.ZipInfo:
    entries = [entry for entry in archive.infolist() if entry.filename == name]
    if len(entries) != 1:
        raise FeedError(f"Client archive must contain one {name}")
    entry = entries[0]
    mode = entry.external_attr >> 16
    if (
        entry.file_size <= 0
        or not stat.S_ISREG(mode)
        or (executable and not mode & 0o111)
    ):
        raise FeedError(f"Client archive entry has invalid type or permissions: {name}")
    return entry


def _small_file(archive: zipfile.ZipFile, name: str) -> bytes:
    entry = _entry(archive, name)
    if entry.file_size > MAX_MANIFEST_BYTES:
        raise FeedError(f"Client archive metadata exceeds the size limit: {name}")
    return archive.read(entry)


def _macho(archive: zipfile.ZipFile, path: str, architecture: str) -> None:
    with archive.open(_entry(archive, path, executable=True)) as binary:
        header = binary.read(32)
    if len(header) != 32 or struct.unpack_from("<2I", header) != (
        0xFEEDFACF,
        MACHO_CPU[architecture],
    ):
        raise FeedError(
            f"Client archive executable does not match {architecture}: {path}"
        )


def _verify_asar(archive: zipfile.ZipFile) -> None:
    entry = _entry(archive, f"{RESOURCES}/app.asar")
    with archive.open(entry) as stream:
        fixed_header = stream.read(16)
        if len(fixed_header) != 16:
            raise FeedError("Client app.asar header is missing")
        size_prefix, header_bytes, payload_bytes, json_bytes = struct.unpack(
            "<4I", fixed_header
        )
        if (
            size_prefix != 4
            or header_bytes != payload_bytes + 4
            or not 0 < json_bytes <= min(MAX_ASAR_HEADER_BYTES, payload_bytes - 4)
            or entry.file_size <= 8 + header_bytes
        ):
            raise FeedError("Client app.asar header has invalid bounds")
        header = json.loads(stream.read(json_bytes))
    files = header.get("files") if isinstance(header, dict) else None
    for name in ("package.json", "main.cjs"):
        entry_metadata = files.get(name) if isinstance(files, dict) else None
        if (
            not isinstance(entry_metadata, dict)
            or type(entry_metadata.get("size")) is not int
            or entry_metadata["size"] <= 0
        ):
            raise FeedError(f"Client app.asar lacks {name}")


def verify_client_bundle(package: BinaryIO, asset: Asset) -> None:
    with zipfile.ZipFile(package) as archive:
        manifest = json.loads(_small_file(archive, f"{RUNTIME}/build.json"))
        expected = {
            "version": asset.version,
            "architecture": MAC_ARCHITECTURES[asset.architecture],
            "commit": asset.commit,
        }
        if not isinstance(manifest, dict) or any(
            manifest.get(key) != value for key, value in expected.items()
        ):
            raise FeedError(
                "Client runtime manifest does not match the selected version, architecture, and commit"
            )
        try:
            plist = plistlib.loads(_small_file(archive, f"{APP}/Info.plist"))
        except plistlib.InvalidFileException as exc:
            raise FeedError("Client application Info.plist is invalid") from exc
        if not isinstance(plist, dict) or (
            plist.get("CFBundleExecutable"),
            plist.get("CFBundlePackageType"),
        ) != ("TeamUp", "APPL"):
            raise FeedError(
                "Client application Info.plist does not describe TeamUp.app"
            )
        _macho(archive, f"{APP}/MacOS/TeamUp", asset.architecture)
        _macho(archive, f"{RUNTIME}/bin/python", asset.architecture)
        _entry(archive, f"{RUNTIME}/bin/teamup-client", executable=True)
        _entry(archive, f"{RUNTIME}/bin/teamup-mcp", executable=True)
        _verify_asar(archive)
