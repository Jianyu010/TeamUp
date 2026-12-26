import traceback
from itertools import product

import pytest


@pytest.fixture
def every_case(tmp_path, monkeypatch):
    """Run a check for every combination of values, and report each one that fails.

    Each case has its own directory, and its patches are undone after it. These
    are loops, not parameters, because the Windows policy lists every test ID.
    """

    def run(check, *, count, **values):
        ran, failures = 0, []
        for case in product(*values.values()):
            arguments = dict(zip(values, case, strict=True))
            folder = tmp_path / f"case-{len(list(tmp_path.iterdir()))}"
            folder.mkdir()
            try:
                check(folder, **arguments)
            except (KeyboardInterrupt, SystemExit, pytest.exit.Exception):
                raise
            except (pytest.skip.Exception, pytest.xfail.Exception):
                if not failures:
                    raise
                break  # what failed before it is reported
            except BaseException:  # noqa: BLE001 - reported below
                name = ", ".join(f"{key}={value!r}" for key, value in arguments.items())
                failures.append((name, traceback.format_exc()))
            finally:
                monkeypatch.undo()
            ran += 1
        if failures:
            names = "; ".join(name for name, _ in failures)
            details = "\n".join(f"--- {name}\n{error}" for name, error in failures)
            pytest.fail(f"{len(failures)} of {ran} cases failed: {names}\n{details}", pytrace=False)
        assert ran == count

    return run
