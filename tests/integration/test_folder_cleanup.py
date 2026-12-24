"""A stopped stack's folder goes away even if a file in it is briefly in use (#695)."""

import sys
import threading
import time
from contextlib import contextmanager

from tests._cleanup import remove_folder


@contextmanager
def undeletable(folder):
    """Make ``folder/log`` impossible to delete, for real, until released."""
    folder.mkdir()
    log = folder / "log"
    log.write_text("busy")
    if sys.platform == "win32":
        held = log.open("rb")
        release = held.close
    else:
        folder.chmod(0o500)

        def release():
            folder.chmod(0o700)

    try:
        yield release
    finally:
        if folder.exists():
            release()


def test_a_file_that_is_briefly_in_use_only_delays_the_removal(tmp_path, capsys):
    root = tmp_path / "stack"
    root.mkdir()
    with undeletable(root / "client") as release:
        started = time.monotonic()
        timer = threading.Timer(0.5, release)
        timer.start()
        remove_folder(root)
        timer.join()
        # The Windows clock moves in steps of about 16 ms, so 0.5 s can measure a little less.
        assert time.monotonic() - started >= 0.45
    assert not root.exists()
    assert capsys.readouterr().err == ""


def test_a_file_that_stays_in_use_is_named_without_its_full_path(tmp_path, capsys):
    root = tmp_path / "stack"
    root.mkdir()
    with undeletable(root / "client"):
        remove_folder(root, within=0.3)
        assert root.exists()
    report = capsys.readouterr().err
    assert "cleanup: client/log is still there after 0.3s: PermissionError" in report
    assert str(tmp_path) not in report


def test_a_folder_that_is_already_gone_is_fine(tmp_path, capsys):
    remove_folder(tmp_path / "absent")
    assert capsys.readouterr().err == ""
