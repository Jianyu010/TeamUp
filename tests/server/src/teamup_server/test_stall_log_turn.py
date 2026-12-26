"""The shared stall log has one writer at a time, and says so when it skips."""

import importlib.util

import _live_server
from _live_server import STALL_WATCH, append_stall_log

from tests.integration import test_loop


def _log_turn():
    """The lock module, loaded by path the way the parent loads it."""
    spec = importlib.util.spec_from_file_location(
        "teamup_test_stall_log_turn_unit", STALL_WATCH / "log_turn.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_append_writes_the_block(tmp_path):
    kept = tmp_path / "stalls.log"
    _log_turn().append(kept, "=== a test\n")
    assert kept.read_text(encoding="utf-8") == "=== a test\n"


def test_append_says_when_it_skips_the_shared_log(tmp_path, capsys, monkeypatch):
    module = _log_turn()

    def busy(kept):
        raise OSError("locked")

    monkeypatch.setattr(module, "turn", busy)
    kept = tmp_path / "stalls.log"
    module.append(kept, "=== a test\n")
    assert not kept.exists()
    assert "shared log skipped (OSError)" in capsys.readouterr().err


def test_the_parent_appends_through_the_child_lock(tmp_path, monkeypatch):
    module = _log_turn()
    calls = []
    monkeypatch.setattr(module, "append", lambda kept, text: calls.append((kept, text)))
    monkeypatch.setattr(_live_server, "_STALL_LOG_MODULE", module)
    kept = tmp_path / "stalls.log"
    append_stall_log(kept, "=== a test\n")
    assert calls == [(kept, "=== a test\n")]


def test_the_parent_says_when_the_lock_module_is_unavailable(
    tmp_path, capsys, monkeypatch
):
    def missing():
        raise ImportError("no module")

    monkeypatch.setattr(_live_server, "_stall_log", missing)
    kept = tmp_path / "stalls.log"
    append_stall_log(kept, "=== a test\n")
    assert not kept.exists()
    assert "shared log skipped (ImportError)" in capsys.readouterr().err


def test_the_loop_parent_still_touches_the_triggers_when_the_lock_module_is_unavailable(
    tmp_path, capsys, monkeypatch
):
    # A directory without log_turn.py: the load fails before anything is appended.
    monkeypatch.setattr(test_loop, "_ON_DEMAND_WATCH", tmp_path)
    monkeypatch.setenv("TEAMUP_TEST_STALL_DUMP_LOG", str(tmp_path / "stalls.log"))
    trigger = tmp_path / "server.stall-dump"
    monkeypatch.setattr(test_loop, "_STALL_TRIGGERS", [trigger])
    test_loop._ask_for_stacks("teamup_create_room")
    assert trigger.exists()
    assert "shared log skipped (FileNotFoundError)" in capsys.readouterr().err


def _broken_log_turn(folder):
    """A log_turn.py whose contents are not valid Python."""
    (folder / "log_turn.py").write_text("def append(kept, text:\n", encoding="utf-8")


def test_the_parent_says_when_the_lock_module_is_broken_python(
    tmp_path, capsys, monkeypatch
):
    _broken_log_turn(tmp_path)
    monkeypatch.setattr(_live_server, "STALL_WATCH", tmp_path)
    monkeypatch.setattr(_live_server, "_STALL_LOG_MODULE", None)
    kept = tmp_path / "stalls.log"
    append_stall_log(kept, "=== a test\n")
    assert not kept.exists()
    assert "shared log skipped (SyntaxError)" in capsys.readouterr().err


def test_the_loop_parent_still_touches_the_triggers_when_the_lock_module_is_broken_python(
    tmp_path, capsys, monkeypatch
):
    _broken_log_turn(tmp_path)
    monkeypatch.setattr(test_loop, "_ON_DEMAND_WATCH", tmp_path)
    kept = tmp_path / "stalls.log"
    monkeypatch.setenv("TEAMUP_TEST_STALL_DUMP_LOG", str(kept))
    trigger = tmp_path / "server.stall-dump"
    monkeypatch.setattr(test_loop, "_STALL_TRIGGERS", [trigger])
    test_loop._ask_for_stacks("teamup_create_room")
    assert trigger.exists()
    assert not kept.exists()
    assert "shared log skipped (SyntaxError)" in capsys.readouterr().err
