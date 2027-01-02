"""Whether a recorded process is still the Client's own (#1143, F44).

docs/modules/managed-workers.md, "The second check" and "A stop that failed". There are three
answers: it is ours, it is not ours, and the system could not be read. The last one is no answer,
so ``proves`` raises OSError. Only the system's answers are replaced here, for Linux and for
macOS, so these cases run on every system.
"""

import asyncio
import builtins
import ctypes
import errno
import io
import os
import sys
from pathlib import Path

import pytest
from teamup_harnesses import keeper, workers

from tests import _process_answers
from tests._env import minimal_env

PID = 4242
BOOT = "0b7c1c0e-6f0e-4f0e-9d53-0f6c5a1f7c11"
LINUX, MACOS = f"linux:{BOOT}:777", "macos:1700000000.25"
STAT, BOOT_ID = f"/proc/{PID}/stat", "/proc/sys/kernel/random/boot_id"


def stat(ticks=777):
    """A name can hold spaces and brackets. The start time is the 22nd field."""
    return f"{PID} (a) b (c) S 1 {PID} {PID} {'0 ' * 15}{ticks} 0 0\n".encode()


class System:
    """What the system says about one process: a value, or the error that a read ends with."""

    def __init__(self, name):
        self.name = name
        self.stat, self.boot, self.group = stat(), f"{BOOT}\n".encode(), PID
        self.library = None  # the error that loading libproc ends with
        self.function = True  # whether libproc has proc_pidinfo
        self.seconds, self.size, self.errno = 1700000000, None, 0

    def open(self, file, mode="r", *args, **kwargs):
        path = str(file)
        if not path.startswith("/proc/"):
            return _real_open(file, mode, *args, **kwargs)
        if self.name != "linux":
            raise FileNotFoundError(errno.ENOENT, "No such file or directory", path)
        answer = {STAT: self.stat, BOOT_ID: self.boot}[path]
        if isinstance(answer, FailingRead):
            return answer
        if isinstance(answer, Exception):
            raise answer
        return io.BytesIO(answer) if "b" in mode else io.TextIOWrapper(io.BytesIO(answer), "utf-8")

    def getpgid(self, pid):
        assert pid == PID
        if isinstance(self.group, Exception):
            raise self.group
        return self.group

    def CDLL(self, name, *args, **kwargs):
        if self.name == "linux" or self.library:
            raise self.library or OSError(f"{name}: cannot open shared object file")

        class Library:
            def proc_pidinfo(_self, pid, flavor, arg, buffer, size):
                assert (pid, flavor, size) == (PID, 3, 136)
                if self.errno is not None:
                    ctypes.set_errno(self.errno)
                if self.size is None:
                    numbers = ctypes.cast(buffer, ctypes.POINTER(ctypes.c_uint64))
                    numbers[15], numbers[16] = self.seconds, 25
                return size if self.size is None else self.size

        if not self.function:
            return object()
        library = Library()
        library.proc_pidinfo = _Call(library.proc_pidinfo)
        return library


class _Call:
    """A function that takes the attributes of a foreign one, such as ``argtypes``."""

    def __init__(self, function):
        self.function = function

    def __call__(self, *args):
        return self.function(*args)


class FailingRead(io.BytesIO):
    """A file that opens, and whose read says that the process is gone."""

    def read(self, *_):
        raise ProcessLookupError(errno.ESRCH, "No such process")

    readline = readlines = readinto = read


_real_open = builtins.open


@pytest.fixture
def asks(monkeypatch):
    def ask(system, question, *args):
        with monkeypatch.context() as patch:
            patch.setattr(sys, "platform", system.name)
            patch.setattr(builtins, "open", system.open)
            patch.setattr(io, "open", system.open)
            patch.setattr(ctypes, "CDLL", system.CDLL)
            patch.setattr(os, "getpgid", system.getpgid, raising=False)
            try:
                return question(*args)
            except (OSError, ValueError, AttributeError) as exc:  # the caller checks which one
                return exc

    return ask


SYSTEMS = pytest.mark.parametrize("name,started", [("linux", LINUX), ("darwin", MACOS)], ids=["linux", "macos"])


@SYSTEMS
def test_a_process_with_the_recorded_numbers_is_ours(asks, name, started):
    assert asks(System(name), keeper.proves, PID, PID, started) is True


def unreadable(name, **answers):
    return pytest.param(name, answers, id="-".join((name, *answers.pop("id").split())))


@pytest.mark.parametrize("name,answers", [
    unreadable("linux", id="too many open files", stat=OSError(errno.EMFILE, "Too many open files")),
    unreadable("linux", id="no permission", stat=PermissionError(errno.EACCES, "Permission denied")),
    unreadable("linux", id="read error", stat=OSError(errno.EIO, "Input/output error")),
    unreadable("linux", id="empty", stat=b""),
    unreadable("linux", id="too short", stat=f"{PID} (worker) S 1\n".encode()),
    unreadable("linux", id="boot not open", boot=OSError(errno.EMFILE, "Too many open files")),
    unreadable("linux", id="boot no permission", boot=PermissionError(errno.EACCES, "Permission denied")),
    unreadable("linux", id="boot missing", boot=FileNotFoundError(errno.ENOENT, "No such file or directory")),
    unreadable("linux", id="boot empty", boot=b"\n"),
    unreadable("linux", id="boot not text", boot=b"\xff\xfe\n"),
    unreadable("linux", id="group no permission", group=PermissionError(errno.EPERM, "Operation not permitted")),
    unreadable("darwin", id="too many open files", size=0, errno=errno.EMFILE),
    unreadable("darwin", id="no permission", size=0, errno=errno.EPERM),
    unreadable("darwin", id="empty", size=0),
    unreadable("darwin", id="too short", size=64),
    unreadable("darwin", id="no libproc", library=OSError("libproc.dylib: cannot be loaded")),
    unreadable("darwin", id="no proc_pidinfo", function=False),
    unreadable("darwin", id="group no permission", group=PermissionError(errno.EPERM, "Operation not permitted")),
])
def test_an_answer_that_could_not_be_read_is_no_answer(asks, name, answers):
    system = System(name)
    vars(system).update(answers)
    result = asks(system, keeper.proves, PID, PID, LINUX if name == "linux" else MACOS)
    assert isinstance(result, OSError), f"a failed read became {result!r}"


@pytest.mark.parametrize("size", [0, 64], ids=["empty", "too short"])
def test_an_earlier_process_that_is_gone_says_nothing_about_this_one(asks, size):
    """errno keeps its value until a call sets it, and this answer doesn't set it."""
    system = System("darwin")
    system.size, system.errno = 0, errno.ESRCH
    assert asks(system, keeper.proves, PID, PID, MACOS) is False
    system.size, system.errno = size, None
    result = asks(system, keeper.proves, PID, PID, MACOS)
    assert isinstance(result, OSError), f"the old answer became {result!r}"


@pytest.mark.parametrize("name,answers", [
    unreadable("linux", id="gone", stat=FileNotFoundError(errno.ENOENT, "No such file or directory")),
    unreadable("linux", id="gone while it is read", stat=FailingRead()),
    unreadable("linux", id="another start time", stat=stat(778)),
    unreadable("linux", id="another boot", boot=b"b0070000-0000-4000-8000-000000000000\n"),
    unreadable("linux", id="another boot and no process file",
               boot=b"b0070000-0000-4000-8000-000000000000\n", stat=OSError(errno.EMFILE, "Too many open files")),
    unreadable("linux", id="another boot and no permission",
               boot=b"b0070000-0000-4000-8000-000000000000\n", stat=PermissionError(errno.EACCES, "Permission denied")),
    unreadable("linux", id="another group", group=PID + 1),
    unreadable("linux", id="group gone", group=ProcessLookupError(errno.ESRCH, "No such process")),
    unreadable("darwin", id="gone", size=0, errno=errno.ESRCH),
    unreadable("darwin", id="another start time", seconds=1700000001),
    unreadable("darwin", id="another group", group=PID + 1),
    unreadable("darwin", id="group gone", group=ProcessLookupError(errno.ESRCH, "No such process")),
])
def test_only_the_system_says_no(asks, name, answers):
    system = System(name)
    vars(system).update(answers)
    assert asks(system, keeper.proves, PID, PID, LINUX if name == "linux" else MACOS) is False


@pytest.mark.parametrize("numbers", [(PID, PID + 1), (1, 1), (0, 0), (-5, -5)], ids=str)
@pytest.mark.parametrize("started", [LINUX, MACOS, "None", "", None], ids=["linux", "macos", "text", "empty", "none"])
def test_numbers_that_cannot_be_a_proof_need_no_read(asks, numbers, started):
    if numbers == (PID, PID + 1) or started in ("None", "", None):
        system = System("linux")
        system.stat = system.boot = system.group = OSError(errno.EMFILE, "Too many open files")
        assert asks(system, keeper.proves, *numbers, started) is False
    else:
        assert asks(System("linux"), keeper.proves, *numbers, started) is False


@pytest.mark.parametrize("name,answers", [
    ("linux", {"stat": OSError(errno.EMFILE, "Too many open files")}),
    ("linux", {"stat": b""}),
    ("darwin", {"size": 0, "errno": errno.EPERM}),
    ("darwin", {"library": OSError("libproc.dylib: cannot be loaded")}),
    ("linux", {"boot": b"\xff\xfe\n"}),
    ("darwin", {"function": False}),
], ids=["linux-files", "linux-empty", "macos-permission", "macos-no-libproc", "linux-boot", "macos-no-function"])
def test_the_keepers_own_look_at_the_cli_never_raises(asks, name, answers):
    """``ended`` runs while a turn runs, and ``start_time`` is the keeper's report.

    Only the proof tells a failed read apart (#1139).
    """
    system = System(name)
    vars(system).update(answers)
    assert isinstance(asks(system, keeper.ended, PID), bool)
    assert asks(system, keeper.start_time, PID) is None


_CLI = """
import sys
from pathlib import Path
mode = sys.stdin.read()
Path("unreadable").touch()
if mode == "error":
    sys.exit(1)
print('{"type":"session","sessionId":"original"}')
print('{"type":"final","text":"answer"}')
"""


def own_turn(tmp_path, monkeypatch, mode, record):
    env = minimal_env(home=tmp_path)
    monkeypatch.setattr(workers, "_environment", lambda *_: env)
    monkeypatch.setattr(workers, "_command", lambda *_: [sys.executable, "-c", _CLI])
    return asyncio.run(workers.run_turn(
        "dsh", Path(sys.executable), tmp_path, tmp_path, mode, "original", record=record))


@pytest.mark.skipif(os.name != "posix", reason="POSIX worker process groups")
@pytest.mark.parametrize("mode", ["answer", "error"])
@pytest.mark.parametrize("answer", [
    "too many open files", "no permission for the process", "a system that answers in another way"])
def test_an_unreadable_proof_at_the_end_keeps_the_turns_own_result(tmp_path, monkeypatch, answer, mode):
    log = tmp_path / "answers"
    for owner, name in ((builtins, "open"), (io, "open"), (ctypes, "CDLL"), (os, "getpgid"), (os, "killpg")):
        monkeypatch.setattr(owner, name, getattr(owner, name))  # put back after the test

    def record(pid, pgid, started):
        # The system answers until the CLI has the prompt. Then only the last proof is left.
        _process_answers.replace(pgid, answer, str(tmp_path / "unreadable"), str(log))
        return True

    if mode == "answer":
        assert own_turn(tmp_path, monkeypatch, mode, record) == ("original", "answer")
    else:
        with pytest.raises(ValueError, match="Worker command failed"):
            own_turn(tmp_path, monkeypatch, mode, record)
    answers = log.read_text().split()
    assert answers and "stop" not in answers, "no answer was replaced, or a group was stopped without a proof"


@pytest.mark.skipif(os.name != "posix", reason="POSIX worker process groups")
def test_a_keeper_that_cannot_read_the_start_time_starts_no_cli(tmp_path, monkeypatch):
    """The real lookup fails inside the keeper; its report and the refusal stay as they are."""
    records = []
    script = (
        "import builtins, ctypes, io, sys; from pathlib import Path; from teamup_harnesses import keeper\n"
        "real, library = builtins.open, ctypes.CDLL\n"
        "def refuse(file, *args, **kwargs):\n"
        "    if str(file).startswith('/proc/'):\n"
        "        Path('asked').touch(); raise OSError(24, 'Too many open files')\n"
        "    return real(file, *args, **kwargs)\n"
        "def no_library(name, *args, **kwargs):\n"
        "    if 'libproc' in str(name):\n"
        "        Path('asked').touch(); raise OSError('cannot be loaded')\n"
        "    return library(name, *args, **kwargs)\n"
        "builtins.open = io.open = refuse; ctypes.CDLL = no_library\n"
        f"import os; os.chdir({str(tmp_path)!r})\n"
        "keeper.main()\n")

    async def turn():
        loop = asyncio.get_running_loop()
        spawn = loop.subprocess_exec

        async def launch(factory, program, *args, **kwargs):
            index = args.index("teamup_harnesses.keeper")
            return await spawn(factory, program, *args[:index - 1], "-c", script, *args[index + 1:], **kwargs)

        monkeypatch.setattr(loop, "subprocess_exec", launch)
        await workers.run_turn("dsh", Path(sys.executable), tmp_path, tmp_path, "answer", "original",
                               record=lambda *identity: records.append(identity) is None)

    monkeypatch.setattr(workers, "_environment", lambda *_: minimal_env(
        {"PYTHONPATH": os.pathsep.join(sys.path)}, home=tmp_path))
    monkeypatch.setattr(workers, "_command", lambda *_: [sys.executable, "-c", _CLI])
    with pytest.raises(ValueError, match="Worker turn was not started"):
        asyncio.run(turn())
    assert (tmp_path / "asked").exists()
    assert not records and not (tmp_path / "unreadable").exists()
