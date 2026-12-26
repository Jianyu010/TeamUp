"""Own the Windows process tree of an integration fixture or benchmark."""

import ctypes as c
import subprocess
import time
from contextlib import contextmanager
from ctypes import wintypes as w

from tests._env import allow

_kernel = c.WinDLL("kernel32", use_last_error=True)
_SUSPENDED = 0x00000004
_END_WITHIN = allow(5)
_KILL_ON_JOB_CLOSE = 0x2000
_INVALID = w.HANDLE(-1).value


class _Limits(c.Structure):
    # JOBOBJECT_EXTENDED_LIMIT_INFORMATION, including the aligned basic limits.
    _fields_ = [
        ("times", c.c_int64 * 2),
        ("flags", w.DWORD),
        ("working_set", c.c_size_t * 2),
        ("active", w.DWORD),
        ("affinity", c.c_size_t),
        ("priority", w.DWORD),
        ("scheduling", w.DWORD),
        ("io", c.c_uint64 * 6),
        ("memory", c.c_size_t * 4),
    ]


class _Accounting(c.Structure):
    _fields_ = [
        ("times", c.c_int64 * 4),
        ("faults", w.DWORD),
        ("total", w.DWORD),
        ("active", w.DWORD),
        ("terminated", w.DWORD),
    ]


def _api(name, result, *args):
    fn = getattr(_kernel, name)
    fn.restype = result
    fn.argtypes = args
    return fn


def _check(ok):
    if not ok:
        raise c.WinError(c.get_last_error())
    return ok


@contextmanager
def _handle(value):
    if not value or value == _INVALID:
        raise c.WinError(c.get_last_error())
    try:
        yield value
    finally:
        _check(_api("CloseHandle", w.BOOL, w.HANDLE)(value))


def _stop(job, child):
    _check(_api("TerminateJobObject", w.BOOL, w.HANDLE, w.UINT)(job, 1))
    query = _api("QueryInformationJobObject", w.BOOL, w.HANDLE, w.INT,
                 w.LPVOID, w.DWORD, w.LPVOID)
    wait = _api("WaitForSingleObject", w.DWORD, w.HANDLE, w.DWORD)
    info = _Accounting()
    deadline = time.monotonic() + _END_WITHIN
    # Accounting may reach zero while Windows is still releasing handles.
    while True:
        result = wait(job, max(0, int((deadline - time.monotonic()) * 1000)))
        if result == 258:
            raise subprocess.TimeoutExpired(child.args, _END_WITHIN)
        _check(result == 0)
        _check(query(job, 1, c.byref(info), c.sizeof(info), None))
        if not info.active:
            try:
                child.wait(timeout=max(0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                # Name the whole limit, not the rest of it.
                raise subprocess.TimeoutExpired(child.args, _END_WITHIN) from None
            return
        if time.monotonic() >= deadline:
            raise subprocess.TimeoutExpired(child.args, _END_WITHIN)


def _job_images(job):
    """Report executable names only. Never read command lines or environments."""
    class Processes(c.Structure):
        _fields_ = [
            ("assigned", w.DWORD),
            ("count", w.DWORD),
            ("pids", c.c_size_t * 256),
        ]

    query = _api("QueryInformationJobObject", w.BOOL, w.HANDLE, w.INT,
                 w.LPVOID, w.DWORD, w.LPVOID)
    info = Processes()
    if not query(job, 3, c.byref(info), c.sizeof(info), None):
        return {"(names unavailable)"}
    open_process = _api("OpenProcess", w.HANDLE, w.DWORD, w.BOOL, w.DWORD)
    image = _api("QueryFullProcessImageNameW", w.BOOL, w.HANDLE, w.DWORD,
                 w.LPWSTR, c.POINTER(w.DWORD))
    names = set()
    for pid in info.pids[:info.count]:
        handle = open_process(0x1000, False, pid)
        if handle:
            with _handle(handle):
                buffer = c.create_unicode_buffer(32768)
                size = w.DWORD(len(buffer))
                if image(handle, 0, buffer, c.byref(size)):
                    names.add(buffer.value.rsplit("\\", 1)[-1])
    return names


@contextmanager
def process_tree(*args, report_images=None, **kwargs):
    create = _api("CreateJobObjectW", w.HANDLE, w.LPVOID, w.LPCWSTR)
    with _handle(create(None, None)) as job:
        limits = _Limits(flags=_KILL_ON_JOB_CLOSE)
        configure = _api("SetInformationJobObject", w.BOOL, w.HANDLE, w.INT, w.LPVOID, w.DWORD)
        _check(configure(job, 9, c.byref(limits), c.sizeof(limits)))
        child = subprocess.Popen(*args, **kwargs, creationflags=_SUSPENDED)
        original = None
        assigned = False
        try:
            open_process = _api("OpenProcess", w.HANDLE, w.DWORD, w.BOOL, w.DWORD)
            with _handle(open_process(0x0901, False, child.pid)) as process:
                if child.poll() is not None:
                    raise RuntimeError("fixture exited before job assignment")
                assign = _api("AssignProcessToJobObject", w.BOOL, w.HANDLE, w.HANDLE)
                _check(assign(job, process))
                assigned = True
                # Popen has closed its thread handle. Resume by the same
                # process handle used for assignment, never by a PID lookup.
                resume = c.WinDLL("ntdll").NtResumeProcess
                resume.argtypes = [w.HANDLE]
                resume.restype = w.LONG
                status = resume(process)
                if status < 0:
                    raise OSError(f"NtResumeProcess failed: {status:#x}")
            yield child
        except BaseException as error:
            original = error
            raise
        finally:
            try:
                if assigned:
                    try:
                        if report_images is not None:
                            report_images(_job_images(job))
                    finally:
                        _stop(job, child)
                else:
                    child.kill()
                    child.wait(timeout=5)
            except BaseException as cleanup:
                if original is None:
                    raise
                raise BaseExceptionGroup(
                    "fixture and job teardown failed", [original, cleanup]
                ) from None
