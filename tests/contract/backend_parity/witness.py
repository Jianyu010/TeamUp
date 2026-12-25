"""Release-only observations from production Python frames, including child processes.

A witness is evidence of execution, not an isolation boundary against arbitrary
test code. No production method is replaced. Only predefined labels leave the process.
"""

import inspect
import runpy
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
CLIENT = ROOT / "client/shared/src/teamup_client"
CORE = ROOT / "client/shared/core/src/teamup_core"
# Require a real execution, not a class import or a fixture with the same name.
ROUTES = {
    "core": (
        "teamup_core.collaboration",
        "Collaboration",
        CORE / "collaboration.py",
        {"enroll", "list_rooms", "join_room"},
    ),
    "coordinator": (
        "teamup_client._coordinator",
        "Coordinator",
        CLIENT / "_coordinator.py",
        {"execute"},
    ),
    "native": (
        "teamup_client._upstream",
        "Upstream",
        CLIENT / "_upstream.py",
        {"request"},
    ),
}
ERRORS = {
    "teamup_client.ipc": ("ClientError", CLIENT / "ipc.py"),
    "teamup_client.communication": ("ProviderError", CLIENT / "communication.py"),
    "teamup_core.collaboration": ("CollaborationError", CORE / "collaboration.py"),
    "teamup_client._config": ("ConfigError", CLIENT / "_config.py"),
}
# A rejection earns credit only while it leaves the frame that ran the operation.
# Each entry names the class, its source, and for each method the local variable
# that holds the operation name.
OPERATIONS = {
    "client": (
        "teamup_client._coordinator",
        "Coordinator",
        CLIENT / "_coordinator.py",
        {"execute": "method", "room_command": "method"},
    ),
    "server": (
        "teamup_core.collaboration",
        "Collaboration",
        CORE / "collaboration.py",
        {"submit_room_command": "kind"},
    ),
}
# Every rejection a negative node must observe, all of them, each as
# (code, operation, actor) or (code, operation, actor, (parameter, value)).
# The actor is "client<n>" for the n-th distinct Client installation the node
# launched, counted by its --config path so a restart keeps its number. The
# number follows the order in which the fixture starts its Clients, not the
# order of its names: `peers_for` starts alice, carol, bob. The actor is SERVER
# for a rejection leaving the Server's own command entry, which identifies no
# caller. The optional pair names one request parameter and its value, for a
# node that also makes the same call where a rejection is only incidental.
SERVER = "server"
DENIALS = {
    "identity_and_replay": {("member_identity_changed", "send_message", "client1")},
    # The publish racing the handoff may also be forbidden. Only the publish
    # after the handoff must be, so the stale leader's own request is named.
    "board_cas": {
        ("forbidden", "publish_board", "client1", ("rules", "Stale leader")),
    },
    # Only the changed-intent retry separates this node from the positive one,
    # whose join and finish race may legally end in the same join conflict.
    "task_serialization": {
        ("conflict", "create_task", "client1"),
        ("conflict", "join_task", "client3"),
    },
    "wake_and_invitations": {
        ("forbidden", "join_room", "client2"),
        ("binding_displaced", "list_rooms", "client2"),
    },
    "secure_private": {
        ("not_found", "read_dm", "client2"),
        ("not_found", "read_messages", "client2"),
        ("not_found", "read_messages", "client3"),
    },
    # Both nodes refuse the private send. Only the negative one does so while
    # the same Client finds the Server unreachable.
    "private_denied": {
        ("private_transport_unavailable", "send_dm", "client1"),
        ("unavailable", "binding_status", "client1"),
    },
    "migration": {("server_generation_changed", "create_task", SERVER)},
    "crash_recovery": {("command_outcome_unknown", "create_task", "client1")},
}
LAUNCHES = {
    "teamup_client.main",
    "teamup_server.main",
}


def _real_instance(value, module, name, path):
    loaded = sys.modules.get(module)
    return (
        loaded is not None
        and type(value) is getattr(loaded, name, None)
        and type(value).__module__ == module
        and Path(inspect.getfile(type(value))).resolve() == path
    )


def _label(denial):
    # Name the bound parameter, never its value.
    return "@".join((*denial[:3], *(part[0] for part in denial[3:])))


@contextmanager
def _trace(folder, actor=None):
    seen = set()

    def mark(label):
        if label not in seen:
            (folder / label).touch()
            seen.add(label)

    def start(code, offset):
        if code.co_name not in methods:
            return sys.monitoring.DISABLE
        for label, (module, name, path, names) in ROUTES.items():
            if (
                label in seen
                or code.co_name not in names
                or Path(code.co_filename).resolve() != path
            ):
                continue
            receiver = sys._getframe(1).f_locals.get("self")
            if (
                _real_instance(receiver, module, name, path)
                and getattr(getattr(type(receiver), code.co_name), "__code__", None)
                is code
            ):
                mark(label)

    def unwound(code, offset, exc):
        if code.co_name not in operations:
            return
        spec = ERRORS.get(type(exc).__module__)
        if not spec or not _real_instance(exc, type(exc).__module__, *spec):
            return
        frame = sys._getframe(1)
        receiver = frame.f_locals.get("self")
        for origin, (module, name, path, names) in OPERATIONS.items():
            if (
                code.co_name in names
                and Path(code.co_filename).resolve() == path
                and _real_instance(receiver, module, name, path)
                and getattr(getattr(type(receiver), code.co_name), "__code__", None)
                is code
            ):
                found = (
                    getattr(exc, "code", None),
                    frame.f_locals.get(names[code.co_name]),
                    actor,
                )
                # The Server entry counts only inside a Server process.
                if (actor == SERVER) != (origin == "server"):
                    continue
                params = frame.f_locals.get("params")
                # Only predefined labels leave the process.
                for denial in denials:
                    if denial[:3] == found and all(
                        isinstance(params, dict) and params.get(key) == value
                        for key, value in denial[3:]
                    ):
                        mark(_label(denial))

    methods = set().union(*(route[3] for route in ROUTES.values()))
    operations = set().union(*(spec[3] for spec in OPERATIONS.values()))
    denials = set().union(*DENIALS.values())
    monitor = sys.monitoring
    slot = next(i for i in (3, 4, 2, 1, 0, 5) if monitor.get_tool(i) is None)
    monitor.use_tool_id(slot, "teamup-release")
    callbacks = {
        monitor.events.PY_START: start,
        monitor.events.PY_UNWIND: unwound,
    }
    try:
        for event, callback in callbacks.items():
            monitor.register_callback(slot, event, callback)
        monitor.set_events(slot, sum(callbacks))
        yield
    finally:
        monitor.set_events(slot, 0)
        for event in callbacks:
            monitor.register_callback(slot, event, None)
        monitor.free_tool_id(slot)


def _launch():
    folder, actor, module = sys.argv[1:4]
    del sys.argv[1:4]
    with _trace(Path(folder), actor):
        runpy.run_module(module, run_name="__main__", alter_sys=True)


@contextmanager
def observe(provider, case, function):
    with TemporaryDirectory() as directory:
        folder = Path(directory)
        original = subprocess.Popen.__init__
        clients = []

        def capture(self, args, *rest, **kw):
            if (
                isinstance(args, (list, tuple))
                and len(args) >= 3
                and args[1] == "-m"
                and args[2] in LAUNCHES
            ):
                bootstrap = f"import sys;sys.path.insert(0,{str(ROOT)!r});from tests.contract.backend_parity.witness import _launch;_launch()"
                actor = SERVER
                if args[2] == "teamup_client.main":
                    options = [str(arg) for arg in args[3:]]
                    # A launch that names no installation acts for none.
                    actor = "client0"
                    for at, option in enumerate(options):
                        if option == "--config":
                            named = options[at + 1 : at + 2]
                        elif option.startswith("--config="):
                            named = [option.partition("=")[2]]
                        else:
                            continue
                        if named and named[0]:
                            if named[0] not in clients:
                                clients.append(named[0])
                            actor = f"client{clients.index(named[0]) + 1}"
                        break
                args = [args[0], "-c", bootstrap, directory, actor, *args[2:]]
            original(self, args, *rest, **kw)

        with patch.object(subprocess.Popen, "__init__", capture), _trace(folder):
            yield
        _validate(provider, case, function, {p.name for p in folder.iterdir()})


def _validate(provider, case, function, labels):
    missing = {"core", "coordinator", provider} - labels
    if missing:
        raise AssertionError(
            f"Missing production execution {missing}, observed {labels}"
        )
    if function == "test_negative":
        absent = {_label(denial) for denial in DENIALS[case]} - labels
        if absent:
            raise AssertionError(
                f"No production rejection {sorted(absent)} for {case}, observed {labels}"
            )
