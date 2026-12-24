"""The weekly agents' model: one default, and a relay refusal reported as itself."""

import dataclasses
import json
import random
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
        assert cli.redacted(f"no model `{name}`.", keep=DEFAULT_MODEL) == (
            f"no model `{name}`."
        )
    # The provider's own prefix is public; any other prefix could be part of a key.
    spared = f"csi-provider/{LONG_MODEL}"
    assert cli.redacted(f"no {spared}.", keep=LONG_MODEL) == f"no {spared}."
    assert cli.redacted(f"no models/{LONG_MODEL}.", keep=LONG_MODEL) == "no <redacted>"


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


# Key-shaped fixtures are assembled here so that no key-like literal sits in the tree.
PREFIX = "sk" + "-"
LONG_MODEL = "Vendor-Family-V4/Long-Variant-Name-Flash-20261214"


@pytest.mark.parametrize(
    ("model", "text", "expected"),
    [
        # A key that contains the model id is redacted whole, in either case.
        (
            "flash",
            f"key {PREFIX}Ab12FLASHq9Zk7Lm2Pn4 refused",
            "key <redacted> refused",
        ),
        (
            "flash",
            f"key {PREFIX}Ab12flashq9Zk7Lm2Pn4 refused",
            "key <redacted> refused",
        ),
        (
            DEFAULT_MODEL,
            f"key {PREFIX}abc123{DEFAULT_MODEL.lower()}XyZ987 refused",
            "key <redacted> refused",
        ),
        # A dot does not end a key, with or without a known prefix.
        (
            DEFAULT_MODEL,
            f"key Ab12q9Zk.{DEFAULT_MODEL}.Lm2Pn4XyZ987 refused",
            "key <redacted> refused",
        ),
        (
            "o3",
            f"key {HASHED_KEY[:14]}.{HASHED_KEY[14:30]}.o3.{HASHED_KEY[:9]}",
            "key <redacted>",
        ),
        ("o3", f"key {PREFIX}Ab12.q9Zk.7Lm2 refused", "key <redacted> refused"),
        ("o3", f"key {HASHED_KEY[:34]}.o3 refused", "key <redacted> refused"),
        ("o3", f"key o3.{HASHED_KEY[:30]} refused", "key <redacted> refused"),
        # A prefixed key is one in any letter case, and after an underscore.
        (
            "o3",
            f"key {PREFIX.upper()}Ab12q9Zk7Lm2Pn4 refused",
            "key <redacted> refused",
        ),
        (
            "o3",
            f"key token_{PREFIX}Ab12q9Zk7Lm2Pn4 refused",
            "key token_<redacted> refused",
        ),
        ("o3", f"key=Sk_{HASHED_KEY[:10]} refused", "key=<redacted> refused"),
        (
            "o3",
            "the risk-assessment task-tracking desk_booking",
            "the risk-assessment task-tracking desk_booking",
        ),
        # A bearer token is one in any letter case.
        ("o3", f"bearer {HASHED_KEY[:6]}.{HASHED_KEY[6:12]} sent", "<redacted> sent"),
        ("o3", f"BEARER {HASHED_KEY[:6]}.o3 sent", "<redacted> sent"),
        ("o3", f"bearer o3;{HASHED_KEY[:12]} sent", "<redacted> sent"),
        ("o3", "bearer O3 sent", "bearer O3 sent"),
        (
            "o3",
            "a sentence may end after o3. Another follows o3.",
            "a sentence may end after o3. Another follows o3.",
        ),
        ("o3", f"Bearer abc{'o3'}def refused", "<redacted> refused"),
        ("o3", f"Bearer {HASHED_KEY[:20]}O3{HASHED_KEY[20:]}", "<redacted>"),
        (LONG_MODEL, f"token {LONG_MODEL}{HASHED_KEY}", "token <redacted>"),
        (LONG_MODEL, f"token {HASHED_KEY}{LONG_MODEL.upper()}", "token <redacted>"),
        # A path does not make a key public: `<key>/<id>` goes whole.
        (LONG_MODEL, f"at {HASHED_KEY}/{LONG_MODEL} now", "at <redacted> now"),
        (
            LONG_MODEL,
            f"at {PREFIX}Ab12q9Zk7Lm2/{LONG_MODEL.upper()}",
            "at <redacted>",
        ),
        ("o3", f"at {HASHED_KEY}/o3 now", "at <redacted> now"),
        # A bearer token goes whole, whatever delimiters it holds.
        ("o3", f"Bearer o3;{HASHED_KEY[:12]} sent", "<redacted> sent"),
        ("o3", f"Bearer {HASHED_KEY[:12]}.O3.{HASHED_KEY[:9]} sent", "<redacted> sent"),
        ("o3", "Bearer O3 sent", "Bearer O3 sent"),
        # Standing alone, the id is public and stays, however the relay cased it.
        ("flash", "unknown model FLASH.", "unknown model FLASH."),
        ("o3", "model=o3 is not served", "model=o3 is not served"),
        (LONG_MODEL, f"model={LONG_MODEL.lower()};", f"model={LONG_MODEL.lower()};"),
        (LONG_MODEL, f"no model `{LONG_MODEL}`", f"no model `{LONG_MODEL}`"),
    ],
)
def test_a_key_is_redacted_whole_even_when_it_contains_the_model_id(
    model, text, expected
):
    assert cli.redacted(text, keep=model) == expected


def test_a_model_id_inside_a_key_does_not_name_the_model(relay):
    relay["status"] = 404
    relay["message"] = f"no route for {PREFIX}Ab12retiredq9Zk7Lm2Pn4"
    assert cli.relay_refusal("retired", relay["url"]) is None


def test_generated_keys_never_show_through_around_a_model_id():
    """Differential against plain redaction, which spares nothing.

    Each text is built from parts separated by plain words. A part is either the
    model id standing alone, or a key with the id planted inside it in some case.
    The result must be plain redaction of every key part, and the id parts verbatim.
    """
    rng = random.Random(517)
    alphabet = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"

    def run(length):
        return "".join(rng.choice(alphabet) for _ in range(length))

    def cased(model):
        return rng.choice((model, model.lower(), model.upper(), model.swapcase()))

    def key_with(model):
        planted = cased(model)
        head, tail = run(rng.randint(8, 40)), run(rng.randint(8, 40))
        return rng.choice(
            (
                f"{PREFIX}{head}{planted}{tail}",
                f"{head}{planted}{tail}{run(32)}",
                f"Bearer {head}{planted}{tail}",
                f"{PREFIX}{head}{planted}",
                f"{planted}{run(40)}",
                f"{PREFIX}{head}/{planted}",
                f"{run(34)}/{planted}",
                f"{head}/{planted}",
                f"Bearer {planted};{tail}",
                f"Bearer {head}.{planted}.{tail}",
                f"bearer {planted}.{tail}",
                f"{head}.{planted}.{tail}{run(24)}",
                f"{planted}.{run(34)}",
                f"{run(34)}.{planted}",
                f"{PREFIX}{head}.{planted}",
            )
        )

    def plain(text):
        return cli.KEY_SHAPED.sub("<redacted>", text)

    for model in ("o3", "flash", DEFAULT_MODEL, LONG_MODEL):
        for _ in range(500):
            parts, expected = [], []
            for _ in range(rng.randint(1, 4)):
                if rng.random() < 0.4:
                    alone = cased(model)
                    parts.append(alone)
                    expected.append(alone)
                else:
                    key = key_with(model)
                    parts.append(key)
                    expected.append(plain(key))
            text = " cannot use ".join(parts)
            assert cli.redacted(text, keep=model) == " cannot use ".join(expected), text


@pytest.mark.parametrize("status", [400, 404])
@pytest.mark.parametrize(
    "named",
    [
        "models/{id}",
        "csi-provider/{id}",
        "OpenAI/{ID}",
        "csi-provider/{idl}",
    ],
)
def test_a_path_prefixed_model_id_names_the_model(relay, status, named):
    model = DEFAULT_MODEL
    shown = named.format(id=model, ID=model.upper(), idl=model.lower())
    relay["status"] = status
    relay["message"] = f"The model `{shown}` does not exist"
    assert cli.relay_refusal(model, relay["url"]) == (
        f"HTTP {status}: The model `{shown}` does not exist"
    )


def test_a_long_model_id_is_spared_only_behind_the_providers_own_prefix(relay):
    relay["status"] = 404
    relay["message"] = f"The model `csi-provider/{LONG_MODEL}` does not exist"
    assert cli.relay_refusal(LONG_MODEL, relay["url"]) == (
        f"HTTP 404: The model `csi-provider/{LONG_MODEL}` does not exist"
    )
    relay["message"] = f"The model `models/{LONG_MODEL}` does not exist"
    assert cli.relay_refusal(LONG_MODEL, relay["url"]) == (
        "HTTP 404: The model `<redacted>` does not exist"
    )
