"""Windows pull request pytest jobs and their coverage (docs/ci/contract.md).

    python -m pytest -p scripts.ci.windows_pytest PATH...
    python3 -m scripts.ci.windows_pytest run-excluded --out results/x.excluded.jsonl \
        [--ignore-glob GLOB] PATH...
    python3 -m scripts.ci.windows_pytest coverage --linux FILE... --windows FILE...
    python -m scripts.ci.windows_pytest use-fast-drive [FOLDER] [--env NAME]...

As a pytest plugin it deselects every ``windows_exclusions.pytest`` entry, as one
``--deselect=<node ID>`` each would, and stops pytest when the list is missing
or malformed. No shell carries the list, so none can lose it (#848).
``run-excluded`` runs the listed IDs that fall under PATH (and not under an ignored glob),
writing their outcome file; it writes an empty file when none do. pytest reads the IDs from
a file next to that outcome file, because a Windows command line holds 32,767 characters
(#1103). It exits 0 whatever the listed tests did, and 1 when Python or pytest itself
failed. ``coverage`` applies the shared
``results.windows_coverage`` rule to the outcome files. ``use-fast-drive`` points the
job's later steps at a private temporary folder on ``D:``, after giving that drive's root an
owner the Server trusts; ``--env`` names further variables to point there. It runs only in
GitHub Actions. Standard library only.
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import os
import posixpath
import re
import subprocess
import sys
import time
from pathlib import Path, PureWindowsPath
from typing import Any

from scripts.ci import pytest_outcomes, results
from scripts.ci.gate import POLICY_PATH, load_policy
from scripts.ci.results import covered_by

SUITE = "pytest"
FAST_DRIVE = Path("D:/")
ADMINISTRATORS = "S-1-5-32-544"
PREFIXES = ("covered-by:", "no-equivalent:")
# The options every Windows pytest step uses; pr.yml's main steps spell out the same ones
# (tests/scripts/ci/test_windows_pytest.py checks that they match).
PYTEST_OPTIONS = (
    "-v", "-rfEs", "--continue-on-collection-errors", "-o", "faulthandler_timeout=300",
    "-p", "no:cacheprovider",
)
# Seconds for all of run-excluded. The rest of the step's 5 minutes is for starting it, and for
# stopping a hung test and reporting it: the step's own limit would fail the job.
EXCLUDED_LIMIT = 240
# Of these, the most for collecting. The tests keep enough to print the 120 s stack dump.
COLLECT_LIMIT = 90
LOADED = "teamup-listed-exclusions"  # config.stash key: how many entries the plugin loaded


def _file(node: str) -> str:
    return node.split("::", 1)[0]


def under(node: str, paths: list[str], ignore_globs: list[str]) -> bool:
    """Whether a node ID's file is one of ``paths`` or below one, and not ignored."""
    file = posixpath.normpath(_file(node))
    for path in paths:
        root = posixpath.normpath(path.replace("\\", "/"))
        if root == "." or file == root or file.startswith(root + "/"):
            return not any(fnmatch.fnmatch(file, glob) for glob in ignore_globs)
    return False


def listed(policy: Path) -> dict[str, Any]:
    exclusions = results.windows_exclusions(SUITE, policy)
    return exclusions if isinstance(exclusions, dict) else {}


def coverage(
    linux: dict[str, str], windows: dict[str, str], exclusions: Any
) -> list[dict[str, Any]]:
    """Error entries for Windows pytest coverage, by the shared rule plus the pytest checks."""
    issues: list[dict[str, Any]] = []
    if not isinstance(exclusions, dict):
        return results.windows_coverage([], [], exclusions)
    malformed = sorted(
        id_
        for id_, reason in exclusions.items()
        if not (isinstance(reason, str) and reason.startswith(PREFIXES))
    )
    if malformed:
        issues.append(
            results.windows_issue(
                "windows-exclusions",
                "Windows exclusions",
                "reason must start with covered-by: or no-equivalent: for "
                + ", ".join(malformed),
            )
        )
    wellformed = {id_: reason for id_, reason in exclusions.items() if id_ not in malformed}
    unverified = sorted(
        f"{id_} (covered by {', '.join(nodes) or 'nothing'})"
        for id_, reason in wellformed.items()
        if reason.startswith("covered-by:")
        and (
            not (nodes := covered_by(reason))
            or any(windows.get(node) != "pass" for node in nodes)
        )
    )
    if unverified:
        issues.append(
            results.windows_issue(
                "windows-exclusions",
                "Windows exclusions",
                "covering test did not pass on Windows in this run: " + ", ".join(unverified),
            )
        )
    odd = pytest_outcomes.platform_specific([*linux, *windows])
    if odd:
        issues.append(
            results.windows_issue(
                "windows-node-ids",
                "Windows node IDs",
                "node ID contains a temporary or drive path: " + ", ".join(odd),
            )
        )
    issues += results.windows_coverage(
        [{"id": node, "status": status} for node, status in sorted(linux.items())],
        [{"id": node, "status": status} for node, status in sorted(windows.items())],
        wellformed,
    )
    return issues


def uncovered(
    linux: dict[str, str],
    windows: dict[str, str],
    listed_ids: set[str],
    by_file: dict[Path, dict[str, str]],
) -> list[tuple[str, str, str]]:
    """Linux-run nodes with no Windows run and no entry: node, Windows status, source files."""
    sources_by_file: dict[str, set[str]] = {}
    for path, nodes in by_file.items():
        for other in nodes:
            sources_by_file.setdefault(_file(other), set()).add(path.name)
    rows = []
    for node in sorted(linux):
        if linux[node] not in results.RAN or node in listed_ids:
            continue
        status = windows.get(node, "missing")
        if status in results.RAN:
            continue
        sources = sorted(sources_by_file.get(_file(node), ()))
        rows.append((node, status, ", ".join(sources) or "no Windows outcome file"))
    return rows


def pytest_configure(config: Any) -> None:
    """Deselect the listed exclusions in the run that loads this module with ``-p``."""
    import pytest  # only here: the commands below run without pytest

    try:
        suites = load_policy(POLICY_PATH).get("windows_exclusions")
    except (OSError, ValueError) as error:
        raise pytest.UsageError(f"cannot read the Windows exclusions: {error}") from error
    nodes = suites.get(SUITE) if isinstance(suites, dict) else None
    if not isinstance(nodes, dict):  # an empty object is fine: nothing is excluded any more
        raise pytest.UsageError(f"no windows_exclusions.{SUITE} object in {POLICY_PATH}")
    config.stash[LOADED] = len(nodes)
    config.option.deselect = [*(config.option.deselect or []), *sorted(nodes)]


def pytest_report_header(config: Any) -> str:
    return f"listed Windows exclusions: {config.stash[LOADED]} loaded"


def collected(paths: list[str], ignore_globs: list[str]) -> set[str]:
    """Node IDs pytest collects under the job's paths (ignoring the job's globs).

    Exit 1 (some modules failed to collect) keeps what was collected and shows why; any
    other failure raises, so a broken collection never passes for "nothing to run". So does
    one that takes longer than ``COLLECT_LIMIT``.
    """
    command = [
        sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider",
        "--continue-on-collection-errors", *(f"--ignore-glob={glob}" for glob in ignore_globs),
        *paths,
    ]
    try:
        result = subprocess.run(
            command, capture_output=True, text=True, check=False, timeout=COLLECT_LIMIT
        )
    except subprocess.TimeoutExpired as error:
        raise RuntimeError(f"pytest --collect-only took over {COLLECT_LIMIT} s") from error
    nodes = {line.strip() for line in result.stdout.splitlines() if "::" in line}
    if result.returncode in (0, 5):
        return nodes
    sys.stderr.write(result.stdout[-4000:] + result.stderr[-4000:])
    if result.returncode == 1 and nodes:
        print("\n::warning::Some test modules failed to collect; their listed IDs are not run.")
        return nodes
    raise RuntimeError(f"pytest --collect-only exited {result.returncode}")


def _carried(node: str) -> bool:
    """Whether a file can give pytest this node ID as one argument.

    pytest's parser reads ``@FILE`` (argparse's ``_read_args_from_files``, which pytest
    turns on with ``fromfile_prefix_chars``): it opens the file with the filesystem
    encoding, splits the text with ``str.splitlines()`` and takes every line whole. A line
    that starts with ``@`` is then read as another file and one that starts with ``-`` as
    an option, and an empty line is an empty argument, which collects the whole working
    directory. No collected node ID starts with ``@`` or ``-`` and none holds a line break
    (``collected`` reads the IDs with ``splitlines()`` too), so this refuses only what no
    file can pass.
    """
    return bool(node) and node[0] not in "@-" and node.splitlines() == [node]


def _run_excluded(args: argparse.Namespace) -> int:
    deadline = time.monotonic() + EXCLUDED_LIMIT
    wanted = sorted(
        node for node in listed(args.policy) if under(node, args.paths, args.ignore_glob)
    )
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("", encoding="utf-8")  # present even if the step is stopped early
    ids = out.with_name(out.name + ".ids")
    ids.unlink(missing_ok=True)  # never the list an earlier run left
    # pytest refuses the whole call when one node ID is not collected, so a listed ID this
    # platform never generates would stop the others from running.
    try:
        present = collected(args.paths, args.ignore_glob) if wanted else set()
    except RuntimeError as error:
        print(f"\n::error::Listed IDs not run: {error}")
        return 1
    for node in sorted(set(wanted) - present):
        print(f"Not collected here, so not run: {node}")
    nodes = [node for node in wanted if node in present]
    if not nodes:
        print("No collected windows_exclusions.pytest entries under these paths.")
        return 0
    lost = [node for node in nodes if not _carried(node)]
    if lost:
        print("\n::error::Listed IDs not run: no file can pass " + ", ".join(lost))
        return 1
    # The parser opens the file with the filesystem encoding and errors (UTF-8 on every
    # runner); the default here would be the locale's.
    ids.write_text(
        "".join(f"{node}\n" for node in nodes),
        encoding=sys.getfilesystemencoding(), errors=sys.getfilesystemencodeerrors(),
    )
    command = [
        # A dump at 120 s still prints inside the excluded step's 5-minute limit.
        sys.executable, "-m", "pytest", *PYTEST_OPTIONS, "-o", "faulthandler_timeout=120",
        "-p", "scripts.ci.pytest_outcomes", f"--outcomes-file={out}", f"@{ids}",
    ]
    code = _call(command, deadline - time.monotonic())
    finished, started = _progress(out)
    unfinished = [node for node in nodes if node not in finished]
    if code in (0, 1) and not unfinished:
        return 0
    # A process that ends early leaves the test's name without a newline, and the runner reads
    # a command only at the start of a line.
    print()
    if code is None:
        print(f"::warning::Stopped after {EXCLUDED_LIMIT} s; listed tests without a result: "
              + ", ".join(unfinished))
        return 0
    shown = f"{code} (0x{code & 0xFFFFFFFF:x})"
    # 3 to 5 are pytest's own errors. Any other end with some tests done and some not came
    # from the listed test that was running.
    if code not in (3, 4, 5) and started and unfinished:
        print(f"::warning::pytest ended with {shown} while a listed test ran; "
              "without a result: " + ", ".join(unfinished))
        return 0
    print(f"::error::pytest itself ended with {shown} while running the listed exclusions.")
    return 1


def _call(command: list[str], limit: float) -> int | None:
    """The command's exit code, or None when it and its children were stopped at the limit."""
    sys.stdout.flush()
    with subprocess.Popen(command) as process:
        try:
            return process.wait(limit)
        except subprocess.TimeoutExpired:
            if os.name == "nt":  # its children too: nothing else ends them
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(process.pid)], check=False)
            process.kill()
            return None


def _progress(out: Path) -> tuple[set[str], bool]:
    """The node IDs whose teardown is recorded, and whether any phase is.

    A line that a crash cut short is passed over.
    """
    lines = out.read_text(encoding="utf-8", errors="replace").splitlines()
    finished = set()
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if row["when"] == "teardown":
            finished.add(row["nodeid"])
    return finished, bool(lines)


def _coverage(args: argparse.Namespace) -> int:
    try:
        linux = pytest_outcomes.read(args.linux)
        by_file = {path: pytest_outcomes.read([path]) for path in args.windows}
    except ValueError as exc:
        print(f"::error::outcome file missing or unreadable: {exc}")
        return 1
    windows = pytest_outcomes.merge(*by_file.values())
    exclusions = results.windows_exclusions(SUITE, args.policy)
    issues = coverage(linux, windows, exclusions)
    # Only the PR run has per-node Windows outcomes. NP/NS references
    # are checked against the corresponding suite by results.windows_coverage.
    for suite in ("nightly", "weekly"):
        entries = results.windows_exclusions(suite, args.policy)
        if not isinstance(entries, dict):
            issues.append(results.windows_issue(
                "windows-exclusions", "Windows exclusions", f"invalid windows_exclusions.{suite}"
            ))
            continue
        for id_, reason in entries.items():
            for node in covered_by(reason):
                if results.scenario_id(node):
                    continue
                if not results.pytest_node(node):
                    detail = "invalid coverage reference"
                elif windows.get(node) != "pass":
                    detail = "covering test did not pass on Windows in this run"
                else:
                    continue
                issues.append(results.windows_issue(
                    "windows-exclusions", "Windows exclusions", f"{suite} {id_}: {detail}: {node}",
                ))
    listed_ids = set(exclusions) if isinstance(exclusions, dict) else set()
    rows = uncovered(linux, windows, listed_ids, by_file)
    # One line per node: error details are capped, so the full list lives here.
    for node, status, sources in rows:
        print(f"uncovered: {node} (Windows: {status}; file in: {sources})")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary and rows:
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write("### Linux tests with no Windows result\n\n"
                         "| Node ID | Windows | Windows outcome file |\n|---|---|---|\n")
            handle.writelines(f"| `{node.replace('|', '\\|')}` | {status} | {sources} |\n"
                              for node, status, sources in rows)
    for issue in issues:
        print(f"::error::{issue['title']}: {issue['detail']}")
    print(f"Linux nodes: {len(linux)}; Windows nodes: {len(windows)}; errors: {len(issues)}")
    return 1 if issues else 0


def _owner(root: Path) -> str:
    """The SID that owns a folder, or an empty string when it cannot be read."""
    sid = "[System.Security.Principal.SecurityIdentifier]"
    script = f"(Get-Acl -LiteralPath '{root}').GetOwner({sid}).Value"
    done = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True, text=True, check=False,
    )
    if done.returncode:
        print(f"Get-Acl {root} exited {done.returncode}: {done.stderr.strip()}", flush=True)
        return ""
    return done.stdout.strip()


def _own_drive_root(root: Path) -> str:
    """Give a drive's root to Administrators; what went wrong, or an empty string.

    The hosted runner's ``D:`` belongs to NETWORK SERVICE, which the Server refuses to
    keep storage under (#767). Only the root's owner changes: no entry, nothing below it.
    """
    print(f"{root} is owned by {_owner(root) or 'an unknown account'}", flush=True)
    subprocess.run(["icacls", str(root)], check=False)
    changed = subprocess.run(
        ["icacls", str(root), "/setowner", f"*{ADMINISTRATORS}"], check=False
    )
    if changed.returncode:
        return f"icacls {root} /setowner exited {changed.returncode}"
    owner = _owner(root)
    if owner != ADMINISTRATORS:
        return f"{root} is owned by {owner or 'an unknown account'} after the change"
    print(f"{root} is now owned by {owner}", flush=True)
    return ""


def _use_fast_drive(args: argparse.Namespace) -> int:
    """C: can stall for seconds on one flush, long enough to time out a healthy Client (#640).

    Run it from a bash step. In a pwsh step of the elevated runner a new folder belongs to
    Administrators, not to the runner's account, and ``provision`` refuses it.
    """
    github_env = os.environ.get("GITHUB_ENV")
    if os.environ.get("GITHUB_ACTIONS") != "true" or not github_env:
        # The new owner stays: elsewhere this would change someone's data drive for good.
        print("::error::use-fast-drive changes the owner of a drive, so it runs only in GitHub "
              "Actions (GITHUB_ACTIONS=true and GITHUB_ENV set). Nothing was changed.")
        return 1
    system = os.environ.get("SystemDrive", "")
    if not system or PureWindowsPath(FAST_DRIVE).drive.upper() == system.upper():
        print(f"::error::{FAST_DRIVE} is or may be the system drive; its owner is not changed.")
        return 1
    if not FAST_DRIVE.is_dir():
        print("::warning::This runner has no D: drive, so the tests use the slower C:.")
        return 0
    problem = _own_drive_root(FAST_DRIVE)
    if problem:
        print(f"::error::The Server would refuse the test files' drive: {problem}.")
        return 1
    folder = FAST_DRIVE / args.folder
    # The Server and Client refuse a folder that other accounts can write to.
    subprocess.run(
        [sys.executable, "-m", "teamup_server.main", "provision", "--path", str(folder)],
        check=True,
    )
    with open(github_env, "a", encoding="utf-8") as env:
        env.writelines(f"{name}={folder}\n" for name in ("TEMP", "TMP", *args.env))
    return 0


def _matching(pattern: str):
    """An argparse type that accepts only text the whole pattern matches."""
    def check(value: str) -> str:
        if not re.fullmatch(pattern, value):
            raise argparse.ArgumentTypeError(f"{value!r} does not match {pattern}")
        return value
    return check


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--policy", type=Path, default=POLICY_PATH)
    commands = parser.add_subparsers(dest="command", required=True)
    excluded = commands.add_parser("run-excluded")
    excluded.add_argument("--out", required=True)
    excluded.add_argument("--ignore-glob", action="append", default=[])
    excluded.add_argument("paths", nargs="+")
    excluded.set_defaults(run=_run_excluded)
    cover = commands.add_parser("coverage")
    cover.add_argument("--linux", type=Path, nargs="+", required=True)
    cover.add_argument("--windows", type=Path, nargs="+", required=True)
    cover.set_defaults(run=_coverage)
    fast = commands.add_parser("use-fast-drive")
    # The nightly clean-up step deletes only a folder with this prefix.
    fast.add_argument("folder", nargs="?", default="tu-ci-tests",
                      type=_matching(r"tu-ci-[a-z0-9-]+"))
    fast.add_argument("--env", action="append", default=[], metavar="NAME",
                      type=_matching(r"[A-Z][A-Z0-9_]*"))
    fast.set_defaults(run=_use_fast_drive)
    args = parser.parse_args(argv)
    return int(args.run(args))


if __name__ == "__main__":
    raise SystemExit(main())
