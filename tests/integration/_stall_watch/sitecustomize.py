"""Test-only: arm a stack dump for a Client that misses its readiness window.

Loaded by the child through PYTHONPATH only when test_loop.process starts
teamup_client.main on Windows. It keeps the ``-m`` launch shape (the release
witness patches those launches), arms faulthandler for the startup window,
and cancels the timer as soon as the Client's IPC endpoint accepts connections.

The endpoint file is stat-stamped first: on a restart it is the previous
Client's endpoint, and opening it while unchanged can block the restarting
Client's own unlink of that file.
"""

import faulthandler
import importlib.util
import json
import os
import socket
import sys
import threading
import time

FLAG = "TEAMUP_TEST_CLIENT_STALL_DUMP"
SECONDS_ENV = "TEAMUP_TEST_CLIENT_STALL_SECONDS"
DEFAULT_SECONDS = 12.0
# Keep watching for readiness well past the dump interval so a late cancel
# stops the repeating dump; the watcher exits at this cap regardless.
READY_POLL_CAP_SECONDS = 300.0


def config_argument(argv):
    if "serve" not in argv or "--config" not in argv:
        return None
    index = argv.index("--config")
    if index + 1 >= len(argv):
        return None
    return argv[index + 1]


def endpoint_stamp(path):
    try:
        info = os.stat(path)
    except OSError:
        return None
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)


def cancel_when_ready(endpoint, seconds):
    deadline = time.monotonic() + max(seconds, READY_POLL_CAP_SECONDS)
    initial = endpoint_stamp(endpoint)
    while time.monotonic() < deadline:
        if endpoint_stamp(endpoint) == initial:
            time.sleep(0.05)
            continue
        try:
            with open(endpoint, encoding="utf-8") as source:
                port = json.load(source)["port"]
            with socket.create_connection(("127.0.0.1", port), timeout=0.1):
                pass
        except (OSError, ValueError, KeyError, TypeError):
            time.sleep(0.05)
            continue
        faulthandler.cancel_dump_traceback_later()
        return


def watch(argv):
    if os.environ.get(FLAG) != "1":
        return
    config = config_argument(argv)
    if config is None:
        return
    try:
        with open(config, encoding="utf-8") as source:
            endpoint = json.load(source)["socket_path"]
    except (OSError, ValueError, KeyError, TypeError):
        return
    seconds = float(os.environ.get(SECONDS_ENV, DEFAULT_SECONDS))
    print(f"stall-watch armed: {seconds}s", file=sys.stderr, flush=True)
    faulthandler.dump_traceback_later(seconds, exit=False, repeat=True)
    threading.Thread(
        target=cancel_when_ready, args=(endpoint, seconds), daemon=True
    ).start()


def watch_on_demand():
    """Load the Server's watcher too: only one ``sitecustomize`` is imported."""
    if not os.environ.get("TEAMUP_TEST_SERVER_STALL_TRIGGER"):
        return
    path = os.path.join(
        os.path.dirname(os.path.abspath(__file__)),
        os.pardir, os.pardir, "server", "_stall_watch", "sitecustomize.py",
    )
    spec = importlib.util.spec_from_file_location("on_demand_stall_watch", path)
    spec.loader.exec_module(importlib.util.module_from_spec(spec))


watch(sys.argv)
watch_on_demand()
