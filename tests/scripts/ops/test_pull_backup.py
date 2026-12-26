import fcntl
import hashlib
import json
import os
import resource
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
from datetime import UTC, datetime, timedelta
from errno import EIO, ENOSPC
from time import monotonic
from types import SimpleNamespace

import pytest

from scripts.ops import pull_backup

NOW = datetime(2026, 11, 26, 8, 15, tzinfo=UTC)
SOURCES = ("pilot", "primary")
SNAPSHOTS = {
    source: b"SQLite format 3\x00snapshot-" + source.encode() for source in SOURCES
}


@pytest.fixture
def backup_root(tmp_path, monkeypatch):
    root = tmp_path / "backup root"
    root.mkdir(mode=0o700)
    monkeypatch.setattr(pull_backup, "utc_now", lambda: NOW)
    return root


@pytest.fixture
def ssh(monkeypatch):
    responses = {
        source: (0, payload, receipt(payload)) for source, payload in SNAPSHOTS.items()
    }

    def start(command, *, stdin, stdout, stderr, bufsize):
        assert command[:9] == [
            "/usr/bin/ssh",
            "-F",
            "/private/ssh config",
            "-o",
            "BatchMode=yes",
            "-o",
            "StrictHostKeyChecking=yes",
            "-o",
            "ClearAllForwardings=yes",
        ]
        assert command[9:-1] == ["--", "teamup-backup"]
        assert stdin == subprocess.DEVNULL
        assert stdout == stderr == subprocess.PIPE
        assert bufsize == 0
        response = responses[command[-1]]
        if response is None:
            raise subprocess.TimeoutExpired(command, 180, stderr=b"private detail")
        returncode, payload, diagnostic = response

        def stream(data):
            file = tempfile.TemporaryFile(buffering=0)  # noqa: SIM115 - the receiver closes it
            file.write(data)
            file.seek(0)
            return file

        return SimpleNamespace(
            stdout=stream(payload), stderr=stream(diagnostic),
            poll=lambda: returncode, wait=lambda timeout: returncode,
        )

    monkeypatch.setattr(pull_backup.subprocess, "Popen", start)
    return responses


def receipt(payload):
    return (
        b"TEAMUP_BACKUP_SHA256 " + hashlib.sha256(payload).hexdigest().encode() + b"\n"
    )


def run_cli(command, root, *sources):
    options = [command, "--root", str(root)]
    if command == "pull":
        options += ["--ssh-config", "/private/ssh config", "--host", "teamup-backup"]
    else:
        options += ["--max-age-hours", "2"]
    for source in sources or SOURCES:
        options += ["--source", source]
    return pull_backup.main(options)


def generation_name(timestamp):
    return timestamp.strftime("%Y%m%dT%H%M%S.%fZ")


def manifest(timestamp):
    return {
        "version": 1,
        "created_at": timestamp.isoformat(timespec="microseconds").replace(
            "+00:00", "Z"
        ),
        "sources": {
            source: {
                "file": f"{source}.sqlite3",
                "sha256": hashlib.sha256(payload).hexdigest(),
                "size_bytes": len(payload),
            }
            for source, payload in SNAPSHOTS.items()
        },
    }


def write_generation(root, timestamp):
    generation = root / generation_name(timestamp)
    generation.mkdir(mode=0o700)
    (generation / "manifest.json").write_text(json.dumps(manifest(timestamp)))
    for source, payload in SNAPSHOTS.items():
        (generation / f"{source}.sqlite3").write_bytes(payload)
    for entry in generation.iterdir():
        entry.chmod(0o600)
    return generation


def test_publishes_one_private_generation_for_two_sources(backup_root, ssh):
    assert run_cli("pull", backup_root) == 0

    generation = backup_root / generation_name(NOW)
    assert list(backup_root.iterdir()) == [generation]
    assert stat.S_IMODE(generation.stat().st_mode) == 0o700
    assert json.loads((generation / "manifest.json").read_text()) == manifest(NOW)
    for source, payload in SNAPSHOTS.items():
        assert (generation / f"{source}.sqlite3").read_bytes() == payload
    assert all(
        stat.S_IMODE(item.stat().st_mode) == 0o600 for item in generation.iterdir()
    )
    assert run_cli("check", backup_root) == 0


@pytest.mark.parametrize(
    "second_response",
    [
        (1, b"snapshot", b"private remote error"),
        (0, b"truncated", receipt(b"truncated snapshot")),
        (0, b"snapshot", receipt(b"snapshot")[:-2] + b"\n"),
        (0, b"snapshot", receipt(b"snapshot") + b"private remote error\n"),
        (0, b"", receipt(b"")),
        None,
    ],
)
def test_failed_second_source_preserves_prior_generation(
    backup_root, ssh, second_response, capsys
):
    prior = write_generation(backup_root, NOW - timedelta(days=31))
    ssh["primary"] = second_response

    assert run_cli("pull", backup_root) != 0

    assert list(backup_root.iterdir()) == [prior]
    assert (prior / "pilot.sqlite3").read_bytes() == SNAPSHOTS["pilot"]
    output = capsys.readouterr()
    assert output.out == ""
    assert "primary" in output.err
    assert "private remote error" not in output.err
    assert "private detail" not in output.err


@pytest.mark.parametrize("sources", [("pilot", "pilot"), ("../pilot",), ("pilot; id",)])
def test_rejects_unsafe_or_duplicate_sources(backup_root, sources):
    assert run_cli("pull", backup_root, *sources) != 0
    assert list(backup_root.iterdir()) == []


def test_rejects_a_public_or_symlink_root(backup_root, ssh):
    alias = backup_root.with_name("alias")
    alias.symlink_to(backup_root)
    assert run_cli("pull", alias) != 0

    backup_root.chmod(0o755)
    assert run_cli("pull", backup_root) != 0
    assert list(backup_root.iterdir()) == []


def test_pull_requires_an_exclusive_nonblocking_lock(backup_root, ssh):
    root_fd = os.open(backup_root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(root_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert run_cli("pull", backup_root) != 0
    finally:
        os.close(root_fd)

    assert list(backup_root.iterdir()) == []


def test_existing_generation_is_never_replaced(backup_root, ssh):
    generation = write_generation(backup_root, NOW)
    existing = (generation / "manifest.json").read_bytes()

    assert run_cli("pull", backup_root) != 0

    assert list(backup_root.iterdir()) == [generation]
    assert (generation / "manifest.json").read_bytes() == existing


def test_unsynced_publication_is_rolled_back(backup_root, ssh, monkeypatch):
    prior = write_generation(backup_root, NOW - timedelta(hours=1))
    root_inode = backup_root.stat().st_ino
    fsync = os.fsync

    def fail_root_fsync(fd):
        if os.fstat(fd).st_ino == root_inode:
            raise OSError("simulated directory sync error")
        fsync(fd)

    monkeypatch.setattr(pull_backup.os, "fsync", fail_root_fsync)

    assert run_cli("pull", backup_root) != 0

    assert list(backup_root.iterdir()) == [prior]


def test_check_rejects_missing_and_stale_generations(backup_root):
    assert run_cli("check", backup_root) != 0
    write_generation(backup_root, NOW - timedelta(hours=2, seconds=1))
    assert run_cli("check", backup_root) != 0


@pytest.mark.parametrize(
    "damage", ["manifest", "same-size snapshot", "missing", "symlink"]
)
def test_check_fails_if_latest_generation_is_corrupt(backup_root, damage):
    write_generation(backup_root, NOW - timedelta(minutes=60))
    latest = write_generation(backup_root, NOW - timedelta(minutes=1))
    target = latest / "pilot.sqlite3"
    if damage == "manifest":
        (latest / "manifest.json").write_text("{}")
    elif damage == "same-size snapshot":
        target.write_bytes(b"X" * len(SNAPSHOTS["pilot"]))
    else:
        target.unlink()
        if damage == "symlink":
            target.symlink_to(
                backup_root / generation_name(NOW - timedelta(minutes=60)) / target.name
            )

    assert run_cli("check", backup_root) != 0


def test_check_requires_all_configured_sources(backup_root):
    write_generation(backup_root, NOW)

    assert run_cli("check", backup_root, "pilot", "other") != 0


def test_retention_keeps_hourly_and_newest_daily_without_touching_other_paths(
    backup_root, ssh
):
    hourly = [
        write_generation(backup_root, NOW - timedelta(days=7, hours=-offset))
        for offset in (0, 1)
    ]
    daily = write_generation(backup_root, NOW - timedelta(days=8))
    superseded = write_generation(backup_root, NOW - timedelta(days=8, hours=1))
    day_30 = write_generation(backup_root, NOW - timedelta(days=30, hours=1))
    expired = write_generation(backup_root, NOW - timedelta(days=31))
    unrelated = backup_root / "unrelated"
    unrelated.mkdir()
    unrelated_link = backup_root / generation_name(NOW - timedelta(days=32))
    unrelated_link.symlink_to(unrelated)
    unrecognized = write_generation(backup_root, NOW - timedelta(days=33))
    (unrecognized / "unrelated").write_text("keep me")

    assert run_cli("pull", backup_root) == 0

    assert all(
        path.is_dir() for path in [*hourly, daily, day_30, unrelated, unrecognized]
    )
    assert unrelated_link.is_symlink()
    assert (unrecognized / "unrelated").read_text() == "keep me"
    assert not superseded.exists()
    assert not expired.exists()


def test_retention_does_not_follow_symlinked_generation_files(backup_root, ssh):
    expired = write_generation(backup_root, NOW - timedelta(days=31))
    target = backup_root / "unrelated.sqlite3"
    target.write_bytes(SNAPSHOTS["pilot"])
    target.chmod(0o600)
    snapshot = expired / "pilot.sqlite3"
    snapshot.unlink()
    snapshot.symlink_to(target)

    assert run_cli("pull", backup_root) == 0

    assert snapshot.is_symlink()
    assert target.read_bytes() == SNAPSHOTS["pilot"]


def test_pruning_failure_reports_successful_publication_separately(
    backup_root, ssh, monkeypatch, capsys
):
    def fail_pruning(*args):
        raise OSError("private storage detail")

    monkeypatch.setattr(pull_backup, "prune_generations", fail_pruning)

    assert run_cli("pull", backup_root) != 0

    assert (backup_root / generation_name(NOW) / "manifest.json").is_file()
    error = capsys.readouterr().err.lower()
    assert "published" in error
    assert "retention failed" in error
    assert "private storage detail" not in error


def test_interrupted_retention_is_retried_without_touching_unrelated_paths(
    backup_root, ssh, monkeypatch
):
    expired = write_generation(backup_root, NOW - timedelta(days=31))
    abandoned = backup_root / ".teamup-pull-abcd1234"
    abandoned.mkdir(mode=0o700)
    (abandoned / "pilot.sqlite3").write_bytes(b"unfinished")
    unrelated = backup_root / ".teamup-pull-keep"
    unrelated.mkdir(mode=0o700)
    real_rmtree = shutil.rmtree

    def interrupt_pruning(path, *args, **kwargs):
        if str(path).split("/")[-1] == f".teamup-expired-{expired.name}":
            raise OSError("simulated interrupted cleanup")
        return real_rmtree(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(shutil, "rmtree", interrupt_pruning)
        assert run_cli("pull", backup_root) != 0
    pending_cleanup = backup_root / f".teamup-expired-{expired.name}"
    assert pending_cleanup.is_dir()
    assert not expired.exists()
    assert not abandoned.exists()

    monkeypatch.setattr(pull_backup, "utc_now", lambda: NOW + timedelta(hours=1))
    assert run_cli("pull", backup_root) == 0
    assert not pending_cleanup.exists()
    assert unrelated.is_dir()


def test_retention_keeps_an_older_daily_copy_if_newest_is_corrupt(backup_root, ssh):
    newest_daily = write_generation(backup_root, NOW - timedelta(days=8))
    older_daily = write_generation(backup_root, NOW - timedelta(days=8, hours=1))
    (newest_daily / "pilot.sqlite3").write_bytes(b"corrupt")

    assert run_cli("pull", backup_root) == 0

    assert older_daily.is_dir()


def test_metadata_only_check_detects_size_changes_without_rehashing(backup_root):
    generation = write_generation(backup_root, NOW)
    snapshot = generation / "pilot.sqlite3"
    payload = snapshot.read_bytes()
    snapshot.write_bytes(b"A" * len(payload))

    args = [
        "check",
        "--root",
        str(backup_root),
        "--max-age-hours",
        "2",
        "--source",
        "pilot",
        "--source",
        "primary",
    ]
    assert pull_backup.main([*args, "--metadata-only"]) == 0
    assert pull_backup.main(args) != 0

    snapshot.write_bytes(payload[:-1])
    assert pull_backup.main([*args, "--metadata-only"]) != 0


def test_receiver_accepts_an_operator_configured_ssh_deadline(backup_root, monkeypatch):
    def receive(staging, ssh_config, host, source, timeout_seconds):
        assert timeout_seconds == 240
        payload = SNAPSHOTS[source]
        file = staging / f"{source}.sqlite3"
        file.write_bytes(payload)
        file.chmod(0o600)
        return {
            "file": file.name,
            "sha256": hashlib.sha256(payload).hexdigest(),
            "size_bytes": len(payload),
        }

    monkeypatch.setattr(pull_backup, "receive_snapshot", receive)
    assert (
        pull_backup.main(
            [
                "pull",
                "--root",
                str(backup_root),
                "--ssh-config",
                "/private/ssh config",
                "--host",
                "teamup-backup",
                "--source",
                "pilot",
                "--ssh-timeout-seconds",
                "240",
            ]
        )
        == 0
    )


LEDGER = b'{"seq":1}\n'
LEDGER_FILE = "primary.reconciliation.jsonl"


def with_ledger(state="ok", ledger=LEDGER, digest=None):
    payload = SNAPSHOTS["primary"]
    line = f"TEAMUP_BACKUP_LEDGER {state}"
    if ledger is not None:
        line += f" {digest or hashlib.sha256(ledger).hexdigest()} {len(ledger)}"
    return 0, payload + (ledger or b""), receipt(payload) + line.encode() + b"\n"


def write_pair(root, timestamp, problem=None):
    generation = write_generation(root, timestamp)
    data = manifest(timestamp) | {"version": 2}
    data["sources"]["primary"]["ledger"] = {
        "file": LEDGER_FILE,
        "sha256": hashlib.sha256(LEDGER).hexdigest(),
        "size_bytes": len(LEDGER),
        "problem": problem,
    }
    (generation / "manifest.json").write_text(json.dumps(data))
    (generation / LEDGER_FILE).write_bytes(LEDGER)
    (generation / LEDGER_FILE).chmod(0o600)
    return generation


def stored_ledger(root, timestamp=NOW):
    data = json.loads((root / generation_name(timestamp) / "manifest.json").read_text())
    return data["version"], data["sources"]["primary"].get("ledger")


def test_publishes_the_ledger_beside_its_database(backup_root, ssh):
    ssh["primary"] = with_ledger()

    assert run_cli("pull", backup_root) == 0

    generation = backup_root / generation_name(NOW)
    assert (generation / "primary.sqlite3").read_bytes() == SNAPSHOTS["primary"]
    assert (generation / LEDGER_FILE).read_bytes() == LEDGER
    assert stat.S_IMODE((generation / LEDGER_FILE).stat().st_mode) == 0o600
    assert stored_ledger(backup_root) == (2, {
        "file": LEDGER_FILE, "sha256": hashlib.sha256(LEDGER).hexdigest(),
        "size_bytes": len(LEDGER), "problem": None,
    })
    assert not (generation / "pilot.reconciliation.jsonl").exists()
    assert run_cli("check", backup_root) == 0


@pytest.mark.parametrize("ledger", [LEDGER, None], ids=["copy", "no-copy"])
def test_a_ledger_problem_keeps_the_database_and_fails_the_jobs(backup_root, ssh, capsys, ledger):
    ssh["primary"] = with_ledger("refused", ledger)

    assert run_cli("pull", backup_root) == 1

    assert "published" in (error := capsys.readouterr().err) and "primary: refused" in error
    generation = backup_root / generation_name(NOW)
    assert (generation / "primary.sqlite3").read_bytes() == SNAPSHOTS["primary"]
    assert (generation / LEDGER_FILE).exists() == (ledger is not None)
    assert run_cli("check", backup_root) == 1
    assert "primary: refused" in capsys.readouterr().err


def test_a_response_that_broke_off_publishes_nothing(backup_root, ssh):
    code, payload, diagnostic = with_ledger()
    for broken in (
        (code, payload[:-1], diagnostic),
        (code, payload[: -len(LEDGER)], diagnostic),
        (code, payload[:3], diagnostic),
        (code, payload, receipt(SNAPSHOTS["primary"])),
        (code, payload, diagnostic[:-5]),
        (code, payload, diagnostic + b"x" * 100_000),
        (255, payload, diagnostic),
        with_ledger(digest="0" * 64),
        with_ledger("ok", None),
        with_ledger("none"),
    ):
        ssh["primary"] = broken
        assert run_cli("pull", backup_root) == 1
        assert list(backup_root.iterdir()) == []


def test_a_local_disk_without_room_for_the_ledger_keeps_the_database(
    backup_root, ssh, monkeypatch
):
    ssh["primary"] = with_ledger()

    def full(*_):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(pull_backup.shutil, "copyfileobj", full)
    assert run_cli("pull", backup_root) == 1
    assert stored_ledger(backup_root) == (2, {"problem": "not_copied"})
    generation = backup_root / generation_name(NOW)
    assert (generation / "primary.sqlite3").read_bytes() == SNAPSHOTS["primary"]
    assert not (generation / LEDGER_FILE).exists()


def test_a_ledger_that_is_no_longer_sent_is_reported_until_the_source_says_none(
    backup_root, ssh, monkeypatch, capsys
):
    write_pair(backup_root, NOW - timedelta(hours=3))
    plain = ssh["primary"]
    answers = [(plain, 1), (plain, 1), (with_ledger("none", None), 0), (plain, 0)]
    for hours, (answer, code) in enumerate(answers):
        ssh["primary"] = answer
        now = NOW + timedelta(hours=hours)
        monkeypatch.setattr(pull_backup, "utc_now", lambda now=now: now)
        assert run_cli("pull", backup_root) == code
        assert ("primary: not_sent" in capsys.readouterr().err) == bool(code)
        expected = (2, {"problem": "not_sent"}) if code else (1, None)
        assert stored_ledger(backup_root, now) == expected


@pytest.mark.parametrize("damage", ["changed", "removed", "readable", "unlisted"])
def test_check_covers_the_ledger_copy(backup_root, damage):
    generation = write_pair(backup_root, NOW)
    assert run_cli("check", backup_root) == 0
    ledger = generation / LEDGER_FILE
    if damage == "changed":
        ledger.write_bytes(LEDGER.replace(b"1", b"2"))
    elif damage == "removed":
        ledger.unlink()
    elif damage == "readable":
        ledger.chmod(0o644)
    else:
        (generation / "manifest.json").write_text(json.dumps(manifest(NOW)))
    assert run_cli("check", backup_root) == 1


@pytest.mark.parametrize("change", [
    {"file": "../primary.reconciliation.jsonl"}, {"sha256": "x"}, {"size_bytes": -1},
    {"size_bytes": True}, {"problem": ""}, {"problem": 1}, {"more": 1},
], ids=["file", "digest", "size", "type", "empty", "number", "field"])
def test_a_damaged_ledger_record_is_refused(backup_root, change, capsys):
    path = write_pair(backup_root, NOW) / "manifest.json"
    data = json.loads(path.read_text())
    data["sources"]["primary"]["ledger"] |= change
    path.write_text(json.dumps(data))
    assert run_cli("check", backup_root) == 1
    assert "invalid generation manifest" in capsys.readouterr().err


def test_retention_deletes_a_pair_together_and_prefers_a_complete_one(backup_root, ssh):
    day = NOW - timedelta(days=8)
    newest = write_pair(backup_root, day, "refused")
    also_refused = write_pair(backup_root, day - timedelta(hours=1), "refused")
    complete = write_pair(backup_root, day - timedelta(hours=2))
    superseded = write_pair(backup_root, day - timedelta(hours=3))
    expired = write_pair(backup_root, NOW - timedelta(days=31))
    ssh["primary"] = with_ledger()

    assert run_cli("pull", backup_root) == 0

    kept = {newest, complete, backup_root / generation_name(NOW)}
    assert set(backup_root.iterdir()) == kept, (also_refused, superseded, expired)
    assert (complete / LEDGER_FILE).exists()


@pytest.mark.parametrize("room", ["database", "nothing"])
def test_a_disk_that_fills_up_during_the_transfer_keeps_a_whole_database(
    backup_root, ssh, monkeypatch, capsys, room
):
    database, ledger = b"d" * 200_000, b"l" * 200_000
    monkeypatch.setitem(SNAPSHOTS, "primary", database)
    ssh["primary"] = with_ledger(ledger=ledger)
    before = resource.getrlimit(resource.RLIMIT_FSIZE)
    limit = 300_000 if room == "database" else 100_000
    start = pull_backup.subprocess.Popen

    def start_then_fill_up(*args, **streams):
        resource.setrlimit(resource.RLIMIT_FSIZE, before)  # The far end has room.
        process = start(*args, **streams)
        resource.setrlimit(resource.RLIMIT_FSIZE, (limit, before[1]))
        return process

    monkeypatch.setattr(pull_backup.subprocess, "Popen", start_then_fill_up)
    try:
        assert run_cli("pull", backup_root) == 1
    finally:
        resource.setrlimit(resource.RLIMIT_FSIZE, before)
    error = capsys.readouterr().err
    if room == "nothing":
        assert "no room" in error
        assert list(backup_root.iterdir()) == []
        return
    assert "primary: not_copied" in error
    assert stored_ledger(backup_root) == (2, {"problem": "not_copied"})
    assert (backup_root / generation_name(NOW) / "primary.sqlite3").read_bytes() == database


def test_an_unknown_ledger_warns_and_succeeds(backup_root, ssh, monkeypatch, capsys):
    ssh["primary"] = with_ledger("unknown", None)
    for hours in (0, 1):  # The second run has an "unknown" before it, which is no ledger.
        now = NOW + timedelta(hours=hours)
        monkeypatch.setattr(pull_backup, "utc_now", lambda now=now: now)
        assert run_cli("pull", backup_root) == 0
        assert "not known whether primary uses" in capsys.readouterr().err
        assert stored_ledger(backup_root, now) == (2, {"problem": "unknown"})
        assert run_cli("check", backup_root) == 0
        assert "not known whether primary uses" in capsys.readouterr().err


def test_an_unknown_ledger_after_a_known_one_fails(backup_root, ssh, capsys):
    write_pair(backup_root, NOW - timedelta(hours=1))
    ssh["primary"] = with_ledger("unknown", None)
    assert run_cli("pull", backup_root) == 1
    assert "primary: not_sent" in capsys.readouterr().err


def test_a_retention_failure_does_not_hide_the_ledger_problem(
    backup_root, ssh, monkeypatch, capsys
):
    def fail_pruning(*args):
        raise OSError

    ssh["primary"] = with_ledger("refused")
    monkeypatch.setattr(pull_backup, "prune_generations", fail_pruning)
    assert run_cli("pull", backup_root) == 1
    error = capsys.readouterr().err
    assert "retention failed" in error and "primary: refused" in error


def test_a_response_is_stored_whole_when_each_write_takes_only_a_part(
    backup_root, ssh, monkeypatch
):
    ssh["primary"] = with_ledger()
    write = os.write
    monkeypatch.setattr(pull_backup.os, "write", lambda fd, data: write(fd, data[:7]))
    assert run_cli("pull", backup_root) == 0
    generation = backup_root / generation_name(NOW)
    assert (generation / "primary.sqlite3").read_bytes() == SNAPSHOTS["primary"]
    assert (generation / LEDGER_FILE).read_bytes() == LEDGER


def test_a_broken_disk_is_not_called_a_full_one(backup_root, ssh, monkeypatch, capsys):
    def broken(*_):
        raise OSError(EIO, "private detail")

    monkeypatch.setattr(pull_backup.os, "write", broken)
    assert run_cli("pull", backup_root) == 1
    error = capsys.readouterr().err
    assert os.strerror(EIO) in error
    assert "no room" not in error and "private detail" not in error
    assert list(backup_root.iterdir()) == []


def test_a_wrong_ledger_length_on_a_full_disk_is_an_invalid_receipt(
    backup_root, ssh, monkeypatch, capsys
):
    def full(*_):
        raise OSError(ENOSPC, "full")

    code, payload, _ = with_ledger()
    line = f"TEAMUP_BACKUP_LEDGER ok {'0' * 64} {len(payload) + 1}\n".encode()
    ssh["primary"] = (code, payload, receipt(SNAPSHOTS["primary"]) + line)
    monkeypatch.setattr(pull_backup.os, "write", full)
    assert run_cli("pull", backup_root, "primary") == 1
    assert "invalid SSH checksum receipt for primary" in capsys.readouterr().err


@pytest.mark.parametrize("ends", [True, False], ids=["success", "timeout"])
def test_a_process_that_ssh_leaves_behind_does_not_hold_the_job(
    backup_root, tmp_path, monkeypatch, capsys, ends
):
    """A real child, whose own child keeps the output open for longer than any limit here."""
    payload, left = SNAPSHOTS["pilot"], tmp_path / "left-behind"
    script = f"""
import pathlib, subprocess, sys, time
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"], stderr=2)
pathlib.Path({str(left)!r}).write_text(str(child.pid))
sys.stdout.buffer.write({payload!r})
sys.stdout.flush()
sys.stderr.write({receipt(payload).decode()!r})
sys.stderr.flush()
time.sleep({0 if ends else 120})
"""
    start, started = subprocess.Popen, []

    def ssh(_command, **streams):
        started.append(start([sys.executable, "-c", script], **streams))
        return started[-1]

    monkeypatch.setattr(pull_backup.subprocess, "Popen", ssh)
    limit = 30 if ends else 3
    command = [
        "pull", "--root", str(backup_root), "--ssh-config", "/unused", "--host", "unused",
        "--source", "pilot", "--ssh-timeout-seconds", str(limit),
    ]
    began = monotonic()
    try:
        status = pull_backup.main(command)
        took = monotonic() - began
        os.kill(int(left.read_text()), 0)  # It is still there, so this proves something.
        assert started[0].returncode is not None, "the receiver left SSH itself running"
    finally:
        os.kill(int(left.read_text()), signal.SIGKILL)
        started[0].kill()
    assert took < (limit if ends else 25)
    assert status == (0 if ends else 1), capsys.readouterr().err
    if ends:
        copy = backup_root / generation_name(NOW) / "pilot.sqlite3"
        assert copy.read_bytes() == payload
    else:
        assert "timed out" in capsys.readouterr().err
        assert list(backup_root.iterdir()) == []
    with pull_backup.private_directory(backup_root) as fd:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def pull_from(monkeypatch, root, payload, diagnostic, scratch, fill=None):
    """Run the receiver with a real child that sends its receipt after everything else."""
    response = scratch / "response"
    response.write_bytes(payload)
    script = f"""
import os, shutil, sys
with open({str(response)!r}, "rb") as file:
    shutil.copyfileobj(file, sys.stdout.buffer)
sys.stdout.flush()
if {fill is not None}:  # The last bytes that the response itself left free.
    file = os.open({str(fill)!r}, os.O_WRONLY | os.O_CREAT)
    size = 1 << 20
    while size:
        try:
            os.write(file, b"f" * size)
            os.fsync(file)
        except OSError:
            size //= 2
sys.stderr.write({diagnostic.decode()!r})
"""
    start = subprocess.Popen
    with monkeypatch.context() as patch:
        patch.setattr(
            pull_backup.subprocess, "Popen",
            lambda _ssh, **streams: start([sys.executable, "-c", script], **streams),
        )
        return run_cli("pull", root, "primary")


def test_a_really_full_disk_publishes_every_database_that_fits(
    small_disk, tmp_path, monkeypatch, capsys
):
    """Whatever room is left, the outcome is a whole database or a loud failure."""
    database, ledger = b"d" * 1_500_000, b"l" * 1_500_000
    monkeypatch.setitem(SNAPSHOTS, "primary", database)
    _, payload, diagnostic = with_ledger(ledger=ledger)
    ballast = small_disk / "ballast"
    outcomes = {}
    for spare in (-200_000, 100_000, 750_000, 1_400_000, 2_000_000, 3_300_000):
        root = small_disk / "backups"
        root.mkdir(mode=0o700)
        disk = os.statvfs(small_disk)
        free = disk.f_bavail * disk.f_frsize
        with ballast.open("wb") as file:
            file.write(b"b" * (free - len(database) - spare))
            os.fsync(file.fileno())
        status = pull_from(monkeypatch, root, payload, diagnostic, tmp_path)
        error = capsys.readouterr().err
        generations = list(root.iterdir())
        if generations:
            [generation] = generations
            assert (generation / "primary.sqlite3").read_bytes() == database
            data = json.loads((generation / "manifest.json").read_text())
            outcomes[spare] = data["sources"]["primary"]["ledger"]["problem"] or "complete"
            assert status == (outcomes[spare] != "complete"), error
        else:
            assert status == 1
            outcomes[spare] = "no room" if "no room" in error else error
        ballast.unlink()
        shutil.rmtree(root)
    assert outcomes == {
        -200_000: "no room", 100_000: "not_copied", 750_000: "not_copied",
        1_400_000: "not_copied", 2_000_000: "not_copied", 3_300_000: "complete",
    }


def test_the_receipt_needs_no_room_on_the_full_disk(small_disk, tmp_path, monkeypatch, capsys):
    database, ledger = b"d" * 1_500_000, b"l" * 6_000_000
    monkeypatch.setitem(SNAPSHOTS, "primary", database)
    _, payload, diagnostic = with_ledger(ledger=ledger)
    root = small_disk / "backups"
    root.mkdir(mode=0o700)
    (small_disk / "ballast").write_bytes(b"b" * 2_000_000)
    filler = small_disk / "filler"

    status = pull_from(monkeypatch, root, payload, diagnostic, tmp_path, fill=filler)

    assert filler.exists()
    assert status == 1
    assert "primary: not_copied" in capsys.readouterr().err
    [generation] = root.iterdir()
    assert (generation / "primary.sqlite3").read_bytes() == database


def test_a_flood_of_diagnostics_is_read_but_not_kept(tmp_path):
    script = "import sys; sys.stderr.write('x' * 5_000_000); sys.stdout.write('end')"
    with (tmp_path / "stored").open("wb") as stored:
        status, size, receipt_ = pull_backup.run_capture(
            [sys.executable, "-c", script], stored, 60
        )
    assert (status, size) == (0, 3)
    assert receipt_ == b"x" * (pull_backup.MAX_RECEIPT_BYTES + 1)


def test_an_untested_ledger_says_which_setting_is_missing(backup_root, ssh, capsys):
    for state, helps in (("untested", True), ("refused", False)):
        ssh["primary"] = with_ledger(state)
        assert run_cli("pull", backup_root) == 1
        assert ("set teamup_server" in capsys.readouterr().err) == helps
        assert run_cli("check", backup_root) == 1
        assert ("set teamup_server" in capsys.readouterr().err) == helps
        shutil.rmtree(backup_root / generation_name(NOW))
