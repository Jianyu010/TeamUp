"""Enter the installed WSL Client runtime through the existing desktop launcher."""

import argparse
import os
import sys
from pathlib import Path


def absolute_path(value):
    # Leaves a path with an unknown home as typed, so the check below refuses it.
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
            raise ValueError(
                "Install the TeamUp Client runtime in WSL before opening TeamUp."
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
    except (OSError, ValueError) as error:
        print(str(error), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
