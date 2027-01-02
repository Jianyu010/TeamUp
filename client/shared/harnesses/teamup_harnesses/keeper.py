"""The keeper and the gate of one native turn (docs/modules/managed-workers.md).

The Client starts the keeper as a fresh program, never in the worker's folder.
The keeper is the parent of the gate, and the gate becomes the CLI in the same
process once the Client has recorded the gate's identity and said "go". The
keeper only passes that "go" on. It ends the CLI's process group when the Client
ends or when the CLI ends, and it never reaps the CLI before the group has
ended, so the group's number cannot belong to another process while the keeper
stops it.

    python -P -m teamup_harnesses.keeper LIFE REPORT GO WORKSPACE -- COMMAND...
    python -P -m teamup_harnesses.keeper --gate GO_FD WORKSPACE -- COMMAND...

LIFE, REPORT and GO are the Client's descriptors for the keeper: the read end of
the pipe that closes when the Client ends, the write end of the report, and the
read end of the pipe that carries the Client's "go". GO_FD is the read end of
the pipe that carries it to the gate.
"""

import errno
import os
import select
import signal
import sys

_GATE_SECONDS = 2.0
# The current folder is never searched for modules, so nothing in the worker's
# folder can be loaded in place of this package or of a standard module.
_ISOLATED = ["-P"] if sys.version_info >= (3, 11) else []


def _info(pid):
    """The system's record of a process on macOS, or None when it has none.

    Raises OSError when the system could not be read: no library, no
    permission, too many open files, or an answer that is empty or has
    another size.
    """
    try:
        import ctypes
    except ImportError as error:  # without it the system's record cannot be read at all
        raise OSError(errno.ENOSYS, "ctypes is not available") from error

    class _Info(ctypes.Structure):
        _fields_ = [
            ("head", ctypes.c_uint32 * 12),
            ("comm", ctypes.c_char * 16),
            ("name", ctypes.c_char * 32),
            ("counts", ctypes.c_uint32 * 5),
            ("nice", ctypes.c_int32),
            ("sec", ctypes.c_uint64),
            ("usec", ctypes.c_uint64),
        ]

    lib = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
    try:
        read = lib.proc_pidinfo
    except AttributeError as error:  # a library without proc_pidinfo
        raise OSError(errno.ENOSYS, "the library has no proc_pidinfo") from error
    info = _Info()
    size = ctypes.sizeof(info)
    # An answer that does not set errno must not inherit the one of an earlier call.
    ctypes.set_errno(0)
    if read(pid, 3, 0, ctypes.byref(info), size) != size:
        code = ctypes.get_errno()
        if code == errno.ESRCH:
            return None  # the system says the process does not exist
        raise OSError(code, f"proc_pidinfo could not read process {pid}")
    return info


def _boot():
    """The identity of this boot, as Linux reports it.

    Raises OSError when it could not be read, also when the answer is empty
    or is not text.
    """
    try:
        with open("/proc/sys/kernel/random/boot_id") as handle:
            boot = handle.read().strip()
    except ValueError as error:  # UnicodeDecodeError: the ID is not text
        raise OSError(errno.EIO, "could not read the boot ID") from error
    if not boot:
        raise OSError(errno.EIO, "the boot ID is empty")
    return boot


def _start_time(pid, boot=None):
    """The start time of a process as the system reports it.

    None when the system says the process does not exist, OSError when the
    system could not be read. ``boot`` is this boot's identity when the
    caller has it already.
    """
    if sys.platform.startswith("linux"):
        try:
            with open(f"/proc/{pid}/stat", "rb") as handle:
                fields = handle.read().rsplit(b")", 1)[1].split()
            ticks = fields[19].decode()
        except (FileNotFoundError, ProcessLookupError):
            return None  # the system says the process does not exist
        except (IndexError, ValueError) as error:
            raise OSError(errno.EIO, f"could not read the process file of {pid}") from error
        return f"linux:{_boot() if boot is None else boot}:{ticks}"
    info = _info(pid)
    if info is None:
        return None
    return f"macos:{info.sec}.{info.usec}"


def start_time(pid):
    """The start time of a process as the system reports it, or None.

    macOS reports an absolute time. Linux counts from the boot, so the identity
    of the boot is part of the answer and it cannot repeat after a reboot.
    None when the process does not exist, and when the system could not be
    read: the keeper's report says "None" for both, and only the proof tells
    them apart.
    """
    try:
        return _start_time(pid)
    except OSError:
        return None


def ended(pid):
    """Whether the process has ended, without reaping it. A stopped one has not.

    It never raises: a read that fails says "ended" here. Only the proof
    tells a failed read apart (#1139).
    """
    try:
        with open(f"/proc/{pid}/stat", "rb") as handle:
            return handle.read().rsplit(b")", 1)[1].split()[0] == b"Z"
    except (OSError, IndexError):
        pass
    try:
        return _info(pid) is None
    except OSError:
        return True


def proves(pid, pgid, started):
    """Whether the recorded number still leads the recorded group with the recorded start time.

    False only where the system itself says so: the recorded numbers cannot
    be a proof at all, the process or its group does not exist any more, or
    the process has another start time, another boot or another group.
    OSError when the system could not be read: that is no answer, and the
    caller stops nothing.
    """
    if pid != pgid or pid <= 1 or not isinstance(started, str) or not started or started == "None":
        return False
    boot = None
    if sys.platform.startswith("linux") and started.startswith("linux:"):
        # The boot is compared first: after a reboot nothing can be ours,
        # whatever the process file says.
        boot = _boot()
        if boot != started.split(":", 2)[1]:
            return False
    if _start_time(pid, boot) != started:
        return False
    try:
        return os.getpgid(pid) == pgid
    except ProcessLookupError:
        return False


class Unreadable(OSError):
    """The system does not let the Client look at the recorded process."""


def runs(pid, pgid, started):
    """Whether the recorded process is still provably its own, in three answers.

    True: the number leads the recorded group with the recorded start time.
    False: it is gone, has ended, or the number belongs to a foreign process.
    Raises Unreadable when the system does not let the Client look.
    """
    if pid != pgid or pid <= 1 or not started or started == "None":
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        raise Unreadable("The system does not let the Client look at the process") from None
    if ended(pid):
        # ended() is True also on a system that cannot look at a process at all,
        # which the Client's own process tells apart from one that has ended.
        if start_time(os.getpid()) is None:
            raise Unreadable("The system does not let the Client look at the process")
        return False
    current = start_time(pid)
    if current is None:
        raise Unreadable("The system does not let the Client look at the process")
    if current != started:
        return False
    try:
        return os.getpgid(pid) == pgid
    except ProcessLookupError:
        return False
    except PermissionError:
        raise Unreadable("The system does not let the Client look at the process") from None


def _gate(go, workspace, argv):
    ready, _, _ = select.select([go], [], [], _GATE_SECONDS)
    data = os.read(go, 1) if ready else b""
    if not data:
        # No "go": the gate ends by itself, and the CLI never runs.
        os._exit(0)
    # The keeper holds no other descriptor for the CLI: it closed them before it
    # started the gate, and everything Python opened is closed on exec.
    os.close(go)
    os.chdir(workspace)
    os.execvp(argv[0], argv)


def _keeper(life, report, go_in, workspace, argv):
    gate_r, gate_w = os.pipe()
    ready_r, ready_w = os.pipe()
    pid = os.fork()
    if pid == 0:
        for fd in (gate_w, ready_r, life, report, go_in):
            os.close(fd)  # the gate and the CLI inherit no pipe of the keeper
        os.set_inheritable(gate_r, True)  # a pipe from os.pipe() is closed on exec
        os.setpgid(0, 0)
        os.write(ready_w, b"x")  # the gate is in its own process group now
        os.close(ready_w)
        os.execv(sys.executable, [sys.executable, *_ISOLATED, "-m", "teamup_harnesses.keeper",
                                  "--gate", str(gate_r), workspace, "--", *argv])
        os._exit(127)
    os.close(gate_r)
    os.close(ready_w)
    os.read(ready_r, 1)  # wait for the gate's group, so that the report cannot read it too early
    os.close(ready_r)
    os.close(0)  # the keeper holds neither the CLI's stdin nor its stdout
    os.close(1)
    started = start_time(pid)
    os.write(report, f"{pid} {os.getpgid(pid)} {started or 'None'}\n".encode())
    os.close(report)
    watched = [life, go_in]
    while True:
        ready, _, _ = select.select(watched, [], [], 0.05)
        if go_in in ready:
            data = os.read(go_in, 1)
            if data:
                os.write(gate_w, data)  # the keeper only passes the Client's "go" on
            os.close(gate_w)
            os.close(go_in)
            watched.remove(go_in)
        if life in ready and not os.read(life, 1):
            break  # the Client is gone
        if ended(pid):
            break  # the CLI ended; one that is only stopped has not
    try:
        os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        # No member, or only the ended, unreaped gate, which macOS refuses to signal.
        pass
    _, status = os.waitpid(pid, 0)
    sys.exit(os.waitstatus_to_exitcode(status))


def main():
    args = sys.argv[1:]
    if args and args[0] == "--gate":
        _gate(int(args[1]), args[2], args[args.index("--") + 1:])
        return
    _keeper(int(args[0]), int(args[1]), int(args[2]), args[3], args[args.index("--") + 1:])


if __name__ == "__main__":
    main()
