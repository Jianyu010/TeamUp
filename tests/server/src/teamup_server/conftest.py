import subprocess
import sys

import pytest
from teamup_server.private_paths import PrivatePathError, require_windows_private


@pytest.fixture(autouse=True)
def _private_tmp_path(tmp_path):
    if sys.platform == "win32":
        try:
            require_windows_private(tmp_path)
        except PrivatePathError:
            user = subprocess.run(
                ["whoami"], capture_output=True, text=True, check=True
            ).stdout.strip()
            subprocess.run(
                [
                    "icacls",
                    str(tmp_path),
                    "/inheritance:r",
                    "/grant:r",
                    f"{user}:(OI)(CI)F",
                    "/remove:g",
                    "*S-1-5-18",
                    "*S-1-5-32-544",
                    "*S-1-3-4",
                ],
                check=True,
                capture_output=True,
            )
    yield
