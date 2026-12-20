"""Every output path of the live harness is redacted.

This module is offline and ungated: it runs with no network and with
``TEAMUP_LIVE`` unset. The sentinel is built at runtime, so no token-shaped
literal is written anywhere in this directory. It also holds the harness's own
boundaries: the provider globals it borrows are returned, and the evidence it
writes stays private to the operator.
"""

import asyncio
import inspect
import io
import json
import logging
import os
import secrets
import stat
import string
import subprocess
import sys
import time
import traceback
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from tests._env import minimal_env
from tests._source import ROOT
from tests.live._live_support import (
    LIVE_LABEL,
    REDACTED,
    REDACTOR,
    EvidenceWriter,
    LiveError,
    LiveSession,
    LiveState,
    Pacer,
    RateLimitStop,
    Recorder,
    RedactingFormatter,
    configuration,
    contains_token_shape,
    evidence_privacy,
    exact_redaction_evidence,
    identity_label,
    instrumented,
    live_logger,
    machine_record,
    redacted_logging,
    scrub_report,
    scrub_text,
    utc_stamp,
)

_HERE = Path(__file__).resolve().parent


def sentinel():
    """A token-shaped value assembled at runtime, never written as a literal."""
    return "xo" + "x" + "b-" + secrets.token_urlsafe(24)


def tenant_sentinel():
    return "t-" + secrets.token_urlsafe(18)


def bearer_sentinel():
    return "Bearer " + secrets.token_urlsafe(18)


def sample_state():
    state = LiveState()
    state.started = utc_stamp()
    state.node_ids = [
        "tests/live/test_live_transport.py::test_send",
        "tests/live/test_live_release_cells.py::test_v1[board_cas]",
    ]
    state.outcomes = {node: "passed" for node in state.node_ids}
    return state


def sample_record():
    state = sample_state()
    return machine_record(
        state,
        finished=utc_stamp(),
        counts={"passed": 2, "failed": 0, "skipped": 0, "not run": 0},
        results=[
            {
                "node": node,
                "state": "passed",
                "reason": "",
                "identity_mode": state.identity,
                "identity_model": identity_label(state.identity),
            }
            for node in state.node_ids
        ],
    )


def test_the_sentinels_are_token_shaped():
    """The redaction tests below are not vacuous."""
    for value in (sentinel(), tenant_sentinel(), bearer_sentinel()):
        assert contains_token_shape(value)


def test_sentinel_never_reaches_the_log(caplog):
    value = sentinel()
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(RedactingFormatter("%(message)s"))
    logger = live_logger("teamup.live.redaction")
    logger.addHandler(handler)
    try:
        with caplog.at_level(logging.DEBUG, logger="teamup.live.redaction"):
            logger.warning("probe %s", value)
            logger.info("probe %(probe)s", {"probe": value})
            logger.debug("probe %s", tenant_sentinel())
            try:
                raise LiveError(f"boom {value}")
            except LiveError as error:
                logger.error("the live path failed", exc_info=error)
    finally:
        logger.removeHandler(handler)
    assert value not in stream.getvalue()
    assert value not in caplog.text
    assert REDACTED in stream.getvalue()


def test_sentinel_never_reaches_the_evidence_writer(tmp_path):
    value = sentinel()
    payload = sample_record()
    payload["probe"] = value
    payload["nested"] = {"chat": [value, {"deep": tenant_sentinel()}]}
    payload["credential"] = value
    payload["results"][0]["reason"] = f"probe {value}"
    writer = EvidenceWriter(tmp_path)
    record = writer.build(payload)
    path = writer.write(payload)
    written = path.read_text(encoding="utf-8")
    assert value not in written
    assert value not in json.dumps(record, ensure_ascii=False, sort_keys=True)
    assert record["credential"] == REDACTED
    assert not contains_token_shape(written)


def test_sentinel_never_reaches_an_exception_message():
    value = sentinel()
    errors = (
        LiveError(f"probe {value}", detail=value),
        RateLimitStop("chat.postMessage", 429, retry_after=value, reset=value),
    )
    for error in errors:
        assert value not in str(error)
        assert value not in repr(error)
        assert value not in json.dumps(error.evidence(), ensure_ascii=False, default=str)
    try:
        raise LiveError(f"raised {value}")
    except LiveError as caught:
        rendered = "".join(
            traceback.format_exception(type(caught), caught, caught.__traceback__)
        )
    assert value not in rendered


def test_sample_evidence_record_has_no_token_shape():
    record = EvidenceWriter(_HERE).build(sample_record())
    text = json.dumps(record, ensure_ascii=False, sort_keys=True, default=str)
    assert not contains_token_shape(text)
    for field in (
        "live",
        "identity_mode",
        "identity_model",
        "os",
        "python",
        "revision",
        "command",
        "node_ids",
        "counts",
        "started_utc",
        "finished_utc",
        "results",
        "findings",
        "rate_limit",
        "pacing",
        "exact_redaction",
        "evidence_privacy",
    ):
        assert field in record, field
    assert record["live"] == LIVE_LABEL
    assert record["identity_model"] == identity_label("labels")
    assert record["distinct_identity_evidence"] is False


def test_no_token_shaped_literal_in_the_live_sources():
    offenders = [
        path.name
        for path in sorted(_HERE.glob("*.py"))
        if contains_token_shape(path.read_text(encoding="utf-8"))
    ]
    assert not offenders, offenders


def test_a_sentinel_exception_never_reaches_evidence_or_a_log(caplog, monkeypatch):
    """The error path redacts the provider's own object, not only strings.

    Returning a raw object would let a later ``json.dumps(default=str)`` print
    the provider's text, token included.
    """
    value = sentinel()

    class Detail:
        def __str__(self):
            return f"provider echoed {value}"

    class ProviderFailure(Exception):
        pass

    failure = ProviderFailure(f"provider echoed {value}")
    rendered = LiveError("probe", detail=Detail(), error=failure)
    assert value not in json.dumps(rendered.evidence(), ensure_ascii=False, default=str)
    assert isinstance(rendered.details["detail"], str)
    assert isinstance(rendered.details["error"], str)

    state = LiveState()
    state.configure(
        SimpleNamespace(
            provider="slack",
            workspace="workspace",
            room="room",
            agent="agent",
            configured_by="TEAMUP_CHAT_CREDENTIAL",
        ),
        "labels",
    )
    session = LiveSession(state)
    from teamup_client import chat

    async def failing(*args, **kwargs):
        raise failure

    monkeypatch.setattr(chat, "invoke", failing)
    with caplog.at_level(logging.DEBUG, logger="teamup.live"):
        with pytest.raises(LiveError) as caught:
            asyncio.run(session.send(target="agent", text="probe", request_id="req"))
        live_logger().error("the live path failed", exc_info=caught.value)
    assert value not in json.dumps(
        caught.value.evidence(), ensure_ascii=False, default=str
    )
    assert value not in caplog.text


def test_a_credential_that_matches_no_shape_is_redacted_by_value(caplog):
    """A lowercase hexadecimal secret matches no shape and is redacted by value."""
    secret = secrets.token_hex(16)
    assert not contains_token_shape(secret)
    environ = {
        "TEAMUP_CHAT_PROVIDER": "slack",
        "TEAMUP_CHAT_WORKSPACE": "TTEAMUP",
        "TEAMUP_CHAT_ROOM": "CTEAMUP",
        "TEAMUP_CHAT_AGENT": "live",
        "TEAMUP_CHAT_CREDENTIAL": secret,
    }
    configuration(environ)
    try:
        assert secret not in repr(REDACTOR)
        assert secret not in str(REDACTOR)
        payload = sample_record()
        payload["probe"] = f"echoed {secret}"
        payload["nested"] = {"chat": [secret]}
        record = EvidenceWriter(_HERE).build(payload)
        assert secret not in json.dumps(
            record, ensure_ascii=False, sort_keys=True, default=str
        )
        error = LiveError(f"probe {secret}", detail=secret)
        assert secret not in json.dumps(
            error.evidence(), ensure_ascii=False, default=str
        )
        logger = live_logger("teamup.live.value")
        with caplog.at_level(logging.DEBUG, logger="teamup.live.value"):
            logger.warning("probe %s", secret)
        assert secret not in caplog.text
    finally:
        REDACTOR.clear()


def test_a_sentinel_logged_by_httpx_never_reaches_capture(caplog):
    """A record from another logger is redacted before any handler renders it."""
    value = sentinel()
    logger = logging.getLogger("httpx")
    with caplog.at_level(logging.DEBUG, logger="httpx"):
        logger.info("HTTP Request: GET https://example.invalid/ %s", value)
        logger.debug("request headers %s", {"authorization": value})
    assert caplog.records, "the record never reached the capture handler"
    assert value not in caplog.text
    assert REDACTED in caplog.text


def test_the_evidence_directory_and_file_are_private(tmp_path):
    """The modes are asserted only where POSIX permission bits exist."""
    if os.name == "nt":
        pytest.skip("Windows has no POSIX permission bits; the record says so instead")
    directory = tmp_path / "evidence"
    path = EvidenceWriter(directory).write(sample_record())
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


@pytest.mark.parametrize(
    ("platform", "expected"),
    [
        ("posix", "evidence directory mode 0700, record mode 0600"),
        ("nt", "evidence ACLs not restricted (Windows)"),
    ],
)
def test_the_evidence_record_states_the_privacy_it_can_promise(monkeypatch, platform, expected):
    with monkeypatch.context() as patch:
        patch.setattr(os, "name", platform)
        privacy = evidence_privacy()
        record = EvidenceWriter(_HERE).build(sample_record())
    assert privacy == expected
    assert record["evidence_privacy"] == expected


def test_the_evidence_record_reports_both_exact_redaction_modes():
    """A credential is covered by value; a profile name covers nothing."""
    secret = secrets.token_hex(16)
    assert not contains_token_shape(secret)
    credential_environ = {
        "TEAMUP_CHAT_PROVIDER": "slack",
        "TEAMUP_CHAT_WORKSPACE": "TTEAMUP",
        "TEAMUP_CHAT_ROOM": "CTEAMUP",
        "TEAMUP_CHAT_AGENT": "live",
        "TEAMUP_CHAT_CREDENTIAL": secret,
    }
    try:
        configuration(credential_environ)
        record = EvidenceWriter(_HERE).build(
            machine_record(LiveState(), environ=credential_environ)
        )
        assert record["exact_redaction"] == {
            "values": 1,
            "min_length": 8,
            "mode": "credential",
            "note": "credential loaded and exact-matched",
        }
        assert secret not in json.dumps(
            record, ensure_ascii=False, sort_keys=True, default=str
        )
    finally:
        REDACTOR.clear()

    profile_environ = {
        key: value
        for key, value in credential_environ.items()
        if key != "TEAMUP_CHAT_CREDENTIAL"
    }
    profile_environ["TEAMUP_CHAT_FEISHU_PROFILE"] = "profile-name-for-cli"
    try:
        configuration(profile_environ)
        record = EvidenceWriter(_HERE).build(
            machine_record(LiveState(), environ=profile_environ)
        )
        assert record["exact_redaction"]["values"] == 0
        assert record["exact_redaction"]["min_length"] == 8
        assert record["exact_redaction"]["mode"] == "profile"
        assert "not available" in record["exact_redaction"]["note"]
        assert "profile-name-for-cli" not in json.dumps(
            record, ensure_ascii=False, sort_keys=True, default=str
        )
    finally:
        REDACTOR.clear()


def test_the_redactor_holds_no_value_in_its_repr_or_attributes():
    secret = secrets.token_hex(16)
    try:
        REDACTOR.load([secret])
        assert secret not in repr(REDACTOR)
        assert secret not in str(REDACTOR)
        assert "values=1" in repr(REDACTOR)
        assert REDACTOR.count() == 1
        try:
            exposed = vars(REDACTOR)
        except TypeError:
            # A slotted instance has no attributes for vars() to print.
            exposed = {}
        assert secret not in json.dumps(exposed, ensure_ascii=False, default=str)
    finally:
        REDACTOR.clear()
    assert REDACTOR.count() == 0


def test_instrumented_restores_the_product_globals():
    from teamup_client import chat
    from teamup_client.providers import feishu, slack

    before = (slack.httpx, feishu.httpx, chat.run_json_command, chat.run_slack_command)
    with instrumented(Recorder()):
        assert (slack.httpx, feishu.httpx) != before[:2]
        assert chat.run_json_command is not before[2]
        assert chat.run_slack_command is not before[3]
    after = (slack.httpx, feishu.httpx, chat.run_json_command, chat.run_slack_command)
    assert after == before


def test_the_note_is_conditional_when_a_credential_is_too_short():
    """A short credential is not exact-matched, and the note says so."""
    short = "".join(secrets.choice("0123456789abcdef") for _ in range(6))
    assert not contains_token_shape(short)
    environ = {
        "TEAMUP_CHAT_PROVIDER": "slack",
        "TEAMUP_CHAT_WORKSPACE": "TTEAMUP",
        "TEAMUP_CHAT_ROOM": "CTEAMUP",
        "TEAMUP_CHAT_AGENT": "live",
        "TEAMUP_CHAT_CREDENTIAL": short,
    }
    configuration(environ)
    try:
        field = exact_redaction_evidence(environ)
        assert field["mode"] == "credential"
        assert field["values"] == 0
        assert field["note"] == (
            "credential shorter than 8 characters; not exact-matched, shape-only"
        )
        assert short not in json.dumps(field, ensure_ascii=False, sort_keys=True)
    finally:
        REDACTOR.clear()
    secret = secrets.token_hex(16)
    environ["TEAMUP_CHAT_CREDENTIAL"] = secret
    configuration(environ)
    try:
        field = exact_redaction_evidence(environ)
        assert field["mode"] == "credential"
        assert field["values"] == 1
        assert field["note"] == "credential loaded and exact-matched"
        assert secret not in json.dumps(field, ensure_ascii=False, sort_keys=True)
    finally:
        REDACTOR.clear()


def _chat_environ(**extra):
    environ = {
        "TEAMUP_CHAT_PROVIDER": "slack",
        "TEAMUP_CHAT_WORKSPACE": "TTEAMUP",
        "TEAMUP_CHAT_ROOM": "CTEAMUP",
        "TEAMUP_CHAT_AGENT": "live",
    }
    environ.update(extra)
    return environ


def test_exact_redaction_reports_a_loaded_credential():
    """The count and the note come from the environ that sets the mode."""
    secret = secrets.token_hex(16)
    environ = _chat_environ(TEAMUP_CHAT_CREDENTIAL=secret)
    configuration(environ)
    try:
        field = exact_redaction_evidence(environ)
        assert field == {
            "values": 1,
            "min_length": 8,
            "mode": "credential",
            "note": "credential loaded and exact-matched",
        }
        assert secret not in json.dumps(field, ensure_ascii=False, sort_keys=True)
    finally:
        REDACTOR.clear()


def test_exact_redaction_reports_a_short_credential():
    """A short credential is not exact-matched, whatever else the redactor holds."""
    other = secrets.token_hex(16)
    short = "".join(secrets.choice("0123456789abcdef") for _ in range(6))
    configuration(_chat_environ(TEAMUP_CHAT_CREDENTIAL=other))
    try:
        environ = _chat_environ(TEAMUP_CHAT_CREDENTIAL=short)
        field = exact_redaction_evidence(environ)
        assert field["values"] == 0
        assert field["mode"] == "credential"
        assert field["note"] == (
            "credential shorter than 8 characters; not exact-matched, shape-only"
        )
        assert short not in json.dumps(field, ensure_ascii=False, sort_keys=True)
    finally:
        REDACTOR.clear()


def test_exact_redaction_reports_a_credential_that_was_not_loaded():
    """A credential this environ never loaded is not claimed as exact-matched."""
    secret = secrets.token_hex(16)
    REDACTOR.clear()
    environ = _chat_environ(TEAMUP_CHAT_CREDENTIAL=secret)
    field = exact_redaction_evidence(environ)
    assert field["values"] == 1
    assert field["mode"] == "credential"
    assert field["note"] == "credential not loaded; shape-only"
    assert secret not in json.dumps(field, ensure_ascii=False, sort_keys=True)


def _fake_provider(calls, *, limit_auth=False):
    """A canned Slack-shaped provider that records every call it receives."""

    class _Transport(httpx.AsyncHTTPTransport):
        async def handle_async_request(self, request):
            path = request.url.path
            calls.append(path)
            if path.endswith("/auth.test"):
                if limit_auth:
                    return httpx.Response(
                        429,
                        headers={
                            "Retry-After": "30",
                            "x-ogw-ratelimit-reset": "1700000030",
                        },
                    )
                return httpx.Response(
                    200,
                    json={"ok": True, "team_id": "TTEAMUP", "bot_id": "BTEAMUP"},
                )
            if path.endswith("/chat.postMessage"):
                return httpx.Response(
                    200,
                    json={
                        "ok": True,
                        "ts": "1700000000.000100",
                        "channel": "CTEAMUP",
                    },
                )
            if path.endswith("/conversations.history"):
                return httpx.Response(
                    200, json={"ok": True, "messages": [], "has_more": False}
                )
            return httpx.Response(404, json={"ok": False, "error": "unknown"})

    return _Transport


def _run_probe(
    tmp_path, name, source, *options, credential=None, expected=pytest.ExitCode.TESTS_FAILED
):
    """Run an isolated failing or skipped test with one report hook."""
    probe = tmp_path / name
    probe.write_text(source, encoding="utf-8")
    extra = {
        "PYTHONPATH": str(ROOT),
        "PYTHONUTF8": "1",
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
    }
    if credential is None:
        options = ("-p", "tests.live._report_plugin", *options)
    else:
        # Copy the real hook so pytest collects the probe under its _HERE.
        # Revisit this copy if the hook loads resources relative to __file__.
        (tmp_path / "conftest.py").write_bytes((_HERE / "conftest.py").read_bytes())
        extra.update(_chat_environ(TEAMUP_CHAT_CREDENTIAL=credential))
        extra["TEAMUP_LIVE_EVIDENCE_DIR"] = str(tmp_path / "evidence")
    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            probe.name,
            "-q",
            "--color=no",
            "-p",
            "no:cacheprovider",
            *options,
        ],
        env=minimal_env(extra, home=tmp_path),
        capture_output=True,
        encoding="utf-8",
        cwd=tmp_path,
        timeout=180,
        check=False,
    )
    assert completed.returncode == expected
    return completed.stdout + completed.stderr


def _canned_session(monkeypatch, calls, *, limit_auth=False):
    """A live session on the canned provider, with the chat variables set."""
    monkeypatch.setattr(
        httpx._client, "AsyncHTTPTransport", _fake_provider(calls, limit_auth=limit_auth)
    )
    monkeypatch.setenv("TEAMUP_CHAT_PROVIDER", "slack")
    monkeypatch.setenv("TEAMUP_CHAT_WORKSPACE", "TTEAMUP")
    monkeypatch.setenv("TEAMUP_CHAT_ROOM", "CTEAMUP")
    monkeypatch.setenv("TEAMUP_CHAT_AGENT", "live")
    monkeypatch.setenv("TEAMUP_CHAT_CREDENTIAL", sentinel())
    state = LiveState()
    state.configure(configuration(), "labels")
    return state, LiveSession(state)


def test_the_forged_replay_cell_claims_no_send_and_says_why(monkeypatch):
    """The cell claims no send reaches the provider, and the record counts the auth calls."""
    from tests.live.test_live_release_cells import _identity_and_replay

    calls = []
    state, session = _canned_session(monkeypatch, calls)
    try:
        with instrumented(state.recorder):
            asyncio.run(_identity_and_replay(session, negative=True))
            asyncio.run(
                session.send(target="live", text="probe", request_id="req-1")
            )
            before = state.recorder.count("send")
            forged = asyncio.run(
                session.send(target="live", text="forged", request_id="req-1")
            )
            replay_sends = state.recorder.count("send") - before
        assert forged == {"error": "conflict"}
        # The forged replay adds no send: its own send count is 0.
        assert replay_sends == 0
        sends = sum(1 for path in calls if path.endswith("/chat.postMessage"))
        auths = sum(1 for path in calls if path.endswith("/auth.test"))
        assert sends == state.recorder.count("send")
        # Each chat.invoke builds a fresh provider and authorizes once, so the
        # count is one per invoke and is deterministic for this canned flow:
        # two in the cell (_identity_and_replay), one for this test's own
        # send, and one for the forged replay. Pinned exactly, not ">=".
        assert auths == 4
        record = EvidenceWriter(_HERE).build(machine_record(state))
        assert record["provider_calls"]["send_calls"] == sends
        assert record["provider_calls"]["auth_calls"] == auths
        assert record["provider_calls"]["history_calls"] == 0
        claim = inspect.getsource(_identity_and_replay)
        assert "no send reaches the provider" in claim
        assert "never reaches the provider" not in claim
    finally:
        REDACTOR.clear()


def test_a_rate_limit_on_the_auth_call_stops_the_run(monkeypatch):
    """A 429 on auth.test stops the run and records the method and the headers."""
    calls = []
    state, session = _canned_session(monkeypatch, calls, limit_auth=True)
    try:
        with instrumented(state.recorder):
            with pytest.raises(RateLimitStop) as caught:
                asyncio.run(
                    session.send(target="live", text="probe", request_id="req-auth")
                )
            stop = caught.value
            assert stop.api_method == "auth.test"
            assert stop.status == 429
            assert stop.retry_after == "30"
            assert stop.reset == "1700000030"
            assert state.recorder.observations[-1]["kind"] == "auth"
            before = state.recorder.total()
            with pytest.raises(RateLimitStop):
                asyncio.run(
                    session.send(target="live", text="again", request_id="req-again")
                )
            assert state.recorder.total() == before
    finally:
        REDACTOR.clear()


def test_an_auth_call_takes_a_pacing_slot():
    """Auth and token calls are paced like every other classified call."""
    pacer = Pacer()
    recorder = Recorder(pacer, "room")

    async def run():
        started = time.monotonic()
        await recorder.before("auth")
        await recorder.before("auth")
        return time.monotonic() - started

    elapsed = asyncio.run(run())
    assert pacer.auth_calls == 2
    assert elapsed >= 0.9 * pacer.send_interval


def test_exact_match_scrubs_the_live_failure_report(tmp_path):
    """Exercise the real live conftest with a credential no shape can catch."""
    value = secrets.token_hex(8)
    assert not contains_token_shape(value)
    source = (
        "import logging\n"
        "import os\n"
        "import sys\n"
        "from tests.live._live_support import configuration\n"
        "\n"
        "def test_exact_failure():\n"
        "    configuration()\n"
        "    value = os.environ['TEAMUP_CHAT_CREDENTIAL']\n"
        "    print('stdout=' + value)\n"
        "    print('stderr=' + value, file=sys.stderr)\n"
        "    logging.warning('log=%s', value)\n"
        "    raise AssertionError('failure=' + value)\n"
    )
    # Use the only ungated module name. Never opt in to a live run.
    output = _run_probe(
        tmp_path, "test_live_redaction.py", source, "--tb=short", credential=value
    )
    assert "1 failed" in output
    assert value not in output
    for marker in ("failure", "stdout", "stderr", "log"):
        assert f"{marker}={REDACTED}" in output


def test_a_failing_assertion_never_prints_the_credential(tmp_path):
    """A failing assertion is scrubbed in pytest's own report."""
    value = sentinel()
    source = (
        "def test_fails_with_the_credential():\n"
        f"    secret = {value!r}\n"
        "    assert secret in 'nothing'\n"
    )
    output = _run_probe(tmp_path, "test_probe_report.py", source)
    assert "1 failed" in output
    assert value not in output


def test_a_failing_test_never_prints_the_credential_in_its_sections(tmp_path):
    """The captured stdout, stderr and log sections are scrubbed as well."""
    value = sentinel()
    source = (
        "import logging\n"
        "import sys\n"
        "\n"
        "\n"
        "def test_fails_after_printing_the_credential():\n"
        f"    secret = {value!r}\n"
        "    print('printed ' + secret)\n"
        "    print('errored ' + secret, file=sys.stderr)\n"
        "    logging.getLogger('probe').warning('logged %s', secret)\n"
        "    assert secret in 'nothing'\n"
    )
    output = _run_probe(tmp_path, "test_probe_sections.py", source)
    assert "1 failed" in output
    assert "Captured stdout" in output
    assert value not in output


def test_a_skip_reason_is_scrubbed_and_keeps_its_tuple_shape(tmp_path):
    """A skip's reason is scrubbed, and its longrepr keeps the tuple shape."""
    value = sentinel()
    report = SimpleNamespace(
        longrepr=("probe.py", 4, f"skipped because {value}"),
        sections=[("Captured stdout", f"printed {value}")],
    )
    scrub_report(report)
    assert isinstance(report.longrepr, tuple)
    assert len(report.longrepr) == 3
    assert report.longrepr[:2] == ("probe.py", 4)
    assert value not in report.longrepr[2]

    source = (
        "import pytest\n"
        "\n"
        "\n"
        "def test_skips_with_the_credential():\n"
        f"    pytest.skip({('skipped because ' + value)!r})\n"
    )
    output = _run_probe(
        tmp_path, "test_probe_skip.py", source, "-rs", expected=pytest.ExitCode.OK
    )
    assert "1 skipped" in output
    assert REDACTED in output
    assert value not in output


def _mixed(length):
    """A random run that always holds an upper, a lower and a digit."""
    alphabet = string.ascii_letters + string.digits
    parts = [
        secrets.choice(string.ascii_lowercase),
        secrets.choice(string.ascii_uppercase),
        secrets.choice(string.digits),
    ]
    parts.extend(secrets.choice(alphabet) for _ in range(length - 3))
    secrets.SystemRandom().shuffle(parts)
    return "".join(parts)


# Every shape in the module that carries a fixed literal prefix.
PREFIXED_SHAPES = ("slack", "tenant", "jwt", "bearer")


def prefixed_sentinel(shape, head=16, middle=8, tail=8):
    """A token behind one shape's fixed prefix, and its two-underscore random part.

    The head satisfies the longest minimum of the four shapes, and the part
    after the first underscore stays under the 20-character floor of the
    entropy shape, so a shape that cannot cross an underscore leaves a tail
    behind. The windows are always taken from the random part, never from a
    prefix, which may legitimately appear in a note.
    """
    random_part = "_".join((_mixed(head), _mixed(middle), _mixed(tail)))
    if shape == "slack":
        value = "xo" + "x" + "b-" + random_part
    elif shape == "tenant":
        value = "t-" + random_part
    elif shape == "bearer":
        value = "Bearer " + random_part
    elif shape == "jwt":
        # The random part is the last of the three segments, so a shape that
        # stops at the underscore still matches and leaves a tail behind.
        value = "ey" + "J" + _mixed(9) + "." + _mixed(9) + "." + random_part
    else:
        raise ValueError(f"unknown shape: {shape}")
    return value, random_part


def test_prefixed_sentinel_rejects_unknown_shapes():
    with pytest.raises(ValueError, match="unknown shape"):
        prefixed_sentinel("unknown")


def surviving_windows(random_part, output, size=6):
    """Every 6-character window of the random part still present in ``output``."""
    return sorted(
        {
            random_part[index : index + size]
            for index in range(len(random_part) - size + 1)
            if random_part[index : index + size] in output
        }
    )


@pytest.mark.parametrize("shape", PREFIXED_SHAPES)
def test_no_window_of_an_underscored_token_survives_any_redaction_path(
    tmp_path, shape
):
    """No tail after an underscore survives, on any path that uses scrub_text.

    The windows are taken from the random part only: the fixed prefix of the
    shape may legitimately appear in a note. The positions covered are the
    head, the middle, the tail after the first underscore and the tail after
    the second underscore.
    """
    value, random_part = prefixed_sentinel(shape)
    outputs = {}

    outputs["scrub_text"] = scrub_text(f"echoed {value}")

    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    logger = logging.getLogger("teamup.live.underscore")
    logger.setLevel(logging.DEBUG)
    logger.addHandler(handler)
    try:
        with redacted_logging():
            logger.warning("probe %s", value)
    finally:
        logger.removeHandler(handler)
    outputs["log record factory"] = stream.getvalue()

    report = SimpleNamespace(
        longrepr=f"assert {value!r} in 'nothing'",
        longreprtext=f"assert {value!r} in 'nothing'",
        sections=[("Captured stdout", f"printed {value}")],
    )
    scrub_report(report)
    outputs["report scrub"] = f"{report.longrepr}\n{report.sections[0][1]}"

    record = EvidenceWriter(tmp_path).build({"probe": value, "nested": [value]})
    assert "withheld" not in record
    assert record["probe"] == REDACTED
    assert record["nested"] == [REDACTED]
    outputs["evidence writer"] = json.dumps(record, ensure_ascii=False, sort_keys=True)

    for path, output in outputs.items():
        assert value not in output, (shape, path)
        assert not surviving_windows(random_part, output), (
            shape,
            path,
            surviving_windows(random_part, output),
        )


@pytest.fixture
def matrix(monkeypatch, capsys):
    """Use the real adapter and projection with synthetic HTTP responses only."""
    from tests.live import slack_matrix as runner

    keys = ["xoxb-" + secrets.token_hex(16) for _ in range(3)]
    bots = ["B" + secrets.token_hex(6) for _ in keys]
    state = SimpleNamespace(rows=[], calls=[], fault="", missing_scope=False)
    monkeypatch.setenv("TEAMUP_LIVE", "1")
    monkeypatch.setenv("TEAMUP_CHAT_ROOM", "CMATRIX")
    monkeypatch.setenv("TEAMUP_CHAT_WORKSPACE", "TMATRIX")
    for var in runner.CREDENTIAL_VARIABLES[1:]:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(runner, "Pacer", lambda: Pacer(0, 0))

    async def request(client, method, url, **kwargs):
        api = url.path.split("/")[-1]
        state.calls.append(api)
        index = keys.index(kwargs["headers"]["Authorization"].split()[1])
        bot = bots[index]
        headers = {"x-oauth-scopes": ",".join(runner.SCOPES)}
        status = 200
        if state.fault == api:
            status, data = 429, {"error": keys[index]}
        elif api == "auth.test":
            if state.missing_scope:
                headers.clear()
            data = {"ok": True, "team_id": "TMATRIX", "bot_id": bot}
        elif api == "chat.postMessage":
            ts = f"{len(state.rows) + 1}.000001"
            state.rows.insert(
                0,
                {
                    "ts": ts,
                    "type": "message",
                    "subtype": "bot_message",
                    "bot_id": bot,
                    "text": kwargs["json"]["text"],
                },
            )
            data = {"ok": True, "ts": ts, "channel": "CMATRIX"}
        else:
            assert api == "conversations.history"
            data = {
                "ok": True,
                "messages": state.rows,
                "has_more": getattr(state, "more", False),
            }
        return httpx.Response(
            status, json=data, headers=headers, request=httpx.Request(method, url)
        )

    monkeypatch.setattr(httpx.AsyncClient, "request", request)

    def run(phase, slot, *, profile=None, ok=True):
        monkeypatch.setenv("TEAMUP_CHAT_CREDENTIAL", keys[(profile or slot) - 1])
        result = runner.main([phase, "ab12cd34ef56", str(slot)])
        output = capsys.readouterr()
        assert not output.err
        assert all(
            value not in output.out for value in keys + bots + ["TMATRIX", "CMATRIX"]
        )
        record = json.loads(output.out)
        assert (result, record["state"]) == ((0, "OK") if ok else (1, "STOP"))
        return record

    state.run = run
    roster = [run("check", slot)["fingerprint"] for slot in (1, 2, 3)]
    monkeypatch.setenv("TEAMUP_LIVE_ROSTER", ",".join(roster))
    return state


def test_matrix_cross_bot_spoof_and_session_routes(matrix):
    for slot in (1, 2, 3):
        matrix.run("send", slot)
    for slot in (3, 2, 1):
        result = matrix.run("verify", slot)
        assert result["other_bots"] == 2
        assert result["routing"] == ("separate" if slot == 1 else "not tested")
        assert result["spoof_author"] == "slot1"
        assert not result["limited"]


@pytest.mark.parametrize(
    "fault", ["auth.test", "conversations.history", "chat.postMessage"]
)
def test_matrix_stops_at_first_limit(matrix, fault):
    matrix.fault = fault
    matrix.calls.clear()
    report = matrix.run("send", 1, ok=False)
    assert report["limited"] and report["http_429"]
    assert matrix.calls[-1] == fault and matrix.calls.count(fault) == 1


def test_matrix_denies_wrong_profile_missing_scope_and_no_opt_in(matrix, monkeypatch):
    assert matrix.run("send", 1, profile=2, ok=False)["reason"] == "wrong_profile"
    matrix.missing_scope = True
    assert matrix.run("send", 1, ok=False)["reason"] == "missing_or_unknown_scopes"
    assert not matrix.rows
    monkeypatch.delenv("TEAMUP_LIVE")
    matrix.calls.clear()
    matrix.run("check", 1, ok=False)
    assert not matrix.calls


@pytest.mark.parametrize("fault", ["missing", "duplicate", "spoof"])
def test_matrix_requires_all_markers_and_real_author(matrix, fault):
    for slot in (1, 2, 3):
        matrix.run("send", slot)
    if fault == "missing":
        matrix.rows.pop()
    elif fault == "duplicate":
        matrix.rows.insert(0, dict(matrix.rows[0], ts="5.000001"))
    else:
        matrix.rows[2]["bot_id"] = matrix.rows[1]["bot_id"]
    reason = {
        "missing": "missing_marker",
        "duplicate": "duplicate_marker",
        "spoof": "wrong_author",
    }
    assert matrix.run("verify", 3, ok=False)["reason"] == reason[fault]


@pytest.mark.parametrize("phase", ["check", "send", "verify"])
def test_matrix_refuses_non_test_history_on_first_page(matrix, phase):
    matrix.rows.append(
        {"ts": "1.000001", "type": "message", "text": "private sentinel"}
    )
    matrix.more = True
    matrix.calls.clear()
    result = matrix.run(phase, 1, ok=False)
    assert result["reason"] == "unexpected_channel_content"
    assert "private sentinel" not in json.dumps(result)
    assert result["rejected_rows"] == 1
    assert matrix.calls == ["auth.test", "conversations.history"]


@pytest.mark.parametrize("spoof_only", [True, False])
def test_matrix_no_repeat_post(matrix, spoof_only):
    matrix.run("send", 1)
    if spoof_only:
        matrix.rows.pop()
    matrix.calls.clear()
    assert matrix.run("send", 1, ok=False)["reason"] == "already_sent"
    assert "chat.postMessage" not in matrix.calls


def test_matrix_allows_setup_events_and_rejects_duplicate_roster(matrix, monkeypatch):
    matrix.rows.append({"ts": "1.000001", "type": "message", "subtype": "group_join"})
    check = matrix.run("check", 1)
    monkeypatch.setenv("TEAMUP_LIVE_ROSTER", ",".join([check["fingerprint"]] * 2))
    matrix.calls.clear()
    assert matrix.run("send", 1, ok=False)["reason"] == "invalid_roster"
    assert not matrix.calls
