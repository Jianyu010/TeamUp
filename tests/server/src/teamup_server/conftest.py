import sys

import pytest
from teamup_server.private_paths import create_private_directory


@pytest.fixture
def tmp_path(tmp_path_factory):
    root = tmp_path_factory.mktemp("private-root")
    if sys.platform == "win32":
        private = create_private_directory(root / "data")
        (private / ".teamup-first-setup").touch()
        return private
    return root
