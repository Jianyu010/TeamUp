"""Compare two copies of a database, without and with sidecars; needs only the standard library.

``restore-by-hand`` prints the command that makes the copies and runs this file.
It prints names, counts and times, and no other content.
"""

import sqlite3
import sys
from contextlib import closing
from pathlib import Path

_LATEST = "messages, latest created_at"


def _look(database: Path) -> dict[str, object]:
    if not database.is_file() or database.stat().st_size == 0:
        raise sqlite3.DatabaseError("it is missing or empty")
    # Never create a file. Read-only is not enough to undo what a journal holds.
    with closing(sqlite3.connect(f"{database.absolute().as_uri()}?mode=rw", uri=True)) as connection:
        problem = connection.execute("PRAGMA integrity_check").fetchone()[0]
        if problem != "ok":
            raise sqlite3.DatabaseError("the integrity check failed")
        tables = connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        found = {}
        for (table,) in tables:
            name = '"' + table.replace('"', '""') + '"'
            found[f"{table}, rows"] = connection.execute(f"SELECT count(*) FROM {name}").fetchone()[0]
        if "messages, rows" in found:
            columns = [row[1] for row in connection.execute("PRAGMA table_info(messages)")]
            if "created_at" in columns:
                query = "SELECT max(created_at) FROM messages"
                found[_LATEST] = connection.execute(query).fetchone()[0]
        return found


def main(directory: Path) -> int:
    found = {}
    for name in ("alone", "together"):
        try:
            found[name] = _look(directory / f"{name}.sqlite3")
            print(f"{name}: ok")
        except (sqlite3.Error, OSError) as error:
            reason = getattr(error, "strerror", None) or error  # without the path
            print(f"{name}: this copy is damaged or cannot be read ({reason}).")
    if len(found) < 2:
        print("The files may not belong together. Keep every original file.")
        return 1
    alone, together = found["alone"], found["together"]
    for key in sorted({*alone, *together}):
        if key == _LATEST or alone.get(key) != together.get(key):
            print(f"{key}: {alone.get(key, 'none')} alone, {together.get(key, 'none')} together")
    print("End of the differences. They do not prove that the files belong together.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(Path(sys.argv[1])))
