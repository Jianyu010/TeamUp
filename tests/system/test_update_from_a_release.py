"""An update from a published release: its database goes on under the code of this checkout (#1065).

A new database runs every migration step, so a test that starts with one can't see a step that an
existing database misses. Here the release's own code makes the database, over HTTP: nothing is
imitated by hand, and nothing is stored in the repository.

After a release, add its commit to ``RELEASES``. It stays there for as long as people may update
from it directly.
"""

import re
import sqlite3
import subprocess
from contextlib import closing
from unittest.mock import patch

import _stack
import pytest
from _stack import Server, clean_env, command

from tests._env import PROCESS_START_TIMEOUT
from tests._old_release import V0_5_3, server_paths, unpack
from tests._private import private_data_dir

RELEASES = {"v0.5.3": V0_5_3}

# What may stay different between an updated database and a new one: the line that the failing test
# prints, and the reason. The order of the columns is no difference, because an added one comes last.
INTENDED = {"v0.5.3": {}}


@pytest.fixture(scope="module", params=RELEASES)
def release(request, tmp_path_factory):
    """The name of a release, and its own Server code."""
    return request.param, server_paths(unpack(RELEASES[request.param], tmp_path_factory.mktemp("release")))


@pytest.fixture
def released(release):
    """While it is entered, every Server command runs the code of the release."""
    name, paths = release
    module, _ = _stack.SOURCES["server"]

    def enter():
        return patch.dict(_stack.SOURCES, {"server": (module, paths)})

    with enter():
        (python, *_), env = command("server")
    loaded = subprocess.run(
        [python, "-c", "import teamup_core, teamup_server; print(teamup_core.__file__, teamup_server.__file__)"],
        env=clean_env() | env, capture_output=True, text=True, timeout=PROCESS_START_TIMEOUT, check=True,
    ).stdout
    assert all(str(path) in loaded for path in paths), f"not the code of {name}: {loaded}"
    return enter


def inbox(api, member, **params):
    return api.call("GET", "/v1/inbox", member.token, params=params)["events"]


def texts(rows):
    return [row["text"] for row in rows]


def use(api, lead, peer, room, word):
    """What people do all day: a message with and without a mention, and reading both."""
    before = len(api.history(lead, room))
    api.send(lead, room, f"{word}, everyone")
    api.send(lead, room, f"{word}, peer", mention=peer.member_id)
    assert texts(api.history(peer, room))[before:] == [f"{word}, everyone", f"{word}, peer"]
    assert texts(event["message"] for event in inbox(api, peer))[-2:] == [f"{word}, everyone", f"{word}, peer"]


def test_people_go_on_after_the_update_and_after_a_way_back(ws, released):
    server = Server(ws, {})
    with released():
        server.start()
        key = server.account_key("owner")
        with closing(server.api()) as api:
            lead, peer = (api.enroll(key, role, session=role) for role in ("Lead", "Peer"))
            room, done, later = (api.create_room(lead, name) for name in ("Work", "Done", "Later"))
            for place in (room, done, later):
                api.read_and_ack_board(lead, place)
                api.join(peer, place)
                api.read_and_ack_board(peer, place)
                api.send(lead, place, "old, peer", mention=peer.member_id)
            use(api, lead, peer, room, "old")
            history = texts(api.history(peer, room))
        server.stop()

    server.start()
    with closing(server.api()) as api:
        assert texts(api.history(peer, room)) == history
        # Nobody knows whether a chat has taken an old mention (#1026). A new one was not taken.
        assert [event["message"]["text"] for event in inbox(api, peer, unprocessed=True, wake_settlement=True)
                if event["message"]["room_id"] == room] == ["old, peer", "old, peer"]
        api.send(lead, room, "new, peer", mention=peer.member_id)
        assert [event["wake_taken"] for event in inbox(api, peer, unprocessed=True, wake_settlement=True)
                if event["message"]["room_id"] == room] == [None, None, False]
        use(api, lead, peer, room, "new")
        api.call("POST", f"/v1/rooms/{done}/archive", lead.token)
    server.restart()
    with closing(server.api()) as api:
        use(api, lead, peer, room, "restarted")
        history = texts(api.history(peer, room))
    server.stop()

    # The update is taken back, and this time the database stays.
    with released():
        server.start()
        with closing(server.api()) as api:
            assert texts(api.history(peer, room)) == history
            use(api, lead, peer, room, "back")
            api.call("POST", f"/v1/rooms/{later}/archive", lead.token)
        server.stop()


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


def test_an_updated_database_has_the_schema_of_a_new_one(ws, release, released):
    name, _ = release
    # On Windows a private folder takes one new database only, so each Server has a folder of its own.
    updated, new = (Server(ws, {}, db=private_data_dir(ws.root, kind) / f"{kind}.db") for kind in ("updated", "new"))
    with released():
        updated.start().stop()
    for server in (updated, new):
        server.start().stop()
    updated, new = schema(updated.db), schema(new.db)
    assert any(line.startswith("table messages: ") for line in new), "the schema was not read"
    differences = {f"missing after the update: {line}" for line in new - updated}
    differences |= {f"only after the update: {line}" for line in updated - new}
    assert not differences - set(INTENDED[name]), (
        f"A database of {name} differs from a new one after the update. Does a migration step skip "
        "existing databases? If a difference is meant to stay, name it in INTENDED with the reason.\n"
        + "\n".join(sorted(differences - set(INTENDED[name])))
    )
    assert not set(INTENDED[name]) - differences, "INTENDED names a difference that is gone"
