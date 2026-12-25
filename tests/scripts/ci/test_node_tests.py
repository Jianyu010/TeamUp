"""The command of `3 · Windows JavaScript` runs its whole set or stops (#794, #797)."""

from __future__ import annotations

import json
import re
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest

from scripts.ci import unrun_tests
from tests._env import PROCESS_START_TIMEOUT, allow, minimal_env

ROOT = Path(__file__).resolve().parents[3]
HELPER = "scripts/ci/node_tests.mjs"
DIRECTORIES = [
    "tests/client/shared/desktop",
    "tests/client/shared/src/teamup_client/console",
    "tests/client/shared/harnesses",
    "tests/client/windows/native-desktop",
]
FILES = [
    "tests/client/windows-wsl/desktop/console-protocol.test.cjs",
    "tests/client/windows-wsl/desktop/install-win.test.cjs",
]
PASSING = 'require("node:test")("fine", () => {});\n'
# Preloaded into the helper: writes the files it would run, and runs nothing.
SPY = """\
const child = require("node:child_process");
child.spawnSync = (_node, words) => {
  const files = words.filter((word) => !word.startsWith("-"));
  require("node:fs").writeFileSync(process.env.SPY, JSON.stringify(files));
  return { status: 0 };
};
require("node:module").syncBuiltinESMExports();
"""
# Preloaded into the helper: reading one directory fails after others were read.
BROKEN = """\
const fs = require("node:fs");
const read = fs.readdirSync;
fs.readdirSync = (directory, ...rest) => {
  if (String(directory).endsWith("console")) throw new Error("EIO: cannot read console");
  return read(directory, ...rest);
};
"""

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")


def _step() -> str:
    workflow = (ROOT / ".github/workflows/pr.yml").read_text(encoding="utf-8")
    job = workflow.split("\n  windows-javascript:\n", 1)[1]
    return re.split(r"\n      - ", job.split("- name: Run the focused JavaScript tests\n", 1)[1])[0]


def _command() -> list[str]:
    """The words of the step's command; the step folds them into one line for PowerShell."""
    settings, script = _step().split("        run: >-\n", 1)
    assert "shell: pwsh" in settings
    words = shlex.split(script)
    assert words[:3] == ["node", HELPER, "--test"]
    return words[1:]


def _run(root: Path, preload: Path | None = None, **more: str) -> subprocess.CompletedProcess[str]:
    before = ["--require", str(preload)] if preload else []
    return subprocess.run(
        [shutil.which("node"), *before, *_command()], check=False, cwd=root,
        env=minimal_env(more), capture_output=True, text=True, encoding="utf-8",
        timeout=allow(PROCESS_START_TIMEOUT),
    )


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    """A repository with the helper and one passing test for each path of the step."""
    for file in [*(f"{directory}/below/one.test.cjs" for directory in DIRECTORIES), *FILES]:
        (tmp_path / file).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / file).write_text(PASSING, encoding="utf-8")
    (tmp_path / HELPER).parent.mkdir(parents=True)
    shutil.copy(ROOT / HELPER, tmp_path / HELPER)
    return tmp_path


def _node_tests(root: Path, *words: str, preload: Path | None = None):
    before = ["--require", str(preload)] if preload else []
    return subprocess.run(
        [shutil.which("node"), *before, HELPER, *words], check=False, cwd=root,
        env=minimal_env(), capture_output=True, text=True, encoding="utf-8",
        timeout=allow(PROCESS_START_TIMEOUT),
    )


def _started(root: Path) -> bool:
    return (root / "results/windows-javascript.xml").exists()


def test_the_step_runs_every_file_of_its_set_and_the_unrun_check_reads_it(tmp_path):
    spy, preload = tmp_path / "files.json", tmp_path / "spy.cjs"
    preload.write_text(SPY, encoding="utf-8")
    result = _run(ROOT, preload, SPY=str(spy))
    assert result.returncode == 0, result.stderr
    expected = [
        path.relative_to(ROOT).as_posix()
        for directory in DIRECTORIES
        for path in (ROOT / directory).rglob("*")
        if path.is_file() and path.name.endswith((".test.cjs", ".test.mjs", ".test.js"))
    ]
    assert len(expected) > len(DIRECTORIES)
    assert sorted(json.loads(spy.read_text(encoding="utf-8"))) == sorted([*expected, *FILES])

    (run,) = unrun_tests.runs("jobs:\n  only:\n    steps:\n      - name: Tests\n" + _step())
    assert (run.kind, run.paths) == (unrun_tests.NODE, [*DIRECTORIES, *FILES])


def test_the_step_passes_and_keeps_its_results(tree):
    result = _run(tree)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Running 6 JavaScript test files" in result.stdout
    assert (tree / "results/windows-javascript.xml").read_text(encoding="utf-8").count("<testcase") == 6
    assert "pass 6" in (tree / "results/windows-javascript.log").read_text(encoding="utf-8")


def test_a_failing_test_fails_the_step_and_names_the_code(tree):
    (tree / FILES[0]).write_text("process.exit(3);\n", encoding="utf-8")
    result = _run(tree)
    assert result.returncode == 1
    assert "node --test ended with 1 (0x1)" in result.stderr


@pytest.mark.parametrize("path", [*DIRECTORIES, *FILES])
def test_a_missing_path_stops_the_step(tree, path):
    target = tree / path
    shutil.rmtree(target) if target.is_dir() else target.unlink()
    result = _run(tree)
    assert result.returncode == 1
    assert f"missing test path: {path}" in result.stderr
    assert not _started(tree)


def test_a_directory_without_tests_stops_the_step(tree):
    (tree / DIRECTORIES[2] / "below/one.test.cjs").rename(tree / DIRECTORIES[2] / "below/one.cjs")
    result = _run(tree)
    assert result.returncode == 1
    assert f"no JavaScript tests found in {DIRECTORIES[2]}" in result.stderr
    assert not _started(tree)


def test_a_listing_that_fails_midway_stops_the_step(tree):
    preload = tree / "broken.cjs"
    preload.write_text(BROKEN, encoding="utf-8")
    result = _run(tree, preload)
    assert result.returncode == 1
    assert "cannot read console" in result.stderr
    assert not _started(tree)


@pytest.mark.parametrize(
    ("result", "message"),
    [
        ('{ status: null, signal: "SIGKILL" }', "node --test ended with SIGKILL"),
        ("{ status: 0x80000004, signal: null }", "node --test ended with 2147483652 (0x80000004)"),
        ('{ status: null, signal: null, error: new Error("spawn EACCES") }',
         "node_tests: spawn EACCES"),
    ],
    ids=["signal", "crash", "cannot-start"],
)
def test_a_node_that_a_signal_ends_or_that_cannot_start_fails_the_step(tree, result, message):
    preload = tree / "ended.cjs"
    preload.write_text(
        f'require("node:child_process").spawnSync = () => ({result});\n'
        'require("node:module").syncBuiltinESMExports();\n', encoding="utf-8",
    )
    done = _run(tree, preload)
    assert done.returncode != 0
    assert message in done.stderr


@pytest.mark.parametrize("ending", ["cjs", "mjs", "js"])
def test_each_ending_of_a_test_file_is_found_and_accepted_by_name(tree, ending):
    file = tree / "more/below" / f"one.test.{ending}"
    file.parent.mkdir(parents=True)
    file.write_text("", encoding="utf-8")
    for path in ("more", f"more/below/one.test.{ending}"):
        result = _node_tests(tree, "--test", path)
        assert result.returncode == 0, result.stderr
        assert "Running 1 JavaScript test files" in result.stdout


def test_the_command_needs_the_test_option(tree):
    result = _node_tests(tree, FILES[0])
    assert result.returncode == 1
    assert "--test is required" in result.stderr
    assert "Running" not in result.stdout


@pytest.mark.parametrize("path", ["more", "more.cjs", "one.test.cjs.txt", "one.test.ts"])
def test_a_file_that_is_no_test_file_stops_the_step(tree, path):
    (tree / path).write_text(PASSING, encoding="utf-8")
    result = _node_tests(tree, "--test", FILES[0], path)
    assert result.returncode == 1
    assert f"not a test file: {path}" in result.stderr
    assert "Running" not in result.stdout


def test_a_reporter_destination_is_split_at_the_first_equals_sign(tree):
    result = _node_tests(tree, "--test", "--test-reporter=tap",
                         "--test-reporter-destination=out/a=b/c=d.log", FILES[0])
    assert result.returncode == 0, result.stderr
    assert "pass 1" in (tree / "out/a=b/c=d.log").read_text(encoding="utf-8")


@pytest.mark.parametrize("option", ["--test-reporter-destination", "--test-reporter-destination="])
def test_a_reporter_destination_without_a_value_is_refused(tree, option):
    result = _node_tests(tree, "--test", "--test-reporter=tap", option, FILES[0])
    assert result.returncode == 1
    assert "--test-reporter-destination needs a value" in result.stderr
    assert "Running" not in result.stdout
