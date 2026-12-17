from unittest.mock import patch

from scripts.ci import check


def test_fast_checks_stop_at_first_failure():
    with patch("sys.argv", ["check"]), patch.object(check.subprocess, "run") as run:
        run.return_value.returncode = 7
        assert check.main() == 7
        assert run.call_count == 1


def test_full_extends_fast_checks():
    fast = check.commands(False)
    full = check.commands(True)
    assert full[:len(fast)] == fast
    assert all("-m" in args and "not macos" in args for args in full[len(fast):])
    assert "tests/install" in full[-1]
