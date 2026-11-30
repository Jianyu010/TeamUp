import socket
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="Unix socket forwarding")
PROVIDER = Path(__file__).resolve().parents[4] / "client/macos/desktop/connection/ssh.py"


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
                input="", capture_output=True, text=True, timeout=5, check=False,
            )
            assert attempt.stdout == "socket_conflict\n"
            assert path.stat().st_ino == identity
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:
                peer.connect(str(path))
