"""Run the real HTTP boundary and its host socket adapter against a fixture runner."""

import json
import socketserver
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from teamup_server.collaboration import Collaboration
from teamup_server.main import create_app
from test_admin_console import PASSWORD, auth, console_token, login_token

PATH = "/v1/console/server-updates"
RUNNING = "0.3.2.dev9"


def artifact(version, sha256="b" * 64):
    return {
        "version": version,
        "platform": "linux",
        "architecture": "x64",
        "commit": "a" * 40,
        "sha256": sha256,
        "size_bytes": 100,
        "url": "https://example.invalid/package",
        "release_notes_url": "https://example.invalid/notes",
    }


@pytest.fixture
def update_server(tmp_path, monkeypatch, request):
    class Runner:
        def __init__(self):
            self.releases = [
                artifact("0.3.1"),
                artifact("0.3.2.dev8"),
                artifact("0.3.2.dev10"),
                artifact("0.3.3.dev8"),
                artifact("0.3.3.dev12"),
                artifact("0.3.2"),
                artifact("0.3.3"),
                artifact("0.3.4rc1"),
            ]
            self.requests = []
            self.jobs = {}
            self.catalog_down = False

        def respond(self, request):
            self.requests.append(request)
            match request["operation"]:
                case "catalog":
                    if self.catalog_down:
                        return {"error": "unavailable"}
                    return {"releases": self.releases}
                case "status":
                    job_id = request.get("job_id") or next(reversed(self.jobs), None)
                    return {"job": self.jobs.get(job_id)}
                case "submit":
                    job = {
                        "job_id": request["job_id"],
                        "state": "queued",
                        "release": request["release"],
                        "previous_version": request["expected_version"],
                        "observed_version": None,
                        "failure": None,
                    }
                    self.jobs[job["job_id"]] = job
                    return {"job": job}
            pytest.fail(f"Unknown runner operation {request}")

    runner = Runner()

    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            message = json.loads(self.rfile.readline())
            response = runner.respond(message)
            self.wfile.write(json.dumps(response).encode() + b"\n")

    # Use a short absolute path on platforms with a 104-byte Unix socket limit.
    with (
        TemporaryDirectory(
            dir=None if sys.platform == "win32" else "/tmp", prefix="teamup-"
        ) as folder,
        socketserver.UnixStreamServer(
            str(Path(folder) / "runner.sock"), Handler
        ) as service,
    ):
        worker = Thread(target=service.serve_forever, daemon=True)
        worker.start()
        monkeypatch.setenv("TEAMUP_SERVER_UPDATE_SOCKET", service.server_address)
        running = getattr(request, "param", RUNNING)
        monkeypatch.setattr("teamup_server.gateway.version", lambda name: running)
        db = tmp_path / "teamup.db"
        owner = Collaboration(db, {})
        for username in ("operator", "reader"):
            owner.create_account(username, PASSWORD)
            owner.grant_console_read(username)
        with TestClient(create_app(db)) as client:
            operator = auth(console_token(client, "operator", PASSWORD))
            reader = auth(console_token(client, "reader", PASSWORD))
            yield owner, client, operator, reader, runner
        service.shutdown()
        worker.join()


def test_dashboard_reads_latest_final_and_development_without_deploy_authority(
    update_server,
):
    _, client, _, reader, runner = update_server
    response = client.get(PATH, headers=reader)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    view = response.json()
    assert view["running_version"] == RUNNING
    assert view["availability"] == "available"
    assert view["can_deploy"] is False
    assert {(entry["version"], entry["channel"]) for entry in view["releases"]} == {
        ("0.3.3", "final"),
        ("0.3.3.dev12", "development"),
    }
    assert all(
        set(entry) == {"version", "channel", "release_id"} for entry in view["releases"]
    )
    assert view["job"] is None
    assert runner.requests == [{"operation": "catalog"}]


def test_submission_requires_console_purpose_and_explicit_live_grant(update_server):
    owner, client, operator, reader, runner = update_server
    body = {
        "version": "0.3.3",
        "expected_version": RUNNING,
        "release_id": "b" * 64,
        "job_id": str(uuid4()),
    }
    enrollment = auth(login_token(client, "operator", PASSWORD))
    assert client.get(PATH, headers=enrollment).status_code == 401
    assert client.post(PATH, headers=enrollment, json=body).status_code == 401
    assert client.post(PATH, headers=reader, json=body).status_code == 403
    owner.set_server_deploy("operator", granted=True)
    assert (
        client.get(PATH, headers=reader, params={"job_id": body["job_id"]}).status_code
        == 403
    )

    owner.set_server_deploy("operator", granted=False)
    response = client.post(PATH, headers=operator, json=body)
    assert response.status_code == 403
    assert response.headers["cache-control"] == "no-store"
    assert runner.requests == []


def test_exact_selection_is_submitted_once_and_reconciled_without_catalog(
    update_server,
):
    owner, client, operator, reader, runner = update_server
    owner.set_server_deploy("operator", granted=True)
    selection = client.get(PATH, headers=operator).json()["releases"][0]
    body = {
        "version": selection["version"],
        "release_id": selection["release_id"],
        "expected_version": RUNNING,
        "job_id": str(uuid4()),
    }
    invalid = client.post(
        PATH, headers=operator, json={**body, "url": "https://other.invalid"}
    )
    assert invalid.status_code == 422
    assert invalid.headers["cache-control"] == "no-store"

    version = body["version"]
    initial = next(item for item in runner.releases if item["version"] == version)
    index = runner.releases.index(initial)
    runner.releases[index] = artifact(version, sha256="c" * 64)
    assert client.post(PATH, headers=operator, json=body).status_code == 409
    runner.releases[index] = initial
    response = client.post(PATH, headers=operator, json=body)
    assert response.status_code == 202
    job = response.json()["job"]
    assert job["state"] == "queued"
    assert job["job_id"] == body["job_id"]
    assert set(job) == {
        "job_id",
        "version",
        "state",
        "previous_version",
        "observed_version",
        "failure",
    }
    submissions = [
        request for request in runner.requests if request["operation"] == "submit"
    ]
    assert submissions == [
        {
            "operation": "submit",
            "job_id": body["job_id"],
            "expected_version": RUNNING,
            "release": {key: initial[key] for key in ("version", "commit", "sha256")},
        }
    ]
    runner.catalog_down = True
    runner.jobs[job["job_id"]].update(state="completed", observed_version=version)
    retry = client.post(PATH, headers=operator, json=body)
    assert retry.status_code == 202
    assert retry.json()["job"]["state"] == "completed"
    assert (
        client.post(
            PATH, headers=operator, json={**body, "version": RUNNING}
        ).status_code
        == 409
    )
    overview = client.get(
        PATH, headers=operator, params={"job_id": body["job_id"]}
    ).json()
    assert overview["job"] == retry.json()["job"]
    assert overview["availability"] == "unavailable"
    assert client.get(PATH, headers=reader).json()["job"] is None
    assert (
        len(
            [request for request in runner.requests if request["operation"] == "submit"]
        )
        == 1
    )


def test_unconfigured_dashboard_shows_version_and_refuses_submission(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("TEAMUP_SERVER_UPDATE_SOCKET", raising=False)
    db = tmp_path / "teamup.db"
    owner = Collaboration(db, {})
    owner.create_account("operator", PASSWORD)
    owner.grant_console_read("operator")
    with TestClient(create_app(db)) as client:
        operator = auth(console_token(client, "operator", PASSWORD))
        response = client.get(PATH, headers=operator)
        assert response.status_code == 200
        assert response.json() == {
            "running_version": client.get("/v1/version").json()["version"],
            "availability": "unavailable",
            "can_deploy": False,
            "releases": [],
            "job": None,
        }
        owner.set_server_deploy("operator", granted=True)
        rejected = client.post(
            PATH,
            headers=operator,
            json={
                "version": "0.3.3",
                "expected_version": RUNNING,
                "release_id": "b" * 64,
                "job_id": str(uuid4()),
            },
        )
        assert rejected.status_code == 503
        assert rejected.json()["error"]["code"] == "update_unavailable"


@pytest.mark.parametrize(
    "update_server",
    ["0.0.0+unknown", "0.3.2.dev0", "0.3.2+vendor", "0.3.2.post1"],
    indirect=True,
)
def test_unknown_and_custom_running_versions_cannot_select_an_update(update_server):
    owner, client, operator, reader, runner = update_server
    installed = client.get("/v1/version").json()["version"]
    response = client.get(PATH, headers=reader)
    assert response.status_code == 200
    assert response.json() == {
        "running_version": installed,
        "availability": "unavailable",
        "can_deploy": False,
        "releases": [],
        "job": None,
    }
    assert runner.requests == []

    owner.set_server_deploy("operator", granted=True)
    result = client.post(
        PATH,
        headers=operator,
        json={
            "version": "0.3.3",
            "expected_version": "0.3.2",
            "release_id": "a" * 64,
            "job_id": str(uuid4()),
        },
    )
    assert result.status_code == 409
    assert [entry["operation"] for entry in runner.requests] == ["status"]
