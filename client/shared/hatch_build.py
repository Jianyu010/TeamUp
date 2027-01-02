"""Hatchling build hook: pack TeamUp's DSH plugin into the Client's wheel.

DSH installs the plugin from a packed archive and not from a folder, because a folder link
misses the plugin's own dependency, and a person's computer may have no npm. The wheel therefore
carries `teamup_harnesses/dsh-wake-plugin/teamup-dsh-wake.tgz`, built here from the plugin's own
sources whenever the wheel is built, also from a source distribution. It is never checked in, so
it cannot become a second copy that is out of date.
"""

from __future__ import annotations

import gzip
import io
import json
import tarfile
import tempfile
from pathlib import Path, PurePosixPath
from typing import Any

from hatchling.builders.hooks.plugin.interface import BuildHookInterface

PLUGIN = Path("harnesses/dsh-wake-plugin")
ARCHIVE = "teamup_harnesses/dsh-wake-plugin/teamup-dsh-wake.tgz"
# A fixed time and no owner, so that the same sources always give the same archive.
MTIME = 315532800  # 1980-01-01T00:00:00Z


class DshPluginArchive(BuildHookInterface):
    """Add the packed DSH plugin to the wheel."""

    PLUGIN_NAME = "dsh-plugin-archive"

    def initialize(self, version: str, build_data: dict[str, Any]) -> None:
        if self.target_name != "wheel":
            return
        self._temporary = tempfile.TemporaryDirectory(prefix="teamup-dsh-wake-")
        archive = Path(self._temporary.name) / "teamup-dsh-wake.tgz"
        archive.write_bytes(pack(Path(self.root) / PLUGIN))
        build_data["force_include"][str(archive)] = ARCHIVE

    def finalize(self, version: str, build_data: dict[str, Any], artifact_path: str) -> None:
        temporary = getattr(self, "_temporary", None)
        if temporary is not None:
            temporary.cleanup()


def pack(plugin: Path) -> bytes:
    """The npm archive of the plugin: `package/<name>` for `package.json` and every file it names."""
    manifest = json.loads((plugin / "package.json").read_text("utf-8"))
    names = dict.fromkeys(["package.json", *manifest["files"]])
    tar = io.BytesIO()
    with tarfile.open(fileobj=tar, mode="w", format=tarfile.PAX_FORMAT) as archive:
        for name in names:
            relative = PurePosixPath(name)
            path = plugin / name
            if relative.is_absolute() or ".." in relative.parts or not path.is_file():
                raise FileNotFoundError(f"The DSH plugin's package.json names {name!r}, which is not a file in {plugin}")
            info = tarfile.TarInfo(f"package/{name}")
            data = path.read_bytes()
            info.size = len(data)
            info.mtime = MTIME
            info.mode = 0o644
            info.type = tarfile.REGTYPE
            info.uid = info.gid = 0
            info.uname = info.gname = ""
            archive.addfile(info, io.BytesIO(data))
    packed = io.BytesIO()
    with gzip.GzipFile(fileobj=packed, mode="wb", mtime=0) as compressed:
        compressed.write(tar.getvalue())
    return packed.getvalue()
