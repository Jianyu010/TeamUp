"""Shared first-party wheel identity checks for the publisher and update worker."""

import re
import stat
from email.parser import BytesHeaderParser
from typing import BinaryIO
from zipfile import BadZipFile, ZipFile

_MAX_METADATA = 1024 * 1024
_CORE_REQUIREMENT = re.compile(
    r"\s*teamup[-_.]+core(?=$|[\s\[<>=!~@;(])", re.IGNORECASE
)


class CoreWheelCheck:
    """Inspect either archive order without loading wheel contents into memory."""

    def __init__(self, server_wheel: str, version: str):
        self.server_wheel = server_wheel
        self.version = version
        self.required = False
        self.found = False

    def inspect(self, name: str, stream: BinaryIO) -> None:
        server = name == self.server_wheel
        if not server and not re.fullmatch(
            r"teamup[_.]+core", name.partition("-")[0], re.IGNORECASE
        ):
            return
        package = "teamup-server" if server else "teamup-core"
        prefix = f"{package.replace('-', '_')}-{self.version}"
        if not name.startswith(prefix + "-"):
            raise ValueError(
                f"{package} wheel filename does not match the release version"
            )
        path = f"{prefix}.dist-info/METADATA"
        try:
            with ZipFile(stream) as wheel:
                records = [
                    entry
                    for entry in wheel.infolist()
                    if entry.filename.endswith(".dist-info/METADATA")
                ]
                if len(records) != 1 or records[0].filename != path:
                    raise ValueError(
                        f"Expected exactly one matching {package} METADATA"
                    )
                entry = records[0]
                if (
                    stat.S_IFMT(entry.external_attr >> 16) not in (0, stat.S_IFREG)
                    or not 0 < entry.file_size <= _MAX_METADATA
                ):
                    raise ValueError(f"Invalid {package} wheel metadata")
                metadata = BytesHeaderParser().parsebytes(wheel.read(entry))
        except (BadZipFile, RuntimeError, NotImplementedError) as exc:
            raise ValueError(f"Cannot read {package} wheel metadata") from exc
        names = [
            re.sub(r"[-_.]+", "-", item).lower()
            for item in metadata.get_all("Name", [])
        ]
        if names != [package] or metadata.get_all("Version") != [self.version]:
            raise ValueError(f"{package} metadata does not match the release version")
        if server:
            self.required = any(
                _CORE_REQUIREMENT.match(dep)
                for dep in metadata.get_all("Requires-Dist", [])
            )
        elif self.found:
            raise ValueError("Multiple teamup-core wheels in release")
        else:
            self.found = True

    def finish(self) -> None:
        if self.required and not self.found:
            raise ValueError("Release lacks the required matching teamup-core wheel")
