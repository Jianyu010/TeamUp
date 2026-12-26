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


def configured_socket(config):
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
    return path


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


def server_url(path):
    with suppress(FileNotFoundError, UnicodeError):
        value = read_private(path, 256).decode().strip()
        match = LOCAL_URL.fullmatch(value)
        if match and 0 < int(match[1]) <= 65535:
            return value
    return None


def console_state(value):
    match = LOCAL_URL.fullmatch(value)
    connection = http.client.HTTPConnection("127.0.0.1", int(match[1]), timeout=1)
    try:
        headers = {"Authorization": f"Bearer {match[2]}"}
        connection.request("GET", "/api/login", headers=headers)
        response = connection.getresponse()
        if response.status == 404:
            # Older Clients predate interactive sign-in.
            response.read()
            connection.request("GET", "/api/versions", headers=headers)
            response = connection.getresponse()
            if response.status == 200 and response.getheader(
                "Content-Type", ""
            ).startswith("application/json"):
                data = json.loads(response.read(4096))
                if isinstance(data, dict) and set(data) == {
                    "client_version",
                    "server_version",
                    "server_state",
                }:
                    return "legacy"
            return None
        if response.status == 200 and response.getheader("Content-Type", "").startswith(
            "application/json"
        ):
            data = json.loads(response.read(4096))
            if isinstance(data, dict) and data.get("state") in {
                "sign_in_required",
                "ready",
            }:
                return data["state"]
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


def ensure_console(config, client, state_dir, ssh_provider=None):
    socket_path = configured_socket(config)
    # Names the private state, which every spelling of the directory shares.
    resolved_socket = socket_path.parent.resolve() / socket_path.name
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
                json.dumps(
                    {
                        "config": str(config),
                        "socket": list(running) if running else None,
                        "pid": pid,
                    }
                ).encode(),
            )

        record = saved_launch(metadata)
        value = server_url(url_file)
        running = live_socket(socket_path)
        if (
            value
            and record.get("config") == str(config)
            and running_pid(record.get("pid"))
        ):
            status = console_state(value)
            running = live_socket(socket_path)
            if running is None and status == "sign_in_required":
                return value
            if record.get("socket") is None and running is None:
                raise LaunchError(
                    "TeamUp Client is still waiting for sign-in but its Console did not respond. "
                    "Try opening TeamUp again."
                )
            # The launch credential proves this Console is ours. After a revoked
            # session the Client keeps running and asks for a sign-in, and
            # signing in again replaces its socket.
            if running and status in {"ready", "sign_in_required"}:
                if record.get("socket") != list(running):
                    record_endpoint(running, record["pid"])
                return value
            if running and status == "legacy" and record.get("socket") == list(running):
                return value
        if live_socket(socket_path):
            raise LaunchError(
                "This TeamUp Client is already running outside the launcher or its Console is unavailable."
            )

        if not client.is_file() or not os.access(client, os.X_OK):
            raise LaunchError(
                "The TeamUp Client runtime is missing from clients/current.",
                RUNTIME_MISSING,
            )
        require_socket_path(socket_path)
        write_private(metadata, b"")
        with (
            private_file(url_file, writable=True) as output,
            private_file(log_file, writable=True) as log,
        ):
            output.truncate(0)
            log.truncate(0)
            process = subprocess.Popen(
                [str(client), "serve", "--config", str(config), "--console",
                 *(["--ssh-provider", str(ssh_provider)] if ssh_provider else [])],
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=log,
                start_new_session=True,
                cwd=config.parent,
            )
        try:
            write_private(pidfile, str(process.pid).encode())
            deadline = time.monotonic() + 12
            while time.monotonic() < deadline and process.poll() is None:
                value = server_url(url_file)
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
        raise LaunchError(f"The TeamUp Client could not start. See {log_file}.")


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
    args = parser.parse_args()
    os.umask(0o077)
    try:
        mode = os.fstat(sys.stdout.fileno()).st_mode
        if not (stat.S_ISFIFO(mode) or stat.S_ISSOCK(mode)):
            raise LaunchError(
                "The Console URL must be handed to the launcher over a private pipe."
            )
        path = absolute_path(args.config)
        client = absolute_path(args.client)
        state_dir = absolute_path(args.state_dir)
        ssh_provider = absolute_path(args.ssh_provider) if args.ssh_provider else None
        if not os.path.lexists(path):
            # First run (#571): the desktop offers to create the profile.
            print(json.dumps({"state": "setup_required", "intent": "disconnected"}), flush=True)
            return 0
        value = ensure_console(path, client, state_dir, ssh_provider)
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
