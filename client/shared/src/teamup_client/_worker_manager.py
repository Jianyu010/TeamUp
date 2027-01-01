"""The worker manager of the one normal Client, step 1 (#993).

docs/modules/managed-workers.md, "Workers inside the one normal Client (#993)":
step 1 adds the idle manager and its read-only status. Without a permission and
without the option the manager starts no process, no thread and no timer, creates
no file for idle operation, and holds nothing about a room or a permission.
Later steps give it the work.
"""

import secrets
import sys

# "Bounded waits": the most a caller waits for `running`, the status or `reserve`.
# The deadlines of the worker part live in this one place.
STATUS_WAIT_SECONDS = 1


def platform_supported(platform: str | None = None) -> bool:
    """Whether a managed worker is supported by the platform ("Platforms").

    macOS and WSL2 (Linux) support one; native Windows has no worker supervisor.
    Nothing is refused on WSL2 for being WSL2.
    """
    return (sys.platform if platform is None else platform) != "win32"


class WorkerManager:
    """One for each Client. In step 1 it has an identity and a status, nothing else."""

    def __init__(self) -> None:
        # New at every start of the Client, the same until it ends, whatever happens in rooms.
        self.manager_id = secrets.token_hex(16)

    def status(self) -> dict:
        """What `teamup-client workers status` answers in step 1 ("Seeing the manager").

        The status never shows a room or a permission as something the manager holds.
        """
        return {
            "manager": True,
            "manager_id": self.manager_id,
            "platform": sys.platform,
            "supported": platform_supported(),
            # The manager of step 1 starts nothing, so none of its turns runs.
            "running_turns": 0,
        }
