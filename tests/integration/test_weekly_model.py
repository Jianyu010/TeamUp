"""The weekly agents' model: one default, and a relay refusal reported as itself."""

import json
import re
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from tests.scenarios.weekly import cli
from tests.scenarios.weekly.agents import DEFAULT_MODEL

ROOT = Path(__file__).resolve().parents[2]
REFUSAL = "key not allowed to access model. This key can only access models=['other']"


@pytest.fixture
def relay():
    """A loopback stand-in for the relay that admits exactly one model."""
    state = {"allowed": "allowed-model", "status": 401, "requests": []}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            state["requests"].append((self.path, body))
            if body["model"] == state["allowed"]:
                status, answer = 200, {"choices": []}
            else:
                status, answer = state["status"], {"error": {"message": REFUSAL}}
            data = json.dumps(answer).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    state["url"] = f"http://127.0.0.1:{server.server_port}/v1"
    yield state
    server.shutdown()
    server.server_close()
    thread.join()


def test_weekly_default_is_the_model_the_other_relay_jobs_default_to():
    # The relay key admits a fixed set of models. #517: the weekly kept a retired
    # default after the labeling and review jobs had moved on, and every agent was refused.
    sources = (
        ".github/workflows/issues.yml",
        ".github/workflows/gate-queue.yml",
        "scripts/ci/autolabel.py",
        "scripts/ci/fork_review.py",
    )
    pattern = re.compile(r"""_MODEL\b[^\n]*['"]([A-Za-z][\w.-]*-\d{4})['"]""")
    for source in sources:
        found = pattern.findall((ROOT / source).read_text(encoding="utf-8"))
        assert found, f"{source} no longer states a default model"
        assert set(found) == {DEFAULT_MODEL}, source


def test_weekly_sources_state_the_default_once():
    package = ROOT / "tests/scenarios/weekly"
    stated = [
        path.name
        for path in sorted(package.glob("*.py"))
        if DEFAULT_MODEL in path.read_text(encoding="utf-8")
    ]
    assert stated == ["agents.py"]


def test_probe_reports_only_an_explicit_refusal(relay):
    assert cli.relay_refusal("allowed-model", relay["url"]) is None
    assert cli.relay_refusal("retired", relay["url"]) == f"HTTP 401: {REFUSAL}"
    assert relay["requests"][0][0] == "/v1/chat/completions"
    relay["status"] = 503
    assert cli.relay_refusal("retired", relay["url"]) is None
    assert cli.relay_refusal("retired", "http://127.0.0.1:1/v1") is None


def test_refused_model_is_reported_once_per_scenario(
    relay, tmp_path, monkeypatch, capsys
):
    monkeypatch.setenv("TEAMUP_LLM_BASE_URL", relay["url"])
    monkeypatch.setenv("TEAMUP_RESULTS_DIR", str(tmp_path))
    monkeypatch.delenv("TEAMUP_AGENT_MODEL", raising=False)
    out = tmp_path / "summary.json"

    assert cli.main(["--only", "WE-01,WE-02", "--out", str(out)]) == 1

    rows = json.loads(out.read_text())["scenarios"]
    assert [row["id"] for row in rows] == ["WE-01", "WE-02"]
    for row in rows:
        assert row["status"] == "error"
        assert "model preflight" in row["detail"]
        assert DEFAULT_MODEL in row["detail"]
        assert REFUSAL in row["detail"]
    assert [body["model"] for _, body in relay["requests"]] == [DEFAULT_MODEL]
    assert "::error::model preflight" in capsys.readouterr().out
