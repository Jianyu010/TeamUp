"""Run the fast contributor checks or add the model-free PR test suites."""

import argparse
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def commands(full: bool) -> list[list[str]]:
    checks = [["ruff", "check", "."], ["mypy"], ["pytest", "-q", "tests/test_boundaries.py"]]
    if full:
        for suite in (
            "tests/server tests/client/shared tests/scripts/ci --cov",
            "tests/integration tests/plugin/mcp tests/client/windows-wsl tests/scripts/ops",
            "tests/system",
            "tests/contract",
            "tests/install",
        ):
            checks.append(["pytest", "-q", "-m", "not macos", *suite.split()])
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
