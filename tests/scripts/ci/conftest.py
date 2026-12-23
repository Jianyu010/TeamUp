from contextlib import contextmanager
from types import SimpleNamespace

import pytest


@pytest.fixture
def inline_perf_children(monkeypatch):
    """Run the child CLI in-process so it sees a test's injected benchmark registry."""
    from tests.scenarios.perf import __main__ as perf

    @contextmanager
    def spawn(argv, handle, env):
        assert argv[1:3] == ["-m", "tests.scenarios.perf"]
        assert "--child" in argv
        yield SimpleNamespace(wait=lambda timeout: perf.main(argv[3:]))

    monkeypatch.setattr(perf, "_spawn", spawn)
