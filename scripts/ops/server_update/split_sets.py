"""Main database files and sidecars that a recovery left apart and that may belong together."""

import shlex
import sys
from collections.abc import Callable
from pathlib import Path

from scripts.ops.snapshot_sqlite import entry_mode

from .host import has_content

WRITES = ("-wal", "-journal")
MAIN = "database.sqlite3"
PARTIAL = "aside.partial"
_COMPARE = Path(__file__).with_name("compare_copies.py")


def split_sets(
    directory: Path, *, live: Path | None = None, live_apart: bool = False
) -> list[tuple[Path, list[Path]]]:
    """Each main file that was set aside, with sidecars that have none; from the files alone.

    ``live_apart`` says that the live main file will be set aside.
    """
    try:
        names = sorted(path.name for path in directory.iterdir())
    except FileNotFoundError:
        return []
    asides = [directory / name / MAIN for name in names if name.startswith("set-aside-")]
    mains = [path for path in (*asides, directory / PARTIAL / MAIN) if entry_mode(path) is not None]
    holders = [directory / "displaced.sqlite3", *asides]
    if live is not None:
        holders.insert(0, live)
        if live_apart:
            mains.append(live)
    alone = [
        [path for path in (Path(f"{main}{suffix}") for suffix in WRITES) if has_content(path)]
        for main in holders if entry_mode(main) is None
    ]
    return [(main, sidecars) for sidecars in alone if sidecars for main in mains]


def describe_split(
    split: list[tuple[Path, list[Path]]], directory: Path, report: Callable[[str], None]
) -> None:
    for main, sidecars in split:
        report(f"These files may belong together: {', '.join(map(str, (main, *sidecars)))}")
        report(
            "Delete none of them, and do not open one alone, before this check. The main"
            " file alone can look complete without the last writes. The check works on"
            " copies and leaves them in a new directory. Run it in a shell:"
        )
        report(_check_command(main, sidecars, directory))
        report(
            "The check cannot prove that the files belong together. Files that do not can also"
            ' give "ok" and more rows, while other rows are lost. Compare the two copies,'
            " alone.sqlite3 and together.sqlite3: look for rows that you know, and at the times"
            " of the last messages in each. Open only copies, and keep all the original files."
            " After the check, acknowledge-recovery needs --files-checked."
        )


def _check_command(main: Path, sidecars: list[Path], directory: Path) -> str:
    copies = [(main, "alone.sqlite3"), (main, "together.sqlite3")]
    copies += [(path, f"together.sqlite3-{path.name.rpartition('-')[2]}") for path in sidecars]
    steps = [
        "umask 077",
        f"d=$(mktemp -d {shlex.quote(f'{directory}/check.XXXXXX')})",
        *(f'cp {shlex.quote(str(path))} "$d/{name}"' for path, name in copies),
        'echo "$d"',
        f'{shlex.quote(sys.executable)} -I {shlex.quote(str(_COMPARE))} "$d"',
    ]
    return f"({' && '.join(steps)})"
