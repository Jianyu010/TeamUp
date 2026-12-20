"""One operator turn for #483. Never run as part of general live pytest."""

import asyncio
import hashlib
import json
import os
import platform
import re
import sys
import tempfile
from html import unescape
from pathlib import Path
from unittest.mock import patch

from teamup_client import chat

from tests._env import minimal_env
from tests.client.shared.src.teamup_client.slack_sessions import check_sessions
from tests.live._live_support import (
    CREDENTIAL_VARIABLES,
    REDACTOR,
    Pacer,
    Recorder,
    configuration,
    instrumented,
    provider_call_counts,
    redacted_logging,
)

SCOPES = {"chat:write", "channels:history", "groups:history"}


class Stop(Exception):
    """Only fixed reasons defined by this runner may be reported."""


class TurnRecorder(Recorder):
    def prepare(self, config, run, roster):
        self.room = config.room
        self.rejected = 0
        self.allowed = {}
        for marker, (fp, label) in roster.items():
            self.allowed[f"[TeamUp {label} -> *]\n{marker}"] = fp
        self.config = config
        self.run = run

    def check_page(self, rows):
        for row in rows:
            if row.get("subtype") in {"channel_join", "group_join"}:
                continue
            wire = unescape(row.get("text", ""))
            if wire not in self.allowed or row.get("type") != "message":
                self.rejected += 1
            elif (
                fingerprint(self.run, self.config, row.get("bot_id"))
                != self.allowed[wire]
            ):
                raise Stop("wrong_author")
        if self.rejected:
            raise Stop("unexpected_channel_content")

    def observe_http(self, method, url, kwargs, response):
        observation = super().observe_http(method, url, kwargs, response)
        self.guard()
        api = observation["api_method"]
        data = response.json()
        if not data.get("ok"):
            raise Stop("provider_refused")
        if api == "conversations.history":
            self.check_page(data["messages"])
        elif api == "chat.postMessage":
            # Only synthetic messages emitted locally can extend the allowlist.
            self.allowed[kwargs["json"]["text"]] = self.local
        elif api == "auth.test":
            self.local = fingerprint(self.run, self.config, data["bot_id"])
            scopes = response.headers.get("x-oauth-scopes", "")
            if not SCOPES.issubset(s.strip() for s in scopes.split(",")):
                raise Stop("missing_or_unknown_scopes")
        return observation

    def evidence(self):
        return {
            **provider_call_counts(self),
            "rejected_rows": getattr(self, "rejected", 0),
            "pages": [
                [o["requested_limit"], o["rows"], o["continues"]]
                for o in self.observations
                if o["kind"] == "history"
            ],
            "limited": self.stop is not None,
            "first_limit": self.observations[-1]["kind"] if self.stop else None,
            "http_429": any(o["status"] == 429 for o in self.observations),
        }


def fingerprint(run, config, author):
    # Never hash or transmit a credential. Bind the roster to this channel and run.
    data = [run, config.workspace, config.room, author]
    return hashlib.sha256(json.dumps(data).encode()).hexdigest()[:16]


def expected_markers(run, roster):
    expected = {f"{run}-{i}": (fp, f"slot{i}") for i, fp in enumerate(roster, 1)}
    expected[f"{run}-spoof"] = (roster[0], "slot2")
    return expected


def verify(rows, run, config, expected):
    remaining = expected.copy()
    for _, _, author, label, target, text in rows:
        if text not in remaining:
            raise Stop("duplicate_marker")
        if target != "*" or remaining.pop(text) != (
            fingerprint(run, config, author),
            label,
        ):
            raise Stop("wrong_author")
    if remaining:
        raise Stop("missing_marker")


async def turn(phase, run, slot, root, recorder):
    config = configuration()
    roster = os.environ.get("TEAMUP_LIVE_ROSTER", "").split(",")
    if phase != "check" and not (
        2 <= len(roster) <= 90
        and slot <= len(roster)
        and len(set(roster)) == len(roster)
        and all(re.fullmatch("[a-f0-9]{16}", fp) for fp in roster)
    ):
        raise Stop("invalid_roster")
    expected = {} if phase == "check" else expected_markers(run, roster)
    recorder.prepare(config, run, expected)
    with instrumented(recorder):
        async with chat.open_chat() as mail:
            author = await mail.synchronize()
            fp = fingerprint(run, config, author)
            if phase == "check":
                return {"fingerprint": fp}
            if fp != roster[slot - 1]:
                raise Stop("wrong_profile")
            if phase == "send":
                marker = f"{run}-{slot}"
                previous = {row[-1] for row in mail.timeline(limit=100)}
                if marker in previous or (slot == 1 and f"{run}-spoof" in previous):
                    raise Stop("already_sent")
                await mail.post(config.agent, "*", marker, marker)
                if slot == 1:
                    marker = f"{run}-spoof"
                    await mail.post("slot2", "*", marker, marker)
                return {"sent": recorder.count("send")}
            verify(mail.timeline(limit=100), run, config, expected)
            if slot == 1 and not await check_sessions(mail, root, run):
                raise Stop("routing_mismatch")
            return {
                "other_bots": len(roster) - 1,
                "spoof_author": "slot1",
                "routing": "separate" if slot == 1 else "not tested",
            }


def main(args):
    recorder = TurnRecorder(Pacer())
    report = {
        "state": "STOP",
        "os": platform.system(),
        "runner": hashlib.sha256(
            Path(__file__).read_bytes().replace(b"\r\n", b"\n")
        ).hexdigest(),
    }
    try:
        phase, run, number = args
        if not (
            os.getenv("TEAMUP_LIVE") == "1"
            and phase in ("check", "send", "verify")
            and re.fullmatch("[a-f0-9]{12}", run)
            and re.fullmatch("[1-9][0-9]?", number)
            and int(number) <= 90
            and not any(os.getenv(k) for k in CREDENTIAL_VARIABLES[1:])
        ):
            raise Stop("invalid_invocation")
        fields = {
            k: os.environ[k]
            for k in (
                "TEAMUP_CHAT_WORKSPACE",
                "TEAMUP_CHAT_ROOM",
                "TEAMUP_CHAT_CREDENTIAL",
            )
        }
        if not (
            re.fullmatch("T[A-Z0-9]+", fields["TEAMUP_CHAT_WORKSPACE"])
            and re.fullmatch("[CG][A-Z0-9]+", fields["TEAMUP_CHAT_ROOM"])
            and fields["TEAMUP_CHAT_CREDENTIAL"].startswith("xoxb-")
        ):
            raise Stop("invalid_configuration")
        fields.update(
            TEAMUP_CHAT_PROVIDER="slack",
            TEAMUP_CHAT_AGENT=f"slot{number}",
            TEAMUP_LIVE_ROSTER=os.getenv("TEAMUP_LIVE_ROSTER", ""),
        )
        report.update(
            phase=phase, slot=int(number), credential_source="local environment"
        )
        with (
            tempfile.TemporaryDirectory() as home,
            patch.dict(os.environ, minimal_env(fields, home=home), clear=True),
            redacted_logging(),
        ):
            result = asyncio.run(turn(phase, run, int(number), Path(home), recorder))
        report.update(result, state="OK")
    except Stop as error:
        report["reason"] = error.args[0]
    except (Exception, KeyboardInterrupt):  # noqa: BLE001 - never disclose failure data
        # A provider exception, interrupt or setup failure must never emit its text.
        report["reason"] = "rate_limit" if recorder.stop else "operation_failed"
    finally:
        REDACTOR.clear()
    print(json.dumps({**report, **recorder.evidence()}))
    return int(report["state"] != "OK")


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
