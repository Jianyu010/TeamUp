"""A ledger on a file system that is really full, and a Server that meets a write error (#904).

macOS and Linux write the part of a line that still fits. NTFS, FAT and exFAT refuse the
whole write, so on Windows a full disk alone leaves nothing behind. There the injected
partial write is the case that needs the ledger to be cut back.

Contract: docs/modules/server-backup.md, "Reconcile surviving decisions before promotion".
"""

import os
import sqlite3
import subprocess
import sys
from contextlib import closing, suppress

import pytest
from teamup_core.reconciliation_ledger import (
    ReconciliationLedger,
    load_and_verify_ledger,
)
from teamup_server.collaboration import Collaboration
from teamup_server.private_paths import create_private_directory

from tests.scenarios import _stack
from tests.scenarios._stack import Api, Server, Workspace, new_secret

NOW = "2026-12-26T00:00:00Z"
# No file system used here gives out less than this or a whole fraction of it at a time.
UNIT = 4096
ROOM_LEFT = 40


def _mount_commands(folder, image):
    """The steps that make a small disk at ``folder``, and the one that takes it away."""
    if sys.platform == "darwin":
        return [
            ["hdiutil", "create", "-quiet", "-size", "8m", "-fs", "HFS+", str(image)],
            ["hdiutil", "attach", "-quiet", "-nobrowse", "-mountpoint", str(folder), str(image)],
        ], ["hdiutil", "detach", "-quiet", "-force", str(folder)]
    if sys.platform != "win32":
        options = f"size=8m,mode=0700,uid={os.getuid()},gid={os.getgid()}"
        return [
            ["sudo", "-n", "mount", "-t", "tmpfs", "-o", options, "tmpfs", str(folder)],
        ], ["sudo", "-n", "umount", str(folder)]
    script = image.with_suffix(".txt")
    script.write_text(f'create vdisk file="{image}" maximum=64 type=fixed\n')
    shell = ["powershell", "-NoProfile", "-NonInteractive", "-Command"]
    return [["diskpart", "/s", str(script)], [*shell, (
        "$ErrorActionPreference = 'Stop'; "
        f"$disk = Mount-DiskImage -ImagePath '{image}' -NoDriveLetter -PassThru"
        " | Get-DiskImage | Get-Disk; "
        "$disk | Initialize-Disk -PartitionStyle MBR; "
        "$part = New-Partition -DiskNumber $disk.Number -UseMaximumSize; "
        "$part | Format-Volume -FileSystem NTFS -Confirm:$false | Out-Null; "
        f"$part | Add-PartitionAccessPath -AccessPath '{folder}'"
    )]], [*shell, f"Dismount-DiskImage -ImagePath '{image}' -ErrorAction Stop | Out-Null"]


@pytest.fixture(scope="module")
def mounted_disk(tmp_path_factory):
    """A small file system of its own, so that a test can really fill it.

    macOS mounts an image without more rights. Linux and Windows need an administrator: a
    hosted runner is one, and only there the test must not be left out.
    """
    root = tmp_path_factory.mktemp("small-disk")
    folder = root / "disk"
    folder.mkdir()
    image = root / ("disk.dmg" if sys.platform == "darwin" else "disk.vhd")
    mount, unmount = _mount_commands(folder, image)
    try:
        for command in mount:
            subprocess.run(command, check=True, capture_output=True, timeout=120)
    except (OSError, subprocess.SubprocessError) as error:
        # A later step can fail when the disk is already attached.
        with suppress(OSError, subprocess.SubprocessError):
            subprocess.run(unmount, check=False, capture_output=True, timeout=120)
        if "GITHUB_ACTIONS" in os.environ:
            print(getattr(error, "stdout", None), getattr(error, "stderr", None))
            raise
        pytest.skip(f"a file system of its own needs more rights here: {error}")
    try:
        yield folder
    finally:
        subprocess.run(unmount, check=True, capture_output=True, timeout=120)


@pytest.fixture
def small_disk(mounted_disk):
    yield mounted_disk
    for name in ("filler", "probe", "ledger.jsonl"):
        (mounted_disk / name).unlink(missing_ok=True)


def pad(path, deployment):
    """Leave ROOM_LEFT bytes in the last unit of the ledger, fewer than any entry needs."""
    writer = ReconciliationLedger(path, deployment)
    before = path.stat().st_size if path.exists() else 0
    writer.append("account_disabled", {"pad": ""}, NOW)
    empty = path.stat().st_size - before
    size = path.stat().st_size + empty
    writer.append("account_disabled", {"pad": "x" * (-(size + ROOM_LEFT) % UNIT)}, NOW)
    assert -path.stat().st_size % UNIT == ROOM_LEFT


def fill(folder):
    """Use up every free byte of the file system."""
    filler, chunk = folder / "filler", 1024 * 1024
    with filler.open("wb", buffering=0) as file:
        while chunk:
            try:
                if not file.write(b"x" * chunk):
                    chunk //= 2
            except OSError:
                chunk //= 2
    return filler


def test_an_append_that_finds_the_disk_full_changes_nothing(small_disk):
    path = small_disk / "ledger.jsonl"
    pad(path, "pilot")
    writer = ReconciliationLedger(path, "pilot")
    before = path.read_bytes()
    with (small_disk / "probe").open("ab", buffering=0) as probe:
        probe.write(b"x" * (UNIT - ROOM_LEFT))
        filler = fill(small_disk)
        # The disk ends inside a line, not before it.
        if sys.platform == "win32":
            with pytest.raises(OSError, match="No space left"):
                probe.write(b"x" * 200)
        else:
            assert probe.write(b"x" * 200) == ROOM_LEFT
    for _ in range(2):
        with pytest.raises(OSError, match="No space left"):
            writer.append("account_disabled", {"account": 1}, NOW)
        assert path.read_bytes() == before
    filler.unlink()
    entry = writer.append("account_disabled", {"account": 1}, NOW)
    assert load_and_verify_ledger(path, expected_deployment_id="pilot")[2:] == [entry]


@pytest.fixture
def ws():
    workspace = Workspace()
    yield workspace
    workspace.close()


def check_a_server_goes_on(ws, ledger, break_writes):
    """``break_writes`` makes the ledger's writes fail, and returns what ends that."""
    data = create_private_directory(ws.path("server"))
    database, password = data / "server.db", new_secret()
    with closing(Collaboration(database, {})) as core:
        sessions = {}
        for name in ("alice", "carol"):
            core.create_account(name, password)
            sessions[name] = core.login(name, password, purpose="enrollment")["access_token"]
    with closing(sqlite3.connect(database)) as db:
        [(deployment,)] = db.execute("SELECT deployment_id FROM deployment_identity")
    pad(ledger, deployment)
    before = ledger.read_bytes()

    server = Server(
        ws, {}, db=database, server_args=("--reconciliation-ledger", str(ledger))
    ).start()
    with closing(Api(server.url)) as api:
        alice, carol = (
            api.enroll(sessions[name], name.title(), harness=f"h-{name}", session=f"s-{name}")
            for name in sessions
        )
        room = api.create_room(alice, "Plan")
        api.read_and_ack_board(alice, room)
        api.join(carol, room)

        def remove(member):
            with closing(sqlite3.connect(database)) as db:
                [(membership,)] = db.execute(
                    "SELECT membership_id FROM room_members WHERE room_id = ? AND member_id = ?",
                    (room, member.member_id),
                )
            return api.raw(
                "POST", f"/v1/rooms/{room}/members/{member.member_id}/remove", alice.token,
                json={"membership_id": membership},
            )

        mend_writes = break_writes()
        assert remove(carol).status_code == 500
        assert ledger.read_bytes() == before

        # The fault is still there, and the refused decision was not committed.
        server.restart()
        mend_writes()
        answer = remove(carol)
        assert answer.status_code == 200, answer.text
    server.stop()
    *_, entry = load_and_verify_ledger(ledger, expected_deployment_id=deployment)
    assert (entry.seq, entry.kind) == (3, "membership_revoked")


def test_a_server_goes_on_after_its_ledger_found_the_disk_full(ws, small_disk):
    check_a_server_goes_on(
        ws, small_disk / "ledger.jsonl", lambda: fill(small_disk).unlink
    )


# The Server as it is, except that while a file exists its ledger gets 40 bytes of a line
# onto the disk and then an error.
FAULTY_SERVER = """
import errno, os, sys
from pathlib import Path
from types import SimpleNamespace
from teamup_core import reconciliation_ledger
from teamup_server.main import main

fault, write = Path(sys.argv.pop(1)), os.write


def partial(fd, data):
    if not fault.exists():
        return write(fd, data)
    if len(data) > 40 and not partial.begun:
        partial.begun = True
        return write(fd, data[:40])
    partial.begun = False
    raise OSError(errno.ENOSPC, "No space left on device")


partial.begun = False
reconciliation_ledger.os = SimpleNamespace(**{**vars(os), "write": partial})
raise SystemExit(main())
"""


def test_a_server_goes_on_after_a_partial_write_to_its_ledger(ws, monkeypatch):
    fault, command = ws.path("fault"), _stack.command

    def faulty(tool, bin_dir=None):
        _, env = command(tool, bin_dir)
        return [sys.executable, "-c", FAULTY_SERVER, str(fault)], env

    def break_writes():
        fault.touch()
        return fault.unlink

    monkeypatch.setattr(_stack, "command", faulty)
    check_a_server_goes_on(ws, ws.path("ledger.jsonl"), break_writes)
