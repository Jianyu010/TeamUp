import asyncio
import os
import shutil
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

import pytest
from teamup_client._config import create_connection_profile
from teamup_client._local import (
    LocalError,
    endpoint_in_use,
    lock_endpoint,
    open_endpoint,
    private_directory,
    private_file,
    private_socket,
)

from tests._env import minimal_env

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="POSIX mode bits")
windows_only = pytest.mark.skipif(sys.platform != "win32", reason="Windows ACLs")


@contextmanager
def _endpoint_parent(tmp_path):
    """A folder the Client accepts as an endpoint's parent directory."""
    if sys.platform != "win32":
        yield tmp_path
        return
    folder = Path(os.environ["LOCALAPPDATA"]) / f"teamup-endpoint-{uuid4().hex}"
    folder.mkdir()
    try:
        yield folder
    finally:
        shutil.rmtree(folder, ignore_errors=True)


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


@windows_only
def test_a_file_another_account_can_read_is_refused(tmp_path):
    path = tmp_path / "config.json"
    path.write_text("{}", encoding="utf-8")
    granted = subprocess.run(
        ["icacls", str(path), "/grant", "*S-1-5-32-545:(R)"],
        capture_output=True,
        text=True,
        check=False,
        env=minimal_env(),
    )
    assert granted.returncode == 0, granted.stdout
    with pytest.raises(LocalError) as error:
        private_file(path)
    assert "private_path_acl_unsafe" in str(error.value)


def test_a_missing_socket_is_not_a_refusal(tmp_path):
    # A first start, or a start after a clean stop, has no endpoint file, and
    # that must stay "no socket" rather than "this socket is not private".
    with _endpoint_parent(tmp_path) as folder, pytest.raises(FileNotFoundError):
        private_socket(folder / "client.sock")


def test_a_missing_directory_is_not_a_refusal(tmp_path):
    with pytest.raises(FileNotFoundError):
        private_directory(tmp_path / "absent")


def test_open_endpoint_on_a_missing_endpoint_reports_it_as_missing(tmp_path):
    with _endpoint_parent(tmp_path) as folder, pytest.raises(FileNotFoundError):
        asyncio.run(open_endpoint(folder / "client.sock", limit=1024))


def test_lock_endpoint_works_in_an_empty_folder(tmp_path):
    with _endpoint_parent(tmp_path) as folder:
        endpoint = folder / "client.sock"
        with lock_endpoint(endpoint, remove_stale_socket=True):
            assert not endpoint.exists()


HOLD_THE_LOCK = """
import sys
from pathlib import Path
from teamup_client._local import lock_endpoint

with lock_endpoint(Path(sys.argv[1]), remove_stale_socket=False):
    print("held", flush=True)
    sys.stdin.read()
"""


def test_endpoint_in_use_without_a_lock_is_false_and_creates_nothing(tmp_path):
    with _endpoint_parent(tmp_path) as folder:
        assert endpoint_in_use(folder / "absent" / "client.sock") is False
        assert endpoint_in_use(folder / "client.sock") is False
        assert list(folder.iterdir()) == []


def test_endpoint_in_use_reports_a_live_holder_and_not_one_that_exited(tmp_path):
    # A Client holds this lock while it waits for sign-in, before it has a
    # socket (#571). The holder is a separate process, as a Client is.
    with _endpoint_parent(tmp_path) as folder:
        endpoint = folder / "client.sock"
        holder = subprocess.Popen(
            [sys.executable, "-c", HOLD_THE_LOCK, str(endpoint)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            env=minimal_env({key: os.environ[key] for key in ("PYTHONPATH",) if key in os.environ}),
        )
        try:
            assert holder.stdout.readline().strip() == "held"
            assert not endpoint.exists()
            before = sorted(path.name for path in folder.iterdir())
            assert endpoint_in_use(endpoint) is True
            # Asking takes nothing from the holder and changes no file.
            assert endpoint_in_use(endpoint) is True
            with pytest.raises(LocalError, match="already in use"), lock_endpoint(endpoint, remove_stale_socket=False):
                pytest.fail("took a lock that a live process holds")
            assert sorted(path.name for path in folder.iterdir()) == before
        finally:
            holder.kill()
            holder.wait(timeout=30)
            holder.stdin.close()
            holder.stdout.close()
        # The lock file outlives its holder; it alone is not a running Client.
        assert endpoint.with_name("client.sock.lock").exists()
        assert endpoint_in_use(endpoint) is False
        # Asking kept nothing: a Client can take the lock afterwards.
        with lock_endpoint(endpoint, remove_stale_socket=False):
            pass


@windows_only
def test_a_symbolic_link_to_a_missing_target_is_refused_and_creates_nothing(tmp_path):
    with _endpoint_parent(tmp_path) as folder:
        link = folder / "config.json"
        target = folder / "absent.json"
        try:
            link.symlink_to(target)
        except OSError as error:
            pytest.skip(f"this runner cannot create symbolic links: {error}")
        with pytest.raises(LocalError) as error:
            private_file(link, create=True)
        assert "private_path_reparse" in str(error.value)
        # Opening would have followed the link and created its target.
        assert not target.exists()


@windows_only
def test_a_hard_link_to_an_existing_file_is_refused_and_changes_nothing(tmp_path):
    with _endpoint_parent(tmp_path) as folder:
        original = folder / "original.json"
        original.write_text("{}", encoding="utf-8")
        link = folder / "config.json"
        os.link(original, link)
        with pytest.raises(LocalError) as error:
            private_file(link, create=True)
        assert "private_path_acl_unsafe" in str(error.value)
        assert original.read_text(encoding="utf-8") == "{}"
        assert link.read_text(encoding="utf-8") == "{}"


@windows_only
def test_a_profile_the_client_creates_can_be_read_back(tmp_path):
    with _endpoint_parent(tmp_path) as folder:
        # The Client creates this folder itself, with mkdir(mode=0o700), which
        # on Windows grants SYSTEM, Administrators and OWNER RIGHTS; the file
        # inherits all three.
        profile = folder / "profile" / "client.json"
        create_connection_profile(profile, "https://teamup.example.com")
        fd = private_file(profile)
        os.close(fd)
