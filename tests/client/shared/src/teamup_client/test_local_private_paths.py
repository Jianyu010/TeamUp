import subprocess
import sys

import pytest
from teamup_client._local import LocalError, private_directory

from tests._env import minimal_env

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="POSIX mode bits")
windows_only = pytest.mark.skipif(sys.platform != "win32", reason="Windows ACLs")


@posix_only
def test_a_shared_directory_is_refused_with_the_existing_message(tmp_path):
    folder = tmp_path / "shared"
    folder.mkdir(mode=0o755)
    with pytest.raises(LocalError) as error:
        private_directory(folder)
    assert str(error.value) == (
        "Socket directory must be owned by the current user and private"
    )


@posix_only
def test_a_created_directory_is_private_on_posix(tmp_path):
    folder = tmp_path / "private"
    private_directory(folder, create=True)
    assert private_directory(folder) is None


@windows_only
def test_a_shared_directory_is_refused_with_a_message_that_names_the_fix(tmp_path):
    folder = tmp_path / "shared"
    folder.mkdir()

    granted = subprocess.run(
        ["icacls", str(folder), "/grant", "*S-1-5-32-545:(R)"],
        capture_output=True,
        text=True,
        check=False,
        env=minimal_env(),
    )
    assert granted.returncode == 0, granted.stdout
    with pytest.raises(LocalError) as error:
        private_directory(folder)
    message = str(error.value)
    assert "private_path_acl_unsafe" in message
    assert "icacls" in message and "%LOCALAPPDATA%" in message
    # The refusal never names the path.
    assert str(folder) not in message


@windows_only
def test_a_created_directory_is_private_on_windows(tmp_path):
    folder = tmp_path / "private"
    private_directory(folder, create=True)
    assert private_directory(folder) is None
