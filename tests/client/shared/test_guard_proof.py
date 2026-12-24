"""Throwaway: fails on Windows only, to show that a red Windows check blocks a merge (#599)."""

import sys


def test_windows_failure_blocks_the_merge() -> None:
    assert sys.platform != "win32", "deliberate failure for #599"
