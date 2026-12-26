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


class HomeError(BridgeError):
    def __init__(self):
        super().__init__(
            "TeamUp could not find the home directory of the WSL user, which holds its "
            "runtime and profile. Create it, or use absolute WSL paths.",
            HOME_UNKNOWN,
        )


def no_home(value):
    """Whether ``value`` is below a home that is only the root or does not exist."""
    home = os.path.expanduser(value.split("/", 1)[0])
    return value.startswith("~") and (home == "/" or not os.path.isdir(home))


def absolute_path(value):
    path = Path(os.path.expanduser(value))
    if not path.is_absolute():
        if value.startswith("~"):
            raise HomeError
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
            # The runtime must be there already. The launcher can create a home
            # that is missing for the profile and the state directory.
            if no_home(args.runtime):
                raise HomeError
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
