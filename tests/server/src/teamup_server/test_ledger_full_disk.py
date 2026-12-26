"""A ledger on a file system that is really full (#904).

Contract: docs/modules/server-backup.md, "Reconcile surviving decisions before promotion".
"""

import os
import sqlite3
import subprocess
import sys
from contextlib import closing

import pytest
from teamup_core.reconciliation_ledger import (
    ReconciliationLedger,
    load_and_verify_ledger,
)
from teamup_server.collaboration import Collaboration
from teamup_server.private_paths import create_private_directory

from tests.scenarios._stack import Api, Server, Workspace, new_secret

NOW = "2026-12-26T00:00:00Z"
# No file system used here gives out less than this or a whole fraction of it at a time.
UNIT = 4096
ROOM_LEFT = 40


@pytest.fixture
def small_disk(tmp_path):
    """A small file system of its own, so that a test can really fill it.

    macOS mounts an image without more rights. Linux and Windows need an administrator: a
    hosted runner is one, and only there the test must not be left out.
    """
    folder = tmp_path / "disk"
    folder.mkdir()
    if sys.platform == "darwin":
        image = tmp_path / "disk.dmg"
        mount = [
            ["hdiutil", "create", "-quiet", "-size", "8m", "-fs", "HFS+", str(image)],
            ["hdiutil", "attach", "-quiet", "-nobrowse", "-mountpoint", str(folder), str(image)],
        ]
        unmount = ["hdiutil", "detach", "-quiet", "-force", str(folder)]
    elif sys.platform == "win32":
        image, script = tmp_path / "disk.vhd", tmp_path / "create.txt"
        script.write_text(f'create vdisk file="{image}" maximum=64 type=fixed\n')
        shell = ["powershell", "-NoProfile", "-NonInteractive", "-Command"]
        mount = [["diskpart", "/s", str(script)], [*shell, (
            "$ErrorActionPreference = 'Stop'; "
            f"$disk = Mount-DiskImage -ImagePath '{image}' -NoDriveLetter -PassThru"
            " | Get-DiskImage | Get-Disk; "
            "$disk | Initialize-Disk -PartitionStyle MBR; "
            "$part = New-Partition -DiskNumber $disk.Number -UseMaximumSize; "
            "$part | Format-Volume -FileSystem NTFS -Confirm:$false | Out-Null; "
            f"$part | Add-PartitionAccessPath -AccessPath '{folder}'"
        )]]
        unmount = [*shell, f"Dismount-DiskImage -ImagePath '{image}' -ErrorAction Stop | Out-Null"]
    else:
        options = f"size=8m,mode=0700,uid={os.getuid()},gid={os.getgid()}"
        mount = [["sudo", "-n", "mount", "-t", "tmpfs", "-o", options, "tmpfs", str(folder)]]
        unmount = ["sudo", "-n", "umount", str(folder)]
    try:
        for command in mount:
            subprocess.run(command, check=True, capture_output=True, timeout=90)
    except (OSError, subprocess.CalledProcessError) as error:
        if "GITHUB_ACTIONS" in os.environ:
            print(getattr(error, "stdout", None), getattr(error, "stderr", None))
            subprocess.run(unmount, check=False, capture_output=True, timeout=90)
            raise
        pytest.skip(f"a file system of its own needs more rights here: {error}")
    try:
        yield folder
    finally:
        subprocess.run(unmount, check=True, capture_output=True, timeout=90)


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
    filler = fill(small_disk)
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


def test_a_server_goes_on_after_its_ledger_found_the_disk_full(ws, small_disk):
    data = create_private_directory(ws.path("server"))
    ledger = small_disk / "ledger.jsonl"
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

        filler = fill(small_disk)
        assert remove(carol).status_code == 500
        assert ledger.read_bytes() == before

        # The disk is still full, and the refused decision was not committed.
        server.restart()
        filler.unlink()
        answer = remove(carol)
        assert answer.status_code == 200, answer.text
    server.stop()
    *_, entry = load_and_verify_ledger(ledger, expected_deployment_id=deployment)
    assert (entry.seq, entry.kind) == (3, "membership_revoked")
