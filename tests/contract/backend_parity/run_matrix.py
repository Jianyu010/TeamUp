"""Standalone completeness gate for backend contract evidence."""

import argparse
import ast
from itertools import product
from pathlib import Path

import pytest

PROVIDERS = ("native", "slack", "feishu")
TRANSPORT_V1 = (
    "send",
    "expired",
    "throttle_retry",
    "lost_ack",
    "addressed",
    "arrival_spoof",
    "private_denial",
)
# Reviewer decision (issue #398): the v1 transport set stays byte-identical and
# the fault cases join it as v2, verified by this same gate. There is no
# separate fault gate. The new names are appended here and collected by
# test_faults.py, so a v1 name still has exactly one passing source.
TRANSPORT_V2 = TRANSPORT_V1 + (
    "disconnect",
    "duplicate_history",
    "dropped_ack",
    "restart_retry",
    "revoked",
    "private_send_no_leak",
    "concurrent_read",
    "continuation_loop",
    "duplicate_ref_first_wins",
)
# The ordering and replay cases of the history checkpoint contract (issue #415,
# task #30). They are collected by test_ordering.py and by the preserved strict
# regression test_reordered_history.py, which joins the gate with this fix.
#
# The ordering evidence exists for the external adapters only: this contract adds
# no native ordering evidence kind, so the native variant stays with the native
# owners (#417). Issue #459 adds three Native supporting cells for Native event-ID
# monotonicity and drain coverage, `order none`, over existing case names; they
# support the `n/a by declaration` verdict and make no ordering parity claim.
# The cases that need declared evidence run on Slack alone, because Feishu
# declares `order none` and the late-row, head-regression and window rules do not
# apply to it. The one case that needs the Feishu adapter's own page size runs
# on Feishu alone.
#
# `early_end_without_head` is the D1(a) case of issue #439, promoted from the
# adapter suite into the provider-independent set: it needs no declared evidence
# and no provider-specific page shape, so the gate collects it for every
# provider this module has an ordering boundary for. Its native cell is not
# collected: native ordering coverage is limited to the three supporting cells
# of issue #459, because the ordering module has no native ordering evidence
# kind.
ORDERING_PROVIDERS = ("slack", "feishu")
ORDERING_NATIVE = ("late_row", "duplicate_reference", "reordered_history")
ORDERING_SLACK_ONLY = (
    "history_gap_behind_boundary",
    "head_regression",
    "slack_ts_last_digit",
    "tie_tiebreak",
    "window_edge",
    "slack_inclusive_boundary",
)
ORDERING_FEISHU_ONLY = ("head_on_second_page",)
ORDERING_V1 = (
    "late_row",
    "history_gap_behind_boundary",
    "head_regression",
    "burst_finds_head",
    "missing_timestamp",
    "slack_ts_last_digit",
    "tie_tiebreak",
    "duplicate_reference",
    "edited_row",
    "window_edge",
    "rebaseline",
    "rebaseline_skip",
    "refusal_restart",
    "concurrent_read_retry",
    "slack_inclusive_boundary",
    "head_on_second_page",
    "reordered_history",
    "early_end_without_head",
)
RELEASE_V1 = (
    "identity_and_replay",
    "board_cas",
    "task_serialization",
    "wake_and_invitations",
    "secure_private",
    "private_denied",
    "migration",
    "crash_recovery",
)


HERE = Path(__file__).resolve().parent
PHASES = ("setup", "call", "teardown")


def source(case):
    if case in TRANSPORT_V1:
        return HERE / "test_transport.py"
    if case in TRANSPORT_V2:
        return HERE / "test_faults.py"
    if case in ORDERING_V1:
        # The preserved strict regression owns its own module.
        if case == "reordered_history":
            return HERE / "test_reordered_history.py"
        return HERE / "test_ordering.py"
    if case in RELEASE_V1:
        return HERE / f"test_release_{case}.py"
    raise ValueError(case)


def required_nodes(case):
    return ("test_v1", "test_negative") if case in RELEASE_V1 else ("test_v1",)


# Test infrastructure outside this folder also participates in the audit.
WINPROC_MODULE = "tests.integration._windows_server"
WINPROC_IMPORTS = {"ctypes", "ctypes.wintypes"}
HARNESS_MODULES = (
    "tests._source",
    "tests._env",
    "tests.integration.test_loop",
    "tests.integration.test_wake",
    "tests.scenarios._stack",
    "tests.scenarios._room_sync",
    "tests.scenarios._scenario_browser",
    "scripts.ops.snapshot_sqlite",
)
LOCAL_HELPERS = {
    "._native_peers",
    ".authority_peers",
    ".private_release_helpers",
    ".replay_release_helpers",
    ".run_matrix",
}
ALLOWED_IMPORTS = {
    "argparse",
    "asyncio",
    "contextlib",
    "dataclasses",
    "datetime",
    "hashlib",
    "http.server",
    "json",
    "math",
    "os",
    "pathlib",
    "pty",
    "re",
    "secrets",
    "select",
    "shutil",
    "socket",
    "socketserver",
    "sqlite3",
    "ssl",
    "stat",
    "subprocess",
    "sys",
    "tempfile",
    "threading",
    "time",
    "types",
    "urllib.parse",
    "uuid",
    "httpx",
    "mcp",
    "mcp.client.stdio",
    "playwright",
    "pytest",
    "uvicorn",
    "teamup_core",
    "teamup_client._designated",
    "teamup_client._external",
    "teamup_client.communication",
    "teamup_client.ipc",
    "teamup_client.main",
    "teamup_client.providers.feishu",
    "teamup_client.providers.slack",
    "teamup_harnesses",
    "teamup_harnesses.antigravity",
    "teamup_harnesses.codex",
    "teamup_harnesses.dsh",
    "teamup_harnesses.kimi",
    "teamup_harnesses.zcode",
    "teamup_server.collaboration",
    "teamup_server.main",
    *HARNESS_MODULES,
    *LOCAL_HELPERS,
}


# Audit the Windows helper without granting global permission to import it.
HARNESS_MODULES += (WINPROC_MODULE,)


# Only the standalone runtime tracer controls child process launch.
TRACE_IMPORTS = {
    "inspect",
    "runpy",
    "sys.monitoring",
    "unittest.mock",
    ".witness",
    "tests.contract.backend_parity.witness",
}

# Only the cross-process sequence lock of authority_peers.py takes these.
LOCK_IMPORTS = {"fcntl", "msvcrt"}


def prohibited_imports(code, *, integration=False, tracer=False, scoped=()):
    """Require reviewed modules, independent of symbol spelling or aliases."""
    for node in ast.walk(ast.parse(code)):
        if isinstance(node, ast.Import):
            imports = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            module = "." * node.level + (node.module or "")
            imports = [module] if node.module else [module + a.name for a in node.names]
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "__import__"
        ):
            yield "__import__"
            continue
        else:
            continue
        for path in imports:
            if integration and path in {"test_loop", "test_wake"}:
                continue
            if tracer and path in TRACE_IMPORTS:
                continue
            if path not in ALLOWED_IMPORTS and path not in scoped:
                yield path


def empty_nodes(code):
    """Twins must drive distinct scenarios, ignoring comments and docstrings."""
    seen = set()
    for node in ast.parse(code).body:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if node.name not in {"test_v1", "test_negative"}:
            continue
        calls = [
            ast.dump(part)
            for statement in node.body
            for part in ast.walk(statement)
            if isinstance(part, ast.Call)
            and not (
                isinstance(part.func, ast.Name)
                and part.func.id
                in {"print", "repr", "str", "bool", "len", "test_v1", "test_negative"}
            )
        ]
        signature = tuple(calls)
        if not signature or signature in seen:
            yield node.name
        seen.add(signature)


def audit_sources():
    root = HERE.parents[2]
    excluded = {
        HERE / name
        for name in (
            "test_gate.py",
            "test_transport.py",
            "test_faults.py",
            "run_matrix.py",
        )
    }
    paths = set(HERE.rglob("*.py")) - excluded
    helpers = {
        root.joinpath(*name.split(".")).with_suffix(".py") for name in HARNESS_MODULES
    }
    problems = set()
    for path in paths | helpers:
        code = path.read_text(encoding="utf-8")
        for name in empty_nodes(code):
            problems.add(f"{path.name} placeholder or copied twin {name}")
        integration = path in helpers and path.parent.name == "integration"
        tracer = path in {HERE / "witness.py", HERE / "test_witness.py"}
        scoped = ()
        if path == HERE / "authority_peers.py":
            scoped = LOCK_IMPORTS
        elif path == HERE / "test_public_writes.py":
            # Drive the real IPC room implementation, retaining every other audit.
            scoped = ("teamup_client._room_backend",)
        elif path == root / "tests/integration/_windows_server.py":
            scoped = WINPROC_IMPORTS
        elif path == root / "tests/integration/test_loop.py":
            scoped = (WINPROC_MODULE,)
        elif path in {
            root / "scripts/ops/snapshot_sqlite.py",
            root / "scripts/ops/restore_backup.py",
        }:
            # The Windows-only branch shares the Server's published private-path
            # contract; POSIX standalone installs never import it (#492).
            scoped = ("teamup_server.private_paths",)
        for forbidden in prohibited_imports(
            code, integration=integration, tracer=tracer, scoped=scoped
        ):
            problems.add(f"{path.name} unapproved import {forbidden}")
    return problems


class Evidence:
    def __init__(self):
        self.nodes = {}
        self.phases = {}
        self.invalid = set()
        self.witnessed = set()

    def pytest_deselected(self, items):
        self.invalid.update(item.nodeid for item in items)

    def pytest_collection_finish(self, session):
        for item in session.items:
            if item.get_closest_marker("xfail") is not None:
                self.invalid.add(item.nodeid)
            function = getattr(item, "originalname", None)
            if function not in ("test_v1", "test_negative"):
                continue
            params = getattr(getattr(item, "callspec", None), "params", {})
            provider = params.get("provider")
            case = params.get("case", params.get("scenario"))
            if (
                provider not in PROVIDERS
                or case not in TRANSPORT_V2 + ORDERING_V1 + RELEASE_V1
            ):
                self.invalid.add(item.nodeid)
                continue
            name = f"{function}[{provider}-{case}]"
            cell = (provider, case, function)
            module = source(case)
            parameter = "scenario" if case in TRANSPORT_V1 else "case"
            if (
                function not in required_nodes(case)
                or item.obj.__name__ != function
                or params.get(parameter) != case
                or item.nodeid.split("::")[1:] != [name]
                or item.path.resolve() != module
                or Path(item.obj.__code__.co_filename).resolve() != module
                or cell in self.phases
            ):
                self.invalid.add(item.nodeid)
                continue
            self.nodes[item.nodeid] = cell
            self.phases[cell] = []

    @pytest.hookimpl(wrapper=True)
    def pytest_runtest_call(self, item):
        cell = self.nodes.get(item.nodeid)
        if cell is None or cell[1] not in RELEASE_V1:
            return (yield)
        from tests.contract.backend_parity.witness import observe

        with observe(*cell):
            result = yield
        self.witnessed.add(cell)
        return result

    def pytest_runtest_logreport(self, report):
        if not report.passed or hasattr(report, "wasxfail"):
            self.invalid.add(report.nodeid)
            return
        if cell := self.nodes.get(report.nodeid):
            self.phases[cell].append(report.when)

    def gaps(self, cases, providers=PROVIDERS):
        return {
            f"{provider}/{case}"
            for provider, case in product(providers, cases)
            if any(
                tuple(self.phases.get((provider, case, function), ())) != PHASES
                or (
                    case in RELEASE_V1
                    and (provider, case, function) not in self.witnessed
                )
                for function in required_nodes(case)
            )
        }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--release", action="store_true")
    options = parser.parse_args()
    if not __debug__:
        parser.error(
            "Backend gates require Python assertions. Remove -O or PYTHONOPTIMIZE."
        )
    evidence = Evidence()
    files = [source(case) for case in TRANSPORT_V2]
    # The ordering gate: the new ordering cases and the preserved strict
    # regression that joins the gate with this fix.
    files.extend(source(case) for case in ORDERING_V1)
    if options.release:
        evidence.invalid.update(audit_sources())
        files.extend(source(case) for case in RELEASE_V1 if source(case).is_file())
    result = pytest.main(
        ["-q", *map(str, dict.fromkeys(files))],
        plugins=[evidence],
    )
    missing = evidence.gaps(TRANSPORT_V2)
    ordering = (
        evidence.gaps(
            tuple(
                case
                for case in ORDERING_V1
                if case not in ORDERING_SLACK_ONLY + ORDERING_FEISHU_ONLY
            ),
            ORDERING_PROVIDERS,
        )
        | evidence.gaps(ORDERING_SLACK_ONLY, ("slack",))
        | evidence.gaps(ORDERING_FEISHU_ONLY, ("feishu",))
        | evidence.gaps(ORDERING_NATIVE, ("native",))
    )
    pending = evidence.gaps(RELEASE_V1)
    if missing:
        print("Missing transport evidence:", sorted(missing))
    if ordering:
        print("Missing ordering evidence:", sorted(ordering))
    if evidence.invalid:
        print("Invalid evidence:", sorted(evidence.invalid))
    if pending and options.release:
        print("Unverified collaboration capabilities:", sorted(pending))
    if not options.release:
        print("Transport only. Run with --release to assess collaboration parity.")
    return int(
        bool(
            result
            or missing
            or ordering
            or evidence.invalid
            or (options.release and pending)
        )
    )


if __name__ == "__main__":
    raise SystemExit(main())
