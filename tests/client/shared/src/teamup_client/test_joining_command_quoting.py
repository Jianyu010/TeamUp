"""The quoting of a command that an answer gives the person (#957, step 3; Loop Lab msg-75108).

`_joining._command` writes the one command a person is told to run. A wrong quote makes the
person run something else, so the words are read back with the rules of the shell the command
is written for: sh on macOS and Linux, PowerShell on Windows.
"""

import os
import shlex
import sys
from pathlib import Path

import pytest
from teamup_client import _joining

CHAT = "6f1c9b3e-0f2a-4a8e-9c3d-2b7a1d5e4c60"
PROFILES = [
    "plain",
    "with space",
    "with'apostrophe",
    "with ’typographic’ marks",
    'with "double" marks',
    "with space and ' both",
    "with\\backslash",
]
ACTIONS = [
    ("login", ()),
    ("sessions", ("approve", "ordinary", CHAT)),
    ("sessions", ("release", "it's alice", CHAT)),
    ("sessions", ("approve", "ordinary", "-starts-with-a-dash")),
]


def client_words():
    """The words that start a command of the running Client."""
    python = Path(sys.executable).absolute()
    entry = python.with_name("teamup-client.exe" if os.name == "nt" else "teamup-client")
    return [str(entry)] if entry.is_file() else [str(python), "-m", "teamup_client.main"]


def read_back(command):
    """The words as the shell of the system reads them."""
    if os.name == "nt":
        # PowerShell reads ‘ ’ ‚ ‛ as its single quote too. A quoted word ends at the first
        # quote mark that is not doubled, and a doubled one reads back as one mark, so a mark
        # the command failed to double ends the word early.
        words = []
        at = 0
        while at < len(command):
            if command[at].isspace():
                at += 1
            elif command[at] in "‘’‚‛'":
                at, word = at + 1, ""
                while True:
                    if command[at] in "‘’‚‛'":
                        if command[at + 1:at + 2] in tuple("‘’‚‛'"):
                            word, at = word + command[at], at + 2
                            continue
                        at += 1
                        break
                    word, at = word + command[at], at + 1
                words.append(word)
            else:
                end = at
                while end < len(command) and not command[end].isspace():
                    end += 1
                words.append(command[at:end])
                at = end
        return words[1:] if words[:1] == ["&"] else words
    return shlex.split(command)


@pytest.mark.parametrize("folder", PROFILES)
@pytest.mark.parametrize(("action", "arguments"), ACTIONS, ids=[f"{action} {len(arguments)}" for action, arguments in ACTIONS])
def test_the_words_of_the_command_read_back_as_they_were_given(folder, action, arguments):
    profile = Path("/tmp/teamup-quoting") / folder / "client.json"
    command = _joining._command(profile, action, *arguments)
    assert "\n" not in command and "\r" not in command, command
    # A dash in an argument of `sessions` is kept apart from the options by `--`.
    kept = ((arguments[0], "--", *arguments[1:])
            if action == "sessions" and any(a.startswith("-") for a in arguments[1:]) else arguments)
    expected = client_words() + [action, "--config", str(profile), *kept]
    assert read_back(command) == expected, command
