"""Test-session defaults.

``pytest_configure`` runs before any session fixture and before a test module
imports ``teamup_harnesses``, so the harness identity and delivery variables of
whoever runs the tests are gone, and the process home is a session directory,
before a fixture can start a process or build a driver in-process. See ``docs/modules/harness-delivery.md`` ("Test isolation").

``tests/install`` and ``tests/system`` start processes and build wheels, so the
default ``pytest`` run skips them. Their jobs in .github/workflows/pr.yml pass
the directory explicitly, which turns collection on.
"""

import os
import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
_OWN_JOB = (_HERE / "install", _HERE / "system")


def pytest_configure(config):
    from tests._env import AMBIENT_DENY, redirect_process_home

    for name in AMBIENT_DENY:
        os.environ.pop(name, None)
    redirect_process_home()


@pytest.fixture
def socket_dir(tmp_path):
    """A directory for this test's Unix sockets; see ``tests._env.short_socket_dir``.

    On Windows it is ``tmp_path`` itself: no socket path limit applies there.
    """
    if sys.platform == "win32":
        yield tmp_path
        return
    from tests._env import short_socket_dir

    with short_socket_dir() as directory:
        yield directory


def pytest_sessionfinish(session, exitstatus):
    from tests._env import cleanup_homes

    cleanup_homes()


def pytest_ignore_collect(collection_path, config):
    path = Path(collection_path).resolve()
    for suite in _OWN_JOB:
        if path == suite or suite in path.parents:
            named = (Path(arg.split("::")[0]).resolve() for arg in config.args)
            if not any(a == suite or suite in a.parents for a in named):
                return True
            break  # False would switch off --ignore and --ignore-glob below the suite
    return None
