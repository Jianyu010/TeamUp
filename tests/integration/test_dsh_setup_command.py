"""`teamup-client dsh-setup`, the command that prepares DSH Desktop while TeamUp is stopped (#957, step 6).

docs/modules/joining.md, "Setting up DSH, and moving an old setup": the command finds DSH, chooses or creates the
installation, writes the private ``teamup-connection.json``, installs the plugin through DSH's own ``plugin add``
and says what is left to do. Everything that can refuse comes before the first change, a stop at any step names
the step and leaves what was there before working, and a second run ends in the same state.

The tests call ``teamup_client._dsh_setup.setup`` with a throwaway profile, a throwaway ``DSH_HOME`` and a stand-in
for DSH's command. The stand-in lies in a folder whose name contains a space, as the real place has, and is a
``.cmd`` on Windows that starts Python with the recording script, as the real ``dsh.cmd`` starts the app's own
command. ``PATH`` holds nothing but a trap, and the place to look is passed in, so the real DSH of this computer can
never be started. That the stand-in stands in for the real ``dsh plugin add`` is the one thing these tests don't
prove; the trial with the real DSH is separate.
"""

from __future__ import annotations

import json
import os
import secrets
import sys
from contextlib import contextmanager
from types import SimpleNamespace
from uuid import uuid4

import pytest
from teamup_client._config import ConfigError
from teamup_client._local import private_file
from test_loop import (
    Developer,
    available_port,
    private_data_dir,
    process,
    seed_accounts,
    tcp_is_ready,
    wait_for_start,
)
from test_member_origin_approval import configure, install

posix_only = pytest.mark.skipif(
    os.name != "posix", reason="this stop makes the DSH home unwritable with chmod, which native Windows has not"
)

RECORDER = """import json, os, sys
with open({log!r}, "a", encoding="utf-8") as stream:
    stream.write(json.dumps({{"argv": sys.argv[2:], "path": sys.argv[1], "dsh_home": os.environ.get("DSH_HOME")}}) + "\\n")
sys.exit(int(os.environ.get("STAND_IN_EXIT", "0")))
"""

# joining.md, "Setting up DSH": how the refusal reads on a Mac and on the other systems.
REFUSAL_RUNNING = (
    "Step 2: TeamUp is still running. Nothing was changed. In the TeamUp app choose Settings → Prepare for "
    "Update and wait for it to quit. If you started the Client yourself, stop it there. Then run the same "
    "command again."
    if sys.platform == "darwin"
    else "Step 2: TeamUp is still running. Nothing was changed. Stop the Client and run the same command again."
)
REFUSAL_STATIC = (
    "Step 2: The pinned chat uses a fixed binding and will get a new TeamUp identity. "
    "Setup cancelled. Nothing was changed."
)


def command():
    """The command under test. At the base it doesn't exist, and every case here fails."""
    from teamup_client import _dsh_setup

    return _dsh_setup.setup


def shared_entry(chat):
    """The shared MCP entry that pins one chat, as an old setup has it in ``cordis.patch.yml``: a
    list of entries, each with an id, a name and a config."""
    return (
        "- id: teamup\n"
        "  name: teamup\n"
        "  config:\n"
        "    command: /usr/bin/python3\n"
        "    args: ['-m', 'teamup_mcp.main']\n"
        "    env:\n"
        "      TEAMUP_SOCKET: /old/setup/client.sock\n"
        "      TEAMUP_BINDING_KEY: an-old-key\n"
        f"      TEAMUP_DSH_SESSION: {chat}\n"
    )


def stand_in_path(tmp_path):
    """Where the stand-in lies: a folder with a space in its name, as the real place has."""
    return tmp_path / "DeepSeek Harness" / "bin" / ("dsh.cmd" if os.name == "nt" else "dsh")


def write_stand_in(path, log):
    path.parent.mkdir(parents=True, exist_ok=True)
    recorder = path.parent / "recorder.py"
    recorder.write_text(RECORDER.format(log=str(log)), encoding="utf-8")
    if os.name == "nt":
        path.write_text(
            f'@echo off\r\n"{sys.executable}" "{recorder}" "%~f0" %*\r\nexit /b %ERRORLEVEL%\r\n', encoding="utf-8"
        )
    else:
        path.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{recorder}" "$0" "$@"\n', encoding="utf-8")
        path.chmod(0o755)
    return path


@contextmanager
def rig(socket_dir, tmp_path, monkeypatch, *, patch=None):
    """A throwaway profile without a started Client, a throwaway DSH_HOME and a stand-in for DSH's command."""
    port = available_port()
    dev = Developer(socket_dir, "alice", port)
    configure(dev, installs=[install("ordinary")])
    home = tmp_path / "dsh-home"
    (home / "profiles/desktop").mkdir(parents=True)
    patch_path = home / "profiles/desktop/cordis.patch.yml"
    if patch is not None:
        patch_path.write_text(patch, encoding="utf-8")
    archive = tmp_path / "teamup-dsh-plugin.zip"
    archive.write_bytes(b"PK\x03\x04 the plugin archive of this test")
    calls = tmp_path / "calls.jsonl"
    cli = write_stand_in(stand_in_path(tmp_path), calls)
    empty = tmp_path / "empty-bin"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))  # nothing on PATH can be a DSH of this computer
    monkeypatch.setenv("DSH_HOME", str(home))
    yield SimpleNamespace(
        dev=dev, port=port, root=socket_dir, profile=dev.config_path, home=home, patch_path=patch_path,
        archive=archive, cli=cli, calls_path=calls,
    )


def calls_of(rig):
    if not rig.calls_path.exists():
        return []
    return [json.loads(line) for line in rig.calls_path.read_text(encoding="utf-8").splitlines()]


def state(rig):
    """What the person has: the profile, the entries and the connection file."""
    connection = rig.home / "teamup-connection.json"
    return {
        "profile": rig.profile.read_bytes(),
        "patch": rig.patch_path.read_bytes() if rig.patch_path.exists() else None,
        "connection": connection.read_bytes() if connection.exists() else None,
    }


@contextmanager
def running_client(rig):
    """The Client of the throwaway profile, started against a throwaway Server."""
    db = private_data_dir(rig.root) / "server.db"
    seed_accounts(db, rig.dev)
    with process(
        "teamup_server.main", "server/src", ["--db", db, "--port", rig.port], rig.root / "server.log"
    ) as server:
        wait_for_start(lambda: tcp_is_ready(rig.port), server)
        with rig.dev.daemon():
            yield


def connection_of(rig):
    return json.loads((rig.home / "teamup-connection.json").read_text(encoding="utf-8"))


def dsh_local(rig):
    config = json.loads(rig.profile.read_text(encoding="utf-8"))
    return [item for item in config["installs"] if item["harness_instance_id"] == "dsh-local"]


def static_pin(rig, chat):
    """The profile gets a fixed binding for the pinned chat, as an old setup with a pin has it."""
    config = json.loads(rig.profile.read_text(encoding="utf-8"))
    config["bindings"].append({
        "harness_instance_id": "dsh", "session_key": chat, "harness": "dsh",
        "binding_key": secrets.token_urlsafe(32), "member_token": secrets.token_urlsafe(32),
    })
    rig.profile.write_text(json.dumps(config), encoding="utf-8")


def test_a_running_client_makes_the_command_refuse_and_change_nothing(socket_dir, tmp_path, monkeypatch):
    """TeamUp is still running: the command says so in the words of joining.md, names the way on,
    and leaves the profile, the connection file and the plugin alone."""
    setup = command()
    with rig(socket_dir, tmp_path, monkeypatch, patch=shared_entry(str(uuid4()))) as r:
        with running_client(r):
            before = state(r)
            with pytest.raises(ConfigError) as error:
                setup(r.profile, r.archive, bundled=r.cli)
            assert state(r) == before, "the refusal changed something"
        assert str(error.value) == REFUSAL_RUNNING
        assert not (r.home / "teamup-connection.json").exists()
        assert calls_of(r) == [], "the plugin was touched"


def test_the_same_command_succeeds_after_the_client_is_stopped(socket_dir, tmp_path, monkeypatch, capsys):
    """After the Client is stopped the same command goes through: the connection file names the
    socket and the key of the chosen installation, the plugin is added once, the person's entries
    stay, and the last line says what to do next."""
    setup = command()
    with rig(socket_dir, tmp_path, monkeypatch, patch=shared_entry(str(uuid4()))) as r:
        with running_client(r), pytest.raises(ConfigError):
            setup(r.profile, r.archive, bundled=r.cli)
        patch_before = r.patch_path.read_bytes()
        setup(r.profile, r.archive, bundled=r.cli)
        [entry] = dsh_local(r)
        assert connection_of(r) == {"socket_path": str(r.dev.socket_path), "binding_key": entry["binding_key"]}
        assert [call["argv"] for call in calls_of(r)] == [
            ["plugin", "--profile", "desktop", "add", str(r.archive.absolute())]
        ]
        assert [call["dsh_home"] for call in calls_of(r)] == [str(r.home)]
        assert r.patch_path.read_bytes() == patch_before
        printed = capsys.readouterr().out.splitlines()
        assert printed[-1] == "Start TeamUp again, then quit DeepSeek Harness completely and open it again."
        assert "You can delete the old shared MCP entry that sets TEAMUP_DSH_SESSION." in printed
        assert "The new dsh-local installation takes effect when the Client starts again." in printed


def test_the_stand_in_is_called_and_nothing_else(socket_dir, tmp_path, monkeypatch):
    """The place to look is passed in, and PATH holds one trap that records if it is ever started.
    The stand-in is called once, with the plugin archive; the trap is not called."""
    setup = command()
    with rig(socket_dir, tmp_path, monkeypatch, patch=shared_entry(str(uuid4()))) as r:
        trap_log = tmp_path / "trap.jsonl"
        trap = write_stand_in(tmp_path / "trap-bin" / ("dsh.cmd" if os.name == "nt" else "dsh"), trap_log)
        monkeypatch.setenv("PATH", str(trap.parent))
        setup(r.profile, r.archive, bundled=r.cli)
        assert [call["path"] for call in calls_of(r)] == [str(r.cli)]
        assert [call["argv"] for call in calls_of(r)] == [
            ["plugin", "--profile", "desktop", "add", str(r.archive.absolute())]
        ]
        assert not trap_log.exists(), "a command from PATH was started"


def test_a_missing_bundled_command_is_looked_up_on_the_path(socket_dir, tmp_path, monkeypatch):
    """Without the bundled place the command takes ``dsh`` from PATH, and still only that one."""
    setup = command()
    with rig(socket_dir, tmp_path, monkeypatch, patch=shared_entry(str(uuid4()))) as r:
        on_path = write_stand_in(tmp_path / "bin" / ("dsh.cmd" if os.name == "nt" else "dsh"), r.calls_path)
        monkeypatch.setenv("PATH", str(on_path.parent))
        setup(r.profile, r.archive, bundled=tmp_path / "no-such-place" / "dsh")
        assert [call["path"] for call in calls_of(r)] == [str(on_path)]
        assert connection_of(r)["socket_path"] == str(r.dev.socket_path)


def test_a_second_run_ends_in_the_same_state(socket_dir, tmp_path, monkeypatch):
    """D6: running it again changes nothing: the same profile, the same connection file, the same
    entries, and no second installation."""
    setup = command()
    with rig(socket_dir, tmp_path, monkeypatch, patch=shared_entry(str(uuid4()))) as r:
        setup(r.profile, r.archive, bundled=r.cli)
        first = state(r)
        setup(r.profile, r.archive, bundled=r.cli)
        assert state(r) == first
        assert len(dsh_local(r)) == 1
        assert connection_of(r)["binding_key"] == dsh_local(r)[0]["binding_key"]


def test_the_command_never_changes_the_persons_entries(socket_dir, tmp_path, monkeypatch):
    """D8: ``cordis.patch.yml`` is the person's file. The command reads it and leaves every byte,
    also next to another entry the person has there."""
    setup = command()
    text = shared_entry(str(uuid4())) + (
        "- id: teamup-old\n"
        "  name: teamup-old\n"
        "  config:\n"
        "    command: /usr/bin/python3\n"
        "    args: ['-m', 'teamup_mcp.main']\n"
    )
    with rig(socket_dir, tmp_path, monkeypatch, patch=text) as r:
        before = r.patch_path.read_bytes()
        setup(r.profile, r.archive, bundled=r.cli)
        assert r.patch_path.read_bytes() == before


def test_the_connection_file_is_private_and_no_value_is_printed(socket_dir, tmp_path, monkeypatch, capsys):
    """D10: only the person can read the connection file, and neither the socket path nor the key
    shows in anything the command printed."""
    setup = command()
    with rig(socket_dir, tmp_path, monkeypatch, patch=shared_entry(str(uuid4()))) as r:
        setup(r.profile, r.archive, bundled=r.cli)
        connection = connection_of(r)
        assert set(connection) == {"socket_path", "binding_key"}
        with os.fdopen(private_file(r.home / "teamup-connection.json"), "rb"):
            pass  # the Client's own check that only the person can read it
        printed = capsys.readouterr()
        for value in connection.values():
            assert value not in printed.out + printed.err, value
        assert printed.out.splitlines()[-1] == (
            "Start TeamUp again, then quit DeepSeek Harness completely and open it again."
        )


def test_a_missing_plugin_archive_refuses_before_any_change(socket_dir, tmp_path, monkeypatch):
    """The archive is looked for before anything is written: the refusal names it, and the profile
    has no new installation."""
    setup = command()
    with rig(socket_dir, tmp_path, monkeypatch, patch=shared_entry(str(uuid4()))) as r:
        before = state(r)
        r.archive.unlink()
        with pytest.raises(ConfigError) as error:
            setup(r.profile, r.archive, bundled=r.cli)
        assert str(error.value) == "Step 4: the DSH plugin archive is missing. Reinstall the TeamUp Client."
        assert state(r) == before
        assert dsh_local(r) == []


class _Answer:
    """A terminal that answers the command's question with one line."""

    def __init__(self, line):
        self.line = line

    def isatty(self):
        return True

    def readline(self):
        return self.line


@pytest.mark.parametrize(
    "answer, goes_on", [("y\n", True), ("n\n", False), ("\n", False)], ids=["y", "n", "an empty line"]
)
def test_the_question_about_a_fixed_binding_at_a_terminal(
    socket_dir, tmp_path, monkeypatch, capsys, answer, goes_on
):
    """A fixed binding behind the pin would get a new identity, so the command asks at a terminal.
    "y" goes on; "n" and an empty line leave everything as it was."""
    setup = command()
    chat = str(uuid4())
    with rig(socket_dir, tmp_path, monkeypatch, patch=shared_entry(chat)) as r:
        static_pin(r, chat)
        before = state(r)
        monkeypatch.setattr(sys, "stdin", _Answer(answer))
        if goes_on:
            setup(r.profile, r.archive, bundled=r.cli)
            assert connection_of(r)["socket_path"] == str(r.dev.socket_path)
            assert [call["argv"] for call in calls_of(r)] == [
                ["plugin", "--profile", "desktop", "add", str(r.archive.absolute())]
            ]
            assert "Continue? [y/N]" in capsys.readouterr().err
        else:
            with pytest.raises(ConfigError) as error:
                setup(r.profile, r.archive, bundled=r.cli)
            assert str(error.value) == REFUSAL_STATIC
            assert state(r) == before
            assert calls_of(r) == []
            assert "Continue? [y/N]" in capsys.readouterr().err


@pytest.mark.parametrize(
    "stop, step, runs_again",
    [
        ("no DSH profile", "Step 1:", True),
        ("no DSH command", "Step 1:", True),
        ("a running Client", "Step 2:", True),
        ("a fixed binding behind the pin, and no terminal", "Step 2:", False),
        pytest.param("a DSH home that cannot be written", "step 3:", True, marks=posix_only),
        ("a plugin add that fails", "step 4:", True),
    ],
)
def test_a_stop_at_each_step_names_the_step_and_keeps_what_worked(
    socket_dir, tmp_path, monkeypatch, stop, step, runs_again
):
    """D7: wherever the command stops, it names the step and nothing of the person's is left
    changed. Where the cause can be taken away, the same command then goes through. A fixed
    binding behind the pin stays as it is: only the person can decide at a terminal."""
    setup = command()
    chat = str(uuid4())
    with rig(socket_dir, tmp_path, monkeypatch, patch=shared_entry(chat)) as r:
        before = state(r)
        if stop == "no DSH profile":
            monkeypatch.setenv("DSH_HOME", str(tmp_path / "empty-home"))
            bundled, after = r.cli, lambda: monkeypatch.setenv("DSH_HOME", str(r.home))
        elif stop == "no DSH command":
            bundled, after = tmp_path / "no-such-place" / "dsh", lambda: None
        elif stop == "a running Client":
            client = running_client(r)
            client.__enter__()
            before = state(r)  # a started Client has its account in the profile
            bundled, after = r.cli, lambda: client.__exit__(None, None, None)
        elif stop == "a fixed binding behind the pin, and no terminal":
            static_pin(r, chat)
            before = state(r)
            bundled, after = r.cli, lambda: None
        elif stop == "a DSH home that cannot be written":
            r.home.chmod(0o500)
            bundled, after = r.cli, lambda: r.home.chmod(0o700)
        else:
            monkeypatch.setenv("STAND_IN_EXIT", "1")
            bundled, after = r.cli, lambda: monkeypatch.delenv("STAND_IN_EXIT")

        with pytest.raises(ConfigError) as error:
            setup(r.profile, r.archive, bundled=bundled)
        assert str(error.value).startswith(step) or step in str(error.value), str(error.value)
        assert state(r) == before, "the stop left something changed"
        assert len(calls_of(r)) == (1 if step == "step 4:" else 0)

        after()
        if runs_again:
            setup(r.profile, r.archive, bundled=r.cli)  # what worked before still works
            assert connection_of(r)["socket_path"] == str(r.dev.socket_path)
            assert len(dsh_local(r)) == 1
