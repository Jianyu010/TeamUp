import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import pytest
from teamup_client._private_paths import (
    OWNER_RIGHTS_SID,
    TRUSTED_SIDS,
    PrivatePathError,
    _accepted_entry_sids,
    _accepted_owner_sids,
    require_private_path,
)

from tests._env import minimal_env

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="POSIX mode bits")
windows_only = pytest.mark.skipif(sys.platform != "win32", reason="Windows ACLs")


def _grant(path, sid, rights):
    granted = subprocess.run(
        ["icacls", str(path), "/grant", f"*{sid}:{rights}"],
        capture_output=True,
        text=True,
        check=False,
        env=minimal_env(),
    )
    assert granted.returncode == 0, granted.stdout + granted.stderr


def _grant_users(path, rights):
    # S-1-5-32-545 is the local Users group: what a shared folder grants.
    _grant(path, "S-1-5-32-545", rights)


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
    assert OWNER_RIGHTS_SID == "S-1-3-4"


def test_the_owner_must_be_the_user_or_a_trusted_account():
    user = "S-1-5-21-1"
    accepted = _accepted_owner_sids(user, TRUSTED_SIDS)
    # An elevated session makes the Administrators group the owner of what it
    # creates, and an installer can leave a file owned by SYSTEM.
    assert accepted == {user, "S-1-5-18", "S-1-5-32-544"}
    # Any other account stays a refusal, however the session was started.
    assert "S-1-5-32-545" not in accepted
    assert "S-1-5-21-2" not in accepted


def test_an_entry_may_name_the_owner_the_user_a_trusted_account_or_owner_rights():
    # In an elevated session the owner is the Administrators group while the
    # inherited entry names the user, so both have to be accepted.
    accepted = _accepted_entry_sids("S-1-5-32-544", "S-1-5-21-1", TRUSTED_SIDS)
    assert accepted == {"S-1-5-32-544", "S-1-5-21-1", "S-1-3-4", "S-1-5-18"}
    # Everyone else, including the Users group, stays a refusal.
    assert "S-1-5-32-545" not in accepted
    assert "S-1-1-0" not in accepted
    assert "S-1-5-11" not in accepted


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
def test_a_folder_made_in_an_admin_session_is_accepted_in_a_normal_one():
    folder = _localappdata_folder()
    try:
        taken = subprocess.run(
            ["icacls", str(folder), "/setowner", "*S-1-5-32-544"],
            capture_output=True,
            text=True,
            check=False,
            env=minimal_env(),
        )
        if taken.returncode != 0:
            pytest.skip(f"this session cannot change an owner: {taken.stdout}")
        # An elevated session makes the Administrators group the owner while the
        # inherited entry still names the user, and a normal session then reads
        # the folder.
        assert require_private_path(folder, directory=True) == folder
    finally:
        shutil.rmtree(folder, ignore_errors=True)


@windows_only
def test_a_folder_made_in_a_normal_session_is_accepted_in_an_admin_one():
    folder = _localappdata_folder()
    try:
        # An elevated session has the same token user, and the check no longer
        # reads the token's owner, so this folder is accepted in either one.
        # Python's mkdir(mode=0o700) leaves an OWNER RIGHTS entry like this.
        granted = subprocess.run(
            ["icacls", str(folder), "/grant", f"*{OWNER_RIGHTS_SID}:(R)"],
            capture_output=True,
            text=True,
            check=False,
            env=minimal_env(),
        )
        if granted.returncode != 0:
            pytest.skip(f"icacls cannot add an OWNER RIGHTS entry here: {granted.stdout}")
        assert require_private_path(folder, directory=True) == folder
    finally:
        shutil.rmtree(folder, ignore_errors=True)


@windows_only
def test_owner_rights_does_not_excuse_a_foreign_owner(monkeypatch):
    from teamup_client import _private_paths

    folder = _localappdata_folder()
    try:
        # OWNER RIGHTS grants only the object's owner, so the owner check has to
        # come first: a folder owned by someone else is refused whatever its
        # entries say.
        granted = subprocess.run(
            ["icacls", str(folder), "/grant", f"*{OWNER_RIGHTS_SID}:(R)"],
            capture_output=True,
            text=True,
            check=False,
            env=minimal_env(),
        )
        if granted.returncode != 0:
            pytest.skip(f"icacls cannot add an OWNER RIGHTS entry here: {granted.stdout}")
        monkeypatch.setattr(
            _private_paths, "_current_sid_string", lambda: "S-1-5-21-1-2-3-4"
        )
        with pytest.raises(PrivatePathError) as error:
            require_private_path(folder, directory=True)
        assert error.value.category == "private_path_owner_mismatch"
    finally:
        shutil.rmtree(folder, ignore_errors=True)


@windows_only
def test_the_documented_icacls_commands_make_a_shared_folder_private():
    folder = _localappdata_folder()
    try:
        # An entry added directly, which /inheritance:r alone would not remove.
        _grant_users_read(folder)
        with pytest.raises(PrivatePathError) as error:
            require_private_path(folder, directory=True)
        assert error.value.category == "private_path_acl_unsafe"
        account = subprocess.run(
            ["whoami"],
            capture_output=True,
            text=True,
            check=True,
            env=minimal_env(),
        ).stdout.strip()
        # These two commands are the ones the Windows guide documents.
        for command in (
            ["icacls", str(folder), "/reset", "/T"],
            [
                "icacls",
                str(folder),
                "/inheritance:r",
                "/grant:r",
                f"{account}:(OI)(CI)F",
                "*S-1-5-18:(OI)(CI)F",
                "*S-1-5-32-544:(OI)(CI)F",
            ],
        ):
            result = subprocess.run(
                command,
                capture_output=True,
                text=True,
                check=False,
                env=minimal_env(),
            )
            assert result.returncode == 0, result.stdout + result.stderr
        assert require_private_path(folder, directory=True) == folder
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
