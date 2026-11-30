"""Fixed start/stop command used only by the isolated Nightly service supervisor."""

import socket
import sys

if __name__ == "__main__":
    path, action = sys.argv[1:]
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(15)
        client.connect(path)
        client.sendall(action.encode("ascii") + b"\n")
        reply = client.recv(512).decode("utf-8")
        if reply != "ok\n":
            raise SystemExit(reply or "Test service supervisor closed the connection")
