"""Run the fast contributor checks or add the model-free PR test suites."""

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


# The operations tests 3 · Windows UT runs. The other files under tests/scripts/ops, and
# tests/client/windows-wsl, test POSIX-only tools; some cannot even be imported on Windows.
WINDOWS_OPS = (
    "tests/scripts/ops/test_check_windows_migration.py",
    "tests/scripts/ops/test_dispatch_backup.py",
    "tests/scripts/ops/test_restore_backup.py",
    "tests/scripts/ops/test_restore_ledger.py",
    "tests/scripts/ops/test_snapshot_sqlite.py",
)


def _operations(platform: str) -> list[str]:
    """The operations and WSL desktop tests, as 3 · Linux UT or 3 · Windows UT runs them."""
    if platform != "win32":
        return ["tests/client/windows-wsl", "tests/scripts/ops"]
    policy = json.loads((ROOT / ".github/ci/policy.json").read_text(encoding="utf-8"))
    listed = [
        f"--deselect={node}"
        for node in policy["windows_exclusions"]["pytest"]
        if node.split("::", 1)[0] in WINDOWS_OPS
    ]
    return [*WINDOWS_OPS, *listed]


def commands(full: bool, platform: str = sys.platform) -> list[list[str]]:
    checks = [["ruff", "check", "."], ["mypy"], ["pytest", "-q", "tests/test_boundaries.py"]]
    if full:
        for suite in (
            # The Linux unit jobs in one command, so --cov applies the minimum to all of it.
            ["tests/server", "tests/client/shared", "tests/scripts/ci", *_operations(platform), "--cov"],
            ["tests/integration", "tests/plugin/mcp"],
            ["tests/system"],
            ["tests/contract"],
            ["tests/install"],
        ):
            checks.append(["pytest", "-q", "-m", "not macos", *suite])
    return checks


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--full", action="store_true", help="also run the PR test suites")
    full = parser.parse_args().full
    env = os.environ.copy()
    # macOS user temp paths can exceed AF_UNIX limits in nested pytest fixtures.
    if full and sys.platform == "darwin":
        env["TMPDIR"] = "/tmp"
    for args in commands(full):
        print("+", *args, flush=True)
        result = subprocess.run([sys.executable, "-m", *args], check=False, cwd=ROOT, env=env)
        if result.returncode:
            return result.returncode
    return 0


if __name__ == "__main__":
    sys.exit(main())
