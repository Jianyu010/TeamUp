"""Main database files and sidecars that a recovery left apart and that may belong together."""

import os
import shlex
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from scripts.ops.snapshot_sqlite import entry_mode

from .host import has_content

WRITES = ("-wal", "-journal")
MAIN = "database.sqlite3"
PARTIAL = "aside.partial"
_FROM_SNAPSHOT = ("quiesced.sqlite3", "restore.sqlite3", "restore.partial.sqlite3")
_COMPARE = Path(__file__).with_name("compare_copies.py")


@dataclass(frozen=True)
class Split:
    """Sidecars with content that have no main file beside them, one tuple for each place."""

    alone: tuple[tuple[Path, ...], ...]
    mains: tuple[Path, ...]


def split_sets(directory: Path, live: Path, *, restored: bool) -> Split:
    """Look at every file of the job and at the live place, whatever left it there.

    Each main file of another place is a candidate, except those that the recovery
    made from the snapshot. ``restored`` says that the live one is such a file.
    """
    files = _files(directory)
    sidecars = [Path(f"{live}{suffix}") for suffix in WRITES]
    sidecars += [path for suffix in WRITES for path in files if path.name.endswith(suffix)]
    alone: dict[str, list[Path]] = {}
    for path in sidecars:
        main = str(path).rpartition("-")[0]
        if entry_mode(Path(main)) is None and has_content(path) and not _is_copy(path, directory, live):
            alone.setdefault(main, []).append(path)
    mains: dict[tuple[int, int], Path] = {}
    for path in [*files, *([] if restored else [live])]:
        if (path == live or path.suffix == ".sqlite3") and entry_mode(path) is not None:
            entry = path.lstat()  # one file can have a live and a displaced name
            mains.setdefault((entry.st_dev, entry.st_ino), path)
    return Split(tuple(map(tuple, alone.values())), tuple(mains.values()) if alone else ())


def _files(directory: Path) -> list[Path]:
    """Without the copies of a check, and without the snapshot and what is made from it."""
    def refuse(error: OSError) -> None:
        raise error  # a directory that cannot be read is not an empty one

    if entry_mode(directory) is None:
        return []
    found = []
    for place, folders, names in os.walk(directory, onerror=refuse):
        if Path(place) == directory:
            folders[:] = [name for name in folders if not name.startswith(("check.", ".teamup-"))]
            names = [name for name in names if name not in _FROM_SNAPSHOT]
        folders.sort()
        found += [Path(place, name) for name in sorted(names)]
    return found


def _is_copy(path: Path, directory: Path, live: Path) -> bool:
    """Whether a stopped run was copying it, so that the same content has a place already."""
    moved = directory / PARTIAL / MAIN
    if path.parent == moved.parent:
        return is_beginning(path, Path(f"{live}{path.name.removeprefix(MAIN)}"))
    if path.parent != live.parent or entry_mode(moved) is None:
        return False
    copy = Path(f"{moved}{path.name.removeprefix(live.name)}")  # beside its main file
    return is_beginning(path, copy) and is_beginning(copy, path)


def is_beginning(copy: Path, original: Path) -> bool:
    if entry_mode(original) is None or original.lstat().st_size < copy.lstat().st_size:
        return False
    with copy.open("rb") as first, original.open("rb") as second:
        while chunk := first.read(1024 * 1024):
            if second.read(len(chunk)) != chunk:
                return False
    return True


def describe_split(split: Split, directory: Path, report: Callable[[str], None]) -> None:
    for sidecars in split.alone:
        names = ", ".join(map(str, sidecars))
        report(f"Without a main database file beside them: {names}")
        report("They can hold the last writes of the candidate or of another program. Keep them.")
        if not split.mains:
            report(
                "There is no main file here that they can belong to. If you moved one away, copy"
                " it and them to a new directory, under matching names, and look at the copies."
                " After that, acknowledge-recovery needs --files-checked."
            )
        for main in split.mains:
            report(f"These files may belong together: {main}, {names}")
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


def _check_command(main: Path, sidecars: tuple[Path, ...], directory: Path) -> str:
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
