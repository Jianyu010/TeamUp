"""The weekly agents' model: one default, and a relay refusal reported as itself."""

import dataclasses
import json
import re
import socket
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from tests.scenarios.weekly import cli
from tests.scenarios.weekly.agents import DEFAULT_MODEL

ROOT = Path(__file__).resolve().parents[2]
# Shaped like a hashed key, and built here so that no key-like literal sits in the tree.
HASHED_KEY = "".join(f"{value:02x}" for value in range(7, 231, 7))
REFUSAL = "key not allowed to access model. This key can only access models=['other']"


def handler(state):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            state["requests"].append((self.path, body))
            if body["model"] == state["allowed"]:
                status, answer = 200, {"choices": []}
            else:
                status, answer = (
                    state["status"],
                    {"error": {"message": state["message"]}},
                )
            data = json.dumps(answer).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    return Handler


@pytest.fixture
def relay():
    """A loopback stand-in for the relay that admits exactly one model.

    `relay["serve"](state)` starts another such server and returns its origin.
    """
    servers = []

    def serve(state):
        server = HTTPServer(("127.0.0.1", 0), handler(state))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        servers.append((server, thread))
        return f"http://127.0.0.1:{server.server_port}"

    state = {
        "allowed": "allowed-model",
        "status": 401,
        "message": REFUSAL,
        "requests": [],
        "serve": serve,
    }
    state["url"] = serve(state) + "/v1"
    yield state
    for server, thread in servers:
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


def test_weekly_sources_name_a_model_only_in_agents():
    # Searching for the family, not the current value, also catches an old literal.
    family = DEFAULT_MODEL.split("-")[0]
    package = ROOT / "tests/scenarios/weekly"
    counts = {
        path.name: text.count(family)
        for path in sorted(package.glob("*.py"))
        if family in (text := path.read_text(encoding="utf-8"))
    }
    assert counts == {"agents.py": 1}


def test_probe_reports_only_a_denial_of_the_model(relay):
    assert cli.relay_refusal("allowed-model", relay["url"]) is None
    assert relay["requests"][0][0] == "/v1/chat/completions"
    for status in (401, 403):
        relay["status"] = status
        assert cli.relay_refusal("retired", relay["url"]) == f"HTTP {status}: {REFUSAL}"
    # A rate limit, a timeout, a bad request that is not about the model, a wrong
    # path and a failing relay say nothing about the model: the scenarios judge.
    relay["message"] = "Not Found"
    for status in (400, 404, 408, 409, 422, 429, 500, 503):
        relay["status"] = status
        assert cli.relay_refusal("retired", relay["url"]) is None, status
    assert cli.relay_refusal("retired", "http://127.0.0.1:1/v1") is None
    for malformed in ("", "/v1", "127.0.0.1:18081/v1"):
        assert cli.relay_refusal("retired", malformed) is None, malformed


def test_probe_reports_an_unknown_model_named_by_the_relay(relay):
    relay["status"] = 400
    relay["message"] = "Invalid model name passed in model=retired"
    assert cli.relay_refusal("retired", relay["url"]) == f"HTTP 400: {relay['message']}"


def test_probe_survives_a_relay_that_breaks_the_connection():
    with socket.create_server(("127.0.0.1", 0)) as listener:

        def answer():
            connection, _ = listener.accept()
            with connection:
                connection.recv(65536)
                connection.sendall(b"not http\r\n\r\n")

        thread = threading.Thread(target=answer, daemon=True)
        thread.start()
        url = f"http://127.0.0.1:{listener.getsockname()[1]}/v1"
        assert cli.relay_refusal("retired", url) is None
        thread.join()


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


def test_refused_model_does_not_fail_a_selection_that_is_all_skipped(
    relay, tmp_path, monkeypatch, capsys
):
    skipped = dataclasses.replace(cli.SCENARIOS[0], skip="not run on this host")
    monkeypatch.setattr(cli, "SCENARIOS", [skipped])
    monkeypatch.setenv("TEAMUP_LLM_BASE_URL", relay["url"])
    monkeypatch.setenv("TEAMUP_RESULTS_DIR", str(tmp_path))
    monkeypatch.delenv("TEAMUP_AGENT_MODEL", raising=False)
    out = tmp_path / "summary.json"

    assert cli.main(["--out", str(out)]) == 0

    (row,) = json.loads(out.read_text())["scenarios"]
    assert (row["status"], row["detail"]) == ("skip", "not run on this host")
    assert relay["requests"] == []
    assert "::error::" not in capsys.readouterr().out


def test_probe_does_not_ask_an_ambient_proxy(relay, monkeypatch):
    proxy = {"allowed": None, "status": 403, "message": "proxy denied", "requests": []}
    proxy_url = relay["serve"](proxy)
    for name in ("http_proxy", "HTTP_PROXY", "all_proxy", "ALL_PROXY"):
        monkeypatch.setenv(name, proxy_url)
    for name in ("no_proxy", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)

    assert cli.relay_refusal("allowed-model", relay["url"]) is None
    assert cli.relay_refusal("retired", relay["url"]) == f"HTTP 401: {REFUSAL}"
    assert proxy["requests"] == []
    assert len(relay["requests"]) == 2


@pytest.mark.parametrize(
    "secret",
    [
        "sk-Zx9Qw3Lm7Tp2",
        "Bearer abc.def.ghi",
        HASHED_KEY,
    ],
)
def test_key_shaped_text_from_the_relay_is_not_published(relay, secret):
    relay["status"] = 401
    relay["message"] = f"key {secret} not allowed to access model retired"
    reason = cli.relay_refusal("retired", relay["url"])
    assert reason == "HTTP 401: key <redacted> not allowed to access model retired"


def test_model_names_survive_redaction():
    for name in (DEFAULT_MODEL, f"csi-provider/{DEFAULT_MODEL}", "pool_0030"):
        assert cli.KEY_SHAPED.sub("<redacted>", name) == name


def test_dry_run_does_not_probe_the_relay(tmp_path, monkeypatch):
    async def no_scenarios(*args):
        return None

    def probe(*args):
        raise AssertionError("a dry run made a model request")

    monkeypatch.setattr(cli, "relay_refusal", probe)
    monkeypatch.setattr(cli, "scenarios", no_scenarios)
    monkeypatch.setenv("TEAMUP_RESULTS_DIR", str(tmp_path))
    assert cli.main(["--dry-run", "--out", str(tmp_path / "summary.json")]) == 0


def test_a_long_model_id_is_neither_redacted_nor_mistaken_for_silence(relay):
    model = "Vendor-Family-V4/Long-Variant-Name-Flash-20261214"
    assert len(model) >= 40
    assert cli.KEY_SHAPED.search(model)
    leaked = HASHED_KEY
    relay["status"] = 404
    relay["message"] = f"key {leaked} cannot use model={model}; unknown model {model}"
    assert cli.relay_refusal(model, relay["url"]) == (
        f"HTTP 404: key <redacted> cannot use model={model}; unknown model {model}"
    )


def test_a_model_named_only_past_the_cut_is_still_a_refusal(relay):
    relay["status"] = 400
    relay["message"] = "x " * 300 + "unknown model retired"
    reason = cli.relay_refusal("retired", relay["url"])
    assert reason is not None
    assert len(reason) == len("HTTP 400: ") + 400


@pytest.mark.parametrize("status", [400, 404])
def test_a_key_scope_denial_counts_without_the_models_name(relay, status):
    relay["status"] = status
    assert "retired" not in REFUSAL
    assert cli.relay_refusal("retired", relay["url"]) == f"HTTP {status}: {REFUSAL}"
    for silent in (408, 429, 500):
        relay["status"] = silent
        assert cli.relay_refusal("retired", relay["url"]) is None


def test_the_models_name_is_matched_without_regard_to_case(relay):
    relay["status"] = 404
    relay["message"] = "the model `retired-model` does not exist"
    assert cli.relay_refusal("Retired-Model", relay["url"]) is not None


def test_a_long_model_id_in_another_case_is_not_redacted(relay):
    model = "Vendor-Family-V4/Long-Variant-Name-Flash-20261214"
    relay["status"] = 404
    relay["message"] = f"key {HASHED_KEY} cannot use {model.lower()} or {model.upper()}"
    assert cli.relay_refusal(model, relay["url"]) == (
        f"HTTP 404: key <redacted> cannot use {model.lower()} or {model.upper()}"
    )
