"""Read-only pre-install check for recorded private archive paths (#492).

Run with the current release before installing a Windows build that enforces
owner-only storage. It never prints a path and never writes the database.
"""

import argparse
import json
import sqlite3
from pathlib import Path


def _size(path: Path) -> int | None:
    """The size of a file, or None only when Windows says it is not found (#844).

    A link is there even if its target is not; then the size is an error.
    ``private_paths.name_is_absent`` holds the rule; the release that runs this
    check may not have it. Windows raises ``FileNotFoundError`` for further
    errors too, so there the number decides.
    """
    try:
        path.lstat()
    except FileNotFoundError as failure:
        if getattr(failure, "winerror", 2) in (2, 3):
            return None
        raise
    return path.stat().st_size


def check(database: Path) -> dict:
    database = database.resolve()
    if database.stat().st_size == 0:
        return {"status": "database_uninitialized"}
    journal = Path(str(database) + "-journal")
    try:
        if _size(journal) is not None:
            return {"status": "inconclusive_journal"}
    except OSError:
        return {"status": "inconclusive_journal"}
    wal = Path(str(database) + "-wal")
    try:
        if _size(wal):
            return {"status": "inconclusive_wal"}
    except OSError:
        return {"status": "inconclusive_wal"}
    uri = database.as_uri() + "?mode=ro"
    with sqlite3.connect(uri, uri=True) as connection:
        names = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        if not {"rooms", "members"} <= names:
            return {"status": "unknown_schema"}
        if "private_room_archives" not in names:
            return {"status": "ok", "recorded_archive_paths": 0}
        count = connection.execute(
            "SELECT COUNT(*) FROM private_room_archives WHERE artifact_path IS NOT NULL"
        ).fetchone()[0]
    if count:
        return {"status": "migration_blocked", "recorded_archive_paths": count}
    return {"status": "ok", "recorded_archive_paths": 0}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True, type=Path)
    args = parser.parse_args()
    if not args.db.is_file():
        parser.error("--db must point to an existing TeamUp database")
    try:
        result = check(args.db)
    except sqlite3.Error:
        print(json.dumps({"status": "unavailable"}))
        return 2
    print(json.dumps(result, sort_keys=True))
    if result["status"] == "migration_blocked":
        return 3
    if result["status"] not in ("ok", "migration_blocked"):
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
