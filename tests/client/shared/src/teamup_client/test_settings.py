import asyncio
import builtins
import io
import json
import os
import re
import secrets
import signal
import socket
import ssl
import subprocess
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory, gettempdir
from unittest.mock import patch

import httpx
import pytest
from teamup_client import settings
from teamup_client._config import (
    ConfigError,
    ProfilePathTooLong,
    create_connection_profile,
    create_managed_profile,
    locked_config,
    read_config,
)
from teamup_client._connection import SSHProvider, SSHSettings
from teamup_client._local import endpoint_in_use, lock_endpoint
from teamup_client.communication import ProviderError

from tests._env import PROCESS_START_TIMEOUT, minimal_env, short_socket_dir
from tests._private import private_data_dir
from tests._source import CLIENT_PYTHONPATH


@pytest.fixture(autouse=True)
def restored_umask():
    """``settings.main`` narrows the umask of its process, which here runs later tests too."""
    mask = os.umask(0o077)
    os.umask(mask)
    yield
    os.umask(mask)


def call(op, provider=None, **kwargs):
    return asyncio.run(
        settings.handle(
            {"op": op, "provider": provider, **kwargs}, Path("/trusted/ssh.py")
        )
    )


def test_native_forms_and_no_secret_defaults():
    forms = call("describe")["providers"]
    assert {form["id"] for form in forms} == {"ssh", "http", "https"}
    for form in forms:
        assert len({f["id"] for f in form["fields"]}) == len(form["fields"])
        assert not any(
            f.get("type") == "password" and "value" in f for f in form["fields"]
        )


@pytest.mark.parametrize(
    "url",
    [
        "http://192.168.1.12:8765",
        "http://localhost@other.example",
        "https://127.0.0.1",
        "http://127.0.0.1:65536",
        "http://localhost/a",
    ],
)
def test_rejects_non_loopback_and_invalid_local_http_before_probe(url):
    with patch("teamup_client._server_settings._probe") as probe:
        with pytest.raises((ConfigError, ProviderError)):
            call("test", "http", values={"url": url})
        probe.assert_not_called()


@pytest.mark.parametrize(
    "kind,url", [("http", "http://127.0.0.1:8765"), ("https", "https://test.example")]
)
def test_direct_test_and_create_are_separate(kind, url):
    with short_socket_dir() as directory:
        target = directory / "client.json"
        with patch("teamup_client._server_settings._probe") as probe:
            assert call("test", kind, values={"url": url}) == {"state": "ready"}
            probe.assert_awaited_once_with(url, None)
            assert not target.exists()
            call("create", kind, values={"url": url}, config=str(target))
            config = read_config(target)
            assert config.server_url == url and config.account_token is None
            assert not config.bindings and config.socket_path.parent == target.parent
            before = target.read_bytes()
            with pytest.raises(FileExistsError):
                call("create", kind, values={"url": url}, config=str(target))
            assert target.read_bytes() == before


def test_ssh_alias_and_explicit_options_reach_probe_and_saved_profile():
    @asynccontextmanager
    async def probe(self):
        commands.append(self._command())
        yield

    commands = []
    with short_socket_dir() as directory, patch.object(SSHProvider, "open", probe):
        target = directory / "client.json"
        key = directory / "key with spaces"
        key.touch()
        fields = {
            "host": "office",
            "user": "alex",
            "remote_port": "8765",
            "ssh_port": "2222",
            "identity_file": str(key),
        }
        call("create", "ssh", values=fields, config=str(target))
        saved = read_config(target)
        assert saved.managed_ssh == SSHSettings("alex@office", 8765, 2222, str(key))
        args = commands[0]
        assert args[args.index("--identity-file") + 1] == str(key)
        assert args[args.index("--ssh-port") + 1] == "2222"
        assert args[args.index("--host") + 1] == "alex@office"
        with pytest.raises(ValueError):
            call("test", "ssh", values={**fields, "host": "-oProxyCommand=something"})
        assert len(commands) == 1


@pytest.mark.skipif(sys.platform != "win32", reason="Windows probe directory")
def test_windows_probe_stays_in_the_user_temporary_directory():
    probes = []

    @asynccontextmanager
    async def probe(self):
        probes.append(self._socket.parent)
        yield

    real_is_dir = Path.is_dir

    def is_dir(self):
        # Many Windows machines have a drive-root \tmp that other local
        # users can read and write; the probe must ignore it.
        return True if self == Path("/tmp") else real_is_dir(self)

    with (
        TemporaryDirectory() as directory,
        patch.object(SSHProvider, "open", probe),
        patch.object(Path, "is_dir", is_dir),
    ):
        target = Path(directory) / "client.json"
        call(
            "create",
            "ssh",
            values={"host": "office", "remote_port": "8765"},
            config=str(target),
        )
    assert len(probes) == 1
    assert probes[0].parent == Path(gettempdir())


@pytest.mark.parametrize("legacy", [False, True])
def test_invalid_probe_response_fails_closed(legacy):
    responses = (
        [httpx.Response(404), httpx.Response(401, json=["unexpected"])]
        if legacy
        else [httpx.Response(200, text="<html>Login</html>")]
    )
    with (
        patch.object(httpx.AsyncClient, "get", side_effect=responses),
        pytest.raises(ProviderError, match="server_unavailable"),
    ):
        call("test", "https", values={"url": "https://test.example"})


# First run (#571): the helper's `setup` operation publishes the original
# profile with its sockets in a POSIX private-socket directory beside it. That
# layout is not offered on native Windows: no host reaches first-run setup
# there, and the helper refuses a drive-letter path for its colon. The WSL
# desktop runs the helper inside WSL. The refusals that come before the layout
# run on every platform.
posix_only = pytest.mark.skipif(
    sys.platform == "win32",
    reason="the POSIX private-socket layout is not offered on native Windows: no host reaches first-run setup there, "
    "and a drive-letter path is refused for its colon",
)


@posix_only
@pytest.mark.parametrize(
    "kind,values",
    [
        ("http", {"url": "http://127.0.0.1:8765"}),
        ("https", {"url": "https://test.example"}),
        ("ssh", {"host": "office", "user": "alex", "remote_port": "8765", "ssh_port": "2222"}),
    ],
)
def test_setup_probes_then_publishes_the_original_profile_with_private_sockets(kind, values):
    @asynccontextmanager
    async def forward(self):
        order.append("probe")
        yield

    async def probe(origin, ca):
        order.append("probe")

    order = []
    with (
        short_socket_dir() as directory,
        patch.object(SSHProvider, "open", forward),
        patch("teamup_client._server_settings._probe", probe),
    ):
        target = Path(directory) / "client.json"
        assert call("setup", kind, values=values, config=str(target)) == {"state": "ready"}
        assert order == ["probe"]
        config = read_config(target)
        sockets = config.socket_path.parent
        assert sockets.parent == target.parent.resolve() and sockets.name.startswith(".teamup-")
        assert config.account_token is None and not config.bindings
        if kind == "ssh":
            assert config.managed_ssh == SSHSettings("alex@office", 8765, 2222, None)
            assert config.server_socket == sockets / "server.sock"
        else:
            assert config.server_url == values["url"] and config.managed_ssh is None
        assert target.stat().st_mode & 0o077 == 0
        # The helper leaves the socket directory to the launcher and Client.
        assert not sockets.exists()


@posix_only
def test_setup_publishes_the_private_ca_and_matches_the_connection_setup_layout():
    with short_socket_dir() as directory, patch("teamup_client._server_settings._probe"):
        target = Path(directory) / "client.json"
        ca = Path(directory) / "ca.pem"
        ca.write_text("not read by this test")
        with patch("teamup_client._config._parse"):
            call("setup", "https", values={"url": "https://test.example", "ca_file": str(ca)}, config=str(target))
        saved = json.loads(target.read_text())
        assert saved["ca_file"] == str(ca)
        other = Path(directory) / "other.json"
        create_managed_profile(other, "office", 8765)
        # The same layout, though no two profiles share a directory (#762).
        layout = re.compile(re.escape(str(target.parent.resolve())) + r"/\.teamup-[0-9a-f]{16}/client\.sock")
        sockets = [saved["socket_path"], json.loads(other.read_text())["socket_path"]]
        assert all(layout.fullmatch(path) for path in sockets) and sockets[0] != sockets[1]


@posix_only
def test_a_failed_setup_probe_publishes_nothing_and_can_be_retried():
    async def refused(origin, ca):
        raise ProviderError("server_unavailable")

    with short_socket_dir() as directory:
        target = Path(directory) / "client.json"
        other = Path(directory) / "other.json"
        other.write_bytes(b"{}")
        with (
            patch("teamup_client._server_settings._probe", refused),
            pytest.raises(ProviderError, match="server_unavailable"),
        ):
            call("setup", "http", values={"url": "http://127.0.0.1:8765"}, config=str(target))
        assert sorted(path.name for path in Path(directory).iterdir()) == ["other.json"]
        assert other.read_bytes() == b"{}"
        with patch("teamup_client._server_settings._probe"):
            assert call("setup", "http", values={"url": "http://127.0.0.1:8765"}, config=str(target)) == {
                "state": "ready"
            }


def test_setup_never_replaces_an_existing_profile_and_refuses_before_probing():
    with short_socket_dir() as directory, patch("teamup_client._server_settings._probe") as probe:
        target = Path(directory) / "client.json"
        target.write_bytes(b'{"mine": true}')
        with pytest.raises(ProviderError, match="profile_exists"):
            call("setup", "http", values={"url": "http://127.0.0.1:8765"}, config=str(target))
        probe.assert_not_called()
        assert target.read_bytes() == b'{"mine": true}'
        if sys.platform != "win32":
            # A dangling link has the place too, and nothing is written through it.
            link = Path(directory) / "link.json"
            link.symlink_to(Path(directory) / "missing")
            for op in ("setup", "test"):
                with pytest.raises(ProviderError, match="profile_exists"):
                    call(op, "http", values={"url": "http://127.0.0.1:8765"}, config=str(link), first_run=True)
            probe.assert_not_called()
            assert not link.exists()


def test_setup_refuses_a_path_that_cannot_hold_the_private_sockets_before_probing():
    with short_socket_dir() as directory, patch("teamup_client._server_settings._probe") as probe:
        # Every Windows drive path has a colon; elsewhere a folder name supplies one.
        folder = Path(directory) if sys.platform == "win32" else Path(directory) / "a:b"
        too_long = Path(directory) / ("d" * 120) / "client.json"
        # A first-run test reports the same refusal as the save it precedes.
        for op in ({"op": "setup"}, {"op": "test", "first_run": True}):
            for target in (folder / "client.json", too_long):
                with pytest.raises((ProviderError, ProfilePathTooLong)) as refusal:
                    call(**op, provider="http", values={"url": "http://127.0.0.1:8765"}, config=str(target))
                # The colon comes first, and on Windows both paths have one.
                if target == too_long and sys.platform != "win32":
                    assert refusal.type is ProfilePathTooLong
                    assert refusal.value.socket == "client"
                else:
                    assert refusal.value.code == "profile_location_unusable"
        probe.assert_not_called()
        assert list(Path(directory).iterdir()) == []


def test_first_run_refuses_a_place_where_the_profile_cannot_be_created_before_probing():
    # Test and Connect give the same answer, ask no server and create nothing
    # (#810). On native Windows every absolute path is already refused with this
    # code for its colon, so the permission cases say something on POSIX only.
    values = {"url": "http://127.0.0.1:8765"}
    with short_socket_dir() as directory, patch("teamup_client._server_settings._probe") as probe:
        locked = Path(directory) / "locked"
        locked.mkdir()
        (locked / "inside").mkdir()
        unsearchable = Path(directory) / "unsearchable"
        (unsearchable / "inside").mkdir(parents=True)
        (Path(directory) / "file").write_bytes(b"mine")
        targets = [
            locked / "client.json",
            locked / "missing" / "deeper" / "client.json",
            unsearchable / "inside" / "client.json",
            Path(directory) / "file" / "client.json",
            Path(directory) / "file" / "missing" / "client.json",
        ]
        if sys.platform != "win32":
            dangling = Path(directory) / "dangling"
            dangling.symlink_to(Path(directory) / "nowhere")
            targets.append(dangling / "client.json")
        locked.chmod(0o500)
        unsearchable.chmod(0o600)
        try:
            for target in targets:
                for op in ("setup", "test"):
                    with pytest.raises(ProviderError) as refusal:
                        call(op, "http", values=values, config=str(target), first_run=True)
                    assert (target, op, refusal.value.code) == (target, op, "profile_location_unusable")
            probe.assert_not_called()
        finally:
            locked.chmod(0o700)
            unsearchable.chmod(0o700)
        assert [path.name for path in locked.iterdir()] == ["inside"]
        assert (Path(directory) / "file").read_bytes() == b"mine"
        assert not (Path(directory) / "nowhere").exists()
        if sys.platform != "win32":
            # The same place works once it is writable, missing folders included.
            target = locked / "missing" / "deeper" / "client.json"
            assert call("test", "http", values=values, config=str(target), first_run=True) == {"state": "ready"}
            assert not (locked / "missing").exists()
            assert call("setup", "http", values=values, config=str(target)) == {"state": "ready"}
            assert target.exists()


def test_a_publication_that_the_system_refuses_is_an_unusable_location():
    # What the permission check cannot foresee: the place changes during the
    # probe, or the write itself fails, as on a full disk (#810).
    values = {"url": "http://127.0.0.1:8765"}
    with short_socket_dir() as directory:
        parent = Path(directory) / "profile"
        target = parent / "client.json"

        async def taken(origin, ca):
            parent.write_bytes(b"not a directory")

        with patch("teamup_client._server_settings._probe", taken), pytest.raises(ProviderError) as refusal:
            call("setup", "http", values=values, config=str(target))
        assert refusal.value.code == "profile_location_unusable"
        parent.unlink(missing_ok=True)
        with (
            patch("teamup_client._server_settings._probe"),
            patch("teamup_client._config.NamedTemporaryFile", side_effect=OSError(28, "No space left on device")),
            pytest.raises(ProviderError) as refusal,
        ):
            call("setup", "http", values=values, config=str(target))
        assert refusal.value.code == "profile_location_unusable"
        assert not target.exists()


def test_a_profile_path_that_is_not_absolute_is_refused_and_writes_nothing(monkeypatch, capsys):
    # A `~name` that names nobody stays as typed, so it is not absolute. It used
    # to end the helper with a traceback, and `create` used to publish a relative
    # path below the helper's working directory (#810).
    import io
    import json

    monkeypatch.setattr(sys, "argv", ["settings", "/trusted/ssh.py"])
    monkeypatch.setattr(settings.os, "umask", lambda mask: mask)
    # Windows guesses the home of another name from these.
    monkeypatch.delenv("USERPROFILE", raising=False)
    monkeypatch.delenv("HOMEPATH", raising=False)
    with short_socket_dir() as directory, patch("teamup_client._server_settings._probe") as probe:
        monkeypatch.chdir(directory)
        try:
            # The last name cannot be encoded, so looking it up fails with a ValueError.
            for config in ("~teamup-no-such-user/client.json", "relative/client.json", "~\ud800/client.json"):
                for op in ("test", "create", "setup"):
                    request = {"op": op, "provider": "http", "values": {"url": "http://127.0.0.1:8765"},
                               "config": config, "first_run": True}
                    raw = json.dumps(request).encode()
                    monkeypatch.setattr(sys, "stdin", type("Input", (), {"buffer": io.BytesIO(raw)})())
                    settings.main()
                    assert json.loads(capsys.readouterr().out) == {"error": "invalid_configuration"}, (config, op)
            assert list(Path(directory).iterdir()) == []
        finally:
            # Windows cannot remove the directory a process works in.
            monkeypatch.undo()
        probe.assert_not_called()


def test_a_first_run_test_reports_an_existing_profile_and_an_ordinary_test_does_not_look():
    with short_socket_dir() as directory, patch("teamup_client._server_settings._probe") as probe:
        target = Path(directory) / "client.json"
        target.write_bytes(b'{"mine": true}')
        values = {"url": "http://127.0.0.1:8765"}
        with pytest.raises(ProviderError, match="profile_exists"):
            call("test", "http", values=values, config=str(target), first_run=True)
        with pytest.raises(ProviderError, match="invalid_configuration"):
            call("test", "http", values=values, config="relative/client.json", first_run=True)
        probe.assert_not_called()
        # A test from Settings names no profile path and only probes.
        assert call("test", "http", values=values) == {"state": "ready"}
        probe.assert_called_once()
        # Only the literal true marks a first-run test.
        for marker in (1, "true", False, None):
            assert call("test", "http", values=values, config=str(target), first_run=marker) == {"state": "ready"}
        assert target.read_bytes() == b'{"mine": true}'


def test_a_released_desktop_re_saves_a_connection_with_its_profile_path():
    # Desktops up to v0.4.15 name the existing profile on the test that
    # precedes a rename or a re-save (#814). It must only probe.
    with short_socket_dir() as directory, patch("teamup_client._server_settings._probe") as probe:
        target = Path(directory) / "client.json"
        target.write_bytes(b'{"mine": true}')
        url = "http://127.0.0.1:8765"
        assert call("test", "http", values={"url": url}, config=str(target)) == {"state": "ready"}
        probe.assert_awaited_once_with(url, None)
        assert target.read_bytes() == b'{"mine": true}'


@posix_only
def test_setup_reports_a_profile_that_appears_during_the_probe():
    with short_socket_dir() as directory:
        target = Path(directory) / "client.json"

        async def racing(origin, ca):
            target.write_bytes(b'{"winner": true}')

        with (
            patch("teamup_client._server_settings._probe", racing),
            pytest.raises(ProviderError, match="profile_exists"),
        ):
            call("setup", "http", values={"url": "http://127.0.0.1:8765"}, config=str(target))
        assert target.read_bytes() == b'{"winner": true}'
        assert [path.name for path in Path(directory).iterdir()] == ["client.json"]


HOLD_THE_CLIENT_LOCK = """
import sys
from pathlib import Path
from teamup_client._local import lock_endpoint

with lock_endpoint(Path(sys.argv[1]), remove_stale_socket=False):
    print("held", flush=True)
    sys.stdin.read()
"""


def snapshot(directory):
    """Every entry below ``directory``: its kind, mode, times and bytes."""
    entries = {}
    for path in (directory, *sorted(directory.rglob("*"))):
        info = path.lstat()
        content = path.read_bytes() if path.is_file() else None
        entries[path] = (info.st_ino, info.st_mode, info.st_mtime_ns, content)
    return entries


@posix_only
def test_a_profile_set_up_again_gets_a_new_directory_and_leaves_the_earlier_one_alone():
    # #762: a new profile at the path of an earlier one used to adopt its
    # directory, with the connection intent, sign-out reason and caches in it.
    values = {"url": "http://127.0.0.1:8765"}

    def through_setup(target):
        assert call("test", "http", values=values, config=str(target), first_run=True) == {"state": "ready"}
        assert not target.exists()
        assert call("setup", "http", values=values, config=str(target)) == {"state": "ready"}

    def through_connection_setup(target):
        create_managed_profile(target, "office", 8765)

    publishers = (through_setup, through_connection_setup)
    with short_socket_dir() as directory, patch("teamup_client._server_settings._probe"):
        target = Path(directory) / "client.json"
        moved = Path(directory) / "moved.json"
        for first in publishers:
            for second in publishers:
                # 0o755 is not private and 0o500 not writable. Neither is a
                # reason to refuse now, and neither is repaired.
                for mode in (0o700, 0o755, 0o500):
                    first(target)
                    earlier = read_config(target).socket_path
                    earlier.parent.mkdir(mode=0o700)
                    for suffix in ("", ".lock", ".connection.intent", ".console.sqlite3", ".rooms.sqlite3"):
                        left = earlier.with_name(earlier.name + suffix)
                        left.write_bytes(b"earlier" + suffix.encode())
                        left.chmod(0o600)
                    earlier.parent.chmod(mode)
                    before = snapshot(earlier.parent)
                    target.rename(moved)

                    second(target)
                    config = read_config(target)
                    assert config.socket_path.parent != earlier.parent
                    assert config.socket_path.parent.parent == target.parent.resolve()
                    # Nothing of the new profile exists yet but its file.
                    assert not os.path.lexists(config.socket_path.parent)
                    if config.server_socket is not None:
                        assert config.server_socket.parent == config.socket_path.parent
                    assert snapshot(earlier.parent) == before
                    # The earlier profile was only moved, and still finds its own.
                    assert read_config(moved).socket_path == earlier

                    earlier.parent.chmod(0o700)
                    target.unlink()
                    moved.unlink()


@posix_only
def test_a_client_of_an_earlier_profile_neither_blocks_nor_joins_a_new_one():
    # The launcher finds a Client only through the socket its profile names, so
    # a Client of a deleted profile cannot be taken for the new profile's (#762).
    with short_socket_dir() as directory, patch("teamup_client._server_settings._probe"):
        target = Path(directory) / "client.json"
        values = {"url": "http://127.0.0.1:8765"}
        call("setup", "http", values=values, config=str(target))
        earlier = read_config(target).socket_path
        target.unlink()
        holder = subprocess.Popen(
            [sys.executable, "-c", HOLD_THE_CLIENT_LOCK, str(earlier)],
            env=minimal_env({"PYTHONPATH": CLIENT_PYTHONPATH}),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        )
        try:
            assert holder.stdout.readline().strip() == "held"
            # First as a Client that waits for sign-in, which has no socket, then
            # as one that is signed in and listens.
            with socket.socket(socket.AF_UNIX) as listener:
                for signed_in in (False, True):
                    if signed_in:
                        listener.bind(str(earlier))
                        listener.listen(1)
                    assert call("test", "http", values=values, config=str(target), first_run=True) == {
                        "state": "ready"
                    }
                    assert call("setup", "http", values=values, config=str(target)) == {"state": "ready"}
                    # The new profile's own Client gets its lock while the other runs.
                    with locked_config(target, remove_stale_socket=True) as (config, _, _):
                        assert config.socket_path.parent != earlier.parent
                        assert config.socket_path.parent.stat().st_mode & 0o777 == 0o700
                    target.unlink()
            assert holder.poll() is None and endpoint_in_use(earlier)
        finally:
            holder.kill()
            holder.wait(timeout=30)
            holder.stdin.close()
            holder.stdout.close()


@posix_only
def test_a_directory_name_that_is_taken_is_not_used(monkeypatch):
    names = ["0" * 16, "1" * 16, "2" * 16]
    with short_socket_dir() as directory, patch("teamup_client._server_settings._probe"):
        root = Path(directory).resolve()
        (root / f".teamup-{names[0]}").mkdir()
        (root / f".teamup-{names[1]}").symlink_to(root / "nowhere")
        target = root / "client.json"
        for publish in (
            lambda: call("setup", "http", values={"url": "http://127.0.0.1:8765"}, config=str(target)),
            lambda: create_managed_profile(target, "office", 8765),
        ):
            # One round of names for each time a name is chosen.
            drawn = iter(names * 2)
            monkeypatch.setattr(secrets, "token_hex", lambda size, drawn=drawn: next(drawn))
            publish()
            assert read_config(target).socket_path == root / f".teamup-{names[2]}" / "client.sock"
            target.unlink()


PUBLISH_THE_FIRST_PROFILE = """
import sys
from pathlib import Path
from teamup_client._config import ConfigError, create_managed_profile, create_original_profile

path, port = Path(sys.argv[1]), int(sys.argv[2])
print("ready", flush=True)
sys.stdin.readline()
try:
    if port % 2:
        create_managed_profile(path, "office", port)
    else:
        create_original_profile(path, f"http://127.0.0.1:{port}")
except (FileExistsError, ConfigError) as error:
    print("lost" if isinstance(error, FileExistsError) or "already exists" in str(error) else repr(error))
else:
    print("won")
"""


@posix_only
def test_of_several_first_profiles_published_at_once_one_wins_and_the_others_leave_nothing():
    with short_socket_dir() as directory:
        target = Path(directory) / "client.json"
        ports = range(9000, 9006)
        processes = []
        try:
            for port in ports:
                processes.append(subprocess.Popen(
                    [sys.executable, "-c", PUBLISH_THE_FIRST_PROFILE, str(target), str(port)],
                    env=minimal_env({"PYTHONPATH": CLIENT_PYTHONPATH}),
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                ))
            for process in processes:
                assert process.stdout.readline().strip() == "ready"
            for process in processes:
                process.stdin.write("go\n")
                process.stdin.flush()
            results = [process.communicate(timeout=PROCESS_START_TIMEOUT)[0].strip() for process in processes]
        finally:
            for process in processes:
                process.kill()
                process.wait(timeout=30)
                process.stdin.close()
                process.stdout.close()
        assert sorted(results) == ["lost"] * 5 + ["won"]
        assert read_config(target).server_url == f"http://127.0.0.1:{ports[results.index('won')]}"
        assert [path.name for path in Path(directory).iterdir()] == ["client.json"]


def test_only_an_unknown_operation_makes_the_helper_answer_invalid_request(monkeypatch, capsys):
    # The bridge reads `invalid_request` from `setup` as a helper that predates
    # the operation (`update_required`). That holds only while a helper that
    # has the operation gives every bad input another code.
    import io
    import json

    monkeypatch.setattr(sys, "argv", ["settings", "/trusted/ssh.py"])
    monkeypatch.setattr(settings.os, "umask", lambda mask: mask)

    def answer(request):
        raw = request if isinstance(request, bytes) else json.dumps(request).encode()
        monkeypatch.setattr(sys, "stdin", type("Input", (), {"buffer": io.BytesIO(raw)})())
        settings.main()
        return json.loads(capsys.readouterr().out)

    with short_socket_dir() as directory, patch("teamup_client._server_settings._probe") as probe:
        config = str(Path(directory) / "client.json")
        local = {"url": "http://127.0.0.1:8765"}
        bad = [
            b"not json",
            {"op": "setup"},
            {"op": "setup", "provider": "http", "values": local},
            {"op": "setup", "provider": "http", "values": local, "config": 7},
            {"op": "setup", "provider": "chat", "values": local, "config": config},
            {"op": "setup", "provider": "http", "values": [], "config": config},
            {"op": "setup", "provider": "http", "values": {}, "config": config},
            {"op": "setup", "provider": "http", "values": {"url": 7}, "config": config},
            {"op": "setup", "provider": "http", "values": {"url": "x" * 5000}, "config": config},
            {"op": "setup", "provider": "http", "values": {"url": "not an origin"}, "config": config},
            {"op": "setup", "provider": "http", "values": {"url": "http://example.com"}, "config": config},
            {"op": "setup", "provider": "http", "values": {**local, "extra": "1"}, "config": config},
            {"op": "setup", "provider": "https", "values": {"url": "http://team.example"}, "config": config},
            {"op": "setup", "provider": "https", "config": config,
             "values": {"url": "https://team.example", "ca_file": str(Path(directory) / "missing.pem")}},
            {"op": "setup", "provider": "https", "config": config,
             "values": {"url": "https://team.example", "ca_file": "relative.pem"}},
            {"op": "setup", "provider": "ssh", "values": {"host": "-oProxyCommand=x", "remote_port": "8765"},
             "config": config},
            {"op": "setup", "provider": "ssh", "values": {"host": "office", "remote_port": "port"}, "config": config},
            {"op": "setup", "provider": "ssh", "config": config,
             "values": {"host": "office", "remote_port": "8765", "identity_file": str(Path(directory) / "no-key")}},
        ]
        for request in bad:
            result = answer(request)
            assert "error" in result and result["error"] != "invalid_request", (request, result)
        probe.assert_not_called()
        assert list(Path(directory).iterdir()) == []
        # The one source of the code: an operation this helper does not have,
        # which is how a helper without `setup` answers it.
        assert answer({"op": "publish", "provider": "http", "values": local, "config": config}) == {
            "error": "invalid_request"
        }


def test_the_helper_reports_fixed_codes_for_setup_refusals(monkeypatch, capsys):
    import io
    import json

    request = {"op": "setup", "provider": "http", "values": {"url": "http://127.0.0.1:8765"}, "config": "relative.json"}
    monkeypatch.setattr(sys, "argv", ["settings", "/trusted/ssh.py"])
    # The helper narrows the umask of its own process; keep this one's as it is.
    monkeypatch.setattr(settings.os, "umask", lambda mask: mask)
    monkeypatch.setattr(sys, "stdin", type("Input", (), {"buffer": io.BytesIO(json.dumps(request).encode())})())
    settings.main()
    assert json.loads(capsys.readouterr().out) == {"error": "invalid_configuration"}

    # A location that cannot hold the sockets has its own fixed code, and the
    # answer never names the path.
    with short_socket_dir() as directory:
        folder = Path(directory) if sys.platform == "win32" else Path(directory) / "a:b"
        request["config"] = str(folder / "client.json")
        monkeypatch.setattr(sys, "stdin", type("Input", (), {"buffer": io.BytesIO(json.dumps(request).encode())})())
        settings.main()
        assert json.loads(capsys.readouterr().out) == {"error": "profile_location_unusable"}


# A named connection whose profile file is gone (#763): `missing` decides it.
def missing(profile):
    try:
        return call("missing", config=str(profile) if isinstance(profile, Path) else profile)
    except ProviderError as error:
        return {"error": error.code}


GONE = {"state": "missing", "client": "none"}
BLOCKED, UNDECIDED = {"state": "blocked"}, {"state": "undecided"}
UNCONFIRMED = {"error": "profile_unconfirmed"}


@pytest.fixture
def connection():
    """The profile path of a published named connection."""
    with short_socket_dir() as directory:
        profile = private_data_dir(directory) / "profiles" / "0123456789abcdef" / "client.json"
        create_connection_profile(profile, "http://127.0.0.1:8765")
        yield profile


def test_a_profile_file_counts_as_gone_only_in_a_place_that_holds_connections(connection):
    folder, profiles = connection.parent, connection.parent.parent
    assert missing(connection) == {"state": "present"}
    connection.write_bytes(b"not a profile")
    assert missing(connection) == {"state": "present"}
    connection.unlink()
    left = folder / "client.sock.rooms.sqlite3"
    left.write_bytes(b"old messages")
    assert missing(connection) == GONE
    assert [path.name for path in folder.iterdir()] == [left.name]
    left.unlink()
    folder.rmdir()
    other = profiles / "fedcba9876543210"
    other.mkdir()
    assert missing(connection) == GONE
    # An empty folder can be the place of a disk that is not connected, also
    # with a file that the system left there and beside an original profile.
    other.rmdir()
    (profiles.parent / "client.json").write_text("{}", encoding="utf-8")
    assert list(profiles.iterdir()) == []
    assert missing(connection) == UNDECIDED
    (profiles / ".DS_Store").write_bytes(b"")
    assert missing(connection) == UNDECIDED
    (profiles / ".DS_Store").unlink()
    profiles.rmdir()
    # On Windows the fixture's private root holds a marker of its own.
    before = snapshot(profiles.parent)
    assert missing(connection) == UNDECIDED
    assert snapshot(profiles.parent) == before


def test_something_else_in_the_place_of_a_profile_is_named_as_that(connection):
    connection.unlink()
    connection.mkdir()
    assert missing(connection) == BLOCKED
    connection.rmdir()
    for taken in (connection.parent, connection.parent.parent):
        taken.rmdir()
        taken.write_bytes(b"a file")
        assert missing(connection) == BLOCKED
        taken.unlink()
    for config in ("relative/client.json", "~teamup-no-such-user/x/y/client.json", 7, None):
        assert missing(config) == UNCONFIRMED


def test_a_link_to_nothing_is_no_proof(connection):
    folder, profiles, nowhere = connection.parent, connection.parent.parent, connection.parents[2] / "unmounted"
    connection.unlink()
    connection.symlink_to(nowhere)
    assert missing(connection) == BLOCKED
    connection.unlink()
    folder.rmdir()
    folder.symlink_to(nowhere, target_is_directory=True)
    assert missing(connection) == BLOCKED
    # On Windows a link to a folder is removed like a folder.
    remove = os.rmdir if sys.platform == "win32" else os.unlink
    remove(folder)
    (profiles / "fedcba9876543210").symlink_to(nowhere, target_is_directory=True)
    assert missing(connection) == UNDECIDED
    remove(profiles / "fedcba9876543210")
    profiles.rmdir()
    profiles.symlink_to(nowhere, target_is_directory=True)
    assert missing(connection) == UNDECIDED


def folder_link(link, target):
    """A link to a folder: on Windows a junction, which its lstat reports as a folder."""
    if sys.platform == "win32":
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], check=True, capture_output=True,
                       env=minimal_env(), timeout=PROCESS_START_TIMEOUT)
        assert link.is_junction()
    else:
        link.symlink_to(target, target_is_directory=True)


def test_a_linked_connection_folder_is_blocked_and_a_link_higher_up_is_followed(connection):
    folder, profiles = connection.parent, connection.parent.parent
    remove = os.rmdir if sys.platform == "win32" else os.unlink
    elsewhere = profiles.parent / "elsewhere"
    # The Client refuses a linked folder, so a good file behind it is no profile.
    folder.rename(elsewhere)
    folder_link(folder, elsewhere)
    assert missing(connection) == BLOCKED
    (elsewhere / "client.json").unlink()
    assert missing(connection) == BLOCKED
    # Nor does a link show that the place holds connections.
    assert missing(profiles / "fedcba9876543210" / "client.json") == UNDECIDED
    remove(folder)
    elsewhere.rmdir()

    # A data folder, or its `profiles`, kept on another disk behind a link.
    create_connection_profile(connection, "http://127.0.0.1:8765")
    data = profiles.parent
    folder_link(data / "linked", data)
    profiles.rename(elsewhere)
    folder_link(profiles, elsewhere)
    for path in (connection, data / "linked" / connection.relative_to(data)):
        assert missing(path) == {"state": "present"}
        content = connection.read_bytes()
        connection.unlink()
        assert missing(path) == GONE
        connection.write_bytes(content)
    remove(data / "linked")
    remove(profiles)


def test_a_place_that_changes_during_the_look_is_undecided(connection, monkeypatch):
    # The disk goes away, or comes back, between two looks. The file is there all along.
    folder, profiles = connection.parent, connection.parent.parent
    away = profiles.parent / "away"
    (profiles / "fedcba9876543210").mkdir()
    real = Path.lstat

    def look(at, source, target, *, before):
        """`missing`, with ``source`` renamed just before or after its first look ``at``."""
        moved = []

        def lstat(path):
            if path != at or moved:
                return real(path)
            moved.append(path)
            if before:
                source.rename(target)
                return real(path)
            try:
                return real(path)
            finally:
                source.rename(target)

        monkeypatch.setattr(Path, "lstat", lstat)
        try:
            return missing(connection)
        finally:
            monkeypatch.undo()
            assert moved

    assert look(connection, profiles, away, before=True) == UNDECIDED
    away.rename(profiles)
    folder.rename(away)
    assert look(folder, away, folder, before=False) == UNDECIDED
    assert missing(connection) == {"state": "present"}


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permission bits")
def test_a_closed_or_shared_folder_is_named_as_that(connection):
    folder, profiles = connection.parent, connection.parent.parent
    connection.unlink()
    for closed in (folder, profiles):
        closed.chmod(0o600)
        try:
            assert missing(connection) == UNCONFIRMED
        finally:
            closed.chmod(0o700)
    shared = {"state": "missing", "client": "not_private"}
    folder.chmod(0o755)
    assert missing(connection) == shared
    folder.chmod(0o700)
    lock = folder / "client.sock.lock"
    lock.touch(mode=0o600)
    assert missing(connection) == GONE
    lock.chmod(0o644)
    assert missing(connection) == shared


def test_a_client_that_still_runs_for_a_missing_profile_is_reported(connection):
    endpoint = read_config(connection).socket_path
    connection.unlink()
    with lock_endpoint(endpoint, remove_stale_socket=False):
        assert missing(connection) == {"state": "missing", "client": "running"}
    # The lock file that an exited Client leaves is not a running Client.
    assert endpoint.with_name(endpoint.name + ".lock").exists()
    assert missing(connection) == GONE


# Saved connections for the SSH offer (#572): `summary` reports each profile's
# display-safe destination and nothing else.
def test_summary_reports_saved_destinations_and_never_a_path_or_a_user(monkeypatch):
    from tests._tls import Authority

    with short_socket_dir() as directory:
        root = Path(directory).resolve()
        key = root / "id_test"
        key.write_text("not a real key\n", encoding="utf-8")
        ca = Authority(root, "ca").ca_file

        def saved(name, *arguments):
            path = root / name / "client.json"
            create_connection_profile(path, *arguments)
            return path

        https = saved("a", "https://team.example.com:8443", None, str(ca))
        local = saved("b", "http://127.0.0.1:8765", None, None)
        broken = root / "broken.json"
        broken.write_text("{", encoding="utf-8")
        broken.chmod(0o600)
        profiles = {https: {"transport": "https", "origin": "https://team.example.com:8443"},
                    local: {"transport": "http", "origin": "http://127.0.0.1:8765"}, broken: None}
        if sys.platform != "win32":
            # A managed SSH profile forwards to a Unix socket, which native Windows does not offer.
            ssh = saved(
                "s", "http://127.0.0.1:8765",
                {"host": "deploy@team-server", "remote_port": 8765, "ssh_port": 2222, "identity_file": str(key)}, None,
            )
            profiles[ssh] = {"transport": "ssh", "host": "team-server", "port": 8765}
        before = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in profiles}
        listing = sorted(str(path) for path in root.rglob("*"))
        # The certificate and key files are never opened, by Python or by OpenSSL.
        opened = []

        def guard(owner, name):
            real = getattr(owner, name)

            def guarded(*arguments, **options):
                for value in (*arguments, *options.values()):
                    if isinstance(value, (str, os.PathLike)) and Path(value).name in {ca.name, key.name}:
                        opened.append(name)
                        raise PermissionError(name)
                return real(*arguments, **options)

            monkeypatch.setattr(owner, name, guarded)

        for owner, name in (
            (builtins, "open"), (io, "open"), (os, "open"), (ssl.SSLContext, "load_verify_locations"),
        ):
            guard(owner, name)
        for name in ("HOME", "USERPROFILE"):
            monkeypatch.setenv(name, str(root))

        answer = call("summary", configs=[
            *map(str, profiles), str(root / "absent.json"), "relative/client.json", "~/b/client.json", 7,
        ])
        assert opened == []
        assert answer == {"destinations": [*profiles.values(), None, None, profiles[local], None]}
        text = str(answer)
        for private in (str(root), "deploy", "2222", "id_test", "ca.pem", "client.sock"):
            assert private not in text
        # Read-only: no file is changed, created or removed.
        assert {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in before} == before
        assert sorted(str(path) for path in root.rglob("*")) == listing


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="native Windows has no interval timer signal, and its desktop runs no summary helper",
)
def test_a_summary_that_hangs_ends_its_own_process():
    # From Windows the desktop can end wsl.exe but not the helper inside WSL.
    # A read that never returns stands for a file system that does not answer.
    assert settings.SUMMARY_SECONDS == 10
    script = (
        "import os\n"
        "from teamup_client import settings\n"
        "settings.SUMMARY_SECONDS = 0.05\n"
        "kept = os.pipe()\n"
        "settings._summary = lambda config: os.read(kept[0], 1)\n"
        "settings.main()\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", script, "/trusted/ssh.py"],
        input=b'{"op": "summary", "configs": ["/profile"]}\n',
        env=minimal_env({"PYTHONPATH": CLIENT_PYTHONPATH}),
        stdout=subprocess.PIPE,
        timeout=PROCESS_START_TIMEOUT,
        check=False,
    )
    assert (done.returncode, done.stdout) == (-signal.SIGALRM, b"")


def test_only_an_operation_that_just_looks_runs_under_the_time_limit(monkeypatch, capsys):
    # The others may wait for a Server for longer, and `setup` and `create` publish a file.
    armed = {}

    async def handle(request, _ssh_program):
        armed[request["op"]] = sys.platform != "win32" and signal.getitimer(signal.ITIMER_REAL)[0] > 0
        return {}

    monkeypatch.setattr(settings, "handle", handle)
    monkeypatch.setattr(sys, "argv", ["settings", "/trusted/ssh.py"])
    for op in ("summary", "missing", "describe", "test", "create", "setup"):
        monkeypatch.setattr(sys, "stdin", type("In", (), {"buffer": io.BytesIO(json.dumps({"op": op}).encode())})())
        settings.main()
    assert armed == {
        "summary": sys.platform != "win32", "missing": sys.platform != "win32", "describe": False, "test": False, "create": False, "setup": False,
    }


def test_summary_needs_no_provider_and_refuses_a_malformed_request(monkeypatch, capsys):
    import io
    import json

    assert asyncio.run(settings.handle({"op": "summary", "configs": []}, Path("/trusted/ssh.py"))) == {
        "destinations": [],
    }
    for request in ({"op": "summary"}, {"op": "summary", "configs": 3}):
        monkeypatch.setattr(sys, "argv", ["settings", "/trusted/ssh.py"])
        monkeypatch.setattr(sys, "stdin", type("In", (), {"buffer": io.BytesIO(json.dumps(request).encode())})())
        settings.main()
        assert json.loads(capsys.readouterr().out) == {"error": "invalid_configuration"}
        if sys.platform != "win32":
            # A refused request leaves no limit running.
            assert signal.getitimer(signal.ITIMER_REAL)[0] == 0


@pytest.mark.parametrize(
    "problem,code",
    [
        (httpx.ConnectError("refused"), "connection_failed"),
        (httpx.ConnectTimeout("timed out"), "connection_failed"),
        (httpx.ReadTimeout("timed out"), "connection_failed"),
        (OSError("unreachable"), "connection_failed"),
        (ValueError("not JSON"), "server_unavailable"),
    ],
)
def test_a_direct_probe_that_gets_no_answer_reports_its_class(problem, code):
    with (
        patch.object(httpx.AsyncClient, "get", side_effect=problem),
        pytest.raises(ProviderError, match=code),
    ):
        call("test", "https", values={"url": "https://test.example"})
    with (
        patch.object(httpx.AsyncClient, "get", side_effect=problem),
        pytest.raises(ProviderError, match=code),
    ):
        call("test", "http", values={"url": "http://127.0.0.1:8765"})


FILE_FIELDS = {
    "identity_file": ("ssh", {"host": "office", "remote_port": "8765"}),
    "ca_file": ("https", {"url": "https://team.example"}),
}


def assert_file_unavailable(field, path, monkeypatch, capsys):
    """The helper answers the fixed code for ``path`` and never probes."""
    provider, values = FILE_FIELDS[field]
    request = {"op": "test", "provider": provider, "values": {**values, field: str(path)}}
    monkeypatch.setattr(sys, "argv", ["settings", "/trusted/ssh.py"])
    monkeypatch.setattr(settings.os, "umask", lambda mask: mask)
    monkeypatch.setattr(sys, "stdin", type("Input", (), {"buffer": io.BytesIO(json.dumps(request).encode())})())
    with (
        patch("teamup_client._server_settings._probe") as probe,
        patch.object(SSHProvider, "open") as forward,
    ):
        settings.main()
    assert json.loads(capsys.readouterr().out) == {"error": "file_unavailable"}
    probe.assert_not_called()
    forward.assert_not_called()


@pytest.mark.parametrize("field", FILE_FIELDS)
def test_the_helper_answers_file_unavailable_for_a_path_without_a_known_home(
    field, unresolved_home, tmp_path, monkeypatch, capsys
):
    # A file that really has the typed name, below the working directory, is
    # not what the person meant and is never used (#808).
    typed = Path(unresolved_home + "/key")
    monkeypatch.chdir(tmp_path)
    typed.parent.mkdir()
    typed.touch()
    assert_file_unavailable(field, typed, monkeypatch, capsys)


@pytest.mark.parametrize("field", FILE_FIELDS)
def test_the_helper_answers_file_unavailable_for_a_home_name_that_cannot_be_encoded(field, monkeypatch, capsys):
    # JSON can carry half a surrogate pair. POSIX raises UnicodeEncodeError
    # while it looks this user up (#808).
    assert_file_unavailable(field, "~\ud800/key", monkeypatch, capsys)


@pytest.mark.parametrize("field", FILE_FIELDS)
def test_the_helper_answers_file_unavailable_for_a_name_that_is_too_long(field, tmp_path, monkeypatch, capsys):
    assert_file_unavailable(field, tmp_path / ("k" * 1000), monkeypatch, capsys)


@pytest.mark.parametrize("field", FILE_FIELDS)
def test_the_helper_answers_file_unavailable_below_a_folder_it_cannot_search(field, tmp_path, monkeypatch, capsys):
    # The file does not exist, so the answer is also right where mode 0 stops
    # nobody (Windows, root). Elsewhere the check itself is refused.
    folder = tmp_path / "locked"
    folder.mkdir()
    folder.chmod(0)
    try:
        assert_file_unavailable(field, folder / "key", monkeypatch, capsys)
    finally:
        folder.chmod(0o700)


def test_a_key_or_certificate_path_still_expands_the_home_directory(tmp_path, monkeypatch):
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(tmp_path))
    (tmp_path / "ca.pem").touch()
    values = {"url": "https://team.example", "ca_file": "~/ca.pem"}
    with patch("teamup_client._server_settings._probe") as probe:
        assert call("test", "https", values=values) == {"state": "ready"}
    probe.assert_awaited_once_with("https://team.example", str(tmp_path / "ca.pem"))
