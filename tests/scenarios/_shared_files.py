"""Small files that the fake Codex and a scenario both read and write.

Each side takes the same lock, so a reader never sees half a file and Windows never
refuses a write because another process has the file open. The fake Codex runs as a
script, so this imports only the standard library.
"""

import sys
from contextlib import contextmanager

if sys.platform == "win32":
    import ctypes
    import msvcrt
    from ctypes import wintypes

    class Overlapped(ctypes.Structure):
        _fields_ = [
            ("Internal", ctypes.c_size_t),
            ("InternalHigh", ctypes.c_size_t),
            ("Offset", wintypes.DWORD),
            ("OffsetHigh", wintypes.DWORD),
            ("hEvent", wintypes.HANDLE),
        ]

    # Wait on the first byte without polling or delaying unrelated logs.
    acquire = ctypes.WinDLL("kernel32", use_last_error=True).LockFileEx
    acquire.argtypes = [
        wintypes.HANDLE,
        *([wintypes.DWORD] * 4),
        ctypes.POINTER(Overlapped),
    ]
    acquire.restype = wintypes.BOOL
    LOCKFILE_EXCLUSIVE_LOCK = 2
else:
    import fcntl


@contextmanager
def writer_lock(path):
    # Lock a separate file so readers can still follow the complete JSON lines.
    # Closing its handle releases the lock even when a fixture process exits.
    with path.with_suffix(".lock").open("a+b") as lock:
        if sys.platform == "win32":
            handle = msvcrt.get_osfhandle(lock.fileno())
            if not acquire(
                handle, LOCKFILE_EXCLUSIVE_LOCK, 0, 1, 0, ctypes.byref(Overlapped())
            ):
                raise ctypes.WinError(ctypes.get_last_error())
        else:
            fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def read_text(path):
    with writer_lock(path):
        return path.read_text()


def write_text(path, text):
    with writer_lock(path):
        path.write_text(text)
