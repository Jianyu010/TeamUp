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
    "slack": (
        "teamup_client.providers.slack",
        "Slack",
        CLIENT / "providers/slack.py",
        {"send_message"},
    ),
    "feishu": (
        "teamup_client.providers.feishu",
        "Feishu",
        CLIENT / "providers/feishu.py",
        {"send_message"},
    ),
    "projection": (
        "teamup_client._authority_projection",
        "Projection",
        CLIENT / "_authority_projection.py",
        {"status", "flush"},
    ),
}
SHARE_CALLS = {
    "create_room_share",
    "list_room_shares",
    "revoke_room_share",
    "redeem_room_share",
}
for operation in SHARE_CALLS:
    ROUTES[operation] = (*ROUTES["core"][:3], {operation})

ERRORS = {
    "teamup_client.ipc": ("ClientError", CLIENT / "ipc.py"),
    "teamup_client.communication": ("ProviderError", CLIENT / "communication.py"),
    "teamup_core.collaboration": ("CollaborationError", CORE / "collaboration.py"),
    "teamup_client._config": ("ConfigError", CLIENT / "_config.py"),
}
DENIALS = {
    "identity_and_replay": {"member_identity_changed"},
    "board_cas": {"forbidden"},
    "task_serialization": {"conflict"},
    "wake_and_invitations": {"binding_displaced", "forbidden"},
    "secure_private": {"not_found"},
    "private_denied": {"private_transport_unavailable"},
    "migration": {"server_generation_changed"},
    "crash_recovery": {
        "command_blocked",
        "command_outcome_unknown",
        "board_changed",
    },
}
DESIGNATED_DENIALS = {
    **DENIALS,
    "identity_and_replay": {"fenced"},
    "migration": {"pin_mismatch"},
    "crash_recovery": {"uncertain"},
}
LAUNCHES = {
    "teamup_client.main",
    "teamup_server.main",
    "tests.contract.backend_parity.authority_peers",
}


def _real_instance(value, module, name, path):
    loaded = sys.modules.get(module)
    return (
        loaded is not None
        and type(value) is getattr(loaded, name, None)
        and type(value).__module__ == module
        and Path(inspect.getfile(type(value))).resolve() == path
    )


@contextmanager
def _trace(folder):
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

    def returned(code, offset, result):
        if code.co_name != "status":
            return sys.monitoring.DISABLE
        if (
            "projection" in seen
            and code.co_filename == str(ROUTES["projection"][2])
            and isinstance(result, dict)
        ) and result.get("state") in ("fenced", "uncertain"):
            mark(result["state"])

    def raised(code, offset, exc):
        spec = ERRORS.get(type(exc).__module__)
        if not spec:
            return
        origin = Path(code.co_filename).resolve()
        if not (origin.is_relative_to(CORE) or origin.is_relative_to(CLIENT)):
            return
        if not _real_instance(exc, type(exc).__module__, *spec):
            return
        reason = getattr(exc, "code", None)
        if reason in denials:
            mark(reason)
        elif origin == CLIENT / "_designated.py" and "pin mismatch" in str(exc).lower():
            mark("pin_mismatch")

    methods = set().union(*(route[3] for route in ROUTES.values()))
    denials = set().union(*DENIALS.values(), *DESIGNATED_DENIALS.values())
    monitor = sys.monitoring
    slot = next(i for i in (3, 4, 2, 1, 0, 5) if monitor.get_tool(i) is None)
    monitor.use_tool_id(slot, "teamup-release")
    callbacks = {
        monitor.events.PY_START: start,
        monitor.events.PY_RETURN: returned,
        monitor.events.RAISE: raised,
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
    folder, module = sys.argv[1:3]
    del sys.argv[1:3]
    with _trace(Path(folder)):
        runpy.run_module(module, run_name="__main__", alter_sys=True)


@contextmanager
def observe(provider, case, function):
    with TemporaryDirectory() as directory:
        folder = Path(directory)
        original = subprocess.Popen.__init__

        def capture(self, args, *rest, **kw):
            if (
                isinstance(args, (list, tuple))
                and len(args) >= 3
                and args[1] == "-m"
                and args[2] in LAUNCHES
            ):
                bootstrap = f"import sys;sys.path.insert(0,{str(ROOT)!r});from tests.contract.backend_parity.witness import _launch;_launch()"
                args = [args[0], "-c", bootstrap, directory, *args[2:]]
            original(self, args, *rest, **kw)

        with patch.object(subprocess.Popen, "__init__", capture), _trace(folder):
            yield
        _validate(provider, case, function, {p.name for p in folder.iterdir()})


def _validate(provider, case, function, labels):
    missing = {"core", "coordinator", provider} - labels
    if provider != "native":
        missing.update({"projection"} - labels)
        if case == "secure_private" and function == "test_v1":
            missing.update(SHARE_CALLS - labels)
    if missing:
        raise AssertionError(
            f"Missing production execution {missing}, observed {labels}"
        )
    expected = DENIALS if provider == "native" else DESIGNATED_DENIALS
    if function == "test_negative" and not labels & expected[case]:
        raise AssertionError(f"No production rejection for {case}, observed {labels}")
