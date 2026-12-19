"""Install the report redaction in a pytest run outside this directory.

The hook lives in this directory's conftest, which a run that collects another
directory never loads, so a deliberately failing test outside ``tests/live``
needs the hook from a plugin. The plugin holds no value of its own: it only
scrubs what pytest is about to print.
"""

import pytest

from tests.live._live_support import scrub_report


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_logreport(report):
    scrub_report(report)
