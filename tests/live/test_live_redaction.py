"""Every output path of the live harness is redacted.

This module is offline and ungated: it runs with no network and with
``TEAMUP_LIVE`` unset. The sentinel is built at runtime, so no token-shaped
literal is written anywhere in this directory.
"""

import io
import json
import logging
import secrets
import traceback
from pathlib import Path

from tests.live._live_support import (
    LIVE_LABEL,
    REDACTED,
    EvidenceWriter,
    LiveError,
    LiveState,
    RateLimitStop,
    RedactingFormatter,
    contains_token_shape,
    identity_label,
    live_logger,
    machine_record,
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
