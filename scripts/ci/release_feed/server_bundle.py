"""Check the portable Server bundle format without extracting or installing it."""

from __future__ import annotations

import configparser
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
from itertools import product
from typing import BinaryIO

from scripts.ci.release_feed.catalog import MAX_SERVER_BYTES, Asset, FeedError
from scripts.ops.server_update.core_wheel import CoreWheelCheck

MAX_MANIFEST_BYTES = 4096
MAX_WHEEL_BYTES = 3 * MAX_SERVER_BYTES
MAX_WHEELS = 256
PILOT_MINOR = 14
PILOT_PYTHON = f"3.{PILOT_MINOR}"
PILOT_CPYTHON_TAG = f"cp3{PILOT_MINOR}"
GENERIC_PYTHON_TAGS = {
    "py3",
    PILOT_CPYTHON_TAG,
    *(f"py3{minor}" for minor in range(PILOT_MINOR + 1)),
}
ABI3_PYTHON_TAGS = {f"cp3{minor}" for minor in range(2, PILOT_MINOR + 1)}
LINUX_PLATFORM_ARCH = {"arm64": "aarch64", "x86_64": "x86_64"}
MANYLINUX = re.compile(r"manylinux_[0-9]+_[0-9]+")
WHEEL_STEM = re.compile(r"[^-]+-[^-]+(?:-[0-9][^-]*)?")
MAX_WHEEL_METADATA_BYTES = 1024 * 1024
WHEEL_NAME = re.compile(r"[a-zA-Z0-9_.+-]{1,251}\.whl")


class _EntryPointParser(configparser.ConfigParser):
    def optionxform(self, optionstr: str) -> str:
        return optionstr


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


def _matches_target(tag: tuple[str, str, str], architecture: str) -> bool:
    python, abi, platform = tag
    linux_arch = LINUX_PLATFORM_ARCH[architecture]
    linux_end = f"_{linux_arch}"
    policy = platform.removesuffix(linux_end)
    linux = platform.endswith(linux_end) and (
        policy in ("linux", "manylinux2014")
        or (linux_arch == "x86_64" and policy in ("manylinux1", "manylinux2010"))
        or MANYLINUX.fullmatch(policy) is not None
    )
    if abi == "none":
        return python in GENERIC_PYTHON_TAGS and (linux or platform == "any")
    return linux and (
        (python, abi) == (PILOT_CPYTHON_TAG, PILOT_CPYTHON_TAG)
        or (abi == "abi3" and python in ABI3_PYTHON_TAGS)
    )


def _filename_tags(name: str) -> tuple[str, set[tuple[str, str, str]]]:
    parts = name.removesuffix(".whl").rsplit("-", 3)
    if len(parts) != 4 or not WHEEL_STEM.fullmatch(parts[0]):
        raise FeedError(f"invalid wheel filename: {name}")
    stem, python, abi, platform = parts
    tags = set(product(python.split("."), abi.split("."), platform.split(".")))
    dist_info = "-".join(stem.split("-")[:2]) + ".dist-info"
    return dist_info, tags


def _read_wheel_metadata(wheel: zipfile.ZipFile, path: str) -> bytes:
    entry = wheel.getinfo(path)
    file_type = stat.S_IFMT(entry.external_attr >> 16)
    if (
        file_type not in (0, stat.S_IFREG)
        or not 0 < entry.file_size <= MAX_WHEEL_METADATA_BYTES
    ):
        raise FeedError("wheel metadata must be a bounded regular file")
    return wheel.read(entry)


def _verify_server_wheel(wheel: zipfile.ZipFile, dist_info: str, version: str) -> None:
    metadata_path = f"{dist_info}/METADATA"
    wheel_path = f"{dist_info}/WHEEL"
    record_path = f"{dist_info}/RECORD"
    entry_points_path = f"{dist_info}/entry_points.txt"
    required = {
        metadata_path,
        wheel_path,
        record_path,
        entry_points_path,
        "teamup_server/__init__.py",
        "teamup_server/main.py",
    }
    names = wheel.namelist()
    if len(names) != len(set(names)) or not required.issubset(names):
        raise FeedError("Server wheel is missing required package files or metadata")
    for path in required:
        file_type = stat.S_IFMT(wheel.getinfo(path).external_attr >> 16)
        if file_type not in (0, stat.S_IFREG):
            raise FeedError(
                "Server wheel metadata and package files must be regular files"
            )

    metadata = BytesHeaderParser().parsebytes(
        _read_wheel_metadata(wheel, metadata_path)
    )
    name = re.sub(r"[-_.]+", "-", metadata.get("Name", "")).lower()
    if name != "teamup-server" or metadata.get_all("Version") != [version]:
        raise FeedError("Server wheel metadata does not match the selected release")

    entry_points = _EntryPointParser(delimiters=("=",), interpolation=None)
    try:
        entry_points.read_string(
            _read_wheel_metadata(wheel, entry_points_path).decode("utf-8")
        )
    except configparser.Error as exc:
        raise FeedError("Server wheel has invalid entry point metadata") from exc
    command = entry_points.get("console_scripts", "teamup-server", fallback=None)
    if entry_points.defaults() or command != "teamup_server.main:main":
        raise FeedError(
            "Server wheel does not declare the expected teamup-server entry point"
        )

    records = csv.reader(
        io.StringIO(_read_wheel_metadata(wheel, record_path).decode("utf-8")),
        strict=True,
    )
    try:
        listed = {path for path, _hash, _size in records}
    except (ValueError, csv.Error) as exc:
        raise FeedError("Server wheel has invalid RECORD metadata") from exc
    if not required.issubset(listed):
        raise FeedError("Server wheel RECORD does not identify expected files")


def _verify_wheel(package: BinaryIO, name: str, asset: Asset, *, server: bool) -> None:
    dist_info, declared = _filename_tags(name)
    usable = {
        "-".join(tag) for tag in declared if _matches_target(tag, asset.architecture)
    }
    if not usable:
        raise FeedError(f"wheel has no compatible pilot CPython and Linux tag: {name}")
    with zipfile.ZipFile(package) as wheel:
        metadata_path = f"{dist_info}/WHEEL"
        if wheel.namelist().count(metadata_path) != 1:
            raise FeedError(f"wheel must contain its own WHEEL metadata: {name}")
        info = BytesHeaderParser().parsebytes(
            _read_wheel_metadata(wheel, metadata_path)
        )
        tags = set(info.get_all("Tag", []))
        if info.get("Wheel-Version") != "1.0" or not usable.intersection(tags):
            raise FeedError(
                f"wheel metadata does not declare a compatible filename tag: {name}"
            )
        if server:
            _verify_server_wheel(wheel, dist_info, asset.version)


def verify_server_bundle(package: BinaryIO, asset: Asset) -> None:
    """Verify a hashed archive's target and the wheelhouse layout expected by the host updater."""
    with tarfile.open(fileobj=package, mode="r|gz") as archive:
        expected = _server_wheel(archive, asset)
        check = CoreWheelCheck(expected, asset.version)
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
            contents = archive.extractfile(member)
            if contents is None:
                raise FeedError(f"cannot open wheel in the release bundle: {name}")
            with contents, tempfile.TemporaryFile() as wheel:
                shutil.copyfileobj(contents, wheel)
                wheel.seek(0)
                _verify_wheel(wheel, name, asset, server=name == expected)
                try:
                    check.inspect(name, wheel)
                except ValueError as exc:
                    raise FeedError(str(exc)) from exc
        if expected not in seen:
            raise FeedError(
                "Server release wheelhouse does not contain the Server wheel"
            )
        try:
            check.finish()
        except ValueError as exc:
            raise FeedError(str(exc)) from exc
