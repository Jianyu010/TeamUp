"""A stopped benchmark must not leave a descendant behind."""

import os
import subprocess
import sys
import time

from tests.scenarios.perf.__main__ import _spawn, _terminate

# The helper starts a grandchild, records its PID and exits, so the grandchild is
# no longer in the child's process tree when the runner stops it.
HELPER = """
import subprocess
import sys

marker = sys.argv[1]
grandchild = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"])
with open(marker, "w") as handle:
    handle.write(str(grandchild.pid))
"""


def _alive(pid):
    if os.name == "nt":
        listing = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
            capture_output=True,
            text=True,
            check=False,
        )
        return str(pid) in listing.stdout
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def test_stopping_a_benchmark_takes_its_grandchild_with_it(tmp_path):
    marker = tmp_path / "grandchild.pid"
    script = tmp_path / "helper.py"
    script.write_text(HELPER)
    log = tmp_path / "child.log"
    with log.open("wb") as handle:
        proc, job = _spawn([sys.executable, str(script), str(marker)], handle)
    proc.wait(timeout=60)
    pid = int(marker.read_text())
    assert _alive(pid), "the grandchild should be running before the stop"

    _terminate(proc, job)

    deadline = time.monotonic() + 30
    while time.monotonic() < deadline and _alive(pid):
        time.sleep(0.2)
    assert not _alive(pid), "a grandchild survived the stop"
