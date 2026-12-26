"""A Client socket path that the system cannot bind gets a named refusal (#776).

Native Windows has no such socket, so there the same long path must keep
working. Only the last test needs real Unix sockets and does not run there.
"""

import asyncio
import io
import json
import os
import secrets
import socket
import subprocess
import sys
from contextlib import nullcontext
from pathlib import Path
from time import monotonic, sleep

import pytest
from teamup_client import (
    _config,
    _connection,
    _local,
    _server_settings,
    _upstream,
    ipc,
    main,
    settings,
)
from teamup_client._config import (
    ConfigError,
    create_connection_profile,
    create_original_profile,
    locked_config,
    read_config,
    require_profile_location,
    save_account_token,
)
from teamup_client._connection import Connection, SSHProvider, SSHSettings
from teamup_client._local import LocalError, SocketPathError, listen, lock_endpoint
from teamup_client._upstream import connect

from tests._env import PROCESS_START_TIMEOUT, minimal_env, short_socket_dir
from tests._private import private_data_dir
from tests._source import CLIENT_PYTHONPATH, ROOT

WINDOWS = sys.platform == "win32"
# What the system's own bind takes, written out here and not read from the code:
# sun_path is 108 bytes on Linux and 104 on macOS, and one of them is the NUL.
LIMIT = 107 if sys.platform.startswith("linux") else 103
REFUSAL = "Use a shorter Client directory"
NAMES = {"ascii": "d", "two-byte": "\u00e9"}


@pytest.fixture
def root():
    with short_socket_dir() as directory:
        yield private_data_dir(directory)


def folder_for(root, size, fill="d", *, below="client.sock"):
    """An absent folder in which ``below`` has a path of exactly ``size`` encoded bytes."""
    room = size - len(os.fsencode(root / "x" / below)) + 1
    width = len(os.fsencode(fill))
    folder = root / (fill * (room // width) + "d" * (room % width))
    assert len(os.fsencode(folder / below)) == size
    return folder


def refused(error=LocalError):
    """The named refusal, or nothing at all on native Windows."""
    if WINDOWS:
        return nullcontext()
    return pytest.raises(error, match=f"^{REFUSAL}.* {LIMIT + 1} bytes .* {LIMIT}$")


def write_profile(root, socket_path, **extra):
    profile = root / "client.json"
    profile.write_text(json.dumps({
        "server_url": "http://127.0.0.1:1",
        "socket_path": str(socket_path),
        "account_token": secrets.token_urlsafe(32),
        "bindings": [],
        "dsh_state": "",
        **extra,
    }), encoding="utf-8")
    profile.chmod(0o600)
    return profile


async def answer(reader, writer):
    await reader.readline()
    writer.write(b'{"result":{"ok":true}}\n')
    await writer.drain()
    writer.close()


async def served_call(path):
    async with listen(path, answer):
        return await ipc.call(path, "k" * 43, "sessions", {})


@pytest.mark.parametrize("fill", NAMES.values(), ids=NAMES)
def test_the_longest_path_the_system_binds_is_served_and_called(root, fill):
    path = folder_for(root, LIMIT, fill) / "client.sock"
    with lock_endpoint(path, remove_stale_socket=True):
        assert asyncio.run(served_call(path)) == {"ok": True}


@pytest.mark.parametrize("fill", NAMES.values(), ids=NAMES)
def test_one_byte_more_is_refused_by_name_where_the_system_refuses_it(root, fill):
    folder = folder_for(root, LIMIT + 1, fill)
    path = folder / "client.sock"
    with refused(), lock_endpoint(path, remove_stale_socket=True):
        assert asyncio.run(served_call(path)) == {"ok": True}
    if WINDOWS:
        return
    assert not folder.exists()
    folder.mkdir(mode=0o700)
    # The system agrees: the rule refuses nothing that would have worked.
    with socket.socket(socket.AF_UNIX) as raw, pytest.raises(OSError):
        raw.bind(str(path))
    with refused():
        asyncio.run(served_call(path))


def test_a_call_names_the_length_and_not_an_absent_client(root):
    async def attach(path):
        async with ipc.attach(path, "k" * 43, {"kind": "codex", "id": "x"}, "address", "token"):
            pass

    for size in (LIMIT, LIMIT + 1):
        path = folder_for(root, size) / "client.sock"
        for request in (ipc.call(path, "k" * 43, "sessions", {}), attach(path)):
            with pytest.raises(ipc.ClientError) as error:
                asyncio.run(request)
            assert error.value.code == "unavailable"
            named = error.value.message.startswith(REFUSAL)
            assert named is (size > LIMIT and not WINDOWS)
            assert str(root) not in error.value.message


def test_serve_and_owner_commands_name_the_length(root, capsys):
    # A managed SSH profile without the desktop's provider is refused right
    # after the lock is taken, so serve ends here on every platform.
    managed = {"server_socket": str(root / "server.sock"),
               "managed_ssh": {"host": "team", "remote_port": 1}}
    for size in (LIMIT, LIMIT + 1):
        named = size > LIMIT and not WINDOWS
        folder = folder_for(root, size)
        profile = write_profile(root, folder / "client.sock", **managed)

        assert main.main(["sessions", "--config", str(profile)]) == 1
        message = json.loads(capsys.readouterr().err)["error"]["message"]
        assert message.startswith(REFUSAL) is named

        assert main.main(["serve", "--config", str(profile)]) == 1
        error = capsys.readouterr().err
        assert error.startswith(REFUSAL if named else "Open TeamUp.app")
        assert folder.exists() is not named


def test_a_profile_with_a_long_path_can_still_be_read_and_corrected(root):
    path = folder_for(root, LIMIT + 1) / "client.sock"
    profile = write_profile(root, path)
    assert read_config(profile).socket_path == path
    summary = settings.handle({"op": "summary", "configs": [str(profile)]}, Path("unused"))
    assert asyncio.run(summary) == {
        "destinations": [{"transport": "http", "origin": "http://127.0.0.1:1"}]
    }
    # What login does with the profile: lock it, then save the new token.
    token = secrets.token_urlsafe(32)
    with locked_config(profile) as (config, data, contents):
        save_account_token(profile, config, data, contents, token)
    assert read_config(profile).account_token == token


def test_creating_a_profile_uses_the_same_limit(root):
    fits = folder_for(root, LIMIT)
    create_connection_profile(fits / "client.json", "https://team.example")
    assert read_config(fits / "client.json").socket_path == fits / "client.sock"

    long = folder_for(root, LIMIT + 1)
    with refused(ConfigError):
        create_connection_profile(long / "client.json", "https://team.example")
    assert (long / "client.json").exists() is WINDOWS
    assert long.exists() is WINDOWS


def test_the_original_profile_uses_the_same_limit(root):
    # The random name takes the 37 bytes that the name made from the path took,
    # so a home directory that had room before #762 still has it.
    root = root.resolve()
    below = Path(".teamup-0123456789abcdef") / "client.sock"
    fits = folder_for(root, LIMIT, below=below) / "client.json"
    long = folder_for(root, LIMIT + 1, below=below) / "client.json"
    if WINDOWS:  # A drive letter's colon rules this layout out, whatever the length.
        for profile in (fits, long):
            with pytest.raises(ConfigError, match="without colons"):
                require_profile_location(profile)
        return
    assert len(os.fsencode(fits.parent)) == LIMIT - 37
    require_profile_location(fits)
    create_original_profile(fits, "https://team.example")
    assert len(os.fsencode(read_config(fits).socket_path)) == LIMIT
    for refuse in (require_profile_location, lambda path: create_original_profile(path, "https://team.example")):
        with refused(ConfigError):
            refuse(long)
    assert not long.parent.exists()


@pytest.mark.parametrize("platform,limit", [("linux", 107), ("darwin", 103), ("win32", None)])
def test_each_platform_has_its_own_limit(monkeypatch, platform, limit):
    # The rule alone, so that no runner leaves another platform's answer unread.
    monkeypatch.setattr(_local.sys, "platform", platform)
    if limit is None:
        _local.require_socket_path("/" + "d" * 5000)
        return
    _local.require_socket_path("/" + "d" * (limit - 1))
    with pytest.raises(LocalError, match=f"at most {limit}$"):
        _local.require_socket_path("/" + "d" * limit)


# Sockets of a Server connection and of a new named connection (#858). Native
# Windows has no limit, so there a stand-in rule lets the same handling run.


@pytest.fixture
def limited(monkeypatch):
    if WINDOWS:
        def rule(path, advice=REFUSAL + ": the socket path"):
            size = len(os.fsencode(path))
            if size > LIMIT:
                raise SocketPathError(
                    f"{advice} takes {size} bytes and this system allows at most {LIMIT}", size - LIMIT
                )

        for module in (_config, _connection, _local):
            monkeypatch.setattr(module, "require_socket_path", rule)


def settings_answer(monkeypatch, capsys, request):
    monkeypatch.setattr(sys, "argv", ["settings", "/trusted/ssh.py"])
    monkeypatch.setattr(settings.os, "umask", lambda mask: mask)
    monkeypatch.setattr(sys, "stdin", type("Input", (), {"buffer": io.BytesIO(json.dumps(request).encode())})())
    settings.main()
    return json.loads(capsys.readouterr().out)


HTTP = {"op": "create", "provider": "http", "values": {"url": "http://127.0.0.1:1"}}


def test_settings_names_a_connection_path_that_is_too_long_before_the_probe(root, limited, monkeypatch, capsys):
    probes = []

    async def probe(*_args):
        probes.append(1)

    monkeypatch.setattr(_server_settings, "_probe", probe)
    for over in (1, 25):
        folder = folder_for(root, LIMIT + over)
        answer = settings_answer(monkeypatch, capsys, {**HTTP, "config": str(folder / "client.json")})
        assert answer == {"error": "profile_path_too_long", "socket": "client", "over": over}
        assert not folder.exists()
    assert probes == []

    fits = folder_for(root, LIMIT)
    assert settings_answer(monkeypatch, capsys, {**HTTP, "config": str(fits / "client.json")}) == {"state": "ready"}
    assert probes == [1]


def test_a_forward_socket_that_is_longer_behind_a_link_is_named(root, limited, monkeypatch):
    # The Client writes both paths alike. Reading resolves only the forward's.
    written, real = root / "short" / "client.json", folder_for(root.resolve(), LIMIT + 3)
    resolve = Path.resolve
    monkeypatch.setattr(Path, "resolve", lambda path, **options:
                        real if path == written.parent else resolve(path, **options))
    _config.require_connection_paths(written, ssh=False)
    with pytest.raises(_config.ProfilePathTooLong) as refusal:
        create_connection_profile(written, "http://127.0.0.1:1", {"host": "team", "remote_port": 1})
    assert (refusal.value.socket, refusal.value.over) == ("server", 3)
    assert not written.parent.exists()


def long_forward(root, *, managed):
    extra = {"managed_ssh": {"host": "team", "remote_port": 1}} if managed else {}
    return write_profile(
        root, root / "client.sock",
        server_socket=str(folder_for(root.resolve(), LIMIT + 2, below="server.sock") / "server.sock"), **extra,
    )


NAMED = f"Use a shorter server_socket path: with links resolved it takes {LIMIT + 2} bytes and this system allows at most {LIMIT}. Restart the TeamUp Client after correcting the profile"


@pytest.mark.parametrize(("managed", "exists"), [(True, False), (False, False), (False, True)],
                         ids=["managed", "own", "own-existing"])
def test_a_request_names_a_server_socket_that_can_never_work(root, limited, monkeypatch, managed, exists):
    if exists:
        monkeypatch.setattr(_upstream, "private_forward_socket", lambda path: path)
    config = read_config(long_forward(root, managed=managed))

    async def through_connect(ready=None):
        async with connect(config, transport_ready=ready) as upstream:
            for method, path, code in (("GET", "/rooms", "unavailable"), ("POST", "/rooms/x/messages", "not_sent")):
                with pytest.raises(ipc.ClientError) as error:
                    await upstream.request(method, path, "k" * 43)
                assert error.value.code == code
                assert NAMED in error.value.message
                assert "retry" not in error.value.message
            raise ipc.ClientError("reached", "")

    with pytest.raises(ipc.ClientError) as error:
        asyncio.run(through_connect())
    if exists:  # As before the check, the connection opens and each request fails.
        assert error.value.code == "reached"
        return
    assert (error.value.code, error.value.message) == ("unavailable", NAMED)
    assert str(root) not in error.value.message
    if managed:  # The running Client keeps going and answers every request.
        with pytest.raises(ipc.ClientError) as error:
            asyncio.run(through_connect(lambda: False))
        assert error.value.code == "reached"


def test_a_server_socket_is_measured_with_links_resolved(root, limited, monkeypatch):
    written, real = root / "link" / "server.sock", folder_for(root, LIMIT + 2, below="server.sock") / "server.sock"
    assert _local.server_socket_refusal(written) is None
    resolve = Path.resolve
    monkeypatch.setattr(Path, "resolve", lambda path, **options:
                        real if path == written else resolve(path, **options))
    assert _local.server_socket_refusal(written) == NAMED


def test_serve_says_once_that_the_server_socket_is_too_long(root, limited, capsys):
    # Without the desktop's provider a managed profile ends right after that line.
    assert main.main(["serve", "--config", str(long_forward(root, managed=True))]) == 1
    first, rest = capsys.readouterr().err.split("\n", 1)
    assert first == NAMED
    assert rest.startswith("Open TeamUp.app")
    # An absent forward of a length that fits may still appear: nothing is said.
    short = write_profile(root, root / "client.sock", server_socket=str(root / "server.sock"),
                          managed_ssh={"host": "team", "remote_port": 1})
    assert main.main(["serve", "--config", str(short)]) == 1
    assert capsys.readouterr().err.startswith("Open TeamUp.app")


def test_a_forward_that_can_never_work_is_not_retried(root, limited, monkeypatch):
    started = []

    async def spawn(*_args, **_options):
        started.append(1)
        raise OSError

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    settled = {"intent": "connected", "state": "connecting", "error": "transport_unavailable"}

    async def exercise(size):
        path = folder_for(root, size, below="server.sock") / "server.sock"
        attempts = []

        class Counted(SSHProvider):
            def open(self):
                attempts.append(1)
                return super().open()

        provider = Counted(Path("/trusted/ssh.py"), path, SSHSettings("team", 1))
        connection = Connection(root / f"intent-{size}", provider, retry_delay=0.001)
        async with connection:
            await asyncio.sleep(0.1)
            assert connection.status() == settled
            if size <= LIMIT:
                assert len(attempts) > 1
                monkeypatch.setattr(SSHProvider, "verify_stopped", lambda _self: asyncio.sleep(0))
                return
            assert attempts == [1]
            # Disconnect, Reconnect and the end of the Client still work.
            await connection.set_intent("disconnected")
            await connection.set_intent("connected")
            await asyncio.sleep(0.05)
            assert (connection.status(), attempts) == (settled, [1, 1])

    asyncio.run(exercise(LIMIT + 1))
    assert started == []
    asyncio.run(exercise(LIMIT))
    assert started


@pytest.mark.parametrize("over", [0, 1])
def test_a_request_is_refused_for_length_only_when_the_forward_can_never_open(root, limited, monkeypatch, over):
    # The refusal comes before the readiness check: both must judge the same path.
    async def spawn(*_args, **_options):
        raise OSError

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    # The socket itself can be a link that is removed later. The forward's own
    # path has no other link left, so its target does not count.
    server = folder_for(root.resolve(), LIMIT + over, below="server.sock") / "server.sock"
    resolve = Path.resolve
    monkeypatch.setattr(Path, "resolve", lambda path, **options:
                        server.with_name("d" * LIMIT) if path == server else resolve(path, **options))
    config = read_config(write_profile(root, root / "client.sock", server_socket=str(server),
                                       managed_ssh={"host": "team", "remote_port": 1}))

    async def exercise():
        provider = SSHProvider(Path("/trusted/ssh.py"), config.server_socket, config.managed_ssh)
        with pytest.raises(_connection.TransportError) as refusal:
            async with provider.open():
                pass
        assert refusal.value.permanent is bool(over)
        async with connect(config, transport_ready=lambda: False) as upstream:
            with pytest.raises(ipc.ClientError) as error:
                await upstream.request("GET", "/rooms", "k" * 43)
        assert error.value.message.startswith("Use a shorter server_socket path") is bool(over)

    asyncio.run(exercise())


def test_serve_starts_and_ends_with_a_server_socket_that_can_never_work(root):
    """Every start that works while a Server is away works here too, and says why once."""
    folder = folder_for(root, LIMIT + 2, below="server.sock")
    folder.mkdir(mode=0o700)
    server = folder / "server.sock"
    # The path cannot be bound as it is, so the socket is made in a short place and moved.
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(str(root / "s"))
        listener.listen()
        (root / "s").chmod(0o600)
        (root / "s").rename(server)
        provider = ROOT / "client/shared/desktop/ssh.py"
        cases = []
        for bindings in range(3):
            for managed, flag in ((False, None), (False, "--console"), (False, "--desktop-console"),
                                  (True, "--console"), (True, "--desktop-console")):
                cases.append((bindings, managed, flag))
        started = []
        try:
            for number, (bindings, managed, flag) in enumerate(cases):
                place = root / str(number)
                place.mkdir(mode=0o700)
                profile = place / "client.json"
                profile.write_text(json.dumps({
                    "server_url": "http://127.0.0.1:1", "socket_path": str(place / "client.sock"),
                    "server_socket": str(folder / "absent.sock" if managed else server),
                    "enrollment_key": secrets.token_urlsafe(32), "dsh_state": "",
                    "bindings": [{
                        "binding_key": secrets.token_urlsafe(32), "member_token": secrets.token_urlsafe(32),
                        "harness_instance_id": "test", "session_key": str(index),
                    } for index in range(bindings)],
                    **({"managed_ssh": {"host": "teamup.invalid", "remote_port": 8765}} if managed else {}),
                }))
                profile.chmod(0o600)
                command = [sys.executable, "-m", "teamup_client.main", "serve", "--config", str(profile)]
                command += [flag] if flag else []
                command += ["--ssh-provider", str(provider)] if managed else []
                started.append((place, subprocess.Popen(
                    command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                    text=True, env=minimal_env({"PYTHONPATH": CLIENT_PYTHONPATH}, home=place),
                )))
                if len(started) % 3 == 0:  # At most three processes at a time.
                    for place, process in started[-3:]:
                        deadline = monotonic() + PROCESS_START_TIMEOUT
                        while not (place / "client.sock").is_socket():
                            assert process.poll() is None, process.communicate()[1]
                            assert monotonic() < deadline, "The Client did not open its socket"
                            sleep(0.05)
                    for _, process in started[-3:]:
                        process.terminate()
                    for _, process in started[-3:]:
                        _, log = process.communicate(timeout=30)
                        assert process.returncode == 0, log
                        assert log.count("Use a shorter server_socket path") == 1
                        assert log.startswith("Use a shorter server_socket path")
                        assert len(log.splitlines()) == 1, log
        finally:
            for _, process in started:
                if process.poll() is None:
                    process.kill()
                process.communicate()
    assert len(started) == 15
