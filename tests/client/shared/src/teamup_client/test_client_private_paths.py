import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import pytest
from teamup_client._local import LocalError, private_file
from teamup_client._private_paths import (
    INHERIT_ONLY_ACE,
    OWNER_RIGHTS_SID,
    TRUSTED_SIDS,
    Ace,
    PrivatePathError,
    decide_private_path,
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


def _account():
    """The current account as `icacls` names it, which is what the guides use."""
    return subprocess.run(
        ["whoami"],
        capture_output=True,
        text=True,
        check=True,
        env=minimal_env(),
    ).stdout.strip()


def _grant_account(path, rights):
    granted = subprocess.run(
        ["icacls", str(path), "/grant", f"{_account()}:{rights}"],
        capture_output=True,
        text=True,
        check=False,
        env=minimal_env(),
    )
    assert granted.returncode == 0, granted.stdout + granted.stderr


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


@windows_only
def test_a_linked_folder_is_refused():
    folder = _localappdata_folder()
    target = folder / "target"
    target.mkdir()
    sentinel = target / "keep.txt"
    sentinel.write_text("keep", encoding="utf-8")
    link = folder / "link"
    try:
        # A junction needs no special rights, unlike a directory symlink.
        made = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            capture_output=True,
            text=True,
            check=False,
            env=minimal_env(),
        )
        assert made.returncode == 0, made.stdout + made.stderr
        assert link.is_junction()
        with pytest.raises(PrivatePathError) as error:
            require_private_path(link, directory=True)
        assert error.value.category == "private_path_reparse"
        # Nothing was created or changed through the junction.
        assert link.is_junction()
        assert sorted(path.name for path in target.iterdir()) == ["keep.txt"]
        assert sentinel.read_text(encoding="utf-8") == "keep"
    finally:
        if link.is_junction():
            os.rmdir(link)
        shutil.rmtree(folder, ignore_errors=True)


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


# The rule itself, decided from SIDs and flags with no Windows call, so it is
# checked on Linux and macOS too even when a Windows case has to be skipped.
USER = "S-1-5-21-1"
OTHER = "S-1-5-21-2"
USERS_GROUP = "S-1-5-32-545"


def test_the_decision_accepts_an_administrators_owner_with_an_entry_for_the_user():
    assert (
        decide_private_path(
            "S-1-5-32-544", [Ace(USER), Ace("S-1-5-18")], USER
        )
        is None
    )


def test_the_decision_accepts_a_user_owner_with_owner_rights_and_trusted_entries():
    assert (
        decide_private_path(
            USER,
            [Ace(OWNER_RIGHTS_SID), Ace("S-1-5-18"), Ace("S-1-5-32-544")],
            USER,
        )
        is None
    )


def test_the_decision_refuses_another_owner_with_only_owner_rights():
    # The owner is decided first: an OWNER RIGHTS entry grants only the
    # object's owner, so it never stands in for the owner check.
    assert (
        decide_private_path(OTHER, [Ace(OWNER_RIGHTS_SID)], USER)
        == "private_path_owner_mismatch"
    )


def test_the_decision_refuses_an_owner_that_is_neither_the_user_nor_trusted():
    assert (
        decide_private_path(OTHER, [Ace(OTHER), Ace("S-1-5-18")], USER)
        == "private_path_owner_mismatch"
    )


def test_the_decision_refuses_an_entry_for_another_account():
    assert (
        decide_private_path(USER, [Ace(USER), Ace(USERS_GROUP)], USER)
        == "private_path_acl_unsafe"
    )


def test_the_decision_refuses_everyone_and_authenticated_users():
    for sid in ("S-1-1-0", "S-1-5-11"):
        assert (
            decide_private_path(USER, [Ace(USER), Ace(sid)], USER)
            == "private_path_acl_unsafe"
        )


def test_the_decision_skips_an_inherit_only_entry():
    assert (
        decide_private_path(USER, [Ace(USER), Ace(USERS_GROUP, INHERIT_ONLY_ACE)], USER)
        is None
    )


def test_the_decision_refuses_an_entry_that_is_not_an_allow():
    assert (
        decide_private_path(USER, [Ace(USER), Ace(USER, allow=False)], USER)
        == "private_path_acl_unsafe"
    )


def test_the_decision_refuses_an_empty_dacl():
    assert decide_private_path(USER, [], USER) == "private_path_acl_unsafe"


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
        # Only a /setowner failure may skip a Windows case, so the entry the
        # test depends on has to be there.
        assert any(
            "Users" in line and "(IO)" in line for line in listing.stdout.splitlines()
        ), listing.stdout
        assert require_private_path(folder, directory=True) == folder
    finally:
        shutil.rmtree(folder, ignore_errors=True)


@windows_only
def test_a_folder_owned_by_the_user_with_an_entry_for_the_user_is_accepted():
    folder = _localappdata_folder()
    try:
        _grant_account(folder, "(R)")
        assert require_private_path(folder, directory=True) == folder
    finally:
        shutil.rmtree(folder, ignore_errors=True)


@windows_only
def test_a_folder_owned_by_administrators_with_an_entry_for_the_user_is_accepted():
    folder = _localappdata_folder()
    try:
        _grant_account(folder, "(R)")
        taken = subprocess.run(
            ["icacls", str(folder), "/setowner", "*S-1-5-32-544"],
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
def test_owner_rights_does_not_excuse_a_foreign_owner(monkeypatch):
    from teamup_client import _private_paths

    folder = _localappdata_folder()
    path = folder / "config.json"
    try:
        path.write_text("{}", encoding="utf-8")
        # Exactly one entry, for OWNER RIGHTS, which grants only the object's
        # owner; the owner check has to come first and refuse a foreign owner.
        # Only a /setowner failure may skip a Windows case, so this is asserted.
        stripped = subprocess.run(
            ["icacls", str(path), "/inheritance:r", "/grant:r", f"*{OWNER_RIGHTS_SID}:(R)"],
            capture_output=True,
            text=True,
            check=False,
            env=minimal_env(),
        )
        assert stripped.returncode == 0, stripped.stdout + stripped.stderr
        monkeypatch.setattr(
            _private_paths, "_current_sid_string", lambda: "S-1-5-21-1-2-3-4"
        )
        with pytest.raises(PrivatePathError) as error:
            require_private_path(path, directory=False)
        assert error.value.category == "private_path_owner_mismatch"
    finally:
        # Restore the inherited entries so the folder can be removed again.
        subprocess.run(
            ["icacls", str(path), "/reset"],
            capture_output=True,
            text=True,
            check=False,
            env=minimal_env(),
        )
        shutil.rmtree(folder, ignore_errors=True)


@windows_only
def test_the_documented_icacls_commands_make_a_shared_folder_private():
    folder = _localappdata_folder()
    path = folder / "config.json"
    try:
        path.write_text("{}", encoding="utf-8")
        # Entries added directly, which /inheritance:r alone would not remove:
        # one on the folder and one on a file inside it, which is what /T is for.
        _grant_users_read(folder)
        _grant_users_read(path)
        with pytest.raises(PrivatePathError) as error:
            require_private_path(folder, directory=True)
        assert error.value.category == "private_path_acl_unsafe"
        with pytest.raises(LocalError):
            private_file(path)
        account = _account()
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
        fd = private_file(path)
        os.close(fd)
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
