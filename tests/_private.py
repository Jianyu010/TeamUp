"""Private Server storage for tests using the public provisioning CLI."""

import subprocess
import sys
from pathlib import Path

from tests._env import minimal_env
from tests._source import ROOT, SERVER_PYTHONPATH

_PRIVATE_DATA_DIRS: dict[Path, Path] = {}


def private_data_dir(root, name: str = "data") -> Path:
    """Return a private data folder on Windows; Linux/macOS keep the same path."""
    base = Path(root)
    if sys.platform != "win32":
        return base
    folder = base / name
    if folder not in _PRIVATE_DATA_DIRS:
        _PRIVATE_DATA_DIRS[folder] = provision_private_root(folder)
    return _PRIVATE_DATA_DIRS[folder]


def provision_private_root(path):
    """Create an owner-only Windows storage root with the published CLI."""
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "teamup_server.main",
            "provision",
            "--path",
            str(path),
        ],
        cwd=ROOT,
        check=False,
        env=minimal_env({"PYTHONPATH": SERVER_PYTHONPATH}),
        capture_output=True,
        text=True,
        timeout=60,
    )
    if result.returncode != 0:
        raise AssertionError(f"provision failed: {result.stderr[-500:]}")
    return Path(path)
