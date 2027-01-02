"""Other answers of the system about one process, for a test of the process proof (#1143).

``replace`` changes what ``open``, ``os.getpgid``, libproc and ``os.killpg`` say about one
process group, and nothing above them: the code that reads the proof stays the real one. A test
calls it in its own process, or writes ``hook`` into a ``sitecustomize.py`` of a Client. It uses
only the standard library, so that the Client can load it before anything else.
"""

import builtins
import ctypes
import errno
import io
import os
import signal
from pathlib import Path

# What a test can name. The first group says nothing about the process, the second says "no".
UNREADABLE = ("too many open files", "no permission for the process", "no permission for its group",
              "an empty answer", "a system that answers in another way")
DENIED = ("it is gone", "another start time", "another group")
_LIBPROC = "libproc"
# "A system that answers in another way": Linux gives a boot ID that is no text, and the library of
# macOS has no proc_pidinfo. Neither is an OSError by itself.
_ODD, _BOOT = UNREADABLE[-1], "/proc/sys/kernel/random/boot_id"


def hook(group, answer, when, log):
    """The text of a ``sitecustomize.py`` that replaces the answers in a whole process."""
    here = str(Path(__file__).resolve())
    return (f"import runpy\nrunpy.run_path({here!r})['replace']"
            f"({group!r}, {answer!r}, {when!r}, {str(log)!r})\n")


def replace(group, answer, when, log):
    """Give ``answer`` about the process that leads ``group``.

    ``when`` is "first" for every read, "second" for each read after a stop that failed, for
    which the stop itself is refused, or a path: from the moment that it exists. Every answer
    that was replaced and every signal to the group is a line in ``log``.
    """
    assert answer in UNREADABLE + DENIED
    stat = f"/proc/{group}/stat"
    real_open, real_getpgid, real_killpg, real_library = (
        builtins.open, os.getpgid, os.killpg, ctypes.CDLL)
    state = {"failed": False}

    def note(line):
        with real_open(log, "a") as output:
            output.write(line + "\n")

    def now(*answers):
        if answer not in answers:
            return False
        if when == "second":
            return state["failed"]
        return when == "first" or os.path.exists(when)

    def other_open(file, *args, **kwargs):
        if str(file) == _BOOT and now(_ODD):
            note("process")
            raw = io.BytesIO(b"\xff\xfe\n")
            return raw if "b" in str((*args, kwargs.get("mode", ""))) else io.TextIOWrapper(raw, "utf-8")
        if str(file) != stat or not now(
                "too many open files", "no permission for the process", "an empty answer",
                "it is gone", "another start time"):
            return real_open(file, *args, **kwargs)
        note("process")
        if answer == "too many open files":
            raise OSError(errno.EMFILE, os.strerror(errno.EMFILE), file)
        if answer == "no permission for the process":
            raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), file)
        if answer == "it is gone":
            raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), file)
        if answer == "an empty answer":
            return io.BytesIO(b"")
        with real_open(file, "rb") as handle:
            head, tail = handle.read().rsplit(b")", 1)
        fields = tail.split()
        fields[19] = b"%d" % (int(fields[19]) + 1)
        return io.BytesIO(head + b") " + b" ".join(fields) + b"\n")

    class Info:
        """libproc's proc_pidinfo. A caller may set ``argtypes`` and ``restype`` on it."""

        def __init__(self, library):
            self.call = library.proc_pidinfo

        def __call__(self, pid, flavor, arg, buffer, size):
            if pid != group or not now(
                    "too many open files", "no permission for the process", "an empty answer",
                    "it is gone", "another start time"):
                return self.call(pid, flavor, arg, buffer, size)
            note("process")
            if answer == "another start time":
                result = self.call(pid, flavor, arg, buffer, size)
                ctypes.cast(buffer, ctypes.POINTER(ctypes.c_uint64))[15] += 1  # the seconds
                return result
            ctypes.set_errno({"too many open files": errno.EMFILE, "it is gone": errno.ESRCH,
                              "no permission for the process": errno.EPERM}.get(answer, 0))
            return 0

    class Library:
        def __init__(self, library):
            self.library, self.info = library, Info(library)

        def __getattr__(self, name):
            if name == "proc_pidinfo":
                if now(_ODD):
                    note("process")
                    raise AttributeError("symbol not found")
                return self.info
            return getattr(self.library, name)

    def other_library(name, *args, **kwargs):
        library = real_library(name, *args, **kwargs)
        return Library(library) if _LIBPROC in str(name) else library

    def other_getpgid(pid):
        if pid == group:
            if now("no permission for its group"):
                note("group")
                raise PermissionError(errno.EPERM, os.strerror(errno.EPERM))
            if now("it is gone"):
                note("group")
                raise ProcessLookupError(errno.ESRCH, os.strerror(errno.ESRCH))
            if now("another group"):
                note("group")
                return group + 1
        return real_getpgid(pid)

    def other_killpg(target, number):
        if target == group and number == signal.SIGKILL:
            note("stop")
            if when == "second":
                state["failed"] = True
                raise PermissionError(errno.EPERM, os.strerror(errno.EPERM))
        return real_killpg(target, number)

    builtins.open = io.open = other_open
    ctypes.CDLL = other_library
    os.getpgid = other_getpgid
    os.killpg = other_killpg
