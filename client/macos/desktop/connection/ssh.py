"""Lease a dedicated OpenSSH forward until the Client closes the input pipe."""

import argparse
import http.client
import os
import re
import select
import signal
import socket
import stat
import subprocess
import sys
import time
from contextlib import suppress
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile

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
    if os.path.lexists(path):
        raise ForwardError("socket_conflict")
    return directory / path.name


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
            if (found.st_dev, found.st_ino) == (owned.st_dev, owned.st_ino):
                path.unlink()


def wait_for_server(path, process, deadline):
    while not stopping():
        if process.poll() is not None:
            raise ForwardError("ssh_unavailable")
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
                probe.settimeout(0.6)
                probe.connect(str(path))
                probe.sendall(
                    b"GET /v1/version HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n"
                )
                response = http.client.HTTPResponse(probe)
                try:
                    response.begin()
                    if response.status in {200, 404}:
                        return True
                finally:
                    response.close()
        except (OSError, http.client.HTTPException):
            pass
        if time.monotonic() >= deadline:
            raise ForwardError("server_unavailable")
        if stopping(0.2):
            break
    return False


def serve(host, port, path, ssh_config):
    path = forwarding_path(path)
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
        if ssh_config is not None:
            arguments.extend(["-F", str(ssh_config)])
        process = subprocess.Popen(
            [*arguments, "--", host], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=ssh_log, env={**os.environ, "LC_ALL": "C"},
        )
        owned = None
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
            if wait_for_server(path, process, time.monotonic() + 3):
                print("ready", flush=True)
                while process.poll() is None and not stopping(0.2):
                    pass
        finally:
            stop_ssh(process)
            remove_forward(path, owned)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--socket", required=True, type=Path)
    parser.add_argument("--host", required=True)
    parser.add_argument("--remote-port", required=True, type=int)
    parser.add_argument("--ssh-config", type=Path)
    args = parser.parse_args()
    if (len(args.host) > 255 or not HOST.fullmatch(args.host)
            or not 1 <= args.remote_port <= 65535):
        return 1
    os.umask(0o077)
    signal.signal(signal.SIGTERM, request_stop)
    try:
        serve(args.host, args.remote_port, args.socket, args.ssh_config)
    except ForwardError as error:
        print(str(error), flush=True)
        return 1
    except OSError:
        print("transport_unavailable", flush=True)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
