import hashlib
import json
import socket
import sqlite3
import tarfile
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from scripts.ops.server_update import artifact, worker
from scripts.ops.server_update.host import UpdateConfig
from scripts.ops.snapshot_sqlite import snapshot_database

VERSION = "1.2.3.dev4"
PREVIOUS_VERSION = "1.2.3.dev3"
COMMIT = "a" * 40
ARCH = "arm64"
PYTHON = "3.12"
WHEEL = f"teamup_server-{VERSION}-py3-none-any.whl"


@pytest.fixture
def configuration(tmp_path):
    root = tmp_path / "install"
    previous = root / "releases" / "prior"
    previous.mkdir(parents=True)
    (root / "current").symlink_to(previous)
    state_dir = tmp_path / "state"
    state_dir.mkdir(mode=0o700)
    database = tmp_path / "live.db"
    with sqlite3.connect(database) as connection:
        connection.execute("CREATE TABLE records (value)")
        connection.execute("INSERT INTO records VALUES ('before')")
    settings = UpdateConfig(
        socket=state_dir / "worker.sock",
        state_dir=state_dir,
        install_root=root,
        database=database,
        health_url="http://127.0.0.1:8888/v1/version",
        python="/usr/bin/python3",
        uv="/usr/bin/uv",
        catalog=str(tmp_path / "feed.json"),
        artifact_dir=tmp_path,
        start_command=("/bin/true",),
        stop_command=("/bin/true",),
        notice_command=("/bin/true",),
    )
    wheel = tmp_path / WHEEL
    wheel.write_bytes(b"test wheel")
    filename = artifact.package(
        VERSION, COMMIT, ARCH, PYTHON, wheel, tmp_path, tmp_path
    )
    entry = {
        "version": VERSION,
        "commit": COMMIT,
        "platform": "linux",
        "architecture": ARCH,
        "url": artifact.asset_url(VERSION, ARCH),
        "sha256": hashlib.sha256(filename.read_bytes()).hexdigest(),
        "size_bytes": filename.stat().st_size,
        "release_notes_url": f"https://github.com/Jianyu010/TeamUp/releases/tag/v{VERSION}",
    }
    feed = {
        "schema_version": 1,
        "channels": {
            "stable": {"client": [], "server": []},
            "development": {"client": [], "server": [entry]},
        },
    }
    (tmp_path / "feed.json").write_text(json.dumps(feed))
    return settings, filename, entry


def test_bundle_round_trip_rejects_digest_version_and_incompatible_python(
    configuration,
):
    settings, filename, entry = configuration
    releases = artifact.read_catalog(settings.catalog, ARCH)
    assert releases == [entry]
    staging = settings.state_dir / "stage"
    staging.mkdir()
    wheel = artifact.verify_and_unpack(entry, settings.artifact_dir, staging, PYTHON)
    assert wheel.read_bytes() == b"test wheel"
    with pytest.raises(ValueError, match="Python"):
        artifact.verify_and_unpack(entry, settings.artifact_dir, staging, "3.14")
    with pytest.raises(ValueError, match="digest"):
        artifact.verify_and_unpack(
            dict(entry, sha256="0" * 64), settings.artifact_dir, staging, PYTHON
        )
    with pytest.raises(ValueError, match="size"):
        artifact.verify_and_unpack(
            dict(entry, size_bytes=filename.stat().st_size + 1),
            settings.artifact_dir,
            staging,
            PYTHON,
        )


def test_archive_rejects_links(configuration):
    settings, filename, entry = configuration
    with tarfile.open(filename, "w:gz") as tar:
        item = tarfile.TarInfo("manifest.json")
        payload = json.dumps(
            {
                "schema_version": 1,
                "version": VERSION,
                "commit": COMMIT,
                "platform": "linux",
                "architecture": ARCH,
                "python": PYTHON,
                "server_wheel": WHEEL,
            }
        ).encode()
        item.size = len(payload)
        tar.addfile(item, BytesIO(payload))
        item = tarfile.TarInfo(f"wheelhouse/{WHEEL}")
        item.type = tarfile.SYMTYPE
        item.linkname = "/etc/passwd"
        tar.addfile(item)
    entry.update(
        sha256=hashlib.sha256(filename.read_bytes()).hexdigest(),
        size_bytes=filename.stat().st_size,
    )
    staging = settings.state_dir / "stage"
    staging.mkdir()
    with pytest.raises(ValueError, match="archive"):
        artifact.verify_and_unpack(entry, settings.artifact_dir, staging, PYTHON)
    assert not (staging / "wheelhouse" / WHEEL).exists()


def test_durable_idempotent_submission_serializes_other_jobs(configuration):
    settings, _, entry = configuration
    service = worker.Worker(settings, architecture=ARCH)
    service.host.version = lambda: PREVIOUS_VERSION
    identity = {key: entry[key] for key in ("version", "commit", "sha256")}
    request = {
        "operation": "submit",
        "job_id": str(uuid.uuid4()),
        "release": identity,
        "expected_version": PREVIOUS_VERSION,
    }
    assert service.request(dict(request, release=dict(identity, sha256="0" * 64))) == {
        "error": "unknown_target"
    }
    assert service.request(dict(request, expected_version="1.0.0")) == {
        "error": "stale_version"
    }
    barrier = threading.Barrier(8)

    def submit(index):
        barrier.wait()
        return service.request(
            request if index < 4 else dict(request, job_id=str(uuid.uuid4()))
        )

    with ThreadPoolExecutor(max_workers=8) as pool:
        replies = list(pool.map(submit, range(8)))
    accepted = [reply["job"]["job_id"] for reply in replies if "job" in reply]
    assert len(set(accepted)) == 1
    assert all(reply == {"error": "busy"} for reply in replies if "error" in reply)
    job_id = accepted[0]
    stored = worker.Worker(settings, architecture=ARCH)
    stored.host.version = lambda: None
    settings.artifact_dir.joinpath("feed.json").unlink()
    assert stored.request({"operation": "status"}) == stored.request(
        {"operation": "status", "job_id": job_id}
    )
    assert stored.request(dict(request, job_id=job_id))["job"]["state"] == "queued"
    assert stored.request(dict(request, job_id=job_id, expected_version="1.0.0")) == {
        "error": "job_conflict"
    }


def test_worker_uses_private_line_oriented_ipc(configuration):
    settings, _, _ = configuration
    service = worker.Worker(settings, architecture=ARCH)
    with (
        TemporaryDirectory(dir="/tmp") as short_path,
        worker.Server(Path(short_path) / "worker.sock", service) as server,
    ):
        socket_path = Path(short_path) / "worker.sock"
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            assert socket_path.stat().st_mode & 0o777 == 0o600
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                client.connect(str(socket_path))
                client.sendall(b'{"operation":"status"}\n')
                assert json.loads(client.makefile("rb").readline()) == {"job": None}
        finally:
            server.shutdown()
            thread.join()


@pytest.mark.parametrize("health_passes", [True, False])
def test_jobs_verify_live_version_or_restore_previous_release(
    configuration, monkeypatch, health_passes
):
    settings, _, entry = configuration
    service = worker.Worker(settings, architecture=ARCH)
    previous = settings.install_root / "releases" / "prior"
    candidate = settings.install_root / "releases" / "candidate"
    candidate.mkdir()
    current = settings.install_root / "current"
    current_version = PREVIOUS_VERSION
    events = []

    def stage(job):
        events.append("stage")
        return candidate

    def stop():
        nonlocal current_version
        events.append("stop")
        current_version = None

    def start():
        nonlocal current_version
        events.append("start")
        if current.resolve() == previous:
            current_version = PREVIOUS_VERSION
        elif health_passes:
            current_version = VERSION

    def check_version(want):
        if current_version != want:
            raise ValueError("wrong live version")

    def announce(job):
        events.append("announce")

    def finish(job, outcome):
        events.append(outcome)

    monkeypatch.setattr(service.host, "stage", stage)
    monkeypatch.setattr(service.host, "stop", stop)
    monkeypatch.setattr(service.host, "start", start)
    monkeypatch.setattr(service.host, "verify", check_version)
    monkeypatch.setattr(service.host, "version", lambda: current_version)
    monkeypatch.setattr(service.host, "announce", announce)
    monkeypatch.setattr(service.host, "finish", finish)
    monkeypatch.setattr(worker, "wait_for_notice", lambda _: None)
    job_id = str(uuid.uuid4())
    assert (
        service.request(
            {
                "operation": "submit",
                "job_id": job_id,
                "expected_version": PREVIOUS_VERSION,
                "release": {key: entry[key] for key in ("version", "sha256", "commit")},
            }
        )["job"]["state"]
        == "queued"
    )
    service.run_pending()
    status = service.request({"operation": "status", "job_id": job_id})["job"]
    assert status["state"] == ("completed" if health_passes else "rolled_back")
    assert status["observed_version"] == (
        VERSION if health_passes else PREVIOUS_VERSION
    )
    assert status["failure"] == (None if health_passes else "health_failed")
    assert events[:4] == ["stage", "announce", "stop", "start"]
    assert events[-1] == status["state"]
    assert current.resolve() == (candidate if health_passes else previous)
    assert (settings.state_dir / job_id / "quiesced.sqlite3").is_file()
    assert (
        settings.state_dir / job_id / "displaced.sqlite3"
    ).exists() is not health_passes
    snapshot_database(settings.database, settings.state_dir / "after.sqlite3")


def test_reconciles_worker_restart_after_database_is_displaced(
    configuration, monkeypatch
):
    settings, _, entry = configuration
    service = worker.Worker(settings, architecture=ARCH)
    previous = service.host.current_release()
    candidate = settings.install_root / "releases" / "candidate"
    candidate.mkdir()
    job_id = str(uuid.uuid4())
    job = {
        "job_id": job_id,
        "state": "restarting",
        "phase": "recovering",
        "restore_database": True,
        "previous_release": str(previous),
        "candidate": str(candidate),
        "release": artifact.identity(entry),
        "previous_version": PREVIOUS_VERSION,
        "observed_version": None,
        "failure": "health_failed",
        "asset": entry,
    }
    job["snapshot_digest"] = service.host.take_recovery_snapshot(job)
    service.host.switch(candidate)
    with sqlite3.connect(settings.database) as connection:
        connection.execute("INSERT INTO records VALUES ('candidate')")
    displaced = settings.state_dir / job_id / "displaced.sqlite3"
    settings.database.rename(displaced)
    service.jobs.save(job)

    restarted = worker.Worker(settings, architecture=ARCH)
    restarted.host.ensure_paths(recovering_database=True)
    running = False

    def start():
        nonlocal running
        running = True

    monkeypatch.setattr(restarted.host, "stop", lambda: None)
    monkeypatch.setattr(restarted.host, "start", start)
    monkeypatch.setattr(restarted.host, "verify", lambda version: None)
    monkeypatch.setattr(
        restarted.host, "version", lambda: PREVIOUS_VERSION if running else None
    )

    restarted.run_pending()

    receipt = restarted.request({"operation": "status", "job_id": job_id})["job"]
    assert receipt["state"] == "rolled_back"
    assert receipt["failure"] == "health_failed"
    assert receipt["observed_version"] == PREVIOUS_VERSION
    assert restarted.host.current_release() == previous
    with sqlite3.connect(settings.database) as connection:
        assert connection.execute("SELECT * FROM records").fetchall() == [("before",)]
    with sqlite3.connect(displaced) as connection:
        assert connection.execute("SELECT * FROM records").fetchall() == [
            ("before",),
            ("candidate",),
        ]


def test_interrupted_stop_reconciles_even_when_previous_server_still_answers(
    configuration, monkeypatch
):
    settings, _, entry = configuration
    service = worker.Worker(settings, architecture=ARCH)
    previous = service.host.current_release()
    job_id = str(uuid.uuid4())
    service.jobs.save(
        {
            "job_id": job_id,
            "state": "restarting",
            "phase": "stopping",
            "previous_release": str(previous),
            "candidate": str(settings.install_root / "releases" / "candidate"),
            "release": artifact.identity(entry),
            "previous_version": PREVIOUS_VERSION,
            "observed_version": PREVIOUS_VERSION,
            "failure": None,
            "asset": entry,
        }
    )
    events = []
    monkeypatch.setattr(service.host, "stop", lambda: events.append("stop"))
    monkeypatch.setattr(service.host, "start", lambda: events.append("start"))
    monkeypatch.setattr(service.host, "verify", lambda target: events.append(target))
    monkeypatch.setattr(service.host, "version", lambda: PREVIOUS_VERSION)

    service.run_pending()

    assert events == ["stop", "start", PREVIOUS_VERSION]
    assert service.request({"operation": "status"})["job"]["state"] == "rolled_back"


def test_malformed_loopback_http_counts_as_unhealthy(configuration):
    from dataclasses import replace

    settings, _, _ = configuration
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]

        def malformed():
            peer, _ = listener.accept()
            with peer:
                peer.recv(4096)
                peer.sendall(b"not an HTTP status line\r\n")

        thread = threading.Thread(target=malformed)
        thread.start()
        try:
            config = replace(settings, health_url=f"http://127.0.0.1:{port}/v1/version")
            assert worker.Worker(config, architecture=ARCH).host.version() is None
        finally:
            thread.join()
