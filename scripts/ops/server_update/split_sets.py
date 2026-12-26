"""Main database files and sidecars that a recovery left apart and that may belong together."""

import os
import shlex
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from scripts.ops.snapshot_sqlite import entry_mode

from .host import MAIN, has_content, is_recorded_set

WRITES = ("-wal", "-journal")
PARTIAL = "aside.partial"
ORIGINAL = "original.sqlite3"  # beside MAIN: a live sidecar not compared with its copy yet
_FROM_SNAPSHOT = ("quiesced.sqlite3", "restore.sqlite3", "restore.partial.sqlite3")
_MAGIC = b"SQLite format 3\0"
_WAL_MAGIC = (b"\x37\x7f\x06\x82", b"\x37\x7f\x06\x83")
_JOURNAL_MAGIC = bytes.fromhex("d9d505f920a163d7")
_COMPARE = Path(__file__).with_name("compare_copies.py")


@dataclass(frozen=True)
class Split:
    """Sidecars with content and no main file known to be theirs, one tuple for each place."""

    alone: tuple[tuple[Path, ...], ...]
    mains: tuple[Path, ...]


def split_sets(
    directory: Path, live: Path, *, restored: bool, live_known: bool = True
) -> Split:
    """Look at every file of the job and at the live place, whatever left it there.

    Each main file of another place is a candidate, except those that the recovery
    made from the snapshot. ``restored`` says that the live one is such a file, and
    ``live_known`` that nobody else can have put it beside the live sidecars.
    """
    files = _files(directory)
    sidecars = [Path(f"{live}{suffix}") for suffix in WRITES]
    sidecars += [path for suffix in WRITES for path in files if path.name.endswith(suffix)]
    alone: dict[str, list[Path]] = {}
    for path in sidecars:
        main = str(path).rpartition("-")[0]
        if not has_content(path) or _is_copy(path, directory, live):
            continue
        beside = Path(main)
        if beside == live:
            known = live_known
        elif beside == directory / PARTIAL / MAIN:
            known = True  # copied while its original stood beside this main file
        else:
            known = entry_mode(beside) is not None and is_recorded_set(
                beside, path.name.removeprefix(beside.name)
            )
        if not known or not _fits(beside, path):
            alone.setdefault(main, []).append(path)
    mains: dict[tuple[int, int], Path] = {}
    for path in [*files, *([] if restored else [live])]:
        if has_content(path) and (path == live or _is_main(path)):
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


def _is_main(path: Path) -> bool:
    if path.suffix == ".sqlite3":
        return True
    with path.open("rb") as file:
        return file.read(len(_MAGIC)) == _MAGIC


def _fits(main: Path, sidecar: Path) -> bool:
    """Whether a main file is there and nothing in the two files speaks against it."""
    if not has_content(main):
        return False
    with main.open("rb") as file:
        header = file.read(100)
    with sidecar.open("rb") as file:
        start = file.read(32)
    if len(header) < 100 or not header.startswith(_MAGIC):
        return False
    if start[:4] in _WAL_MAGIC:
        if header[18:20] != b"\2\2":  # a database that is not in WAL mode
            return False
        stated = start[8:12]
    elif start.startswith(_JOURNAL_MAGIC):
        stated = start[24:28]
    else:
        return True
    size = int.from_bytes(header[16:18], "big")
    return int.from_bytes(stated, "big") == (65536 if size == 1 else size)


def _is_copy(path: Path, directory: Path, live: Path) -> bool:
    """Whether a stopped run was copying it, so that the same content has a place already."""
    moved = directory / PARTIAL / MAIN
    if path.parent == moved.parent and path.name.startswith(ORIGINAL):
        copy = Path(f"{moved}{path.name.removeprefix(ORIGINAL)}")
        return is_beginning(path, copy) and is_beginning(copy, path)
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


def describe_split(
    split: Split, directory: Path, live: Path, report: Callable[[str], None]
) -> None:
    for sidecars in split.alone:
        names = ", ".join(map(str, sidecars))
        report(f"Not known to belong to a main database file beside them: {names}")
        report("They can hold the last writes of the candidate or of another program. Keep them.")
        if not split.mains:
            report(
                f"No main file was found that they can belong to. Looked at {live} and for files in"
                f" {directory} that end in .sqlite3 or begin like an SQLite database."
                " Empty files do not count, nor does what was made from the snapshot."
                " If you moved one away, copy"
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
