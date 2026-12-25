import errno
import os
import sys

import pytest


@pytest.fixture
def tmp_path(tmp_path):
    """A directory the backup scripts accept as private on every platform.

    On Windows they refuse a folder whose access list admits another account, which is what
    pytest's own temporary folder has (docs/modules/server-backup.md, "Private creation").
    """
    if sys.platform != "win32":
        return tmp_path
    from teamup_server.private_paths import create_private_directory

    return create_private_directory(tmp_path / "private")


def _look_error(error):
    """The error of a failed look: an errno by name, or a Windows error by number."""
    if isinstance(error, str):
        return OSError(getattr(errno, error), "injected")
    if sys.platform == "win32":
        return OSError(0, "injected", None, error)
    # Python raises FileNotFoundError for 53, 67 and 161 as well as for 2 and 3.
    failure = OSError(errno.ENOENT if error in (2, 3, 53, 67, 161) else errno.EINVAL, "injected")
    failure.winerror = error
    return failure


@pytest.fixture
def failed_look(monkeypatch):
    """Make looking at one path fail, each time or only the first ``times`` times."""

    def fail(path, error, *, times=None, calls=("stat", "lstat")):
        left = [times]

        def patched(real):
            def look(target, *arguments, **options):
                if not isinstance(target, int) and str(target) == str(path) and left[0] != 0:
                    if left[0] is not None:
                        left[0] -= 1
                    raise _look_error(error)
                return real(target, *arguments, **options)

            return look

        for call in calls:
            monkeypatch.setattr(os, call, patched(getattr(os, call)))

    return fail
