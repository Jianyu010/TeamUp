"""Machinery for the gated live harness.

Nothing here is product code. The harness drives the published chat
composition root (``teamup_client.chat``), so the credential variables are read
by that module alone, and it only observes the provider boundary that module
builds. It paces every send and history read, stops at the first rate limit,
redacts every output path and writes one evidence record per machine.

The values below are the harness's own limits. They never change an adapter:
the Slack page size the adapter asks for is recorded, not adjusted.

The documented live command is ``python -m pytest tests/live -q``. It must
never add ``--showlocals``: a failing frame in the redactor would print the
credential it was filtering.
"""

import asyncio
import json
import logging
import os
import platform
import re
import shlex
import subprocess
import sys
import tempfile
import time
from collections.abc import Mapping
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import httpx

from tests._env import minimal_env
from tests._source import ROOT

LIVE_VARIABLE = "TEAMUP_LIVE"
IDENTITY_VARIABLE = "TEAMUP_LIVE_IDENTITY"
EVIDENCE_DIRECTORY_VARIABLE = "TEAMUP_LIVE_EVIDENCE_DIR"

LIVE_LABEL = "LIVE"
NOT_RUN_REASON = "live not run: TEAMUP_LIVE unset"
REDACTION_MODULE = "test_live_redaction.py"

IDENTITY_MODES = ("labels", "authors")
IDENTITY_LABELS = {
    "labels": "label-distinct, same provider author",
    "authors": "distinct provider authors",
}
UNKNOWN_IDENTITY_LABEL = "unresolved identity model"

# The chat composition root reads these. The harness reads their names and
# their presence, never a credential value.
CHAT_VARIABLES = (
    "TEAMUP_CHAT_PROVIDER",
    "TEAMUP_CHAT_WORKSPACE",
    "TEAMUP_CHAT_ROOM",
    "TEAMUP_CHAT_AGENT",
)
CREDENTIAL_VARIABLES = (
    "TEAMUP_CHAT_CREDENTIAL",
    "TEAMUP_CHAT_FEISHU_PROFILE",
    "TEAMUP_CHAT_SLACK_PROFILE",
)

# Pacing, per room.
SEND_INTERVAL_SECONDS = 1.0
HISTORY_INTERVAL_SECONDS = 60.0
# The Feishu per-group create ceiling, shared by every bot in the group.
FEISHU_GROUP_CREATE_QPS = 5
# The Slack Tier 1 history cap this harness watches for, against the page size
# the adapter itself asks for.
SLACK_TIER1_HISTORY_ROWS = 15
ADAPTER_HISTORY_PAGE = 100

REDACTED = "[redacted]"


# --------------------------------------------------------------------------
# Redaction. Every pattern is assembled from fragments so that no token-shaped
# literal is written in this file, and the source scan in the redaction test
# can hold the whole directory to that rule.
# --------------------------------------------------------------------------


def _shape(*parts):
    return re.compile("".join(parts))


_SLACK_SHAPE = _shape("xo", "x", "[A-Za-z]-[A-Za-z0-9_-]{10,}")
_TENANT_SHAPE = _shape(r"\bt-", "[A-Za-z0-9_-]{16,}")
_JWT_SHAPE = _shape(
    "ey",
    "J[A-Za-z0-9_-]{8,}",
    r"\.",
    "[A-Za-z0-9_-]{8,}",
    r"\.",
    "[A-Za-z0-9_-]{8,}",
)
_BEARER_SHAPE = _shape(r"(?i)bearer[ \t]+", "[A-Za-z0-9._~+/=-]{8,}")
_ENTROPY_SHAPE = re.compile(
    r"(?=[A-Za-z0-9_-]{20,})"
    r"(?=[A-Za-z0-9_-]*[A-Z])"
    r"(?=[A-Za-z0-9_-]*[a-z])"
    r"(?=[A-Za-z0-9_-]*[0-9])"
    r"[A-Za-z0-9_-]{20,}"
)
_TOKEN_SHAPES = (
    _SLACK_SHAPE,
    _TENANT_SHAPE,
    _JWT_SHAPE,
    _BEARER_SHAPE,
    _ENTROPY_SHAPE,
)
_SENSITIVE_KEY = re.compile(
    r"(?i)(credential|secret|token|password|authorization|api[-_]?key)"
)


def contains_token_shape(text):
    """True when ``text`` holds anything this harness treats as a credential."""
    if not isinstance(text, str):
        text = json.dumps(text, ensure_ascii=False, default=str)
    return any(shape.search(text) for shape in _TOKEN_SHAPES)


# Exact credential values, loaded at configure time. They live in memory only,
# are never stored and never logged, and they are applied before every shape so
# that a credential which matches no shape still cannot leave the harness. A
# shorter value is not a credential and would mangle every record.
MIN_EXACT_LENGTH = 8


def _new_redactor():
    """A redactor whose values live in a closure and in no attribute at all.

    ``--showlocals`` prints a frame's locals and ``vars()`` prints an
    instance's attributes, so the values are kept out of both: the instance
    carries no attribute, and its repr names only how many it holds. The live
    command must never add ``--showlocals``.
    """
    values = []

    class Redactor:
        __slots__ = ()

        def load(self, incoming):
            kept = {
                item.strip()
                for item in incoming
                if isinstance(item, str) and len(item.strip()) >= MIN_EXACT_LENGTH
            }
            values[:] = sorted(kept, key=len, reverse=True)

        def clear(self):
            values.clear()

        def count(self):
            return len(values)

        def holds(self, value):
            return isinstance(value, str) and value in values

        def apply(self, text):
            for value in values:
                text = text.replace(value, REDACTED)
            return text

        def __repr__(self):
            return f"Redactor(values={len(values)}, min_length={MIN_EXACT_LENGTH})"

    return Redactor()


REDACTOR = _new_redactor()


def scrub_text(text):
    """Replace every credential value, then every token-shaped run, in ``text``."""
    text = REDACTOR.apply(text)
    for shape in _TOKEN_SHAPES:
        text = shape.sub(REDACTED, text)
    return text


def scrub(value):
    """Return ``value`` with every credential-shaped value removed."""
    if isinstance(value, str):
        return scrub_text(value)
    if isinstance(value, Mapping):
        scrubbed = {}
        for key, item in value.items():
            name = key if isinstance(key, str) else str(key)
            scrubbed[name] = REDACTED if _SENSITIVE_KEY.search(name) else scrub(item)
        return scrubbed
    if isinstance(value, (list, tuple, set, frozenset)):
        return type(value)(scrub(item) for item in value)
    if value is None or isinstance(value, (bool, int, float)):
        # A JSON-native scalar cannot carry a credential, and rendering it as
        # text would turn every count, status and interval into a string.
        return value
    # Everything else, an exception or a URL included, is rendered and scrubbed.
    # Returning the object itself would let a later ``json.dumps(default=str)``
    # print the provider's own text.
    return scrub_text(str(value))


class LiveError(Exception):
    """A harness failure whose message and details never carry a credential."""

    def __init__(self, message, **details):
        super().__init__(scrub_text(str(message)))
        self.details = scrub(details)

    def evidence(self):
        return {"message": str(self), **self.details}


class RateLimitStop(LiveError):
    """The first rate limit of a run. The run stops here; nothing is retried."""

    def __init__(self, api_method, status, *, retry_after=None, reset=None, **details):
        super().__init__(
            "live run stopped at the first rate limit",
            api_method=api_method,
            status=status,
            retry_after=retry_after,
            reset=reset,
            **details,
        )
        self.api_method = api_method
        self.status = status
        self.retry_after = retry_after
        self.reset = reset

    def evidence(self):
        return scrub(
            {
                "api_method": self.api_method,
                "status": self.status,
                "retry_after": self.retry_after,
                "ogw_ratelimit_reset": self.reset,
                "retried": False,
            }
        )


# --------------------------------------------------------------------------
# Logging.
# --------------------------------------------------------------------------

_FORMATTER = logging.Formatter()


def _redact_record(record):
    record.msg = scrub(record.msg)
    if record.args:
        record.args = scrub(record.args)
    if record.exc_info and not record.exc_text:
        record.exc_text = scrub_text(_FORMATTER.formatException(record.exc_info))
    elif record.exc_text:
        record.exc_text = scrub_text(record.exc_text)
    return record


class RedactingFilter(logging.Filter):
    """Scrub a record before any handler, including pytest's own, sees it."""

    def filter(self, record):
        _redact_record(record)
        return True


class RedactingFormatter(logging.Formatter):
    def format(self, record):
        return scrub_text(super().format(record))


def scrub_report(report):
    """Redact what pytest is about to print for one test.

    Exactly these paths are redacted, and each one has a sentinel test:

    - the longrepr of a failing assertion;
    - the captured sections, which pytest builds from the global capture, so
      a printed or errored credential is removed; an in-process ``caplog``
      record is scrubbed earlier, by the log record factory;
    - the reason of a skip, whose longrepr keeps its three-part tuple shape.

    Nothing else in the report is touched.
    """
    longrepr = getattr(report, "longrepr", None)
    if isinstance(longrepr, tuple):
        if len(longrepr) == 3:
            path, line, reason = longrepr
            report.longrepr = (path, line, scrub_text(str(reason)))
    elif longrepr is not None:
        report.longrepr = scrub_text(report.longreprtext)
    sections = getattr(report, "sections", None)
    if sections:
        report.sections = [
            (name, scrub_text(content)) for name, content in sections
        ]
    return report


def live_logger(name="teamup.live"):
    """A logger whose records are redacted before they reach any handler."""
    logger = logging.getLogger(name)
    logger.setLevel(logging.DEBUG)
    if not any(isinstance(item, RedactingFilter) for item in logger.filters):
        logger.addFilter(RedactingFilter())
    return logger


@contextmanager
def redacted_logging(names=("httpx", "httpcore")):
    """Redact every record any handler can see, and quiet the HTTP loggers.

    A filter on one logger covers only the records that logger creates, so a
    record from ``httpx`` or from a provider module would still reach pytest's
    capture handlers and its report sections. The record factory is the one
    place every logger goes through, so a record is scrubbed before any
    handler, including pytest's ``LogCaptureHandler``, can render it. The root
    handlers take the filter as well, and the HTTP loggers are pinned to
    WARNING so their request lines are not emitted at all.
    """
    previous_factory = logging.getLogRecordFactory()
    previous_levels = {}
    attached = []

    def factory(*args, **kwargs):
        return _redact_record(previous_factory(*args, **kwargs))

    root = logging.getLogger()
    try:
        logging.setLogRecordFactory(factory)
        for handler in list(root.handlers):
            if not any(isinstance(item, RedactingFilter) for item in handler.filters):
                redaction = RedactingFilter()
                handler.addFilter(redaction)
                attached.append((handler, redaction))
        for name in names:
            logger = logging.getLogger(name)
            previous_levels[name] = logger.level
            logger.setLevel(logging.WARNING)
        yield
    finally:
        logging.setLogRecordFactory(previous_factory)
        for handler, redaction in attached:
            handler.removeFilter(redaction)
        for name, level in previous_levels.items():
            logging.getLogger(name).setLevel(level)


# --------------------------------------------------------------------------
# Configuration. The names and their presence decide the run; a credential
# value is kept only as a redaction key and never lands in a record.
# --------------------------------------------------------------------------


def _present(environ, name):
    return bool((environ.get(name) or "").strip())


def configuration(environ=None):
    """The live chat coordinates, or a ``LiveError`` naming what is missing."""
    environ = os.environ if environ is None else environ
    # The composition root reads this value itself. The harness keeps it only
    # as a redaction key, so a credential that matches no token shape still
    # cannot reach a log, a record or an exception message. A profile variable
    # holds a profile name, not the secret, so it is never a redaction key.
    REDACTOR.load([environ.get(CREDENTIAL_VARIABLES[0])])
    missing = [name for name in CHAT_VARIABLES if not _present(environ, name)]
    if missing:
        raise LiveError("live chat variables are missing", missing=missing)
    configured_by = [name for name in CREDENTIAL_VARIABLES if _present(environ, name)]
    if len(configured_by) != 1:
        raise LiveError(
            "exactly one credential variable must be set",
            configured=configured_by,
            allowed=list(CREDENTIAL_VARIABLES),
        )
    return SimpleNamespace(
        provider=environ["TEAMUP_CHAT_PROVIDER"].strip(),
        workspace=environ["TEAMUP_CHAT_WORKSPACE"].strip(),
        room=environ["TEAMUP_CHAT_ROOM"].strip(),
        agent=environ["TEAMUP_CHAT_AGENT"].strip(),
        configured_by=configured_by[0],
    )


def exact_redaction_evidence(environ=None):
    """What exact-value redaction covers, from the environ that sets the mode.

    ``values`` counts the credential values of this environ that meet the
    minimum length, so the count never depends on what some earlier run left
    in the redactor. The note then says which of the three cases holds: the
    credential is loaded and exact-matched, it is shorter than the minimum,
    or it was never loaded into the redactor for this environ. No value is
    ever in this record.
    """
    environ = os.environ if environ is None else environ
    if _present(environ, CREDENTIAL_VARIABLES[0]):
        mode = "credential"
        credential = (environ.get(CREDENTIAL_VARIABLES[0]) or "").strip()
        values = 1 if len(credential) >= MIN_EXACT_LENGTH else 0
        if not values:
            note = (
                f"credential shorter than {MIN_EXACT_LENGTH} characters; "
                "not exact-matched, shape-only"
            )
        elif REDACTOR.holds(credential):
            note = "credential loaded and exact-matched"
        else:
            note = "credential not loaded; shape-only"
    elif any(_present(environ, name) for name in CREDENTIAL_VARIABLES[1:]):
        mode = "profile"
        values = 0
        note = (
            "exact-value redaction is not available: the profile variable holds "
            "a profile name, not the secret, so CLI output is shape-only"
        )
    else:
        mode = "unset"
        values = 0
        note = "no credential variable was configured for this run"
    return {
        "values": values,
        "min_length": MIN_EXACT_LENGTH,
        "mode": mode,
        "note": note,
    }


def evidence_privacy():
    """What the evidence file's permissions actually restrict."""
    if os.name == "nt":
        return "evidence ACLs not restricted (Windows)"
    return "evidence directory mode 0700, record mode 0600"


def identity_mode(environ=None):
    environ = os.environ if environ is None else environ
    value = (environ.get(IDENTITY_VARIABLE) or "labels").strip()
    if value not in IDENTITY_MODES:
        raise LiveError(
            f"{IDENTITY_VARIABLE} must be one of {list(IDENTITY_MODES)}", value=value
        )
    return value


def identity_label(mode):
    return IDENTITY_LABELS.get(mode, UNKNOWN_IDENTITY_LABEL)


def distinct_identity_evidence(mode):
    """Admission and DM checks are distinct-identity evidence only here."""
    return mode == "authors"


def pressure_send_rate(bots):
    """Sends per second for one bot of a group, from the shared create ceiling."""
    if not isinstance(bots, int) or bots < 1:
        raise LiveError("a group holds at least one bot", bots=bots)
    ceiling = FEISHU_GROUP_CREATE_QPS / bots
    return min(1.0 / SEND_INTERVAL_SECONDS, ceiling)


def pressure_interval(bots):
    return 1.0 / pressure_send_rate(bots)


# --------------------------------------------------------------------------
# Pacing.
# --------------------------------------------------------------------------


class Pacer:
    """One send per second per room and one history read per minute per room."""

    def __init__(
        self,
        send_interval=SEND_INTERVAL_SECONDS,
        history_interval=HISTORY_INTERVAL_SECONDS,
        clock=time.monotonic,
        sleep=asyncio.sleep,
    ):
        self.send_interval = send_interval
        self.history_interval = history_interval
        self._clock = clock
        self._sleep = sleep
        self._last_send = {}
        self._last_history = {}
        self._last_auth = {}
        self.sends = 0
        self.history_reads = 0
        self.auth_calls = 0
        self.waited = 0.0

    async def _slot(self, last, room, interval):
        previous = last.get(room)
        now = self._clock()
        if previous is not None:
            delay = interval - (now - previous)
            if delay > 0:
                await self._sleep(delay)
                self.waited += delay
        last[room] = self._clock()

    async def send_slot(self, room):
        await self._slot(self._last_send, room, self.send_interval)
        self.sends += 1

    async def history_slot(self, room):
        await self._slot(self._last_history, room, self.history_interval)
        self.history_reads += 1

    async def auth_slot(self, room):
        """An auth or token call takes the same one-per-second slot as a send."""
        await self._slot(self._last_auth, room, self.send_interval)
        self.auth_calls += 1

    def evidence(self):
        return {
            "send_interval_seconds": self.send_interval,
            "history_interval_seconds": self.history_interval,
            "sends": self.sends,
            "history_reads": self.history_reads,
            "auth_calls": self.auth_calls,
            "waited_seconds": round(self.waited, 3),
        }


# --------------------------------------------------------------------------
# Observation of the provider boundary.
# --------------------------------------------------------------------------

_SLACK_RATE_LIMIT_ERRORS = ("ratelimited", "rate_limited")
_FEISHU_RATE_LIMIT_CODES = (99991400, 230020)
_RATE_LIMIT_HEADERS = ("retry-after", "x-ogw-ratelimit-reset")


def _api_method(url):
    path = getattr(url, "path", "") or ""
    for prefix in ("/api/", "/open-apis/"):
        if path.startswith(prefix):
            return path[len(prefix) :]
    return path


def _kind(api_method, http_method):
    if api_method.endswith("chat.postMessage"):
        return "send"
    if api_method.endswith("im/v1/messages"):
        return "send" if http_method == "POST" else "history"
    if api_method.endswith("conversations.history"):
        return "history"
    if api_method.endswith(("auth.test", "tenant_access_token/internal")):
        return "auth"
    if api_method == "whoami":
        return "auth"
    return "other"


def _payload(response):
    try:
        data = response.json()
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _rows(api_method, http_method, data):
    if data is None:
        return None
    if api_method.endswith("conversations.history"):
        rows = data.get("messages")
        return len(rows) if isinstance(rows, list) else None
    if api_method.endswith("im/v1/messages") and http_method == "GET":
        page = data.get("data")
        rows = page.get("items") if isinstance(page, dict) else None
        return len(rows) if isinstance(rows, list) else None
    return None


def _continues(api_method, data):
    if data is None:
        return False
    if api_method.endswith("conversations.history"):
        if data.get("has_more") is True:
            return True
        metadata = data.get("response_metadata")
        cursor = metadata.get("next_cursor") if isinstance(metadata, dict) else None
        return isinstance(cursor, str) and bool(cursor.strip())
    if api_method.endswith("im/v1/messages"):
        page = data.get("data")
        return isinstance(page, dict) and page.get("has_more") is True
    return False


def _requested_limit(kwargs):
    params = kwargs.get("params")
    if not isinstance(params, Mapping):
        return None
    for key in ("limit", "page_size"):
        value = params.get(key)
        if isinstance(value, int):
            return value
        if isinstance(value, str) and value.isdigit():
            return int(value)
    return None


def _rate_limited(data):
    if data is None:
        return False
    if data.get("error") in _SLACK_RATE_LIMIT_ERRORS:
        return True
    return data.get("code") in _FEISHU_RATE_LIMIT_CODES


def _cli_api_method(argv):
    parts = [str(part) for part in list(argv)[:3]]
    for part in parts:
        if part.startswith("/open-apis/"):
            return part.removeprefix("/open-apis/")
    return parts[1] if len(parts) > 1 else "unknown"


def _cli_kind(argv):
    parts = [str(part) for part in list(argv)[:3]]
    http_method = next((part for part in parts if part in ("GET", "POST")), "POST")
    return _kind(_cli_api_method(argv), http_method)


class Recorder:
    """Every provider call the live path makes, with its status and paging.

    Pacing is enforced here, at the boundary, so a multi-page history walk is
    paced per provider call and not only per harness call.
    """

    def __init__(self, pacer=None, room=None):
        self.pacer = pacer
        self.room = room
        self.observations = []
        self.findings = []
        self.stop = None

    # -- pacing and stopping ----------------------------------------------

    async def before(self, kind):
        """Hold the next call to its slot, and never call again once stopped."""
        if self.stop is not None:
            raise self.stop
        if self.pacer is None or self.room is None:
            return
        if kind == "send":
            await self.pacer.send_slot(self.room)
        elif kind == "history":
            await self.pacer.history_slot(self.room)
        elif kind == "auth":
            await self.pacer.auth_slot(self.room)

    # -- observation ------------------------------------------------------

    def observe_http(self, http_method, url, kwargs, response):
        api_method = _api_method(url)
        data = _payload(response)
        kind = _kind(api_method, http_method)
        rows = _rows(api_method, http_method, data)
        limit = _requested_limit(kwargs)
        observation = {
            "api_method": api_method,
            "http_method": http_method,
            "kind": kind,
            "status": response.status_code,
            "rows": rows,
            "requested_limit": limit,
            "continues": _continues(api_method, data),
        }
        self.observations.append(observation)
        self._watch_page(observation)
        if response.status_code == 429 or _rate_limited(data):
            headers = response.headers
            self._stop(
                api_method,
                response.status_code,
                retry_after=headers.get(_RATE_LIMIT_HEADERS[0]),
                reset=headers.get(_RATE_LIMIT_HEADERS[1]),
                transport="http",
            )
        return observation

    def observe_cli(self, api_method, status):
        observation = {
            "api_method": api_method,
            "http_method": "cli",
            "kind": _kind(api_method, "cli"),
            "status": status,
            "rows": None,
            "requested_limit": None,
            "continues": False,
        }
        self.observations.append(observation)
        return observation

    def _watch_page(self, observation):
        """Record the Tier 1 cap when the provider truncated a full page."""
        if (
            observation["api_method"].endswith("conversations.history")
            and observation["requested_limit"] == ADAPTER_HISTORY_PAGE
            and isinstance(observation["rows"], int)
            and observation["rows"] <= SLACK_TIER1_HISTORY_ROWS
            and observation["continues"]
        ):
            self.findings.append(
                {
                    "finding": "slack_tier1_history_cap",
                    "requested_rows": ADAPTER_HISTORY_PAGE,
                    "returned_rows": observation["rows"],
                    "tier1_cap": SLACK_TIER1_HISTORY_ROWS,
                    "adapter_page_size_changed": False,
                }
            )

    def _stop(self, api_method, status, **details):
        if self.stop is None:
            self.stop = RateLimitStop(api_method, status, **details)

    def note_rate_limited(self):
        """A CLI transport reports the limit without headers."""
        if self.stop is None:
            last = self.observations[-1] if self.observations else {}
            self._stop(
                last.get("api_method", "unknown"),
                last.get("status"),
                retry_after=None,
                reset=None,
                transport="cli",
            )

    # -- queries ----------------------------------------------------------

    def guard(self):
        if self.stop is not None:
            raise self.stop

    def total(self):
        return len(self.observations)

    def count(self, kind):
        return sum(1 for item in self.observations if item["kind"] == kind)


def provider_call_counts(recorder):
    """The authorize and token calls beside the sends. No value is in this.

    ``auth_calls`` covers both: ``auth.test``, the CLI ``whoami`` and the
    Feishu tenant access token call are one classified kind. The field names
    avoid a credential word on purpose, so the record's own key redaction
    cannot blank a count.
    """
    return {
        "send_calls": recorder.count("send"),
        "history_calls": recorder.count("history"),
        "auth_calls": recorder.count("auth"),
        "other_calls": recorder.count("other"),
    }


class _RecordingClient(httpx.AsyncClient):
    """The provider's own client, observed and paced at the request boundary."""

    def __init__(self, *args, recorder=None, **kwargs):
        super().__init__(*args, **kwargs)
        self._recorder = recorder

    async def request(self, method, url, **kwargs):
        target = httpx.URL(url)
        if self._recorder is not None:
            await self._recorder.before(_kind(_api_method(target), method))
        response = await super().request(method, target, **kwargs)
        await response.aread()
        if self._recorder is not None:
            self._recorder.observe_http(method, target, kwargs, response)
        return response


class _HttpxView:
    """A module view of httpx whose ``AsyncClient`` records every request."""

    def __init__(self, recorder):
        self._recorder = recorder

    def _client(self, *args, **kwargs):
        return _RecordingClient(*args, recorder=self._recorder, **kwargs)

    def __getattr__(self, name):
        if name == "AsyncClient":
            return self._client
        return getattr(httpx, name)


@contextmanager
def instrumented(recorder):
    """Observe the boundary ``chat.py`` builds, without changing it.

    The provider modules keep their own ``httpx`` global, so the view replaces
    that global for the duration of the run and the composition root still
    reads every credential itself. A CLI transport has no HTTP boundary, so its
    status and method are observed at the host process instead.
    """
    from teamup_client import chat
    from teamup_client.providers import feishu, slack

    original_json = chat.run_json_command
    original_slack = chat.run_slack_command
    original_slack_httpx = slack.httpx
    original_feishu_httpx = feishu.httpx

    async def recorded_json(*args, **kwargs):
        argv = args[1] if len(args) > 1 else ()
        await recorder.before(_cli_kind(argv))
        status, output = await original_json(*args, **kwargs)
        recorder.observe_cli(_cli_api_method(argv), status)
        return status, output

    async def recorded_slack(*args, **kwargs):
        argv = args[3] if len(args) > 3 else ()
        await recorder.before(_cli_kind(argv))
        status, output = await original_slack(*args, **kwargs)
        recorder.observe_cli(_cli_api_method(argv), status)
        return status, output

    try:
        slack.httpx = _HttpxView(recorder)
        feishu.httpx = _HttpxView(recorder)
        chat.run_json_command = recorded_json
        chat.run_slack_command = recorded_slack
        yield
    finally:
        slack.httpx = original_slack_httpx
        feishu.httpx = original_feishu_httpx
        chat.run_json_command = original_json
        chat.run_slack_command = original_slack


# --------------------------------------------------------------------------
# The session and its evidence.
# --------------------------------------------------------------------------


class LiveState:
    """What one machine's live run observed, shared by hooks and fixtures."""

    def __init__(self):
        self.pacer = Pacer()
        self.recorder = Recorder(self.pacer)
        self.config = None
        self.identity = "labels"
        self.node_ids = []
        self.known = set()
        self.outcomes = {}
        self.reasons = {}
        self.started = None
        self.finished = None

    def configure(self, config, identity):
        self.config = config
        self.identity = identity
        self.recorder.room = config.room


class LiveSession:
    """The guarded entry point the live tests use.

    Pacing lives at the provider boundary, so every provider call of a
    multi-page walk takes its own slot.
    """

    def __init__(self, state):
        self.state = state
        self.config = state.config
        self.recorder = state.recorder
        self.pacer = state.pacer
        self.log = live_logger()

    def guard(self):
        self.recorder.guard()

    async def send(self, *, target, text, request_id):
        self.guard()
        return await self._invoke(
            "send", target=target, text=text, request_id=request_id
        )

    async def read(self, *, after=0, limit=25):
        self.guard()
        return await self._invoke("read", after=after, limit=limit)

    async def operation(self, name):
        """An operation the live path does not serve. It is never paced."""
        self.guard()
        return await self._invoke(name)

    async def _invoke(self, operation, **params):
        from teamup_client import chat

        try:
            result = await chat.invoke(operation, **params)
        except LiveError:
            raise
        # The provider's own text must never reach a log or a record.
        except Exception as error:  # noqa: BLE001 - redaction needs every failure
            raise LiveError("the live path failed", operation=operation, error=error) from None
        if not isinstance(result, dict):
            raise LiveError("the live path returned no result", operation=operation)
        if result.get("error") == "rate_limited":
            self.recorder.note_rate_limited()
            raise self.recorder.stop
        self.log.debug("live %s observed %s calls", operation, self.recorder.total())
        return result


def utc_stamp(moment=None):
    moment = moment or datetime.now(UTC)
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def compact_stamp(moment=None):
    moment = moment or datetime.now(UTC)
    return moment.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")


def os_build():
    return {
        "system": platform.system(),
        "release": platform.release(),
        "version": platform.version(),
        "platform": platform.platform(),
        "machine": platform.machine(),
    }


def python_build():
    return {
        "version": platform.python_version(),
        "implementation": platform.python_implementation(),
    }


def revision():
    """The checked out revision, read from git with an explicit environment."""
    try:
        completed = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(ROOT),
            env=minimal_env(),
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    value = completed.stdout.strip()
    return value if completed.returncode == 0 and value else "unknown"


def command_line():
    return " ".join(
        [shlex.quote(sys.executable), "-m", "pytest"]
        + [shlex.quote(argument) for argument in sys.argv[1:]]
    )


def machine_record(
    state,
    *,
    finished=None,
    command=None,
    node_ids=None,
    counts=None,
    results=None,
    environ=None,
):
    """One evidence record for one machine, before redaction is applied."""
    recorder = state.recorder
    return {
        "live": LIVE_LABEL,
        "identity_mode": state.identity,
        "identity_model": identity_label(state.identity),
        "distinct_identity_evidence": distinct_identity_evidence(state.identity),
        "os": os_build(),
        "python": python_build(),
        "revision": revision(),
        "command": command if command is not None else command_line(),
        "node_ids": list(node_ids if node_ids is not None else state.node_ids),
        "counts": dict(counts or {}),
        "started_utc": state.started or utc_stamp(),
        "finished_utc": finished or utc_stamp(),
        "results": list(results or []),
        "findings": list(recorder.findings),
        "rate_limit": recorder.stop.evidence() if recorder.stop else None,
        "pacing": state.pacer.evidence(),
        "provider": state.config.provider if state.config else None,
        "configured_by": state.config.configured_by if state.config else None,
        "exact_redaction": exact_redaction_evidence(environ),
        "evidence_privacy": evidence_privacy(),
        "provider_calls": provider_call_counts(recorder),
        "observations": [
            {
                "api_method": item["api_method"],
                "http_method": item["http_method"],
                "kind": item["kind"],
                "status": item["status"],
                "rows": item["rows"],
                "requested_limit": item["requested_limit"],
            }
            for item in recorder.observations
        ],
    }


class EvidenceWriter:
    """Writes one redacted record. It never writes a token-shaped value."""

    def __init__(self, directory):
        self.directory = Path(directory)

    def build(self, payload):
        record = scrub(payload)
        text = json.dumps(record, ensure_ascii=False, sort_keys=True, default=str)
        if contains_token_shape(text):
            record = json.loads(scrub_text(text))
            text = json.dumps(record, ensure_ascii=False, sort_keys=True, default=str)
        if contains_token_shape(text):
            return {
                "live": LIVE_LABEL,
                "identity_model": record.get("identity_model", UNKNOWN_IDENTITY_LABEL),
                "withheld": "a token-shaped value remained after redaction",
            }
        return record

    def write(self, payload, *, moment=None):
        record = self.build(payload)
        # The evidence is private to the operator who ran the harness, so the
        # directory is created 0700 and the record is created 0600.
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        _restrict(self.directory, 0o700)
        path = self.directory / f"live.{compact_stamp(moment)}.json"
        text = json.dumps(
            record, ensure_ascii=False, indent=2, sort_keys=True, default=str
        )
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(text)
        _restrict(path, 0o600)
        return path


def _restrict(path, mode):
    """Apply ``mode`` when the umask or an earlier creation left it wider."""
    try:
        os.chmod(path, mode)
    except OSError:
        # A directory this process does not own keeps the mode it was made
        # with; the created record itself is always this process's own.
        pass


def evidence_directory(environ=None):
    environ = os.environ if environ is None else environ
    configured = (environ.get(EVIDENCE_DIRECTORY_VARIABLE) or "").strip()
    if configured:
        return Path(configured)
    return Path(tempfile.gettempdir()) / "teamup-live-evidence"
