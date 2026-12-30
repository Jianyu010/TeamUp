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

import os
import select
import signal
import sys

_GATE_SECONDS = 2.0
# The current folder is never searched for modules, so nothing in the worker's
# folder can be loaded in place of this package or of a standard module.
_ISOLATED = ["-P"] if sys.version_info >= (3, 11) else []


def start_time(pid):
    """The start time of a process as the system reports it, or None.

    macOS reports an absolute time. Linux counts from the boot, so the identity
    of the boot is part of the answer and it cannot repeat after a reboot.
    """
    try:
        with open(f"/proc/{pid}/stat", "rb") as handle:
            fields = handle.read().rsplit(b")", 1)[1].split()
        with open("/proc/sys/kernel/random/boot_id") as handle:
            return f"linux:{handle.read().strip()}:{fields[19].decode()}"
    except (OSError, IndexError):
        pass
    try:
        import ctypes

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
        info = _Info()
        size = ctypes.sizeof(info)
        if lib.proc_pidinfo(pid, 3, 0, ctypes.byref(info), size) == size:
            return f"macos:{info.sec}.{info.usec}"
    except Exception:  # noqa: BLE001 - a system without libproc answers None
        return None
    return None


def proves(pid, pgid, started):
    """Whether the number still leads the recorded group with the recorded start time."""
    if start_time(pid) != started:
        return False
    try:
        return os.getpgid(pid) == pgid
    except (ProcessLookupError, PermissionError):
        return False


def _close_above(n):
    try:
        limit = os.sysconf("SC_OPEN_MAX")
    except (ValueError, OSError):
        limit = 1024
    for fd in range(n + 1, limit):
        try:
            os.close(fd)
        except OSError:
            pass


def _gate(go, workspace, argv):
    ready, _, _ = select.select([go], [], [], _GATE_SECONDS)
    data = os.read(go, 1) if ready else b""
    if not data:
        # No "go": the gate ends by itself, and the CLI never runs.
        os._exit(0)
    # The CLI inherits neither the gate's pipe nor any other pipe of the keeper.
    _close_above(2)
    os.chdir(workspace)
    os.execvp(argv[0], argv)


def _keeper(life, report, go_in, workspace, argv):
    ended = False

    def on_child(signum, frame):
        nonlocal ended
        ended = True

    # Learn that the gate or the CLI ended without reaping it.
    signal.signal(signal.SIGCHLD, on_child)
    gate_r, gate_w = os.pipe()
    ready_r, ready_w = os.pipe()
    pid = os.fork()
    if pid == 0:
        os.close(gate_w)
        os.close(ready_r)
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
    os.write(report, f"{pid} {os.getpgid(pid)} {start_time(pid)}\n".encode())
    os.close(report)
    watched = [life, go_in]
    while not ended:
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
