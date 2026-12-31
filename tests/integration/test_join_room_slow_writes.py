"""A join that waits on a slow write fails cleanly, and a retry adds one membership (#737, #1036).

A held write lock on the Server's database is the portable stand-in for a slow
disk: the write on the join's path has to wait, exactly as it would behind a
slow flush or checkpoint, and the test controls how long. Injecting a delay into
``fsync`` itself would not reach SQLite's own writes, and a real slow disk is
not reproducible on CI.

The Server's writers queue for one turn before SQLite's 5 s busy timeout
starts. So what happens to the join depends on its place in that queue:

* The join is first in line. Its own ``BEGIN IMMEDIATE`` runs into the busy
  timeout (``database is locked``), so its transaction never began, and this
  attempt can't apply later.
* Another write is first. That one runs into the timeout, and the join waits
  behind it. The caller may have its answer before the join's turn comes, and
  the join can still apply afterwards.

The caller gets ``command_outcome_unknown`` both times. It says only that the
command may have been sent (room-sync.md), never that the join didn't apply.
What holds in both cases is that a retry leaves exactly one membership, and that
the join is recorded once.

The order is made, not hoped for: ``WRITE_ORDER`` runs inside the Server, notes
which write waits for its turn, has it and is done, and holds the writes back
that the test didn't ask for.
"""

import asyncio
import json
import tempfile
import time
from contextlib import asynccontextmanager, closing
from pathlib import Path
from sqlite3 import connect

from test_loop import (
    Developer,
    available_port,
    private_data_dir,
    process,
    tcp_is_ready,
    tool,
    wait_for_start,
)

from tests._env import allow, isolated_home
from tests.integration._join_records import joins, memberships

# Join and create_room both reach the Server as this write.
COMMAND = "submit_room_command"

# The Server's ``sitecustomize``. Every step of every write is one line in ``turns``. While
# the file ``hold`` exists, only room commands may queue for a write turn. While ``keep``
# exists, the write that has the turn doesn't hand it on, like a write that takes longer.
WRITE_ORDER = '''
import importlib.util, itertools, json, os, threading, time
from contextlib import contextmanager
from pathlib import Path

if os.environ.get("TEAMUP_TEST_SERVER_STALL_TRIGGER"):
    # Only one sitecustomize is imported, so this one loads the stall watcher too.
    folder = Path(importlib.util.find_spec("log_turn").origin).parent
    spec = importlib.util.spec_from_file_location("stall_watcher", folder / "sitecustomize.py")
    spec.loader.exec_module(importlib.util.module_from_spec(spec))

from teamup_core import collaboration

root = Path(os.environ["TEAMUP_TEST_WRITE_ORDER"])
numbers, writing = itertools.count(1), threading.Lock()
take = collaboration.Collaboration._take_write_turn

def note(number, name, step):
    with writing, open(root / "turns", "a", encoding="ascii") as log:
        log.write(json.dumps([number, name, step]) + "\\n")

@contextmanager
def _take_write_turn(self):
    name, number = collaboration._write_turn_name(), next(numbers)
    note(number, name, "arrived")
    if name != "submit_room_command" and (root / "hold").exists():
        note(number, name, "held")
        while (root / "hold").exists():
            time.sleep(0.02)
    note(number, name, "waiting")
    try:
        with take(self):
            note(number, name, "running")
            try:
                yield
            finally:
                while (root / "keep").exists():
                    time.sleep(0.02)
    finally:
        note(number, name, "done")

collaboration.Collaboration._take_write_turn = _take_write_turn
'''


class Turns:
    """What the Server's writers did, and the two switches of ``WRITE_ORDER``."""

    def __init__(self, folder):
        folder.mkdir()
        (folder / "sitecustomize.py").write_text(WRITE_ORDER, encoding="ascii")
        self.folder, self.hold, self.keep = folder, folder / "hold", folder / "keep"

    def last_steps(self):
        """The last step of each write, in the order in which the writes arrived."""
        steps = {}
        text = (self.folder / "turns").read_text(encoding="ascii")
        for line in text.split("\n")[:-1]:
            number, name, step = json.loads(line)
            steps[number] = (name, step)
        return list(steps.values())

    def commands(self):
        """The last step of each room command."""
        return [step for name, step in self.last_steps() if name == COMMAND]

    async def until(self, predicate):
        """Wait for ``predicate``. Unlike a wait in a thread, it ends when a tool call fails."""
        deadline = time.monotonic() + allow(15.0)
        while not predicate():
            assert time.monotonic() < deadline, f"Timed out, last steps: {self.last_steps()}"
            await asyncio.sleep(0.05)

    def release(self):
        """Let every write go on, also after a failure, so that the Server can stop."""
        self.keep.unlink(missing_ok=True)
        self.hold.unlink(missing_ok=True)

    async def quiet(self):
        """Hold the other writes back, and wait until none is waiting or running."""
        self.hold.touch()
        await self.until(lambda: {step for _, step in self.last_steps()} <= {"held", "done"})


@asynccontextmanager
async def room_and_joiner(root):
    port = available_port()
    owner, joiner = Developer(root, "owner", port), Developer(root, "joiner", port)
    database = private_data_dir(root) / "server.db"
    keys = json.dumps({"owner": owner.enrollment_key, "joiner": joiner.enrollment_key})
    turns = Turns(root / "write-order")
    with (
        process(
            "teamup_server.main", "server/src",
            ["--db", database, "--port", port], root / "server.log",
            {"TEAMUP_ENROLLMENT_KEYS": keys, "TEAMUP_TEST_WRITE_ORDER": str(turns.folder)},
            home=isolated_home(),
            prepend=[turns.folder],
        ) as server,
        owner.daemon(), joiner.daemon(),
    ):
        wait_for_start(lambda: tcp_is_ready(port), server)
        async with owner.agent() as creator, joiner.agent() as member:
            await tool(creator, "register", name="Owner", description="Creates the room.")
            joined = await tool(member, "register", name="Joiner", description="Joins the room.")
            room = (await tool(creator, "create_room", name="Slow write"))["room_id"]
            assert memberships(database, room) == 1
            try:
                yield database, turns, creator, member, joined["member_id"], room
            finally:
                turns.release()


async def retry_adds_one(database, turns, member, joiner_id, room):
    turns.hold.unlink()
    sent = len(turns.commands())
    await tool(member, "join_room", room_id=room)
    assert memberships(database, room) == 2, "there must be exactly one new member after the retry"
    assert joins(database, room, joiner_id) == (1, 1, 1), (
        "the join is not recorded exactly once after the retry"
    )
    return len(turns.commands()) - sent


async def join_is_first(root):
    async with room_and_joiner(root) as (database, turns, _, member, joiner_id, room):
        await turns.quiet()
        before = len(turns.commands())
        with closing(connect(database)) as blocker:
            blocker.execute("BEGIN IMMEDIATE")
            await tool(member, "join_room", room_id=room, error="command_outcome_unknown")
            # Its turn ends while the lock is still held, so this attempt is over.
            await turns.until(lambda: turns.commands()[before:] == ["done"])
            blocker.rollback()
        assert memberships(database, room) == 1, "the join applied while blocked"

        assert await retry_adds_one(database, turns, member, joiner_id, room) == 1
        assert len(turns.commands()) == before + 2, "the join was sent again without a retry"


async def other_write_is_first(root):
    async with room_and_joiner(root) as (database, turns, creator, member, joiner_id, room):
        await turns.quiet()
        before = len(turns.commands())
        turns.keep.touch()
        with closing(connect(database)) as blocker:
            blocker.execute("BEGIN IMMEDIATE")
            async with asyncio.TaskGroup() as calls:
                calls.create_task(
                    tool(creator, "create_room", name="First", error="command_outcome_unknown")
                )
                await turns.until(lambda: turns.commands()[before:] == ["running"])
                await tool(member, "join_room", room_id=room, error="command_outcome_unknown")
            # The caller has its answer, and the join still waits for its turn.
            assert turns.commands()[before:] == ["running", "waiting"]
            assert memberships(database, room) == 1, "the join applied while blocked"
            blocker.rollback()

        turns.keep.unlink()
        await turns.until(lambda: turns.commands()[before:] == ["done", "done"])
        assert memberships(database, room) == 2, "the join that was waiting did not apply"
        assert joins(database, room, joiner_id) == (1, 1, 1)

        assert await retry_adds_one(database, turns, member, joiner_id, room) == 1
        assert len(turns.commands()) == before + 3, "a command was sent again without a retry"


def test_a_join_blocked_on_a_slow_write_fails_cleanly_and_retries_once():
    with tempfile.TemporaryDirectory(prefix="tu-737-") as directory:
        asyncio.run(join_is_first(Path(directory)))


def test_a_join_behind_another_slow_write_may_apply_late_and_retries_once():
    with tempfile.TemporaryDirectory(prefix="tu-1036-") as directory:
        asyncio.run(other_write_is_first(Path(directory)))
