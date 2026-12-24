import sys

import pytest


@pytest.fixture
def tmp_path(tmp_path):
    """A directory the backup scripts accept as private on every platform.

    On Windows they refuse a folder whose access list admits another account, which is what
    pytest's own temporary folder has (docs/modules/server-backup.md, "Private creation").
    """
    if sys.platform != "win32":
        return tmp_path
    from teamup_server.private_paths import create_private_directory

    return create_private_directory(tmp_path / "private")
