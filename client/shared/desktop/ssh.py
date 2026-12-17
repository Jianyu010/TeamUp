"""Lease a dedicated OpenSSH forward until the Client closes the input pipe."""

import argparse
import fcntl
import http.client
import json
import os
import re
import select
import signal
import socket
import stat
import subprocess
import sys
import time
from contextlib import contextmanager, suppress
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory, TemporaryFile

OPENSSH = "/usr/bin/ssh"
HOST = re.compile(r"(?:[a-zA-Z0-9_][a-zA-Z0-9_.-]*@)?[a-zA-Z0-9_][a-zA-Z0-9_.-]*")
STOPPING = False


class ForwardError(Exception):
    pass


def request_stop(*_args):
    global STOPPING
    STOPPING = True


def stopping(timeout=0):
    return STOPPING or bool(select.select([sys.stdin], [], [], timeout)[0])


def forwarding_path(path):
    if not path.is_absolute() or not path.name or ":" in str(path):
        raise ForwardError("socket_conflict")
    directory = path.parent.resolve(strict=True)
    for ancestor in (*reversed(directory.parents), directory):
        entry = ancestor.stat()
        if (not stat.S_ISDIR(entry.st_mode) or entry.st_uid not in {0, os.getuid()}
                or (entry.st_mode & 0o022 and not entry.st_mode & stat.S_ISVTX)):
            raise ForwardError("socket_conflict")
    entry = directory.stat()
    if entry.st_uid != os.getuid() or entry.st_mode & 0o077:
        raise ForwardError("socket_conflict")
    return directory / path.name


@contextmanager
def lock_forward(path):
    lock = path.with_name(path.name + ".lease.lock")
    descriptor = os.open(lock, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        entry = os.fstat(descriptor)
        if not stat.S_ISREG(entry.st_mode) or entry.st_uid != os.getuid() or entry.st_mode & 0o077:
            raise ForwardError("socket_conflict")
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ForwardError("socket_conflict") from None
        yield
    finally:
        os.close(descriptor)


def socket_identity(entry):
    return [entry.st_dev, entry.st_ino, entry.st_ctime_ns]


def owner_record(path):
    return path.with_name(path.name + ".owner")


def remove_stale_owned_forward(path):
    record = owner_record(path)
    try:
        descriptor = os.open(record, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return
    with os.fdopen(descriptor, "rb") as source:
        entry = os.fstat(source.fileno())
        if not stat.S_ISREG(entry.st_mode) or entry.st_uid != os.getuid() or entry.st_mode & 0o077:
            raise ForwardError("socket_conflict")
        try:
            identity = json.loads(source.read(256))
        except ValueError:
            raise ForwardError("socket_conflict") from None
        if not isinstance(identity, list) or len(identity) != 3 or any(type(part) is not int for part in identity):
            raise ForwardError("socket_conflict")
    try:
        found = path.lstat()
    except FileNotFoundError:
        record.unlink()
        return
    if not stat.S_ISSOCK(found.st_mode) or socket_identity(found) != identity:
        raise ForwardError("socket_conflict")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
        probe.settimeout(0.5)
        try:
            probe.connect(str(path))
        except (FileNotFoundError, ConnectionRefusedError):
            pass
        else:
            raise ForwardError("socket_conflict")
    remove_forward(path, found)
    record.unlink()


def record_owned_forward(path, entry):
    temporary = None
    try:
        with NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as output:
            temporary = Path(output.name)
            json.dump(socket_identity(entry), output)
            output.flush()
            os.fsync(output.fileno())
        os.link(temporary, owner_record(path))
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def ssh_error(stderr):
    stderr.seek(max(0, stderr.seek(0, os.SEEK_END) - 8192))
    detail = stderr.read().lower()
    if any(message in detail for message in (
        b"host key verification failed", b"remote host identification has changed",
        b"no host key is known",
    )):
        return "host_verification_failed"
    if b"permission denied" in detail or b"authentication failed" in detail:
        return "authentication_failed"
    return "ssh_unavailable"


def stop_ssh(process):
    if process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=2)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def remove_forward(path, owned):
    if owned is not None:
        with suppress(FileNotFoundError):
            found = path.lstat()
            if socket_identity(found) == socket_identity(owned):
                path.unlink()


def probe_http(path, route):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
        probe.settimeout(0.6)
        probe.connect(str(path))
        probe.sendall(f"GET {route} HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n".encode())
        response = http.client.HTTPResponse(probe)
        try:
            response.begin()
            if response.getheader("Content-Type", "").split(";", 1)[0] != "application/json":
                return response.status, {}
            document = json.loads(response.read(1024))
            return response.status, document if isinstance(document, dict) else {}
        finally:
            response.close()


def wait_for_server(path, process, deadline):
    while not stopping():
        if process.poll() is not None:
            raise ForwardError("ssh_unavailable")
        try:
            status, result = probe_http(path, "/v1/version")
            if (status == 200 and set(result) == {"version"}
                    and (result["version"] is None or isinstance(result["version"], str))):
                return True
            if status == 404:
                status, result = probe_http(path, "/v1/auth/capabilities")
                error = result.get("error")
                if status == 401 and isinstance(error, dict) and error.get("code") == "unauthorized":
                    return True
        except (OSError, ValueError, http.client.HTTPException):
            pass
        if time.monotonic() >= deadline:
            raise ForwardError("server_unavailable")
        if stopping(0.2):
            break
    return False


def serve(host, port, path, ssh_config, ssh_port=None, identity_file=None):
    remove_stale_owned_forward(path)
    if os.path.lexists(path):
        raise ForwardError("socket_conflict")
    with (
        TemporaryDirectory(prefix="teamup-ssh-", dir="/tmp") as temporary,
        TemporaryFile() as ssh_log,
    ):
        control = str(Path(temporary) / "control")
        arguments = [
            OPENSSH, "-N", "-T", "-S", control,
            "-o", "ControlMaster=yes",
            "-o", "ControlPersist=no",
            "-o", "ClearAllForwardings=yes",
            "-o", "ForkAfterAuthentication=no",
            "-o", "ExitOnForwardFailure=yes",
            "-o", "StreamLocalBindMask=0177",
            "-o", "StreamLocalBindUnlink=no",
            "-o", "IgnoreUnknown=NoHostAuthenticationForProxyCommand",
            "-o", "NoHostAuthenticationForProxyCommand=no",
            "-o", "NoHostAuthenticationForLocalhost=no",
            "-o", "StrictHostKeyChecking=yes",
            "-o", "UpdateHostKeys=no",
            "-o", "BatchMode=yes",
            "-o", "PasswordAuthentication=no",
            "-o", "KbdInteractiveAuthentication=no",
            "-o", "PermitLocalCommand=no",
            "-o", "ForwardAgent=no",
            "-o", "ForwardX11=no",
            "-o", "Tunnel=no",
            "-o", "ConnectTimeout=8",
            "-o", "ServerAliveInterval=5",
            "-o", "ServerAliveCountMax=2",
        ]
        if ssh_port:
            arguments.extend(["-p", str(ssh_port)])
        if identity_file:
            arguments.extend(["-i", identity_file, "-o", "IdentitiesOnly=yes"])
        if ssh_config is not None:
            arguments.extend(["-F", str(ssh_config)])
        process = subprocess.Popen(
            [*arguments, "--", host], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=ssh_log, env={**os.environ, "LC_ALL": "C"},
        )
        owned = None
        recorded = False
        try:
            deadline = time.monotonic() + 10
            while not os.path.exists(control):
                if process.poll() is not None:
                    raise ForwardError(ssh_error(ssh_log))
                if stopping(0.05):
                    return
                if time.monotonic() >= deadline:
                    raise ForwardError("ssh_unavailable")
            if stopping():
                return
            try:
                result = subprocess.run(
                    [OPENSSH, "-F", "/dev/null", "-S", control, "-O", "forward",
                     "-L", f"{path}:127.0.0.1:{port}", "--", host],
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    timeout=3, check=False,
                )
            except subprocess.TimeoutExpired:
                raise ForwardError("ssh_unavailable") from None
            if result.returncode != 0:
                raise ForwardError("socket_conflict" if os.path.lexists(path) else "ssh_unavailable")
            entry = path.lstat()
            if not stat.S_ISSOCK(entry.st_mode) or entry.st_uid != os.getuid() or entry.st_mode & 0o077:
                raise ForwardError("socket_conflict")
            owned = entry
            record_owned_forward(path, entry)
            recorded = True
            if wait_for_server(path, process, time.monotonic() + 3):
                print("ready", flush=True)
                while process.poll() is None and not stopping(0.2):
                    pass
        finally:
            stop_ssh(process)
            remove_forward(path, owned)
            if recorded:
                owner_record(path).unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--socket", required=True, type=Path)
    parser.add_argument("--host", required=True)
    parser.add_argument("--remote-port", required=True, type=int)
    parser.add_argument("--ssh-config", type=Path)
    parser.add_argument("--ssh-port", type=int)
    parser.add_argument("--identity-file")
    parser.add_argument("--verify-stopped", action="store_true")
    args = parser.parse_args()
    if (len(args.host) > 255 or not HOST.fullmatch(args.host)
            or (args.ssh_port is not None and not 1 <= args.ssh_port <= 65535)
            or (args.identity_file is not None and not Path(args.identity_file).is_absolute())
            or not 1 <= args.remote_port <= 65535):
        return 1
    os.umask(0o077)
    signal.signal(signal.SIGTERM, request_stop)
    try:
        path = forwarding_path(args.socket)
        with lock_forward(path):
            if args.verify_stopped:
                remove_stale_owned_forward(path)
            else:
                serve(args.host, args.remote_port, path, args.ssh_config, args.ssh_port, args.identity_file)
    except ForwardError as error:
        print(str(error), flush=True)
        return 1
    except OSError:
        print("transport_unavailable", flush=True)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
