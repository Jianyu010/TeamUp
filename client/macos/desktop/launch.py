"""Hand a launcher-managed Client console address to the desktop main process."""

import argparse
import fcntl
import hashlib
import http.client
import json
import os
import re
import socket
import stat
import subprocess
import sys
import time
from contextlib import contextmanager, suppress
from pathlib import Path

LOCAL_URL = re.compile(r"http://127\.0\.0\.1:([0-9]{1,5})/#([A-Za-z0-9_-]{43})")
LOGIN_SOCKET = re.compile(r"/tmp/teamup-console-[a-z0-9_]+/login\.sock")


# Exit statuses that name a reason the desktop window may show (#858).
SOCKET_PATH_TOO_LONG = 81
HOME_UNKNOWN = 82
RUNTIME_MISSING = 83


class LaunchError(Exception):
    def __init__(self, message, status=1):
        super().__init__(message)
        self.status = status


def private_directory(path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_mode & 0o077
    ):
        raise LaunchError("The TeamUp launcher state folder must be private.")


@contextmanager
def private_file(path, *, writable=False):
    flags = os.O_NOFOLLOW | os.O_NONBLOCK
    flags |= os.O_RDWR | os.O_CREAT if writable else os.O_RDONLY
    descriptor = os.open(path, flags, 0o600)
    try:
        info = os.fstat(descriptor)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_mode & 0o077
        ):
            raise LaunchError("A TeamUp launcher file is not private.")
        with os.fdopen(
            descriptor, "r+b" if writable else "rb", closefd=False
        ) as stream:
            yield stream
    finally:
        os.close(descriptor)


def read_private(path, size):
    with private_file(path) as stream:
        return stream.read(size)


def write_private(path, content):
    with private_file(path, writable=True) as stream:
        stream.truncate(0)
        stream.write(content)
        stream.flush()


def configured_profile(config):
    try:
        raw = json.loads(read_private(config, 128 * 1024))
        path = Path(raw["socket_path"])
    except (FileNotFoundError, ValueError, KeyError, TypeError) as error:
        raise LaunchError(
            "The selected TeamUp Client configuration is unavailable or invalid."
        ) from error
    if not path.is_absolute():
        raise LaunchError("The Client configuration must name an absolute socket path.")
    # As written, like the Client: the resolved path can be longer than a socket allows.
    return path, "managed_ssh" in raw


def require_socket_path(path):
    """Refuse a socket path that this system cannot bind or connect to.

    The Client's own rule (teamup_client._local), kept here because the launcher
    also starts and attaches to other Client versions.
    """
    limit = (108 if sys.platform.startswith("linux") else 104) - 1
    if len(os.fsencode(path)) > limit:
        raise LaunchError(
            "The Client socket path is too long for this system.", SOCKET_PATH_TOO_LONG
        )


def live_socket(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if (
        not stat.S_ISSOCK(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_mode & 0o077
    ):
        raise LaunchError("The configured Client socket is not a private Unix socket.")
    require_socket_path(path)
    with socket.socket(socket.AF_UNIX) as probe:
        probe.settimeout(0.5)
        try:
            probe.connect(str(path))
        except (FileNotFoundError, ConnectionRefusedError):
            return None
    return info.st_dev, info.st_ino


def server_endpoint(path):
    with suppress(FileNotFoundError, UnicodeError):
        return validated_endpoint(read_private(path, 256))
    return None


def validated_endpoint(raw):
    value = raw.decode().strip()
    lines = value.splitlines()
    if not 1 <= len(lines) <= 2:
        return None
    match = LOCAL_URL.fullmatch(lines[0])
    if not match or not 0 < int(match[1]) <= 65535:
        return None
    if len(lines) == 2:
        if not LOGIN_SOCKET.fullmatch(lines[1]):
            return None
        login = Path(lines[1])
        directory = login.parent.lstat()
        entry = login.lstat()
        if (
            not stat.S_ISDIR(directory.st_mode)
            or not stat.S_ISSOCK(entry.st_mode)
            or any(
                info.st_uid != os.getuid() or info.st_mode & 0o077
                for info in (directory, entry)
            )
        ):
            return None
    return value


def console_state(endpoint):
    value, *private = endpoint.splitlines()
    match = LOCAL_URL.fullmatch(value)
    connection = http.client.HTTPConnection("127.0.0.1", int(match[1]), timeout=3)
    headers = {"Authorization": f"Bearer {match[2]}"}
    try:
        path = "/api/login" if private else "/api/versions"
        connection.request("GET", path, headers=headers)
        response = connection.getresponse()
        content_type = response.getheader("Content-Type", "")
        if response.status == 200 and content_type.startswith("application/json"):
            data = json.loads(response.read(4096))
            if not isinstance(data, dict):
                return None
            if private and data.get("state") in ("sign_in_required", "ready"):
                return data["state"]
            if not private and set(data) == {"client_version", "server_version", "server_state"}:
                return "legacy"
    except (OSError, http.client.HTTPException, ValueError):
        pass
    finally:
        connection.close()
    return None


def saved_launch(path):
    with suppress(FileNotFoundError, ValueError):
        value = json.loads(read_private(path, 4096))
        if isinstance(value, dict):
            return value
    return {}


def running_pid(pid):
    if type(pid) is not int or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def attach_console(client, config, socket_path, running):
    unavailable = "The running TeamUp Client could not provide a Console for the selected profile."
    try:
        result = subprocess.run(
            [str(client), "console-endpoint", "--config", str(config)],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=18, check=False,
            cwd=config.parent,
        )
        if result.returncode == 3 or (
            result.returncode == 2 and b"invalid choice: 'console-endpoint'" in result.stderr
        ):
            raise LaunchError("The running TeamUp Client needs an upgrade before the Console can attach.")
        if result.returncode != 0:
            raise LaunchError(unavailable)
        value = validated_endpoint(result.stdout)
        if (
            value and "\n" in value
            and console_state(value) == "ready"
            and live_socket(socket_path) == running
        ):
            return value
    except (OSError, UnicodeError, subprocess.TimeoutExpired):
        pass
    raise LaunchError(unavailable)


def ensure_console(config, client, state_dir, *, ssh_provider=None, allow_stop_for_update=False):
    config = config.parent.resolve() / config.name
    socket_path, managed = configured_profile(config)
    # Names the private state, which every spelling of the directory shares.
    resolved_socket = socket_path.parent.resolve() / socket_path.name
    if managed:
        if ssh_provider is None or not ssh_provider.is_file():
            raise LaunchError("The TeamUp SSH provider is missing. Update TeamUp.app.")
        private_directory(resolved_socket.parent)
        profile_dir = resolved_socket.with_name(resolved_socket.name + ".desktop")
        if sys.platform == "darwin":
            with private_file(config) as stream:
                raw_path = fcntl.fcntl(stream.fileno(), fcntl.F_GETPATH, bytes(1024))
                config = Path(os.fsdecode(raw_path.partition(b"\0")[0]))
    else:
        private_directory(state_dir)
        key = hashlib.sha256(os.fsencode(resolved_socket)).hexdigest()[:24]
        profile_dir = state_dir / key
    private_directory(profile_dir)
    metadata = profile_dir / "endpoint.json"
    pidfile = profile_dir / "client.pid"
    url_file = profile_dir / "console.url"
    log_file = profile_dir / "client.log"

    with private_file(profile_dir / "launch.lock", writable=True) as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        def record_endpoint(running, pid):
            write_private(
                metadata,
                json.dumps({
                    "config": str(config),
                    "socket": list(running) if running else None,
                    "pid": pid,
                }).encode(),
            )

        record = saved_launch(metadata)
        value = server_endpoint(url_file)
        running = live_socket(socket_path)
        if (
            value
            and record.get("config") == str(config)
            and running_pid(record.get("pid"))
            and (record.get("socket") is None or record["socket"] == list(running or ()))
        ):
            status = console_state(value)
            running = live_socket(socket_path)
            recorded_socket = record.get("socket")
            if status == "sign_in_required" and (
                recorded_socket is None or recorded_socket == list(running or ())
            ):
                return value
            if recorded_socket is None and running is None:
                raise LaunchError(
                    "TeamUp Client is still waiting for sign-in but its Console did not respond. "
                    "Try opening TeamUp again."
                )
            if running and status in {"ready", "legacy"}:
                if record.get("socket") == list(running):
                    return value
                if status == "ready" and record.get("socket") is None:
                    record_endpoint(running, record["pid"])
                    return value
        if running := live_socket(socket_path):
            return attach_console(client, config, socket_path, running)

        if not client.is_file() or not os.access(client, os.X_OK):
            raise LaunchError(
                "The TeamUp Client runtime is missing from clients/current.",
                RUNTIME_MISSING,
            )
        require_socket_path(socket_path)
        def start_client(flag):
            with (
                private_file(url_file, writable=True) as output,
                private_file(log_file, writable=True) as log,
            ):
                output.truncate(0)
                log.truncate(0)
                command = [str(client), "serve", "--config", str(config), flag]
                if managed:
                    command.extend(["--ssh-provider", str(ssh_provider)])
                if allow_stop_for_update and flag == "--desktop-console":
                    command.append("--allow-stop-for-update")
                return subprocess.Popen(
                    command,
                    stdin=subprocess.DEVNULL,
                    stdout=output,
                    stderr=log,
                    start_new_session=True,
                    cwd=config.parent,
                )

        write_private(metadata, b"")
        flags = ("--desktop-console",) if managed else ("--desktop-console", "--console")
        for flag in flags:
            process = start_client(flag)
            try:
                write_private(pidfile, str(process.pid).encode())
                deadline = time.monotonic() + 12
                while time.monotonic() < deadline and process.poll() is None:
                    value = server_endpoint(url_file)
                    if value:
                        status = console_state(value)
                        running = live_socket(socket_path)
                        if status == "sign_in_required":
                            record_endpoint(None, process.pid)
                            return value
                        if running and status in {"ready", "legacy"}:
                            record_endpoint(running, process.pid)
                            return value
                    time.sleep(0.05)
            except BaseException:
                if process.poll() is None:
                    process.terminate()
                    process.wait(timeout=5)
                raise
            if process.poll() is None:
                process.terminate()
                with suppress(subprocess.TimeoutExpired):
                    process.wait(timeout=5)
            if not (
                flag == "--desktop-console" and process.returncode == 2
                and b"unrecognized arguments: --desktop-console" in read_private(log_file, 4096)
            ):
                break
        raise LaunchError(f"The TeamUp Client could not start. See {log_file}.")


def ensure_desktop(config, client, state_dir, ssh_provider, setup, *, allow_stop_for_update=False):
    if ssh_provider is not None and not os.path.lexists(config):
        if setup is not None:
            host, port = setup
            try:
                result = subprocess.run(
                    [str(client), "connection-setup", "--config", str(config),
                     "--ssh-provider", str(ssh_provider), "--host=" + host, "--remote-port=" + port],
                    stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=26,
                    check=False,
                )
            except subprocess.TimeoutExpired:
                raise LaunchError("TeamUp could not verify the SSH connection in time.") from None
            if not os.path.lexists(config):
                if result.returncode == 0 and result.stdout.strip():
                    return result.stdout.strip()
                raise LaunchError(
                    result.stderr.strip() if result.returncode == 1 and result.stderr.strip()
                    else "Update the TeamUp Client runtime to set up a managed SSH connection."
                )
        if not os.path.lexists(config):
            return json.dumps({"state": "setup_required", "intent": "disconnected"})
    return ensure_console(
        config, client, state_dir, ssh_provider=ssh_provider,
        allow_stop_for_update=allow_stop_for_update,
    )


def absolute_path(path):
    """A path from the command line, made absolute; an unknown home is refused."""
    # os.path.expanduser leaves such a path as typed, where Path.expanduser raises.
    # Without this check absolute() would then place it in the current directory.
    path = Path(os.path.expanduser(path))
    if str(path).startswith("~"):
        raise LaunchError(
            "TeamUp could not find the home directory of a path. Use an absolute path.",
            HOME_UNKNOWN,
        )
    return path.absolute()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--client", type=Path, required=True)
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--ssh-provider", type=Path)
    parser.add_argument("--allow-stop-for-update", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--connection-setup", nargs=2, metavar=("HOST", "PORT"))
    args = parser.parse_args()
    os.umask(0o077)
    try:
        mode = os.fstat(sys.stdout.fileno()).st_mode
        if not (stat.S_ISFIFO(mode) or stat.S_ISSOCK(mode)):
            raise LaunchError(
                "The Console URL must be handed to the launcher over a private pipe."
            )
        path = absolute_path(args.config)
        path = path.parent.resolve() / path.name
        value = ensure_desktop(
            path,
            absolute_path(args.client),
            absolute_path(args.state_dir),
            args.ssh_provider,
            args.connection_setup,
            allow_stop_for_update=args.allow_stop_for_update,
        )
        print(value, flush=True)
    except LaunchError as error:
        print(str(error), file=sys.stderr)
        return error.status
    except OSError:
        print(
            "TeamUp could not access the selected profile or its local Console.",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
