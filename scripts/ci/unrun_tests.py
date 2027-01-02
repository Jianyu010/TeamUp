"""Fail when a test file runs in no CI job (docs/ci/contract.md, "Test files no job runs").

    python3 -m scripts.ci.unrun_tests [--root DIR] [--policy FILE]

A Python test file (``test_*.py``, ``*_test.py``) under ``tests/`` must be at or below a path
some workflow step passes to ``pytest``, in a job that does not deselect every test in it by
marker. A Node test file (``*.test.cjs``, ``*.test.mjs``, ``*.test.js``) must be at or below
a path given to a ``node --test`` command, directly or in a variable the step fills. A file no
job runs must be under an entry of ``manual_tests`` in ``.github/ci/policy.json``, which maps
a path to the reason and the command that runs it by hand. ``scripts.ci.deselected_tests``
does the same for single tests, which are listed there by node ID. An entry whose reason lacks that
command, one that matches no test file, and one with a file that a job does run are errors.
So is a file named like a test that no job would collect: one outside ``tests/``, or one with
another runner's naming. So is a command the check cannot read: it does not guess.

What the check cannot see is listed under "Limits" in the contract. Standard library only.
"""

from __future__ import annotations

import argparse
import ast
import fnmatch
import json
import os
import re
import shlex
import sys
import unicodedata
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
POLICY = ".github/ci/policy.json"
PYTHON, NODE = "pytest", "node --test"
PATTERNS = {
    PYTHON: ("test_*.py", "*_test.py"),
    NODE: ("*.test.cjs", "*.test.mjs", "*.test.js"),
}
# Names another runner would collect and the Node steps do not.
STRAY = (
    "*.spec.*", "*.test.ts", "*.test.tsx", "*.test.jsx",
)
# tests/scenarios/conftest.py collects a suite only when TEAMUP_SCENARIOS names it.
SCENARIOS = "tests/scenarios"
# Events that start a workflow without a person; ``cadence`` in the policy adds the suites
# that gate-tick.yml dispatches on schedule.
TRIGGERS = re.compile(
    r"""^['"]?on['"]?:.*\b(pull_request|push|schedule)\b|^  (pull_request|push|schedule):""",
    re.MULTILINE,
)
PRUNED = {"node_modules", "dist", "build", "__pycache__"}
# Commands that name a path without running it.
INERT = ("echo", "ls", "cat", "test", "[", ":")

_ON = re.compile(r"""^['"]?on['"]?:.*?(?=^\S)""", re.MULTILINE | re.DOTALL)
_JOB = re.compile(r"^  (?=[\w-]+:\s*$)", re.MULTILINE)
_STEP = re.compile(r"^\s*- (?=[\w-]+:)", re.MULTILINE)
# A key whose value is a block: the blanks and dashes before it, and the block's kind.
_BLOCK = re.compile(r"((?:\s|- )*)[^\s-].*?:\s+([|>])([-+\d]*)\s*")
# A block without any of these runs no test file and sets no option of a later pytest.
_TESTS = re.compile(r"pytest|PYTEST_ADDOPTS|--test|tests/")
# Stands around the reason a script cannot be read, inside that script; no workflow has it.
_DOUBT = "\0"
_NEVER = re.compile(r"^\s*if:\s*(?:\$\{\{\s*)?false(?:\s*\}\})?\s*$", re.MULTILINE)
# A tests/ path with a directory below tests/, as a whole argument.
_PATH = re.compile(r"tests(?:/[\w.*?\[\]-]+)+")
_NOT = re.compile(r"not\s+(\w+)")
_SUITES = re.compile(r"TEAMUP_SCENARIOS[:=]\s*['\"]?([\w,]+)")
_HOW = re.compile(r"`[^`]*\b(?:pytest|npm|node)\b[^`]*`")
_ADDOPTS = "PYTEST_ADDOPTS"
_VALUE = re.compile(
    r"""\s*PYTEST_ADDOPTS:\s+(?:'((?:[^']|'')*)'|"((?:[^"\\]|\\.)*)"|([^\s'"|>#][^#]*?))"""
    r"""(?:\s+\#.*)?\s*"""
)
_HEREDOC = re.compile(r"(?<!<)<<-?\s*['\"\\]?\w")
_RUNNER = re.compile(r"(?<![\w.])pytest(?!\w)|node\s+--test")
_ASSIGN = re.compile(r"[A-Za-z_]\w*=(?!\().*", re.DOTALL)
_REDIRECT = re.compile(r"\d*(?:&>>?|>>?|<<?)")
_VARIABLE = re.compile(r"\$\{?(\w+)(?:\[[@*]\])?\}?")
# Shell words that come before a command without changing what it runs.
KEYWORDS = {"{", "!", "if", "then", "else", "elif", "do", "while", "until", "time", "exec"}
# What may stand between the start of a command and ``pytest``, besides options.
LAUNCHERS = {"uv", "run", "python", "python3", "py"}
# pytest options that take no value. Any other option without ``=`` is read as taking the
# next argument, so a path after an option the check does not know never counts.
FLAGS = {
    "--quiet", "--verbose", "--exitfirst", "--continue-on-collection-errors", "--showlocals",
    "--strict-markers", "--strict-config", "--no-header", "--no-summary", "--no-cov",
    "--last-failed", "--lf", "--failed-first", "--ff", "--new-first", "--nf", "--cache-clear",
    "--disable-warnings", "--runxfail", "--stepwise", "--sw",
}
# Options with which pytest runs no test.
DRY = {
    "--collect-only", "--co", "--setup-only", "--setup-plan", "--fixtures", "--funcargs",
    "--fixtures-per-test", "--markers", "--help", "-h", "--version", "-V",
}
_SHORT_FLAGS = re.compile(r"-(?:[qvxsl]+|r\w+)")
# node options that take no value; the rule for the others is the one above.
NODE_FLAGS = {"--test", "--test-only", "--watch"}
NODE_FLAG_PREFIXES = ("--no-", "--experimental-", "--enable-")


class Unreadable(ValueError):
    """Something the check will not guess at; the message says what to write instead."""


def _under(file: str, path: str) -> bool:
    return file == path or file.startswith(path + "/")


def _matches(file: str, path: str) -> bool:
    """Whether ``file`` is ``path`` or below it; a wildcard stays within one path segment."""
    parts, wanted = file.split("/"), path.split("/")
    return len(parts) >= len(wanted) and all(
        fnmatch.fnmatchcase(part, pattern) for part, pattern in zip(parts, wanted, strict=False)
    )


def _ignored(file: str, is_glob: bool, value: str) -> bool:
    value = value.removeprefix("./").removesuffix("/")
    if not is_glob:
        return _under(file, value)
    # pytest puts the directory it runs in before the glob and tries the result on every
    # path it enters, so the glob is tried here on the file and each directory above it.
    parts = file.split("/")
    return any(
        fnmatch.fnmatchcase("/".join(parts[:end]), value) for end in range(1, len(parts) + 1)
    )


class Run:
    """The paths one workflow step passes to a test runner, and what it leaves out."""

    def __init__(
        self,
        kind: str,
        paths: list[str],
        ignored: list[tuple[bool, str]] | None = None,
        deselected: set[str] | None = None,
        suites: set[str] | None = None,
        selection: list[str] | None = None,
        excluding: bool = False,
    ):
        self.kind, self.paths = kind, paths
        self.ignored = ignored or []
        self.deselected = deselected or set()
        self.suites = suites or set()
        # The -k and --deselect arguments, which only scripts.ci.deselected_tests applies.
        self.selection = selection or []
        # Whether the command loads the plugin that deselects the listed Windows exclusions.
        self.excluding = excluding

    def covers(self, file: str, marks: set[str] | frozenset[str] = frozenset()) -> bool:
        """Whether the step runs ``file``, whose every test carries ``marks``."""
        if self.deselected & marks:
            return False
        if any(_ignored(file, is_glob, value) for is_glob, value in self.ignored):
            return False
        in_suite = _under(file, SCENARIOS) and file.count("/") > 2
        if in_suite and file.split("/")[2] not in self.suites:
            return False
        return any(_matches(file, path) for path in self.paths)


def _shell(script: str, split: bool = True) -> list[str]:
    """A script without comments and line continuations, cut into its commands.

    A command ends at a new line, ``;``, ``&&``, ``||``, ``|``, ``&`` and a parenthesis.
    The words of an array assignment, ``name=( ... )``, are no command. With ``split``
    false the cleaned text comes back whole, for the caller to search.
    """
    done: list[str] = []
    now: list[str] = []
    quote, at, size = "", 0, len(script)
    while at < size:
        char, after = script[at], script[at + 1 : at + 2]
        if quote:
            if char == "\\" and quote == '"' and after:
                now.append(char + after)
                at += 2
                continue
            if char == quote:
                quote = ""
        elif char == "\\" and after:
            now.append("" if after == "\n" else char + after)
            at += 2
            continue
        elif char in "'\"":
            quote = char
        elif char == "#" and (at == 0 or script[at - 1].isspace()) and not _escaped(script, at - 1):
            end = script.find("\n", at)
            at = size if end < 0 else end
            continue
        elif char == "$" and after == "{":
            end = script.find("}", at)
            end = size if end < 0 else end + 1
            now.append(script[at:end])
            at = end
            continue
        elif split and char == "(" and script[at - 1 : at] == "=":
            at += len(_enclosed(script, at + 1)) + 2
            continue
        elif split and char in "\n;()":
            done.append("".join(now))
            now = []
            at += 1
            continue
        elif split and char in "&|" and not (char == "&" and ">" in (script[at - 1 : at], after)):
            done.append("".join(now))
            now = []
            at += 2 if after == char else 1
            continue
        now.append(char)
        at += 1
    return [*done, "".join(now)]


def _words(command: str) -> list[str] | None:
    try:
        return shlex.split(command)
    except ValueError:
        return None


def _path(word: str) -> str | None:
    word = word.removeprefix("./").removesuffix("/")
    return word if _PATH.fullmatch(word) else None


def _enclosed(text: str, start: int) -> str:
    """The text from ``start`` to the parenthesis that closes the one before it."""
    depth, quote, at = 1, "", start
    while at < len(text):
        char = text[at]
        if quote:
            quote = "" if char == quote else quote
        elif char == "\\":
            at += 1
        elif char in "'\"":
            quote = char
        elif char in "()":
            depth += 1 if char == "(" else -1
            if not depth:
                break
        at += 1
    return text[start:at]


def _fed(text: str, word: str, depth: int = 0) -> list[str]:
    """The tests/ paths a word stands for: itself, or what its variable was filled from.

    A variable is read from an array assignment and from the ``find``, ``printf``, ``echo``
    and ``ls`` commands of a ``mapfile`` or ``$( )`` that fills it, in the same step.
    """
    literal = _path(word)
    if literal:
        return [literal]
    variable = _VARIABLE.fullmatch(word)
    if not variable or depth > 3:
        return []
    name = re.escape(variable.group(1))
    found = []
    for match in re.finditer(rf"(?<![\w$]){name}=\(", text):
        for item in _words(_enclosed(text, match.end())) or []:
            found += _fed(text, item, depth + 1)
    reads = rf"(?:mapfile|readarray)\s+(?:-\w+\s+)*{name}\s*"
    filled = rf"{reads}<\s*<\(|{reads}<<<\s*\"?\$\(|(?<![\w$]){name}=\"?\$\("
    for match in re.finditer(rf"{reads}<<<\s*(\S+)", text):
        for item in _words(match.group(1)) or []:
            found += _fed(text, item, depth + 1)
    for match in re.finditer(filled, text):
        for command in _shell(_enclosed(text, match.end())):
            words = _words(command) or []
            if not words:
                continue
            if words[0] == "find":
                items = []
                for item in words[1:]:
                    if item.startswith(("-", "(", "!")):
                        break
                    items.append(item)
            elif words[0] == "printf":
                items = words[2:]
            elif words[0] in ("echo", "ls"):
                items = [item for item in words[1:] if not item.startswith("-")]
            else:
                continue
            for item in items:
                found += _fed(text, item, depth + 1)
    return found


def _deselected(expression: str) -> set[str]:
    """The markers a ``-m`` expression leaves out: ``not a``, or several joined by ``and``."""
    names = set()
    for term in re.split(r"\s+and\s+", expression.strip()) if expression.strip() else []:
        match = _NOT.fullmatch(term)
        if not match:
            raise Unreadable(
                f"cannot tell what -m {expression!r} leaves out; "
                "use only `not <marker>` terms joined by `and`"
            )
        names.add(match.group(1))
    return names


def _pytest(arguments: list[str], suites: set[str]) -> Run | None:
    """The run that pytest arguments describe, or None when they run nothing."""
    paths: list[str] = []
    ignored: list[tuple[bool, str]] = []
    selection: list[str] = []
    excluding = False
    expression, at = "", 0

    def value(always: bool) -> str:
        nonlocal at
        if at < len(arguments) and (always or not arguments[at].startswith("-")):
            at += 1
            return arguments[at - 1]
        return ""

    while at < len(arguments):
        word = arguments[at]
        at += 1
        redirect = _REDIRECT.match(word)
        if redirect:
            if redirect.end() == len(word):
                at += 1
        elif word.startswith("--"):
            name, given, text = word.partition("=")
            if name in DRY:
                return None
            if name in FLAGS:
                continue
            if not given:
                text = value(name in ("--ignore", "--ignore-glob"))
            if name == "--deselect":
                selection.append(f"--deselect={text}")
            if name in ("--ignore", "--ignore-glob"):
                # pytest normalises the value; the check compares it as written, so a
                # value that normalising would change is refused, not guessed at.
                parts = text.removeprefix("./").removesuffix("/").split("/")
                if not {"", ".", ".."}.isdisjoint(parts) or any(char in text for char in "$`"):
                    raise Unreadable(
                        f"cannot tell what {name} {text} leaves out; write the path from the "
                        "repository root, without a variable and without `.`, `..` or `//`"
                    )
                ignored.append((name == "--ignore-glob", text))
        elif word.startswith("-") and len(word) > 1:
            if word in DRY:
                return None
            if _SHORT_FLAGS.fullmatch(word):
                continue
            text = word[2:] or value(word in ("-m", "-k", "-p", "-o", "-c", "-W", "-n", "-r"))
            if word[:2] == "-m":
                expression = text
            elif word[:2] == "-k":
                selection += ["-k", text]
            elif word[:2] == "-p" and text == "scripts.ci.windows_pytest":
                excluding = True
        else:
            path = _path(word)
            if path:
                paths.append(path)
    return Run(PYTHON, paths, ignored, _deselected(expression), suites, selection, excluding)


def _node(arguments: list[str], text: str) -> Run:
    paths: list[str] = []
    at = 0
    while at < len(arguments):
        word = arguments[at]
        at += 1
        redirect = _REDIRECT.match(word)
        if redirect:
            if redirect.end() == len(word):
                at += 1
        elif word.startswith("-"):
            takes_value = (
                "=" not in word
                and word not in NODE_FLAGS
                and not word.startswith(NODE_FLAG_PREFIXES)
            )
            if takes_value and at < len(arguments) and not arguments[at].startswith("-"):
                at += 1
        else:
            paths += _fed(text, word)
    return Run(NODE, paths)


def _addopts(lines: list[str]) -> list[str] | None:
    """The arguments ``PYTEST_ADDOPTS`` holds in these YAML lines, or None when unset."""
    found = None
    for number, line in enumerate(lines):
        if _ADDOPTS not in line:
            continue
        match = _VALUE.fullmatch(line)
        below = next((later for later in lines[number + 1 :] if later.strip()), "")
        indent = len(line) - len(line.lstrip())
        folded = len(below) - len(below.lstrip()) > indent
        single, double, plain = match.groups() if match else (None, None, None)
        if single is not None:
            text = single.replace("''", "'")
        elif double is not None:
            text = re.sub(r"\\(.)", r"\1", double)
        else:
            text = plain or ""
        words = None if not match or folded or "${{" in text else _words(text)
        if words is None:
            raise Unreadable(
                f"cannot read {_ADDOPTS} from `{line.strip()}`; "
                "give it as one quoted value on the key's own line"
            )
        found = words
    return found


def _step(step: str) -> tuple[str | None, list[str]]:
    """A step's shell script, or None when it has none, and the step's other lines."""
    lines = step.split("\n")
    keys = min(
        (len(line) - len(line.lstrip()) for line in lines[1:] if line.strip()), default=0
    )
    if any(
        re.match(r"\s*uses:", line) and (not number or len(line) - len(line.lstrip()) == keys)
        for number, line in enumerate(lines)
    ):
        return None, lines
    for number, line in enumerate(lines):
        match = re.match(r"(\s*)run:(?:\s+(.*))?$", line)
        if not match or (number and len(match.group(1)) != keys):
            continue
        inline = (match.group(2) or "").strip()
        if inline and inline[0] not in "|>":
            return inline, lines[:number] + lines[number + 1 :]
        body = lines[number + 1 :]
        first = next((item for item in body if item.strip()), "")
        indent = len(first) - len(first.lstrip())
        end = next(
            (
                index for index, item in enumerate(body)
                if item.strip() and len(item) - len(item.lstrip()) < indent
            ),
            len(body),
        )
        # YAML takes the block's indentation away before the shell sees the script.
        lines_of_it = [item[indent:] for item in body[:end]]
        script = (" " if inline.startswith(">") else "\n").join(lines_of_it)
        return script, lines[:number] + body[end:]
    return None, lines


def _literal(words: list[str], command: str) -> None:
    if any("${{" in word for word in words):
        raise Unreadable(
            f"cannot tell what `{command.strip()}` runs; "
            "write its arguments out, without a ${{ }} expression"
        )


def _commands(script: str, suites: set[str], addopts: list[str]) -> list[Run]:
    """The test runs in one step's script."""
    if _DOUBT in script:
        raise Unreadable(script.split(_DOUBT)[1])
    text = _shell(script, split=False)[0]
    if _HEREDOC.search(text) and _RUNNER.search(text):
        raise Unreadable(
            "a here-document in a step that names a test runner; "
            "run the tests in a step of their own"
        )
    found: list[Run] = []
    understood = 0
    for command in _shell(script):
        words = _words(command)
        if words is None:
            if _RUNNER.search(command):
                raise Unreadable(f"cannot read the quoting of `{command.strip()}`")
            continue
        while words and words[0] in KEYWORDS:
            del words[0]
        options = addopts
        while words and _ASSIGN.fullmatch(words[0]):
            name, _, value = words.pop(0).partition("=")
            if name == _ADDOPTS and "$" not in value and _words(value) is not None:
                options = _words(value) or []
                understood += 1
        if not words or words[0] in INERT:
            continue
        if words[0] == "node" and "--test" in words:
            _literal(words, command)
            found.append(_node(words[1:], text))
        runner = next(
            (at for at, word in enumerate(words) if word.rsplit("/", 1)[-1] == "pytest"), None
        )
        if runner is None:
            continue
        before = words[:runner]
        # The Linux nightly supervisor runs the command after -- unchanged.
        # Recognize only this invocation, never an arbitrary Python module.
        if before == [
            "python3", "-E", "-s", "-m", "scripts.ci.limited_step",
            "--limit", "2040", "--out", "results/nightly/step.json", "--",
            "uv", "run", "--no-sync",
        ]:
            before = before[-3:]
        if "install" in before:
            continue
        if any(word not in LAUNCHERS and not word.startswith("-") for word in before):
            raise Unreadable(
                f"cannot tell whether `{command.strip()}` runs pytest; "
                "start the command with pytest, python -m pytest or uv run"
            )
        _literal(words, command)
        run = _pytest([*options, *words[runner + 1 :]], suites)
        if run:
            found.append(run)
    if text.count(_ADDOPTS) > understood:
        raise Unreadable(
            f"a script sets {_ADDOPTS} in a way the check does not read; "
            "set it under env: or in front of the pytest command"
        )
    return found


def _escaped(text: str, at: int) -> bool:
    """Whether an odd number of backslashes stands before ``text[at]``."""
    before = text[:max(at, 0)]
    return (len(before) - len(before.rstrip("\\"))) % 2 == 1


def _bare(line: str, script: bool = True) -> str:
    """A line without the comment that follows ``#`` at its start or after a blank.

    In a ``script``, a blank with a backslash before it is part of a word, and so is the
    ``#``. In a YAML value outside quotes the backslash is a plain character.
    """
    quote, at = "", 0
    while at < len(line):
        char = line[at]
        if quote:
            if char == "\\" and quote == '"':
                at += 1
            elif char == quote:
                quote = ""
        elif char == "\\":
            at += 1  # What follows starts neither a quote nor a comment.
        elif char in "'\"":
            quote = char
        elif (
            char == "#"
            and (at == 0 or line[at - 1] in " \t")
            and not (script and _escaped(line, at - 1))
        ):
            return line[:at].rstrip()
        at += 1
    return line


def _doubt(script: list[tuple[int, str]], folded: bool, digits: str) -> str:
    """Why the line breaks of a script block cannot be read, or an empty string.

    ``script`` has the numbers and the lines of the block as they stand in the workflow.
    """
    lines = [(number, line) for number, line in script if line.strip()]
    whole = "".join(line.strip() for _, line in lines)
    if not (_TESTS.search(re.sub(r"[\\'\"]", "", whole))):
        return ""
    first = lines[0][1]
    if digits:
        return f"line {script[0][0] - 1}: a block with an indentation number; leave the number out"
    indent = len(first) - len(first.lstrip())
    before = ""
    for number, line in script[script.index(lines[0]) : script.index(lines[-1]) + 1]:
        text = line[indent:]
        if folded and (not text.strip() or text[0].isspace()):
            return (
                f"line {number}: an empty or deeper line in a folded block ends a command; "
                "write the script as `run: |`"
            )
        # The shell reads the "#" as part of the word that the backslash continues.
        word = before[:-1]
        if (
            text.startswith("#") and _escaped(before, len(before))
            and (folded or not word or not word[-1].isspace())
        ):
            return f"line {number}: a `#` that continues the word of the line above"
        before = _bare(text)
    return ""


def _uncommented(workflow: str) -> str:
    """The workflow without its comments, outside quotes that open and close on one line.

    A line that was only a comment is dropped, but in a block (``|``, ``>``) it stays as an
    empty line, because it ends a command that the line above continues. A folded block
    (``>``) is one line to the shell, so a comment hides the rest of it. A script whose line
    breaks this would misread gets the reason in its first line, where
    ``_commands`` finds it; in a value that is no script nothing looks for one.
    """
    done: list[str] = []
    column, folded, hidden = -1, False, False  # The open block's key, and its state.
    script: list[tuple[int, str]] = []  # The open block's lines, as they stand.
    start, digits = 0, ""

    def close() -> None:
        doubt = _doubt(script, folded, digits)
        if doubt:
            first = next(at for at in range(len(script)) if script[at][1].strip())
            line = script[first][1]
            blanks = line[: len(line) - len(line.lstrip())]
            done[start + first] = blanks + _DOUBT + doubt + _DOUBT
        script.clear()

    for number, line in enumerate(workflow.splitlines(), 1):
        if column >= 0 and line.strip() and len(line) - len(line.lstrip()) <= column:
            close()
            column = -1
        if column >= 0:
            bare = "" if hidden else _bare(line)
            hidden = hidden or (folded and bare != line)
            script.append((number, line))
            done.append(bare)
            continue
        bare = _bare(line, script=False)
        if bare.strip() or not line.strip():
            done.append(bare)
        opened = _BLOCK.fullmatch(bare)
        if opened:
            blanks, kind, options = opened.groups()
            column, folded, hidden = len(blanks), kind == ">", False
            start, digits = len(done), options.strip("+-")
    close()
    return "\n".join(done)


def scan(workflow: str) -> tuple[list[Run], list[str]]:
    """Every pytest and ``node --test`` run of one workflow's text, and what was unreadable.

    A job with something unreadable counts for nothing, and the second list says what to
    rewrite, each line starting with `` job <id>:`` or ``:``.
    """
    text = _uncommented(workflow)
    head, jobs, body = text.partition("\njobs:\n")
    below = re.search(r"^\S", body, re.MULTILINE)
    if jobs and below:
        head, body = head + "\n" + body[below.start() :], body[: below.start()]
    found: list[Run] = []
    errors: list[str] = []
    try:
        top = _addopts(head.split("\n")) if jobs else None
    except Unreadable as error:
        return [], [f": {error}"]
    for job in _JOB.split(body if jobs else text):
        name = job.split(":", 1)[0].strip() or "?"
        lines = job.split("\n")
        start = next(
            (at for at, line in enumerate(lines) if re.fullmatch(r"\s*steps:\s*", line)), None
        )
        if start is None:
            header, steps = lines, []
        else:
            indent = len(lines[start]) - len(lines[start].lstrip())
            end = next(
                (
                    at for at in range(start + 1, len(lines))
                    if lines[at].strip() and len(lines[at]) - len(lines[at].lstrip()) <= indent
                ),
                len(lines),
            )
            header, steps = lines[:start] + lines[end:], lines[start + 1 : end]
        if _NEVER.search("\n".join(header)):
            continue
        suites = {suite for group in _SUITES.findall(job) for suite in group.split(",")}
        kept = len(found)
        try:
            of_job = _addopts(header)
            for step in _STEP.split("\n".join(steps)):
                script, rest = _step(step)
                of_step = _addopts(rest)
                if script is None or _NEVER.search("\n".join(rest)):
                    continue
                options = next(
                    (value for value in (of_step, of_job, top) if value is not None), []
                )
                found += _commands(script, suites, options)
        except Unreadable as error:
            # Nothing the job runs counts until it can be read.
            del found[kept:]
            errors.append(f" job {name}: {error}")
    return found, errors


def runs(workflow: str) -> list[Run]:
    """Every pytest and ``node --test`` step of one workflow's text that can run."""
    return scan(workflow)[0]


def scheduled(workflow: str, name: str, cadence: Any) -> bool:
    """Whether a workflow starts without a person: by an event, or by the gate's cadence."""
    block = _ON.search(_uncommented(workflow) + "\nend:")
    if block and TRIGGERS.search(block.group()):
        return True
    return isinstance(cadence, dict) and name in cadence


def _mark(node: ast.expr) -> str | None:
    """The marker in ``<name>.mark.x`` or ``mark.x``, called or not; None for anything else."""
    if isinstance(node, ast.Call):
        node = node.func
    if (
        isinstance(node, ast.Attribute)
        and getattr(node.value, "attr", getattr(node.value, "id", "")) == "mark"
    ):
        return node.attr
    return None


def _marks(node: ast.expr) -> set[str]:
    """The markers in a decorator; one that is no marker has none."""
    name = _mark(node)
    return {name} if name else set()


def _pytestmark(body: list[ast.stmt], understood: set[int]) -> set[str]:
    """The markers a module or class body gives its tests through ``pytestmark``.

    The one form read is ``pytestmark = <marker>`` or a list or tuple of markers, once,
    as a statement of the body itself, with or without an annotation.
    """
    found: set[str] = set()
    bound = 0
    for node in body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target, value = node.targets[0], node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            target, value = node.target, node.value
        else:
            continue
        if not (isinstance(target, ast.Name) and target.id == "pytestmark"):
            continue
        items = value.elts if isinstance(value, ast.List | ast.Tuple) else [value]
        names = [_mark(item) for item in items]
        bound += 1
        if bound > 1 or None in names:
            raise Unreadable("pytestmark is not one marker or one list of markers")
        understood.add(id(target))
        found |= {name for name in names if name}
    return found


def file_marks(path: Path) -> set[str]:
    """The markers every test in a Python test file carries.

    Raises Unreadable when the file binds ``pytestmark`` in a way this does not read.
    """
    try:
        text = path.read_text(encoding="utf-8")
        tree = ast.parse(text)
    except (OSError, SyntaxError, ValueError):
        return set()
    tests: list[set[str]] = []
    understood: set[int] = set()

    def visit(body: list[ast.stmt], inherited: set[str]) -> None:
        for node in body:
            decorated = {
                name
                for decorator in getattr(node, "decorator_list", [])
                for name in _marks(decorator)
            }
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                if node.name.startswith("test"):
                    tests.append(inherited | decorated)
            elif isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
                visit(node.body, inherited | decorated | _pytestmark(node.body, understood))

    module = _pytestmark(tree.body, understood)
    visit(tree.body, set())
    # No other binding can exist in a file that never names it; Python reads a name's
    # compatibility characters as the plain ones, so the text is compared the same way.
    for node in ast.walk(tree) if "pytestmark" in unicodedata.normalize("NFKC", text) else ():
        if isinstance(node, ast.ClassDef):
            _pytestmark(node.body, understood)
        named = (
            getattr(node, "id", None),
            getattr(node, "attr", None),
            getattr(node, "asname", None) or getattr(node, "name", None),
            getattr(node, "rest", None),
        )
        stored = isinstance(getattr(node, "ctx", None), ast.Store | ast.Del)
        is_binding = stored or isinstance(
            node,
            ast.alias | ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef
            | ast.ExceptHandler | ast.MatchAs | ast.MatchStar | ast.MatchMapping,
        )
        if "pytestmark" in named and is_binding and id(node) not in understood:
            raise Unreadable(f"line {node.lineno} binds pytestmark in another way")
    return module | (set.intersection(*tests) if tests else set())


def _walk(root: Path) -> list[str]:
    files = []
    for folder, folders, names in os.walk(root):
        folders[:] = [
            name for name in folders if not name.startswith(".") and name not in PRUNED
        ]
        files += [(Path(folder) / name).relative_to(root).as_posix() for name in names]
    return files


def _kind(file: str) -> str | None:
    name = file.rsplit("/", 1)[-1]
    for kind, patterns in PATTERNS.items():
        if any(fnmatch.fnmatchcase(name, pattern) for pattern in patterns):
            return kind
    return None


def test_files(root: Path) -> dict[str, str]:
    """Each test file under ``tests/``, as a POSIX path from ``root``, with its runner."""
    return {
        "tests/" + file: kind
        for file in _walk(root / "tests")
        if (kind := _kind(file))
    }


def misnamed(root: Path) -> list[str]:
    """Files named like tests that no job would collect."""
    issues = []
    for file in sorted(_walk(root)):
        name = file.rsplit("/", 1)[-1]
        stray = any(fnmatch.fnmatchcase(name, pattern) for pattern in STRAY)
        if not _under(file, "tests") and (stray or _kind(file)):
            issues.append(f"{file} is named like a test but is outside tests/; move it there")
        elif stray:
            issues.append(
                f"{file} is not named as the Node steps collect; "
                f"use one of {', '.join(PATTERNS[NODE])}"
            )
    return issues


def workflow_runs(root: Path, policy: dict[str, Any]) -> tuple[list[Run], list[str]]:
    """The test runs of every workflow that starts without a person, and what was unreadable."""
    found: list[Run] = []
    errors: list[str] = []
    folder = root / ".github/workflows"
    for workflow in sorted([*folder.glob("*.yml"), *folder.glob("*.yaml")]):
        text = workflow.read_text(encoding="utf-8")
        if scheduled(text, workflow.stem, policy.get("cadence")):
            readable, unreadable = scan(text)
            found += readable
            errors += [workflow.name + error for error in unreadable]
    return found, errors


def problems(root: Path = ROOT, policy: Path | None = None) -> list[str]:
    """One line for each test file no job runs and each wrong ``manual_tests`` entry."""
    data = json.loads((policy or root / POLICY).read_text(encoding="utf-8"))
    manual: Any = data.get("manual_tests", {})
    if not isinstance(manual, dict):
        return ["manual_tests must map a path under tests/ to the reason no job runs it"]
    found, errors = workflow_runs(root, data)
    files = test_files(root)
    marks: dict[str, set[str]] = {}
    for file, kind in files.items():
        if kind != PYTHON:
            continue
        try:
            marks[file] = file_marks(root / file)
        except Unreadable as error:
            errors.append(
                f"{file}: cannot tell which markers its tests carry: {error}; write "
                "`pytestmark = pytest.mark.x`, or a list of such markers, once, as a "
                "statement of the module or of the class"
            )
    run_files = {
        file
        for file, kind in files.items()
        if any(run.kind == kind and run.covers(file, marks.get(file, set())) for run in found)
    }
    issues = []
    for entry, reason in sorted(manual.items()):
        # Whether a job runs a single node is for scripts.ci.deselected_tests to say.
        path, _, node = entry.partition("::")
        listed = {file for file in files if (file == path if node else _under(file, path))}
        if not (isinstance(reason, str) and _HOW.search(reason)):
            issues.append(
                f"manual_tests entry {entry} needs a reason that gives, in backticks, "
                "the pytest, npm or node command that runs it by hand"
            )
        if not listed:
            issues.append(f"manual_tests entry {entry} matches no test file; remove it")
        elif not node and listed & run_files:
            issues.append(
                f"manual_tests entry {entry} lists files a job runs; narrow or remove it: "
                + ", ".join(sorted(listed & run_files))
            )
    issues += [
        f"no CI job runs {file}"
        for file in sorted(files)
        if file not in run_files and not any(_under(file, entry) for entry in manual)
    ]
    return errors + issues + misnamed(root)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--policy", type=Path)
    args = parser.parse_args(argv)
    issues = problems(args.root, args.policy)
    for issue in issues:
        print(f"::error::{issue}")
    if issues:
        print(
            "Add each file's directory to the job that should run it in .github/workflows, "
            f"or list it under manual_tests in {POLICY} with the reason "
            "(docs/ci/contract.md, \"Test files no job runs\")."
        )
    return 1 if issues else 0


if __name__ == "__main__":
    sys.exit(main())
