"""What a SQLite file looks like inside, to compare an updated file with a new one."""

import re
import sqlite3
from contextlib import closing


def schema(path):
    """Every table with its columns and constraints, every index, trigger and view, as lines."""
    lines = set()
    with closing(sqlite3.connect(path)) as db:
        for pragma in ("user_version", "application_id"):
            lines.add(f"{pragma} {db.execute(f'PRAGMA {pragma}').fetchone()[0]}")
        for kind, name, sql in db.execute("SELECT type, name, sql FROM sqlite_master WHERE sql IS NOT NULL"):
            sql = " ".join(re.sub(r"--.*", "", sql).split())
            if kind != "table" or sql.startswith("CREATE VIRTUAL"):
                lines.add(f"{kind} {name}: {sql}")
                continue
            body, end = sql[sql.index("(") + 1:sql.rindex(")")], sql[sql.rindex(")") + 1:]
            lines.add(f"table {name}{end}")
            lines.update(f"table {name}: {part}" for part in parts(body))
    return lines


def parts(body):
    """The columns and constraints of a table: split at the commas outside brackets and quotes."""
    depth, quoted, found = 0, False, [""]
    for char in body:
        quoted ^= char == "'"
        depth += 0 if quoted else (char == "(") - (char == ")")
        if char == "," and not depth and not quoted:
            found.append("")
        else:
            found[-1] += char
    return [part.strip() for part in found]
