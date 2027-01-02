"""Archive pressure and the weekly isolated online backup/restore drill."""

import asyncio
import hashlib
import json
import subprocess
import sys
import time
from contextlib import closing
from datetime import UTC, datetime
from itertools import count
from pathlib import Path
from unittest.mock import patch

import httpx

from tests._private import provision_private_root
from tests._same_account import answered_no
from tests.scenarios import _results, _stack
from tests.scenarios._legacy_invitations import seed_legacy_invitation
from tests.scenarios.perf import _http
from tests.scenarios.perf.benchmarks import metric, ms

OPS = _stack.ROOT / "scripts" / "ops"
# How long the capture waits for a source write in the middle of its snapshot.
WRITE_DURING_SNAPSHOT_WITHIN = 10


def _auth(member):
    return {"Authorization": f"Bearer {member.token}"}


def _post_json(url: str, payload: dict) -> httpx.Response:
    return httpx.post(url, json=payload, trust_env=False)


def _reconcile_restore(db_path, ledger_path) -> None:
    srv_argv, srv_env = _stack.command("server")
    reconcile = subprocess.run(
        [
            *srv_argv,
            "reconcile-restore",
            "--db",
            str(db_path),
            "--ledger",
            str(ledger_path),
        ],
        capture_output=True,
        text=True,
        env=_stack.clean_env() | srv_env,
        timeout=_stack.allow(30),
        check=False,
    )
    assert reconcile.returncode == 0, reconcile.stderr or reconcile.stdout


async def _create_room(client, number):
    response = await client.post("/v1/rooms", json={"name": f"Archive load {number}"})
    response.raise_for_status()
    return response.json()["room_id"]


async def _archive_room(client, room):
    response = await client.post(f"/v1/rooms/{room}/archive")
    response.raise_for_status()
    archived = response.json()
    assert archived["room_id"] == room
    assert archived["archive_reason"] == "goal_reached"
    return archived


async def _bounded_map(run, items, *, workers):
    # One shared iterator bounds the number of outstanding HTTP requests.
    entries = iter(items)

    async def consume():
        return [await run(item) for item in entries]

    async with asyncio.TaskGroup() as group:
        tasks = [group.create_task(consume()) for _ in range(workers)]
    return [value for task in tasks for value in task.result()]


async def archive_writes(ws, quick, profile):
    background, races = (
        (12, 6) if quick else ((2500, 120) if profile == "weekly" else (300, 30))
    )
    server = _stack.Server(ws, {}).start()
    key = server.account_key("owner")  # A human account owns the creator (#289).
    with closing(server.api()) as api:
        creator = api.enroll(key, "Archive load creator", session="creator")

    async with httpx.AsyncClient(
        base_url=server.url,
        headers=_auth(creator),
        timeout=_stack.allow(10),
        limits=_http.limits(),
        trust_env=False,
    ) as client:
        await _bounded_map(
            lambda number: _create_room(client, number), range(background), workers=8
        )

        async def race(number):
            room = await _create_room(client, background + number)
            path = f"/v1/rooms/{room}"
            response = await client.get(f"{path}/board")
            response.raise_for_status()
            response = await client.post(
                f"{path}/board/ack", json={"version": response.json()["version"]}
            )
            response.raise_for_status()
            body = {"client_message_id": f"before-{number}", "text": "Before archive"}
            response = await client.post(f"{path}/messages", json=body)
            response.raise_for_status()
            before = response.json()

            async def close_room():
                started = time.perf_counter()
                receipt = await _archive_room(client, room)
                return receipt, ms(time.perf_counter() - started)

            async with asyncio.TaskGroup() as group:
                archive = group.create_task(close_room())
                send = group.create_task(
                    client.post(
                        f"{path}/messages",
                        json={
                            "client_message_id": f"race-{number}",
                            "text": "Racing chat",
                        },
                    )
                )

            receipt, took = archive.result()
            racing = send.result()
            expected = [before]
            if racing.status_code == 200:
                expected.append(racing.json())
            else:
                assert racing.status_code == 409, racing.status_code
                assert racing.json()["error"]["code"] == "room_archived"
            response = await client.get(f"{path}/messages")
            response.raise_for_status()
            assert response.json()["messages"] == answered_no(*expected), (
                "archive/send race changed history"
            )
            assert await _archive_room(client, room) == receipt
            return took, racing.is_success

        samples = await _bounded_map(race, range(races), workers=8)
        response = await client.get("/v1/rooms")
        response.raise_for_status()
        assert len(response.json()["rooms"]) == background

    committed = sum(wrote for _, wrote in samples)
    return [
        metric(
            "NP-08-write",
            "archive_transition_latency",
            "ms",
            {"profile": profile, "background_rooms": background, "workers": 8},
            _results.stats([took for took, _ in samples]),
            racing_chat_commits=committed,
            racing_chat_rejections=races - committed,
        )
    ]


async def archive_reads(ws, quick, profile):
    total, readers = (
        (24, 2) if quick else ((3000, 8) if profile == "weekly" else (300, 4))
    )
    page_size = 10 if quick else 50
    server = _stack.Server(ws, {}).start()
    key = server.account_key("owner")  # A human account owns the creator (#289).
    with closing(server.api()) as api:
        creator = api.enroll(key, "Archive reader", session="reader")
        # A separate account, so the outsider is never trusted in the creator's rooms.
        outsider_key = server.account_key("outsider")
        outsider = api.enroll(outsider_key, "Archive outsider", session="outsider")
        live = api.create_room(creator, "Active room")

    async with httpx.AsyncClient(
        base_url=server.url,
        headers=_auth(creator),
        timeout=_stack.allow(10),
        limits=_http.limits(),
        trust_env=False,
    ) as client:

        async def seed(number):
            return await _archive_room(client, await _create_room(client, number))

        records = await _bounded_map(seed, range(total), workers=8)
        expected = sorted(records, key=lambda record: record["room_id"])

        async def scan():
            started = time.perf_counter()
            after, page_times = None, []
            for offset in range(0, total, page_size):
                params = {"limit": page_size}
                if after:
                    params["after"] = after
                page_start = time.perf_counter()
                response = await client.get("/v1/rooms/archive", params=params)
                response.raise_for_status()
                page_times.append(ms(time.perf_counter() - page_start))
                page = response.json()
                expected_page = expected[offset : offset + page_size]
                assert page["rooms"] == expected_page, (
                    f"archive page differs at offset {offset}"
                )
                after = page["next_after"]
                assert after == (
                    expected_page[-1]["room_id"] if offset + page_size < total else None
                )
            return page_times, ms(time.perf_counter() - started)

        async with asyncio.TaskGroup() as group:
            scans = [group.create_task(scan()) for _ in range(readers)]
        response = await client.get("/v1/rooms", headers=_auth(creator))
        response.raise_for_status()
        assert [row["room_id"] for row in response.json()["rooms"]] == [live]
        response = await client.get("/v1/rooms/archive", headers=_auth(outsider))
        response.raise_for_status()
        assert response.json() == {"rooms": [], "next_after": None}

    labels = {
        "profile": profile,
        "archived_rooms": total,
        "readers": readers,
        "page_size": page_size,
    }
    return [
        metric(
            "NP-08-read",
            "archive_page_latency",
            "ms",
            labels,
            _results.stats([took for scan in scans for took in scan.result()[0]]),
        ),
        metric(
            "NP-08-read",
            "archive_scan_latency",
            "ms",
            labels,
            _results.stats([scan.result()[1] for scan in scans]),
        ),
    ]


# Both tools also exit 1 for storage errors. A cleanup warning must stay blocking.
SQLITE_TIMEOUTS = {
    "snapshot_sqlite.py": "Snapshot failed: SQLite snapshot deadline exceeded",
    "restore_backup.py": "Restore failed: SQLite backup timed out. Retry the restore",
}


def _run_cli(script, *args):
    command = [sys.executable, str(OPS / script), *map(str, args)]
    result = _stack.run_process(
        command, capture_output=True, text=True, timeout=_stack.allow(35)
    )
    if (
        result.returncode == 1
        and script in SQLITE_TIMEOUTS
        and result.stderr == SQLITE_TIMEOUTS[script] + "\n"
    ):
        raise TimeoutError(SQLITE_TIMEOUTS[script])
    assert result.returncode == 0, f"{script} failed: {result.stderr[-500:]}"
    return result.stdout


def _capture_and_receive(source, scratch, receiver):
    """Capture online, including off-host publication where supported.

    Returns the snapshot, its digest and publication time, three clock readings, when
    the snapshot itself began and ended, and the seconds that the capture spent on
    waiting for a write and on its restore test.
    """
    if sys.platform == "win32":
        snapshot = receiver / "snapshot.sqlite3"
        started = time.perf_counter()
        _run_cli(
            "snapshot_sqlite.py", source, snapshot, "--timeout-seconds", _stack.allow(20)
        )
        published = time.perf_counter()
        published_at = datetime.now(UTC).isoformat()
        with snapshot.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        return (
            snapshot,
            digest,
            published_at,
            started,
            published,
            time.perf_counter(),
            (started, published),
            (0.0, 0.0),
        )

    from scripts.ops import pull_backup
    host, label = "teamup-recovery-drill", "synthetic"
    options = ["--root", str(receiver), "--source", label]
    ssh_config = scratch / "unused-ssh-config"
    run_capture = pull_backup.run_capture

    def capture_locally(command, *args, **kwargs):
        """Run the receiver's own capture, with only its SSH command replaced."""
        assert command == [
            "/usr/bin/ssh",
            "-F",
            str(ssh_config),
            "-o",
            "BatchMode=yes",
            "-o",
            "StrictHostKeyChecking=yes",
            "-o",
            "ClearAllForwardings=yes",
            "--",
            host,
            label,
        ]
        local = [
            sys.executable,
            str(Path(__file__).with_name("_timed_capture.py")),
            str(OPS),
            str(scratch),
            str(WRITE_DURING_SNAPSHOT_WITHIN),
            "--source",
            str(source),
            "--scratch",
            str(scratch),
            "--timeout-seconds",
            "20",
            # The capture finds the Server's ledger itself and tests the pair with this.
            "--teamup-server",
            str(Path(sys.executable).with_name("teamup-server")),
        ]
        return run_capture(local, *args, **kwargs)

    started = time.perf_counter()
    with patch.object(pull_backup, "run_capture", capture_locally):
        status = pull_backup.main(
            [
                "pull",
                *options,
                "--host",
                host,
                "--ssh-config",
                str(ssh_config),
                "--ssh-timeout-seconds",
                "25",
            ]
        )
    published = time.perf_counter()
    assert not (scratch / "copying").exists() or (scratch / "written").exists(), (
        "no source write was committed during the snapshot"
    )
    assert status == 0, "receiver failed to publish a verified backup generation"
    times = json.loads((scratch / "times.json").read_text())
    _run_cli("pull_backup.py", "check", *options, "--max-age-hours", "1")
    [generation] = [path for path in receiver.iterdir() if path.is_dir()]
    manifest = json.loads((generation / "manifest.json").read_text())
    record = manifest["sources"][label]
    if sys.platform == "linux":
        # Elsewhere the capture cannot see which ledger the running Server uses.
        assert record["ledger"]["problem"] is None and record["ledger"]["file"], record
    return (
        generation / record["file"],
        record["sha256"],
        manifest["created_at"],
        started,
        published,
        time.perf_counter(),
        tuple(times["snapshot"]),
        (times["held"], times["restore_test"]),
    )


async def _send_backup_messages(client, room, start, stop, capture=None, scratch=None):
    """Send the messages; return when each was sent and answered.

    Past the last one, go on only until ``capture`` has seen its write or is done:
    every write in the middle of an online copy starts that copy again.
    """
    path = f"/v1/rooms/{room}/messages"
    samples = []
    for sequence in count(start):
        if sequence >= stop and (
            capture is None or capture.done() or (scratch / "written").exists()
        ):
            return samples
        copying = capture is not None and (scratch / "copying").exists()
        sent = time.perf_counter()
        response = await client.post(
            path,
            json={
                "client_message_id": f"backup-{sequence}",
                "text": f"Recovery log entry {sequence}: " + "r" * 3800,
            },
        )
        response.raise_for_status()
        samples.append((sent, time.perf_counter(), response.json()))
        if copying:
            (scratch / "written").touch()


async def _live_capture(client, room, source, scratch, receiver, seed_end, write_count):
    # Start online capture beside the continuous writer on the live Server.
    # Both the HTTP calls and the capture script have bounded timeouts.
    capture = asyncio.create_task(
        asyncio.to_thread(_capture_and_receive, source, scratch, receiver)
    )
    try:
        writes = await _send_backup_messages(
            client,
            room,
            seed_end,
            seed_end + write_count,
            # The Windows capture does not wait for a write.
            None if sys.platform == "win32" else capture,
            scratch,
        )
    except BaseException as write_error:
        # Wait for the capture before workspace teardown, even on cancellation.
        # A capture timeout must never mask a failed write.
        (outcome,) = await asyncio.shield(asyncio.gather(capture, return_exceptions=True))
        if isinstance(outcome, BaseException):
            raise BaseExceptionGroup(
                "live backup and writes failed", [write_error, outcome]
            ) from None
        raise
    return await asyncio.shield(capture), writes


def _read_history(api, member, room, expected_count):
    history = []
    for _ in range(expected_count // 100 + 1):
        after = history[-1]["message_id"] if history else 0
        page = api.history(member, room, after=after, limit=100)
        history.extend(page)
        assert len(history) <= expected_count, "unexpected restored room messages"
        if len(page) < 100:
            return history
    raise AssertionError("room history failed to terminate")


async def backup_restore(ws, quick, profile):
    seed_count, write_count = (40, 40) if quick else (600, 160)
    scratch, receiver, restore = (
        ws.path(name) for name in ("capture", "receiver", "restore")
    )
    if sys.platform == "win32":
        provision_private_root(receiver)
        provision_private_root(restore)
    else:
        for directory in (scratch, receiver, restore):
            directory.mkdir(mode=0o700)

    ledger_path = ws.path("reconciliation.jsonl")
    if sys.platform != "win32":
        # A new ledger starts as an empty file (docs/modules/server-backup.md, `missing`).
        ledger_path.touch(mode=0o600)
    keys = {"owner": _stack.new_secret(), "peer": _stack.new_secret()}
    source = _stack.Server(
        ws, keys, server_args=("--reconciliation-ledger", str(ledger_path))
    ).start()
    from tests.scenarios._leadership import accounts_cli

    priv_owner_pw = f"PrivOwner!{_stack.new_secret()[:12]}"
    priv_dis_pw = f"PrivDis!{_stack.new_secret()[:12]}"
    accounts_cli(source.db, "create", "np10_priv_owner", password=priv_owner_pw)
    accounts_cli(source.db, "grant-console", "np10_priv_owner")
    accounts_cli(source.db, "grant-account-admin", "np10_priv_owner")
    accounts_cli(source.db, "create", "np10_priv_disabled", password=priv_dis_pw)
    with closing(source.api()) as api:
        login_owner = _post_json(
            f"{source.url}/v1/auth/login",
            {"username": "np10_priv_owner", "password": priv_owner_pw},
        )
        assert login_owner.status_code == 200, login_owner.text
        priv_owner_acct = login_owner.json()["access_token"]
        creator = api.enroll(priv_owner_acct, "Backup creator", session="creator")
        api.call(
            "POST",
            "/v1/presence/heartbeat",
            creator.token,
            json={"reachability": {"state": "ready", "rooms": None}},
        )
        peer = api.enroll(keys["peer"], "Backup peer", session="peer")
        priv_lead = creator
        # Create a private room and pending invitation BEFORE snapshot capture (#316).
        priv_room = api.call(
            "POST",
            "/v1/rooms",
            priv_lead.token,
            json={
                "name": "Private restore target",
                "rules": "Keep closed after restore.",
                "protocol": "Reconcile before promotion.",
                "visibility": "private",
            },
        )["room_id"]
        priv_board = api.call("GET", f"/v1/rooms/{priv_room}/board", priv_lead.token)
        api.call(
            "POST",
            f"/v1/rooms/{priv_room}/board/ack",
            priv_lead.token,
            json={"version": priv_board["version"]},
        )
        pending_inv = seed_legacy_invitation(
            source.db,
            room_id=priv_room,
            invitee_member_id=peer.member_id,
            issuer_token=priv_lead.token,
            client_request_id="np10-priv-inv",
        )
        pending_inv_id = pending_inv["invitation_id"]
        pending_inv_token = pending_inv["invitation_token"]
        archived_room = api.create_room(
            creator, "Recovered archive", rules="Keep this Board"
        )
        api.join(peer, archived_room)
        for member in (creator, peer):
            api.read_and_ack_board(member, archived_room)
        live_room = api.create_room(creator, "Live backup traffic")
        api.read_and_ack_board(creator, live_room)
        archived_path = f"/v1/rooms/{archived_room}"
        message = api.send(creator, archived_room, "Archived recovery sentinel")
        task = api.call(
            "POST",
            f"{archived_path}/tasks",
            creator.token,
            json={"title": "Recovered task", "client_task_id": "recover-task"},
        )
        task_path = f"{archived_path}/tasks/{task['task_id']}"
        api.call("POST", f"{task_path}/join", peer.token)
        api.call(
            "POST",
            f"{task_path}/progress",
            peer.token,
            json={
                "client_progress_id": "recover-progress",
                "note": "Recovery evidence",
            },
        )
        task = api.call("POST", f"{task_path}/finish", creator.token)
        task_history = api.call("GET", f"{task_path}/events", peer.token)
        assert [event["kind"] for event in task_history["events"]] == [
            "created",
            "joined",
            "progress",
            "finished",
        ]
        receipt = api.call("POST", f"{archived_path}/archive", creator.token)
        board = api.call("GET", f"{archived_path}/board/view", creator.token)
        roster = api.call("GET", f"{archived_path}/members", creator.token)

    async with httpx.AsyncClient(
        base_url=source.url,
        headers=_auth(creator),
        timeout=_stack.allow(5),
        limits=_http.limits(),
        trust_env=False,
    ) as client:
        seeded = await _send_backup_messages(client, live_room, 0, seed_count)
        capture, written = await _live_capture(
            client, live_room, source.db, scratch, receiver, seed_count, write_count
        )
    (
        snapshot,
        digest,
        published_at,
        receive_start,
        receive_end,
        verification_end,
        (snapshot_start, snapshot_end),
        (held, restore_test),
    ) = capture
    live_commits = sum(
        snapshot_start <= sent and answered <= snapshot_end
        for sent, answered, _ in written
    )
    assert live_commits > 0, "no source writes committed during the snapshot"

    with closing(source.api()) as api:
        after_capture = api.send(creator, live_room, "Post-capture source sentinel")
        # Post-snapshot decisions recorded in the reconciliation ledger (#316):
        # 1. Revoke the pending private-room invitation
        # 2. Close (archive) the private room
        # 3. Disable np10_priv_disabled account via the running Server's Admin API
        admin_login = _post_json(
            f"{source.url}/v1/auth/login",
            {
                "username": "np10_priv_owner",
                "password": priv_owner_pw,
                "purpose": "console",
            },
        )
        assert admin_login.status_code == 200, admin_login.text
        admin_tok = admin_login.json()["access_token"]
        api.call(
            "POST",
            f"/v1/rooms/{priv_room}/invitations/{pending_inv_id}/revoke",
            priv_lead.token,
        )
        api.call("POST", f"/v1/rooms/{priv_room}/archive", priv_lead.token)
        api.call(
            "POST",
            "/v1/console/accounts/np10_priv_disabled/disable",
            admin_tok,
        )

    destination = restore / "recovered.sqlite3"
    started = time.perf_counter()
    _run_cli(
        "restore_backup.py",
        "--snapshot",
        snapshot,
        "--sha256",
        digest,
        "--destination",
        destination,
        "--timeout-seconds",
        _stack.allow(25),
    )
    # Reconcile restored DB against the post-snapshot ledger before promotion (#316).
    _reconcile_restore(destination, ledger_path)
    restored_at = time.perf_counter()
    recovered = _stack.Server(ws, {}, db=destination).start()
    with closing(recovered.api()) as api:
        # Verify post-snapshot #316 decisions survived restore:
        # - Private room stays closed (cannot send messages; cannot accept revoked invitation)
        # - Disabled account stays disabled (cannot log in)
        assert (
            api.call(
                "POST",
                f"/v1/rooms/{priv_room}/messages",
                priv_lead.token,
                json={"client_message_id": "priv-resurrect", "text": "Should fail"},
                error="room_archived",
            )
            == 409
        )
        join_status = api.call(
            "POST",
            f"/v1/rooms/{priv_room}/join",
            peer.token,
            json={"invitation_token": pending_inv_token},
            error="not_found",
        )
        assert join_status == 404
        dis_login = _post_json(
            f"{recovered.url}/v1/auth/login",
            {"username": "np10_priv_disabled", "password": priv_dis_pw},
        )
        assert dis_login.status_code == 401, dis_login.text
        assert receipt in api.call("GET", "/v1/rooms/archive", peer.token)["rooms"]
        assert api.call("GET", f"{archived_path}/members", peer.token) == roster
        assert api.call("GET", f"{archived_path}/board/view", peer.token) == board
        assert api.history(peer, archived_room) == answered_no(message)
        assert api.call("GET", task_path, peer.token) == task
        assert api.call("GET", f"{task_path}/events", peer.token) == task_history
        assert (
            api.call(
                "POST",
                f"{archived_path}/messages",
                creator.token,
                json={"client_message_id": "frozen", "text": "Still frozen"},
                error="room_archived",
            )
            == 409
        )
        expected = [message for *_, message in seeded + written]
        history = _read_history(api, creator, live_room, len(expected))
        assert len(history) >= seed_count, (
            "recovery lost writes committed before capture"
        )
        assert history == answered_no(*expected[: len(history)]), (
            "restored history has missing or changed writes"
        )
        assert (
            api.call(
                "GET",
                f"/v1/rooms/{live_room}/messages",
                _stack.new_secret(),
                error="unauthorized",
            )
            == 401
        )
        restored_only = api.send(creator, live_room, "Recovery service is writable")
        assert api.history(creator, live_room, after=history[-1]["message_id"]) == answered_no(
            restored_only
        )

    recovery_ms = ms(time.perf_counter() - started)
    recovered.stop()
    with closing(source.api()) as api:
        assert api.history(creator, live_room, after=written[-1][2]["message_id"]) == answered_no(
            after_capture
        ), "restored Server writes changed the source"

    labels = {"profile": profile, "seed_messages": seed_count}
    transport = "local subprocess carrying the production capture stream"
    if sys.platform == "win32":
        labels["capture"] = "local_snapshot"
        transport = "local snapshot without off-host receiver"
    # Recovery time ends when the replacement Server passes its API checks.
    return [
        metric(
            "NP-10",
            name,
            unit,
            labels,
            _results.single(value),
            transport=transport,
            source_writes_during_capture=live_commits,
            rows_recovered=len(history),
            recovery_point_at=history[-1]["created_at"],
            generation_published_at=published_at,
            # Not part of the latency and the lag, which keep their meaning from before #899.
            capture_restore_test_ms=ms(restore_test),
        )
        for name, unit, value in (
            ("backup_capture_receive_latency", "ms", ms(receive_end - receive_start - held - restore_test)),
            ("backup_verify_latency", "ms", ms(verification_end - receive_end)),
            ("backup_snapshot_size", "bytes", snapshot.stat().st_size),
            ("backup_restore_latency", "ms", ms(restored_at - started)),
            ("backup_recovery_time", "ms", recovery_ms),
            (
                "backup_recovery_point_lag",
                "ms",
                ms(
                    (
                        datetime.fromisoformat(published_at)
                        - datetime.fromisoformat(history[-1]["created_at"])
                    ).total_seconds()
                    - restore_test
                ),
            ),
        )
    ]


ARCHIVE_BENCHMARKS = {
    "NP-08-write": ("Archive transitions under room and chat pressure", archive_writes),
    "NP-08-read": ("Archived room reads and pagination under pressure", archive_reads),
    "NP-10": ("Online backup and isolated Server recovery", backup_restore),
}
