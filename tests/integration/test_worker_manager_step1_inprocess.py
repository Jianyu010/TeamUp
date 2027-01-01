"""Row 2 of step 1 of workers inside the one normal Client (#993), seen inside one process.

docs/modules/managed-workers.md at 41847987d7274d5d1983181fc04f33cb89d0b566, "Next to nothing"
and row 2 of "Simple use cases for #993": "The same Client, with no permission | no process, no
thread, no timer and no file; `<socket>.workers.sqlite3` does not exist in a profile without a
journal; nothing new is said in a room".

"No process" and "nothing new is said in a room" are seen from outside a Client process in
test_worker_manager_step1_posix.py, which needs the POSIX worker harness. "No thread" and "no
timer" cannot be seen from outside, so they are checked here, in one process: the manager's
entry point alone, and the Client's own composition root around it. No Server and no Client
process is started, and the profile is a double with the fields the composition root reads.

The entry point is the one Loop Builder-JYL named for task 298 before the code was written
(room message 74862): teamup_client._worker_manager.WorkerManager(), and
coordinator.worker_manager on what teamup_client.main.build_coordinator(config, upstream,
notices, None, None, {}) returns.

Rows 1 and 3 are in test_worker_manager_step1.py, row 4 in test_worker_manager_step1_windows.py.
"""

from __future__ import annotations

import asyncio
import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace

from teamup_client import main
from teamup_client._notices import open_store
from teamup_client._worker_manager import WorkerManager

# Long enough for anything the step starts in the background to show.
SETTLE = 0.3


class Watch:
    """What this process runs and has written, taken before a step."""

    def __init__(self, loop, roots):
        self.loop, self.roots = loop, roots
        self.threads = {thread.ident for thread in threading.enumerate()}
        self.tasks = asyncio.all_tasks(loop)
        # The loop's own list of timer handles: the only place an asyncio timer can be seen.
        self.timers = len(getattr(loop, "_scheduled", []))
        self.files = {path for root in roots for path in root.rglob("*")}

    def started(self):
        """What the step started or wrote, each kind by name."""
        return {
            "threads": [f"{type(thread).__name__} {thread.name}" for thread in threading.enumerate()
                        if thread.ident not in self.threads],
            "tasks": [task.get_coro().__qualname__ for task in asyncio.all_tasks(self.loop)
                      if task not in self.tasks],
            "timers": len(getattr(self.loop, "_scheduled", [])) - self.timers,
            "files": sorted(str(path) for root in self.roots for path in root.rglob("*")
                            if path not in self.files),
        }

    def assert_nothing(self):
        started = self.started()
        assert not any(started.values()), f"an idle manager started or wrote: {started}"


def private_dirs(tmp_path, monkeypatch):
    """An empty working folder and an empty temporary folder, so that a file of the step shows."""
    work = tmp_path / "work"
    (work / "tmp").mkdir(parents=True)
    monkeypatch.chdir(work)
    monkeypatch.setattr(tempfile, "tempdir", str(work / "tmp"))


def test_an_idle_manager_starts_no_thread_no_timer_no_task_and_creates_no_file(tmp_path, monkeypatch):
    """Row 2, "Next to nothing": the manager alone starts no thread, no timer and no task, and
    creates no file for idle operation."""
    private_dirs(tmp_path, monkeypatch)

    async def check():
        watch = Watch(asyncio.get_running_loop(), [tmp_path])
        manager = WorkerManager()
        await asyncio.sleep(SETTLE)
        watch.assert_nothing()
        assert manager.status()["running_turns"] == 0, manager.status()

    asyncio.run(check())


def test_the_client_schedules_nothing_for_an_idle_manager(tmp_path, monkeypatch):
    """Row 2: nothing in the Client schedules anything for the manager. The Client's own
    composition root around it starts no thread, no timer and no task, and creates no file;
    the journal `<socket>.workers.sqlite3` is not there."""
    private_dirs(tmp_path, monkeypatch)
    socket_path = tmp_path / "client.sock"
    config = SimpleNamespace(
        server_url="http://localhost", socket_path=str(socket_path), account_token="account",
        enrollment_key=None, installs=(), bindings=(),
    )

    async def check():
        with open_store(socket_path) as notices:
            watch = Watch(asyncio.get_running_loop(), [tmp_path])
            coordinator = main.build_coordinator(config, None, notices, None, None, {})
            manager = coordinator.worker_manager
            await asyncio.sleep(SETTLE)
            watch.assert_nothing()
            assert isinstance(manager, WorkerManager), type(manager)
            assert manager.status()["running_turns"] == 0, manager.status()
            assert not Path(f"{socket_path}.workers.sqlite3").exists(), "the journal was created"

    asyncio.run(check())
