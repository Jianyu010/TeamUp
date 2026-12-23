import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import pytest
from teamup_client._private_paths import (
    TRUSTED_SIDS,
    PrivatePathError,
    _accepted_owner_sids,
    require_private_path,
)

from tests._env import minimal_env

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="POSIX mode bits")
windows_only = pytest.mark.skipif(sys.platform != "win32", reason="Windows ACLs")


def _grant_users(path, rights):
    # S-1-5-32-545 is the local Users group: what a shared folder grants.
    granted = subprocess.run(
        ["icacls", str(path), "/grant", f"*S-1-5-32-545:{rights}"],
        capture_output=True,
        text=True,
        check=False,
        env=minimal_env(),
    )
    assert granted.returncode == 0, granted.stdout + granted.stderr


def _grant_users_read(path):
    _grant_users(path, "(R)")


def _localappdata_folder():
    """A folder in the default location, which the Client accepts as it is."""
    folder = Path(os.environ["LOCALAPPDATA"]) / f"teamup-private-{uuid4().hex}"
    folder.mkdir()
    return folder


@posix_only
def test_a_private_directory_is_accepted(tmp_path):
    folder = tmp_path / "private"
    folder.mkdir(mode=0o700)
    assert require_private_path(folder, directory=True) == folder


@posix_only
def test_a_directory_other_users_can_read_is_refused(tmp_path):
    folder = tmp_path / "shared"
    folder.mkdir(mode=0o755)
    with pytest.raises(PrivatePathError) as error:
        require_private_path(folder, directory=True)
    assert error.value.category == "private_path_acl_unsafe"
    # The check never changes permissions for the caller.
    assert stat.S_IMODE(folder.stat().st_mode) == 0o755


@posix_only
def test_a_private_file_is_accepted(tmp_path):
    path = tmp_path / "config.json"
    path.write_text("{}", encoding="utf-8")
    path.chmod(0o600)
    assert require_private_path(path, directory=False) == path


@posix_only
def test_a_file_other_users_can_read_is_refused(tmp_path):
    path = tmp_path / "config.json"
    path.write_text("{}", encoding="utf-8")
    path.chmod(0o644)
    with pytest.raises(PrivatePathError) as error:
        require_private_path(path, directory=False)
    assert error.value.category == "private_path_acl_unsafe"


@posix_only
def test_a_link_is_refused(tmp_path):
    folder = tmp_path / "private"
    folder.mkdir(mode=0o700)
    link = tmp_path / "link"
    link.symlink_to(folder)
    with pytest.raises(PrivatePathError) as error:
        require_private_path(link, directory=True)
    assert error.value.category == "private_path_reparse"


def test_the_wrong_kind_of_path_is_refused(tmp_path):
    path = tmp_path / "config.json"
    path.write_text("{}", encoding="utf-8")
    if sys.platform != "win32":
        path.chmod(0o600)
    with pytest.raises(PrivatePathError) as error:
        require_private_path(path, directory=True)
    assert error.value.category == "private_path_type"


def test_a_missing_path_is_not_a_privacy_refusal(tmp_path):
    # Callers tell "there is no socket yet" from "this socket is not private",
    # so a path that does not exist must not become a refusal.
    with pytest.raises(FileNotFoundError):
        require_private_path(tmp_path / "absent", directory=True)
    with pytest.raises(FileNotFoundError):
        require_private_path(tmp_path / "absent.json", directory=False)
    with pytest.raises(FileNotFoundError):
        require_private_path(tmp_path / "absent" / "client.sock", directory=False)


def test_the_trusted_accounts_are_only_system_and_administrators():
    assert TRUSTED_SIDS == {"S-1-5-18", "S-1-5-32-544"}


def test_only_a_trusted_token_owner_may_own_the_path():
    user = "S-1-5-21-1"
    # An elevated session makes the Administrators group its token owner, and
    # then the files it creates are owned by that group.
    assert _accepted_owner_sids(user, "S-1-5-32-544", TRUSTED_SIDS) == {
        user,
        "S-1-5-32-544",
    }
    assert _accepted_owner_sids(user, user, TRUSTED_SIDS) == {user}
    # Any other group stays a refusal, however the session was started.
    assert _accepted_owner_sids(user, "S-1-5-32-545", TRUSTED_SIDS) == {user}
    assert _accepted_owner_sids(user, "S-1-5-21-2", TRUSTED_SIDS) == {user}


@windows_only
def test_the_default_localappdata_folder_is_accepted():
    folder = _localappdata_folder()
    try:
        assert require_private_path(folder, directory=True) == folder
    finally:
        folder.rmdir()


@windows_only
def test_a_folder_another_account_can_read_is_refused():
    folder = _localappdata_folder()
    try:
        _grant_users_read(folder)
        with pytest.raises(PrivatePathError) as error:
            require_private_path(folder, directory=True)
        assert error.value.category == "private_path_acl_unsafe"
    finally:
        shutil.rmtree(folder, ignore_errors=True)


@windows_only
def test_an_inherit_only_entry_is_skipped_but_a_plain_one_is_refused():
    folder = _localappdata_folder()
    try:
        # (IO) makes the entry inherit-only: it grants nothing on this folder,
        # only on what is created inside it, and those are checked one by one.
        _grant_users(folder, "(OI)(CI)(IO)(R)")
        listing = subprocess.run(
            ["icacls", str(folder)],
            capture_output=True,
            text=True,
            check=False,
            env=minimal_env(),
        )
        assert listing.returncode == 0, listing.stdout + listing.stderr
        if not any("Users" in line and "(IO)" in line for line in listing.stdout.splitlines()):
            pytest.skip("icacls did not keep an inherit-only entry on this runner")
        assert require_private_path(folder, directory=True) == folder
    finally:
        shutil.rmtree(folder, ignore_errors=True)


@windows_only
def test_a_folder_owned_by_the_token_owner_is_accepted():
    from teamup_client import _private_paths

    user_sid, owner_sid = _private_paths._current_token_sids()
    if owner_sid == user_sid:
        pytest.skip("this session's token owner is the user, not a group")
    folder = _localappdata_folder()
    try:
        taken = subprocess.run(
            ["icacls", str(folder), "/setowner", f"*{owner_sid}"],
            capture_output=True,
            text=True,
            check=False,
            env=minimal_env(),
        )
        if taken.returncode != 0:
            pytest.skip(f"this session cannot change an owner: {taken.stdout}")
        assert require_private_path(folder, directory=True) == folder
    finally:
        shutil.rmtree(folder, ignore_errors=True)


@windows_only
def test_an_inherited_dacl_is_refused_when_a_protected_one_is_required():
    folder = _localappdata_folder()
    try:
        with pytest.raises(PrivatePathError) as error:
            require_private_path(folder, directory=True, protected_dacl=True)
        assert error.value.category == "private_path_acl_unsafe"
    finally:
        shutil.rmtree(folder, ignore_errors=True)


@windows_only
def test_a_file_another_account_can_read_is_refused_through_its_handle():
    from teamup_client._private_paths import require_private_file_handle

    folder = _localappdata_folder()
    try:
        path = folder / "config.json"
        path.write_text("{}", encoding="utf-8")
        _grant_users_read(path)
        fd = os.open(path, os.O_RDONLY)
        try:
            with pytest.raises(PrivatePathError) as error:
                require_private_file_handle(fd, path)
            assert error.value.category == "private_path_acl_unsafe"
        finally:
            os.close(fd)
    finally:
        shutil.rmtree(folder, ignore_errors=True)


@windows_only
def test_the_open_handle_is_checked_and_the_path_must_still_name_it():
    from teamup_client._private_paths import require_private_file_handle

    folder = _localappdata_folder()
    try:
        first = folder / "first.json"
        first.write_text("{}", encoding="utf-8")
        second = folder / "second.json"
        second.write_text("{}", encoding="utf-8")
        fd = os.open(first, os.O_RDONLY)
        try:
            require_private_file_handle(fd, first)
            # The handle describes the first file, so a path that now names
            # another one must not pass as a description of it.
            with pytest.raises(PrivatePathError) as error:
                require_private_file_handle(fd, second)
            assert error.value.category == "private_path_identity_changed"
        finally:
            os.close(fd)
    finally:
        shutil.rmtree(folder, ignore_errors=True)
