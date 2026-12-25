import ast
import importlib.util
import os
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PACKAGES = {
    "teamup_core": ROOT / "client/shared/core/src/teamup_core",
    "teamup_server": ROOT / "server/src/teamup_server",
    "teamup_client": ROOT / "client/shared/src/teamup_client",
    "teamup_harnesses": ROOT / "client/shared/harnesses/teamup_harnesses",
    "teamup_mcp": ROOT / "plugin/mcp/src/teamup_mcp",
}


def test_boundary_source_io_uses_utf8():
    """Source scans and their fixtures must work even on non-UTF-8 hosts."""
    tree = ast.parse(Path(__file__).read_bytes())
    for call in ast.walk(tree):
        if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Attribute):
            continue
        if call.func.attr in {"read_text", "write_text"}:
            assert any(
                kw.arg == "encoding"
                and isinstance(kw.value, ast.Constant)
                and kw.value.value == "utf-8"
                for kw in call.keywords
            ), call.lineno


def imports(path, package_root):
    package = ".".join(
        (package_root.name, *path.parent.relative_to(package_root).parts)
    )
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"), filename=str(path))):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if node.level:
                module = importlib.util.resolve_name("." * node.level + module, package)
            if module not in PACKAGES:
                yield module
            yield from (f"{module}.{alias.name}" for alias in node.names)


def allowed_core_import(package, path, imported):
    if package == "teamup_client":
        relative = path.relative_to(PACKAGES[package])
        return "providers" not in relative.parts and imported in {
            "teamup_core.Collaboration", "teamup_core.CollaborationError",
            "teamup_core.LivenessPolicy", "teamup_core.Presence", "teamup_core.JournalError",
        }
    if package == "teamup_server" and path.parent == PACKAGES[package] and path.stem in {
        "collaboration", "liveness", "ops_metrics", "reconciliation_ledger", "presence",
    }:
        facade = f"teamup_core.{path.stem}"
        if imported == facade:
            return True
        name = imported.removeprefix(facade + ".")
        return name != imported and name.isidentifier() and not name.startswith("_")
    return False


def test_native_facade_reexports_the_shared_authority():
    from teamup_core import Collaboration, CollaborationError
    from teamup_server import collaboration as native

    assert native.Collaboration is Collaboration
    assert native.CollaborationError is CollaborationError


def test_no_fixture_passes_the_ambient_environment():
    """Every test process gets an explicit environment from tests/_env.py."""
    patterns = (
        "env=" + "os.environ",
        "**" + "os.environ",
        "dict(" + "os.environ)",
        "os.environ" + " |",
        "os.environ" + ".copy(",
    )
    offenders = []
    for path in sorted((ROOT / "tests").rglob("*.py")):
        if path == ROOT / "tests/_env.py":
            continue
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if any(pattern in line for pattern in patterns):
                offenders.append(f"{path.relative_to(ROOT)}:{number}: {line.strip()}")
    assert not offenders, "build environments with tests/_env.py:\n" + "\n".join(offenders)


def test_core_imports_require_public_host_boundaries():
    client = PACKAGES["teamup_client"]
    facade = PACKAGES["teamup_server"] / "collaboration.py"
    public = "teamup_core.Collaboration"
    assert allowed_core_import("teamup_client", client / "main.py", public)
    assert not allowed_core_import("teamup_client", client / "providers/native.py", public)
    assert not allowed_core_import("teamup_client", client / "main.py", "teamup_core._room_changes")
    assert not allowed_core_import("teamup_server", facade, "teamup_core.collaboration._SCHEMA")


def test_production_imports_follow_published_package_boundaries():
    for package, directory in PACKAGES.items():
        files = list(directory.rglob("*.py"))
        assert files, package
        for path in files:
            for imported in imports(path, directory):
                target, _, _ = imported.partition(".")
                if target in PACKAGES and target != package:
                    allowed = (
                        (target == "teamup_core" and allowed_core_import(package, path, imported))
                        or (
                            package == "teamup_mcp"
                            and (
                                imported == "teamup_client.ipc"
                                or imported.startswith("teamup_client.ipc.")
                            )
                        )
                        or (
                            package == "teamup_client"
                            and path == directory / "main.py"
                            and target == "teamup_harnesses"
                        )
                        or (
                            package == "teamup_harnesses"
                            and (
                                imported == "teamup_client.wake_driver"
                                or imported.startswith("teamup_client.wake_driver.")
                            )
                        )
                    )
                    assert allowed, (path, imported)
                if target == "sqlite3" and package == "teamup_server":
                    assert path.parent == directory / "maintenance_notices", path
                if target == "sqlite3" and package == "teamup_core":
                    assert path.stem in {"collaboration", "_room_changes", "_wal_header"}, path
                if imported == "teamup_core._room_changes" or imported.startswith(
                    "teamup_core._room_changes."
                ):
                    assert package == "teamup_core" and path.stem == "collaboration", (
                        path,
                        imported,
                    )
                if imported == "teamup_client._room_store" or imported.startswith(
                    "teamup_client._room_store."
                ):
                    assert package == "teamup_client" and path.stem in {
                        "_room_commands",
                        "_room_sync",
                        "main",
                    }, (path, imported)
                if path.stem != "main":
                    assert imported != f"{package}.main" and not imported.startswith(
                        f"{package}.main."
                    ), (path, imported)


def test_harness_package_root_import_checks_the_named_module(tmp_path, monkeypatch):
    package = tmp_path / "teamup_harnesses"
    package.mkdir()
    monkeypatch.setitem(PACKAGES, "teamup_harnesses", package)
    adapter = package / "example.py"

    adapter.write_text("from teamup_client import wake_driver as wake\n", encoding="utf-8")
    test_production_imports_follow_published_package_boundaries()

    for statement, forbidden in (
        ("from teamup_client import _bindings", "teamup_client._bindings"),
        ("from teamup_client import *", "teamup_client.*"),
        ("import teamup_client", "teamup_client"),
    ):
        adapter.write_text(statement + "\n", encoding="utf-8")
        with pytest.raises(AssertionError) as error:
            test_production_imports_follow_published_package_boundaries()
        assert repr(forbidden) in str(error.value)


def test_room_store_file_and_table_names_are_private():
    directory = PACKAGES["teamup_client"]
    owner = directory / "_room_store.py"
    private_names = (".rooms.sqlite3", "room_scopes", "room_records", "room_commands")
    for path in directory.rglob("*.py"):
        if path != owner:
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"), filename=str(path))):
                if isinstance(node, ast.Constant) and isinstance(node.value, str):
                    assert all(name not in node.value for name in private_names), (
                        path,
                        node.lineno,
                    )


def test_maintenance_notice_sidecar_is_private_to_its_owner():
    directory = PACKAGES["teamup_server"]
    owner = directory / "maintenance_notices"
    for path in directory.rglob("*.py"):
        if path.parent == owner:
            assert not any(
                imported.startswith(("teamup_server.collaboration", "teamup_server.gateway"))
                for imported in imports(path, directory)
            ), path
        else:
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"), filename=str(path))):
                if isinstance(node, ast.Constant) and isinstance(node.value, str):
                    assert ".maintenance-notices.sqlite3" not in node.value, (path, node.lineno)
            if path.stem != "main":
                assert "teamup_server.maintenance_notices.cli" not in imports(path, directory)


def test_client_binding_and_delivery_dependencies_are_acyclic():
    directory = PACKAGES["teamup_client"]
    forbidden = {
        "_bindings": {"_delivery", "_coordinator"},
        "_delivery": {"_bindings", "_coordinator"},
        "_binding_types": {"_bindings", "_delivery", "_coordinator", "_harness"},
    }
    for module, peers in forbidden.items():
        dependencies = set(imports(directory / f"{module}.py", directory))
        for peer in peers:
            assert f"teamup_client.{peer}" not in dependencies, (module, peer)
        if module == "_binding_types":
            assert "sqlite3" not in dependencies


def test_client_binding_and_queue_tables_belong_to_the_notice_store():
    directory = PACKAGES["teamup_client"]
    tables = {
        "codex_attempt_numbers", "codex_dispatch_slots", "member_canonical_scopes",
        "member_wake_permissions", "pending_member_binds", "session_member_bindings",
        "room_arrival_notices",
    }
    for path in directory.rglob("*.py"):
        if path.stem == "_notices":
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"), filename=str(path))):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                assert all(table not in node.value for table in tables), (path, node.lineno)


def test_communication_providers_are_isolated():
    directory = PACKAGES["teamup_client"]
    for path in directory.rglob("*.py"):
        relative = path.relative_to(directory)
        provider = relative.parts[0] == "providers"
        for imported in imports(path, directory):
            parts = imported.split(".")
            if relative == Path("communication.py"):
                assert parts[0] in {"collections", "contextlib", "dataclasses", "enum", "typing"}, imported
            if parts[:2] == ["teamup_client", "providers"]:
                assert relative in (Path("main.py"), Path("chat.py")) or (
                    provider and len(parts) > 2 and parts[2] == Path(relative.parts[1]).stem
                ), (relative, imported)
            elif provider and parts[0] == "teamup_client":
                allowed = {"communication", "ipc"}
                if relative == Path("providers/native.py"):
                    allowed.update({"_protocol", "_upstream"})
                assert len(parts) > 1 and parts[1] in allowed, (relative, imported)
            if provider:
                assert parts[0] not in {
                    "teamup_harnesses", "platform", "winreg", "AppKit", "win32api", "subprocess"
                }, (relative, imported)


def test_group_only_providers_never_reach_the_coordinator():
    """Only the native composition root serves Console sessions.

    `console_secure_private` is an explicit source only while the group-only
    provider path never constructs or serves a Coordinator or ConsoleReader
    (client-console.md#direct-messages-read-only).
    """
    directory = PACKAGES["teamup_client"]
    provider_side = {
        Path("communication.py"),
        # Every provider module is covered by default, including a new one.
        *(item.relative_to(directory) for item in sorted((directory / "providers").glob("*.py"))),
    }
    pure_console_helpers = {"installed_client_version"}
    constructed = set()
    for path in directory.rglob("*.py"):
        relative = path.relative_to(directory)
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"), filename=str(path))):
            if not isinstance(node, ast.Call):
                continue
            name = node.func.id if isinstance(node.func, ast.Name) else (
                node.func.attr if isinstance(node.func, ast.Attribute) else None
            )
            if name in {"Coordinator", "ConsoleReader"}:
                constructed.add((relative, name))
        if relative not in provider_side:
            continue
        for imported in imports(path, directory):
            module, _, member = imported.rpartition(".")
            assert module.rsplit(".", 1)[-1] != "_coordinator", (relative, imported)
            if module.rsplit(".", 1)[-1] == "_console_data" and member:
                assert member in pure_console_helpers, (relative, imported)
    assert constructed == {
        (Path("main.py"), "Coordinator"),
        (Path("main.py"), "ConsoleReader"),
    }, constructed


def test_inbox_workflow_does_not_decode_server_frames_or_routes():
    path = PACKAGES["teamup_client"] / "_inbox.py"
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            assert not node.value.startswith(("/inbox", "event:", "data:")), node.lineno


def test_native_liveness_preserves_named_and_wildcard_exports():
    from teamup_core import liveness
    from teamup_server import liveness as native

    assert native.__all__ == liveness.__all__
    for name in [
        *native.__all__, "CHECK_IN_RETRY_MICROS", "SCHEMA", "SWEEP_BATCH", "Connection", "Presence",
    ]:
        assert getattr(native, name) is getattr(liveness, name)


@pytest.mark.parametrize("module", ["collaboration", "ops_metrics", "reconciliation_ledger"])
def test_native_authority_facades_preserve_module_definitions(module):
    from importlib import import_module

    original = import_module(f"teamup_core.{module}")
    facade = import_module(f"teamup_server.{module}")
    source = PACKAGES["teamup_core"] / f"{module}.py"
    for node in ast.parse(source.read_text(encoding="utf-8")).body:
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            name = node.name
        elif isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name):
            name = node.targets[0].id
        elif isinstance(node, ast.TypeAlias) and isinstance(node.name, ast.Name):
            name = node.name.id
        else:
            continue
        if not name.startswith("_"):
            assert name in facade.__all__
            assert getattr(facade, name) is getattr(original, name)


SUBPROCESS_CALLS = frozenset({"Popen", "run", "call", "check_call", "check_output"})
ASYNC_SPAWNS = frozenset({"create_subprocess_exec", "create_subprocess_shell"})
OS_EXECS = frozenset({"execvpe", "execvp", "execve"})


def _spawn_name(node):
    """The spawn function a call invokes, or None when it starts no process."""
    func = node.func
    if isinstance(func, ast.Attribute):
        base = func.value.id if isinstance(func.value, ast.Name) else None
        if base == "subprocess" and func.attr in SUBPROCESS_CALLS:
            return f"subprocess.{func.attr}"
        if base == "asyncio" and func.attr in ASYNC_SPAWNS:
            return f"asyncio.{func.attr}"
        if base == "os" and func.attr in OS_EXECS:
            return f"os.{func.attr}"
        return None
    if isinstance(func, ast.Name) and (
        func.id == "StdioServerParameters" or func.id in ASYNC_SPAWNS
    ):
        return func.id
    return None


LAUNCH_TOKENS = ("teamup_client.main", "teamup-client", "teamup_mcp.main", "teamup-mcp")


def _enclosing_function(parents, node):
    while node in parents:
        node = parents[node]
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            return node
    return None


def _env_defaults_to_none(function):
    if function is None:
        return False
    args = function.args
    defaults = dict(
        zip((arg.arg for arg in args.args[len(args.args) - len(args.defaults):]), args.defaults)
    )
    defaults.update(zip((arg.arg for arg in args.kwonlyargs), args.kw_defaults))
    default = defaults.get("env")
    return isinstance(default, ast.Constant) and default.value is None


def test_client_and_mcp_spawns_pass_an_explicit_environment():
    """A Client or MCP launch passes an environment; a helper default is not None."""
    offenders = []
    for path in sorted((ROOT / "tests").rglob("*.py")):
        if path == ROOT / "tests/_env.py":
            continue
        source = path.read_text(encoding="utf-8")
        if not any(token in source for token in LAUNCH_TOKENS):
            continue
        tree = ast.parse(source)
        parents = {
            child: parent
            for parent in ast.walk(tree)
            for child in ast.iter_child_nodes(parent)
        }
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            name = _spawn_name(node)
            if name is None:
                continue
            keyword = next((kw for kw in node.keywords if kw.arg == "env"), None)
            if keyword is None and name.startswith("os.exec") and len(node.args) >= 3:
                continue
            where = f"{path.relative_to(ROOT)}:{node.lineno}"
            if keyword is None:
                offenders.append(f"{where}: {name}() without env")
            elif isinstance(keyword.value, ast.Constant) and keyword.value.value is None:
                offenders.append(f"{where}: {name}(env=None)")
            elif (
                isinstance(keyword.value, ast.Name)
                and keyword.value.id == "env"
                and _env_defaults_to_none(_enclosing_function(parents, node))
            ):
                offenders.append(f"{where}: {name}(env=env) from a helper defaulting to None")
    assert not offenders, "pass minimal_env() or an explicit environment:\n" + "\n".join(offenders)


def test_production_code_names_no_retired_chat_backend():
    """The Slack and Feishu backends live only on the archive branch (#559).

    Match plain text, so that strings such as service URLs count too.
    """
    suffixes = {".py", ".js", ".mjs", ".cjs", ".html", ".css"}
    skipped = {"node_modules", "dist", "build", "__pycache__"}
    scanned, offenders = set(), []
    for top in ("client", "server", "plugin"):
        for folder, folders, files in os.walk(ROOT / top):
            folders[:] = [name for name in folders if name not in skipped and name[0] != "."]
            for path in (Path(folder, name) for name in files):
                if path.suffix not in suffixes:
                    continue
                scanned.add(path)
                text = f"{path.relative_to(ROOT)}\n{path.read_text(encoding='utf-8')}".lower()
                if "slack" in text or "feishu" in text:
                    offenders.append(str(path.relative_to(ROOT)))
    assert ROOT / "client/shared/desktop/settings.cjs" in scanned
    assert all(set(root.rglob("*.py")) <= scanned for root in PACKAGES.values())
    assert not offenders, "names a retired chat backend:\n" + "\n".join(sorted(offenders))
