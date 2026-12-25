"""Enter the installed WSL Client runtime through the existing desktop launcher."""

import argparse
import os
import sys
from pathlib import Path

# Exit statuses that name a reason the desktop window may show (#858).
HOME_UNKNOWN = 82
RUNTIME_MISSING = 83


class BridgeError(Exception):
    def __init__(self, message, status):
        super().__init__(message)
        self.status = status


def absolute_path(value):
    if value.startswith("~"):
        # Stays as typed when the user has no home; the entry of an account can
        # also name a directory that was never created.
        home = os.path.expanduser(value.split("/", 1)[0])
        if not os.path.isabs(home) or not os.path.isdir(home):
            raise BridgeError(
                "TeamUp could not find the home directory of the WSL user, which holds its "
                "runtime and profile. Create it, or use absolute WSL paths.",
                HOME_UNKNOWN,
            )
    path = Path(os.path.expanduser(value))
    if not path.is_absolute():
        raise ValueError("TeamUp runtime and profile paths must be absolute WSL paths.")
    return path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("launcher", "runtime", "config", "state-dir"):
        parser.add_argument(f"--{name}", required=True)
    parser.add_argument("--settings", action="store_true")
    parser.add_argument("--ssh-provider")
    args = parser.parse_args()
    if args.settings and not args.ssh_provider:
        parser.error("--settings requires --ssh-provider")
    try:
        runtime = absolute_path(args.runtime)
        launcher = absolute_path(args.launcher)
        profile = absolute_path(args.config)
        state = absolute_path(args.state_dir)
        python, client = runtime / "python", runtime / "teamup-client"
        if not all(
            path.is_file() and os.access(path, os.X_OK) for path in (python, client)
        ):
            raise BridgeError(
                "Install the TeamUp Client runtime in WSL before opening TeamUp.",
                RUNTIME_MISSING,
            )
        extra = ["--ssh-provider", str(absolute_path(args.ssh_provider))] if args.ssh_provider else []
        if args.settings:
            os.execv(python, [str(python), "-IB", "-m", "teamup_client.settings", extra[1]])
        os.execv(
            python,
            [
                str(python),
                "-I",
                str(launcher),
                "--config",
                str(profile),
                "--client",
                str(client),
                "--state-dir",
                str(state),
                *extra,
            ],
        )
    except BridgeError as error:
        print(str(error), file=sys.stderr)
        return error.status
    except (OSError, ValueError) as error:
        print(str(error), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
