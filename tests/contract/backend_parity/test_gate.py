import sys
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from .run_matrix import (
    PHASES,
    PROVIDERS,
    RELEASE_V1,
    TRANSPORT_V2,
    Evidence,
    audit_sources,
    empty_nodes,
    prohibited_imports,
    required_nodes,
    source,
)


def test_release_import_boundaries():
    assert not audit_sources()


@pytest.mark.parametrize(
    "module",
    [
        "teamup_client._authority_projection",
        "teamup_client._designated",
        "teamup_client._external",
        "teamup_client._fold_writes",
        "teamup_client._room_backend",
        "teamup_client.providers.feishu",
        "teamup_client.providers.slack",
    ],
)
def test_external_backends_stay_out_of_every_module(tmp_path, monkeypatch, module):
    from . import run_matrix

    here = tmp_path / "tests" / "contract" / "backend_parity"
    (here / "sub").mkdir(parents=True)
    monkeypatch.setattr(run_matrix, "HERE", here)
    monkeypatch.setattr(run_matrix, "HARNESS_MODULES", ())
    for path in (here / "test_public_sequence.py", here / "sub" / "other.py"):
        path.write_text(f"import {module}", encoding="utf-8")
        assert audit_sources() == {f"{path.name} unapproved import {module}"}
        path.write_text("", encoding="utf-8")


@pytest.mark.parametrize(
    "bad",
    [
        "from fake_core import Collaboration",
        "from . import mock_native as native",
        "from unittest.mock import AsyncMock as Writer",
        "import helpers.native_double",
        "from .test_faults import NativeWire",
        "from tests.fixtures import FakeAuthority",
        "from teamup_server.private_paths import require_private",
    ],
)
def test_rejects_imported_standins(bad):
    assert list(prohibited_imports(bad))
    assert not list(prohibited_imports("from httpx import MockTransport"))


def test_reject_placeholder_with_parameter_decorators():
    code = (
        "@pytest.mark.parametrize('provider', ['native'])\ndef test_v1(provider): pass"
    )
    assert list(empty_nodes(code)) == ["test_v1"]
    assert not list(empty_nodes(code.replace("pass", "run_case(provider)")))


def test_evidence_map_covers_the_frozen_release_matrix():
    assert PROVIDERS == ("native",)
    assert len(set(TRANSPORT_V2)) == 16
    assert len(set(RELEASE_V1)) == 8
    assert not set(TRANSPORT_V2).intersection(RELEASE_V1)
    root = source("send").parents[3]
    table = (root / "docs/architecture/parity-evidence.md").read_text(encoding="utf-8")
    for provider in PROVIDERS:
        for case in RELEASE_V1:
            for name in ("test_v1", "test_negative"):
                expected = f"test_release_{case}.py::{name}[{provider}-{case}]"
                assert table.count(expected) == 1


def item_for(provider, case, name):
    file = source(case)
    return SimpleNamespace(
        originalname=name,
        path=file,
        nodeid=f"{file.name}::{name}[{provider}-{case}]",
        callspec=SimpleNamespace(params={"provider": provider, "case": case}),
        obj=SimpleNamespace(
            __name__=name, __code__=SimpleNamespace(co_filename=str(file))
        ),
        get_closest_marker=lambda marker: None,
    )


@pytest.mark.parametrize(
    "defect",
    [
        None,
        "missing",
        "duplicate",
        "skip",
        "xfail",
        "xpass",
        "deselect",
        "wrong_source",
        "aliased_function",
        "wrong_provider",
        "missing_twin",
        "no_positive_witness",
        "no_negative_witness",
        "reused_node",
        "missing_teardown",
        "orphan_report",
        "duplicate_report",
    ],
)
def test_evidence_validation(defect):
    gate = Evidence()
    case = "board_cas"
    nodes = [
        item_for(provider, case, name)
        for provider in PROVIDERS
        for name in required_nodes(case)
    ]
    first = nodes[0]
    if defect == "missing":
        nodes.pop(0)
    elif defect == "missing_twin":
        nodes.pop(1)
    elif defect == "duplicate":
        nodes.append(first)
    elif defect == "wrong_source":
        first.path = source("migration")
    elif defect == "aliased_function":
        first.obj.__code__.co_filename = str(source("migration"))
    elif defect == "wrong_provider":
        first.callspec.params["provider"] = "slack"
    elif defect == "reused_node":
        nodes[1].nodeid = first.nodeid
    elif defect == "deselect":
        gate.pytest_deselected([first])
    gate.pytest_collection_finish(
        SimpleNamespace(items=nodes[1:] if defect == "orphan_report" else nodes)
    )
    for cell in gate.phases:
        if cell == ("native", case, "test_v1") and defect == "no_positive_witness":
            continue
        if (
            cell == ("native", case, "test_negative")
            and defect == "no_negative_witness"
        ):
            continue
        gate.witnessed.add(cell)
    for item in nodes:
        for phase in PHASES:
            report = SimpleNamespace(nodeid=item.nodeid, when=phase, passed=True)
            if item is first:
                if phase == "call":
                    report.passed = defect not in ("skip", "xfail")
                    if defect in ("xfail", "xpass"):
                        report.wasxfail = "synthetic"
                    if defect == "duplicate_report":
                        gate.pytest_runtest_logreport(report)
                elif phase == "teardown" and defect == "missing_teardown":
                    continue
            gate.pytest_runtest_logreport(report)
    assert bool(gate.invalid or gate.gaps((case,))) == (defect is not None)


@pytest.mark.parametrize("name", ["helpers", "tests.scenarios.support", ".ordinary"])
def test_unknown_test_helpers_fail_regardless_of_name(name):
    assert list(prohibited_imports(f"from {name} import Service as Client")) == [name]


def test_subfolder_and_shared_helpers_are_audited(tmp_path, monkeypatch):
    from . import run_matrix

    folder = tmp_path / "tests/contract/backend_parity"
    subfolder = folder / "shared"
    subfolder.mkdir(parents=True)
    (subfolder / "test_transport.py").write_text("import innocent")
    outside = tmp_path / "tests/fixture.py"
    outside.write_text("from elsewhere import Adapter")
    monkeypatch.setattr(run_matrix, "HERE", folder)
    monkeypatch.setattr(run_matrix, "HARNESS_MODULES", ("tests.fixture",))
    assert audit_sources() == {
        "test_transport.py unapproved import innocent",
        "fixture.py unapproved import elsewhere",
    }


def test_release_evidence_cannot_import_the_lock_modules(tmp_path, monkeypatch):
    from . import run_matrix

    folder = tmp_path / "tests/contract/backend_parity"
    folder.mkdir(parents=True)
    (folder / "test_release_board_cas.py").write_text("import fcntl")
    monkeypatch.setattr(run_matrix, "HERE", folder)
    monkeypatch.setattr(run_matrix, "HARNESS_MODULES", ())
    assert audit_sources() == {"test_release_board_cas.py unapproved import fcntl"}


@pytest.mark.parametrize(
    "body",
    [
        "assert True",
        "pass",
        "return None",
        "test_v1(provider, case)",
        "print('ok')",
        "exercise(provider)",
        "'changed docstring'; exercise(provider)",
    ],
)
def test_negative_must_exercise_a_distinct_scenario(body):
    code = f"def test_v1(provider, case): exercise(provider)\ndef test_negative(provider, case): {body}"
    assert list(empty_nodes(code)) == ["test_negative"]


@pytest.mark.parametrize("observed", [True, False])
def test_release_hook_credits_only_confirmed_runtime_witness(monkeypatch, observed):
    node = item_for("native", "board_cas", "test_negative")
    gate = Evidence()
    gate.pytest_collection_finish(SimpleNamespace(items=[node]))
    cell = ("native", "board_cas", "test_negative")

    @contextmanager
    def observe(*key):
        assert key == cell
        yield
        if not observed:
            raise AssertionError("missing production evidence")

    monkeypatch.setitem(
        sys.modules,
        "tests.contract.backend_parity.witness",
        SimpleNamespace(observe=observe),
    )
    wrapper = gate.pytest_runtest_call(node)
    next(wrapper)
    assert not gate.witnessed
    with pytest.raises(StopIteration if observed else AssertionError):
        next(wrapper)
    assert gate.witnessed == ({cell} if observed else set())


def test_windows_process_imports_are_path_scoped(tmp_path, monkeypatch):
    from . import run_matrix

    folder = tmp_path / "tests/contract/backend_parity"
    folder.mkdir(parents=True)
    integration = tmp_path / "tests/integration"
    integration.mkdir()
    helper = "tests.integration._windows_server"
    storage = "tests._private"
    assert storage in run_matrix.HARNESS_MODULES
    loop = "tests.integration.test_loop"
    monkeypatch.setattr(run_matrix, "HERE", folder)
    monkeypatch.setattr(run_matrix, "HARNESS_MODULES", (helper, storage, loop))
    (integration / "_windows_server.py").write_text("import ctypes, ctypes.wintypes")
    private = tmp_path / "tests/_private.py"
    private.write_text("from tests._env import minimal_env")
    (integration / "test_loop.py").write_text(
        f"from {helper} import process_tree\nfrom {storage} import private_data_dir"
    )
    assert not audit_sources()
    (folder / "test_release_probe.py").write_text(
        f"import ctypes, ctypes.wintypes, {helper}, {storage}"
    )
    private.write_text("from teamup_server.private_paths import require_private")
    (integration / "test_loop.py").write_text("import ctypes")
    assert audit_sources() == {
        "_private.py unapproved import teamup_server.private_paths",
        "test_loop.py unapproved import ctypes",
        "test_release_probe.py unapproved import ctypes",
        "test_release_probe.py unapproved import ctypes.wintypes",
        f"test_release_probe.py unapproved import {helper}",
        f"test_release_probe.py unapproved import {storage}",
    }


def test_dsh_receiver_has_one_audited_importer_and_only_stdlib_dependencies(tmp_path, monkeypatch):
    from . import run_matrix

    folder = tmp_path / "tests/contract/backend_parity"
    folder.mkdir(parents=True)
    integration = tmp_path / "tests/integration"
    integration.mkdir()
    receiver = tmp_path / "tests/_dsh_receiver.py"
    helper = "tests._dsh_receiver"
    assert helper in run_matrix.HARNESS_MODULES
    monkeypatch.setattr(run_matrix, "HERE", folder)
    modules = (helper, "tests.integration.test_wake", "tests.integration.test_loop")
    monkeypatch.setattr(run_matrix, "HARNESS_MODULES", modules)
    receiver.write_text("from http.server import HTTPServer")
    use = f"from {helper} import DshReceiver"
    (integration / "test_wake.py").write_text(use)
    (integration / "test_loop.py").write_text("import asyncio")
    assert not audit_sources()
    (folder / "test_wake.py").write_text(use)
    (integration / "test_loop.py").write_text(f"import {helper} as receiver")
    receiver.write_text("import teamup_client._bindings, teamup_server._sessions, teamup_client.main")
    assert audit_sources() == {
        f"test_wake.py unapproved import {helper}",
        f"test_loop.py unapproved import {helper}",
        "_dsh_receiver.py unapproved import teamup_client._bindings",
        "_dsh_receiver.py unapproved import teamup_server._sessions",
        "_dsh_receiver.py unapproved import teamup_client.main",
    }


def test_cleanup_has_one_audited_importer_and_only_stdlib_dependencies(tmp_path, monkeypatch):
    from . import run_matrix

    folder = tmp_path / "tests/contract/backend_parity"
    folder.mkdir(parents=True)
    scenarios = tmp_path / "tests/scenarios"
    scenarios.mkdir()
    cleanup = tmp_path / "tests/_cleanup.py"
    helper = "tests._cleanup"
    assert helper in run_matrix.HARNESS_MODULES
    monkeypatch.setattr(run_matrix, "HERE", folder)
    modules = (helper, "tests.scenarios._stack", "tests.scenarios._room_sync")
    monkeypatch.setattr(run_matrix, "HARNESS_MODULES", modules)
    use = f"from {helper} import remove_folder"
    cleanup.write_text("import shutil")
    (scenarios / "_stack.py").write_text(use)
    (scenarios / "_room_sync.py").write_text("import asyncio")
    assert not audit_sources()
    (folder / "test_wake.py").write_text(use)
    (scenarios / "_room_sync.py").write_text(use)
    cleanup.write_text("import teamup_client.main, httpx")
    assert audit_sources() == {
        f"test_wake.py unapproved import {helper}",
        f"_room_sync.py unapproved import {helper}",
        "_cleanup.py unapproved import teamup_client.main",
        "_cleanup.py unapproved import httpx",
    }


def test_the_stall_log_loader_has_one_audited_importer(tmp_path, monkeypatch):
    from . import run_matrix

    folder = tmp_path / "tests/contract/backend_parity"
    folder.mkdir(parents=True)
    integration = tmp_path / "tests/integration"
    integration.mkdir()
    scenarios = tmp_path / "tests/scenarios"
    scenarios.mkdir()
    loop = "tests.integration.test_loop"
    assert loop in run_matrix.HARNESS_MODULES
    loader = "importlib.util"
    assert loader not in run_matrix.ALLOWED_IMPORTS
    monkeypatch.setattr(run_matrix, "HERE", folder)
    modules = (loop, "tests.integration.test_wake", "tests.scenarios._stack")
    monkeypatch.setattr(run_matrix, "HARNESS_MODULES", modules)
    (integration / "test_loop.py").write_text(f"import {loader}")
    (integration / "test_wake.py").write_text("import asyncio")
    (scenarios / "_stack.py").write_text("import asyncio")
    assert not audit_sources()
    (integration / "test_loop.py").write_text(f"import {loader}\nimport importlib")
    (integration / "test_wake.py").write_text(f"from {loader} import spec_from_file_location")
    (scenarios / "_stack.py").write_text(f"import {loader}")
    assert audit_sources() == {
        "test_loop.py unapproved import importlib",
        f"test_wake.py unapproved import {loader}",
        f"_stack.py unapproved import {loader}",
    }


@pytest.mark.parametrize("skip_setup", [False, True])
def test_release_gate_rejects_skipped_setup(monkeypatch, skip_setup):
    from . import run_matrix

    case = "board_cas"
    monkeypatch.setattr(sys, "argv", ["run_matrix", "--release"])
    cleared = set()
    for name in list(vars(run_matrix)):
        if name.startswith(("ORDERING_", "TRANSPORT_")):
            monkeypatch.setattr(run_matrix, name, ())
            cleared.add(name)
    assert "ORDERING_NATIVE" in cleared
    monkeypatch.setattr(run_matrix, "RELEASE_V1", (case,))
    monkeypatch.setattr(run_matrix, "audit_sources", set)
    target = ("native", case, "test_negative")

    def run(args, *, plugins):
        assert args == ["-q", str(source(case))]
        [evidence] = plugins
        items = [
            item_for(provider, case, name)
            for provider in PROVIDERS
            for name in required_nodes(case)
        ]
        evidence.pytest_collection_finish(SimpleNamespace(items=items))
        assert not evidence.invalid
        for item in items:
            cell = evidence.nodes[item.nodeid]
            skipped = skip_setup and cell == target
            for phase in PHASES:
                if phase == "call":
                    if skipped:
                        continue
                    evidence.witnessed.add(cell)
                setup_skip = skipped and phase == "setup"
                evidence.pytest_runtest_logreport(
                    SimpleNamespace(
                        nodeid=item.nodeid,
                        when=phase,
                        passed=not setup_skip,
                        skipped=setup_skip,
                        failed=False,
                    )
                )
        nodeid = next(key for key, cell in evidence.nodes.items() if cell == target)
        assert evidence.invalid == ({nodeid} if skip_setup else set())
        assert evidence.gaps((case,)) == ({"native/board_cas"} if skip_setup else set())
        return 0

    monkeypatch.setattr(run_matrix.pytest, "main", run)
    assert run_matrix.main() == (1 if skip_setup else 0)


def test_main_reports_each_ordering_gap(monkeypatch, capsys):
    from . import run_matrix

    assert {name for name in vars(run_matrix) if name.startswith("ORDERING_")} == {
        "ORDERING_NATIVE"
    }
    monkeypatch.setattr(sys, "argv", ["run_matrix", "--release"])
    for name in list(vars(run_matrix)):
        if name.startswith(("RELEASE_", "TRANSPORT_")):
            monkeypatch.setattr(run_matrix, name, ())

    monkeypatch.setattr(run_matrix, "audit_sources", set)

    def no_evidence(args, *, plugins):
        assert args == [
            "-q",
            str(source("late_row")),
            str(source("reordered_history")),
        ]
        assert len(plugins) == 1 and isinstance(plugins[0], run_matrix.Evidence)
        return 0

    monkeypatch.setattr(run_matrix, "pytest", SimpleNamespace(main=no_evidence))
    assert run_matrix.main() == 1
    expected = [
        "native/duplicate_reference",
        "native/late_row",
        "native/reordered_history",
    ]
    assert capsys.readouterr().out.splitlines() == [
        f"Missing ordering evidence: {expected}"
    ]
