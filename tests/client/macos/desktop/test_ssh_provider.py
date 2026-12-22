import json
import socket
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from tests._env import PROCESS_START_TIMEOUT

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="Unix socket forwarding")
PROVIDER = Path(__file__).resolve().parents[4] / "client/shared/desktop/ssh.py"


def test_provider_refuses_existing_forward_without_disturbing_its_listener():
    with TemporaryDirectory(prefix="tu-ssh-test-", dir="/tmp") as temporary:
        path = Path(temporary) / "external.sock"
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as external:
            external.bind(str(path))
            path.chmod(0o600)
            external.listen()
            identity = path.stat().st_ino
            attempt = subprocess.run(
                [sys.executable, "-I", str(PROVIDER), "--socket", str(path),
                 "--host", "example.invalid", "--remote-port", "8765"],
                input="", capture_output=True, text=True, timeout=PROCESS_START_TIMEOUT, check=False,
            )
            assert attempt.stdout == "socket_conflict\n"
            assert path.stat().st_ino == identity
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:
                peer.connect(str(path))


def test_provider_reaps_a_recorded_socket_after_its_listener_stops():
    # Match metadata normally written by the provider after it creates a socket.
    with TemporaryDirectory(prefix="tu-ssh-test-", dir="/tmp") as temporary:
        path = Path(temporary) / "previous.sock"
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(str(path))
            path.chmod(0o600)
            listener.listen()
            entry = path.stat()
            record = path.with_name(path.name + ".owner")
            record.write_text(json.dumps([entry.st_dev, entry.st_ino, entry.st_ctime_ns]))
            record.chmod(0o600)
            argv = [sys.executable, "-I", str(PROVIDER), "--verify-stopped", "--socket", str(path),
                    "--host", "example.invalid", "--remote-port", "8765"]
            live = subprocess.run(argv, capture_output=True, text=True, timeout=PROCESS_START_TIMEOUT, check=False)
            assert live.stdout == "socket_conflict\n"
            assert path.is_socket()
        stopped = subprocess.run(argv, capture_output=True, text=True, timeout=PROCESS_START_TIMEOUT, check=False)
        assert stopped.returncode == 0, stopped.stdout
        assert not path.exists()
        assert not record.exists()
