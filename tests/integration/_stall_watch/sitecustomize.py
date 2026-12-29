"""Test-only: arm a stack dump for a Client that misses its readiness window.

Loaded by the child through PYTHONPATH only when test_loop.process starts
teamup_client.main on Windows. It keeps the ``-m`` launch shape (the release
witness patches those launches), arms a repeating stack dump for the startup
window, and stops it as soon as the Client's IPC endpoint accepts connections.

The dump is the shared one of ``tests/_stacks.py``: a daemon thread that writes
``sys._current_frames()`` while it holds the GIL. ``faulthandler.dump_traceback_later``
read running threads' frames without the GIL, which could hang the timer thread for ever
or crash a Client that was slow but busy (#902). It cannot show a thread that blocks in C
while that thread holds the GIL.

The endpoint file is stat-stamped first: on a restart it is the previous
Client's endpoint, and opening it while unchanged can block the restarting
Client's own unlink of that file.
"""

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
# Keep watching for readiness well past the dump interval so a late answer stops the
# repeating dump; the watcher, and the dump with it, ends at this cap regardless.
READY_POLL_CAP_SECONDS = 300.0
DUMP_LABEL = "stall-watch: the Client's startup"


def _stacks():
    """The shared helper, by path: only this folder is on the child's PYTHONPATH."""
    path = os.path.join(
        os.path.dirname(os.path.abspath(__file__)), os.pardir, os.pardir, "_stacks.py"
    )
    spec = importlib.util.spec_from_file_location("teamup_test_stacks", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def say(text):
    """One dump, written whole: ``log_stacks`` calls this on its own thread."""
    sys.stderr.write(f"{text}\n")
    sys.stderr.flush()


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


def wait_until_ready(endpoint, seconds, initial):
    """Return once the endpoint accepts a connection, or when the cap is reached."""
    deadline = time.monotonic() + max(seconds, READY_POLL_CAP_SECONDS)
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
        return


def dump_until_ready(endpoint, seconds):
    """Every thread's stacks, every ``seconds`` seconds, until the endpoint answers.

    It also ends at the cap of ``READY_POLL_CAP_SECONDS``, which is when the readiness
    watch gives up: an endpoint that never answers is not watched for ever.

    The endpoint's stamp is taken before the helper is loaded, so that an endpoint
    replaced while this thread starts is still seen as a replacement.
    """
    initial = endpoint_stamp(endpoint)
    with _stacks().log_stacks(DUMP_LABEL, seconds, say):
        wait_until_ready(endpoint, seconds, initial)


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
    threading.Thread(
        target=dump_until_ready, args=(endpoint, seconds),
        name="teamup-test-client-stall-watch", daemon=True,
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
