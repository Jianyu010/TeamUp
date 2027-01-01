"""The worker manager of the one normal Client, step 1 (#993).

docs/modules/managed-workers.md, "Workers inside the one normal Client (#993)":
step 1 adds the idle manager and its read-only status. Without a permission and
without the option the manager starts no process, no thread and no timer, creates
no file for idle operation, and holds nothing about a room or a permission.
Later steps give it the work.
"""

import secrets
import sqlite3
import sys

from .ipc import ClientError

# "Bounded waits": the most a caller waits for `running`, the status or `reserve`.
# The deadlines of the worker part live in this one place.
STATUS_WAIT_SECONDS = 1

# What a read of the number of running turns can fail with.
_READ_FAILURES = (sqlite3.Error, OSError, ValueError, TypeError, AttributeError)


def platform_supported(platform: str | None = None) -> bool:
    """Whether a managed worker is supported by the platform ("Platforms").

    macOS and WSL2 (Linux) support one; native Windows has no worker supervisor.
    Nothing is refused on WSL2 for being WSL2.
    """
    return (sys.platform if platform is None else platform) != "win32"


class WorkerManager:
    """One for each Client. In step 1 it has an identity and a status, nothing else."""

    def __init__(self, running_turns=None) -> None:
        # New at every start of the Client, the same until it ends, whatever happens in rooms.
        self.manager_id = secrets.token_hex(16)
        # What reads how many worker turns run in this Client. The composition root sets it
        # to today's Supervisor; None is a Client without a worker part, where no turn runs.
        self.running_turns = running_turns

    def status(self) -> dict:
        """What `teamup-client workers status` answers in step 1 ("Seeing the manager").

        The status never shows a room or a permission as something the manager holds.
        """
        return {
            "manager": True,
            "manager_id": self.manager_id,
            "platform": sys.platform,
            "supported": platform_supported(),
            "running_turns": self._running(),
        }

    def _running(self) -> int:
        """How many worker turns run in this Client, or unavailable when it cannot be read."""
        if self.running_turns is None:
            return 0
        try:
            count = self.running_turns()
        except _READ_FAILURES:
            # Whatever the read fails with, the owner is told rather than shown a zero.
            count = None
        if type(count) is not int or count < 0:
            # "An unanswered status is unavailable, never a count of zero."
            raise ClientError(
                "worker_manager_unavailable",
                "The worker manager cannot read how many worker turns are running.",
            )
        return count
