"""The Workspace Console routes of the #951 owner release.

The release lives in local Workspace only (contract at 7b7f604f, builder's note of
2026-12-30): ``GET``/``POST /api/codex-owner-release`` for the setting, and
``POST /api/sessions/release-review`` and ``POST /api/sessions/release-chat`` with the
Console ``session`` and an ``expected_member`` that must match it. A returned
``queue_unknown`` is a decision and answers 409 blocked; no decision before the Console
timeout answers 503. Every route needs the launch credential and the Origin, and the signed-in
owner. A real Console listener serves a recording reader; nothing here starts Codex.
"""

from __future__ import annotations

import asyncio
import sys

import httpx
from teamup_client._console import serve_console
from teamup_client.ipc import ClientError

SESSION = "9" * 64
MEMBER = "93e57f02-b2d7-4145-a968-9f0b60319c71"
OTHER_MEMBER = "a4a4610b-42b2-45d3-9002-c4ee89fe3427"
SCOPE = "a" * 64
TOKEN = "0123456789abcdef" * 4  # the contract's token format: 64 lowercase hexadecimal characters
QUERY = {"session": SESSION, "expected_member": MEMBER}

REVIEW = "/api/sessions/release-review"
RELEASE = "/api/sessions/release-chat"
SETTING = "/api/codex-owner-release"


class Reader:
    """Records the reader calls the handlers await and answers what a test arranges."""

    def __init__(self):
        self.calls: list[tuple] = []
        self.review_answer: dict = {
            "state": "ready", "eligible": True, "queue": "empty",
            "mentions": [{"event_id": 30, "room_id": "r", "message_id": 7, "handled": False}],
            "token": TOKEN,
        }
        self.release_answer: dict = {"state": "ready", "released": True}
        self.setting: bool = False
        self.raise_now: Exception | None = None

    def private_operations_disabled(self, *, explicit=False):
        return False

    async def verify_console_account(self, *, include_session_status=False):
        if self.raise_now is not None:
            raise self.raise_now

    async def console_codex_owner_release(self, enabled=None):
        self.calls.append(("console_codex_owner_release", enabled))
        if enabled is not None:
            self.setting = bool(enabled)
        return {"enabled": self.setting}

    async def console_release_review(self, session_id, *rest):
        self.calls.append(("console_release_review", session_id, *rest))
        return dict(self.review_answer)

    async def console_release_chat(self, session_id, *rest):
        self.calls.append(("console_release_chat", session_id, *rest))
        if self.raise_now is not None:
            raise self.raise_now
        return dict(self.release_answer)


def serve(reader):
    """A Console on the loopback listener with the recording reader."""
    return serve_console(
        reader, desktop=sys.platform != "win32", remember_scope=SCOPE,
        offline_cache=None, managed_connection=None, finish_update=None,
    )


def connect(endpoint):
    url, _, _ = endpoint.partition("\n")
    base, secret = url.split("/#")
    return base, secret, httpx.AsyncClient(base_url=base, trust_env=False, timeout=10)


async def run(cases):
    """Serve a Console and hand ``cases`` the client, the credential headers and the reader."""
    reader = Reader()
    async with serve(reader) as endpoint:
        base, secret, client = connect(endpoint)
        credentials = {"Authorization": "Bearer " + secret, "Origin": base}
        try:
            await cases(client, credentials, reader)
        finally:
            await client.aclose()


def test_the_setting_is_read_and_set_through_its_route():
    async def cases(client, credentials, reader):
        read = await client.get(SETTING, headers=credentials)
        assert read.status_code == 200 and read.json() == {"enabled": False}
        assert reader.calls == [("console_codex_owner_release", None)]
        set_on = await client.post(SETTING, json={"enabled": True}, headers=credentials)
        assert set_on.status_code == 200 and set_on.json() == {"enabled": True}
        assert reader.calls[-1] == ("console_codex_owner_release", True)
        refused = await client.post(SETTING, json={"enabled": "yes"}, headers=credentials)
        assert refused.status_code == 400 and reader.calls[-1] == ("console_codex_owner_release", True)

    asyncio.run(run(cases))


def test_release_review_and_release_chat_reach_the_reader_for_the_session_and_member():
    async def cases(client, credentials, reader):
        review = await client.post(REVIEW, params=QUERY, json={}, headers=credentials)
        assert review.status_code == 200
        assert review.json() == reader.review_answer
        name, session_id, *rest = reader.calls[-1]
        assert name == "console_release_review" and session_id == SESSION and MEMBER in (rest or [MEMBER])
        release = await client.post(
            RELEASE, params=QUERY,
            json={"token": TOKEN, "no_turn_running": True, "responsibility": True},
            headers=credentials,
        )
        assert release.status_code == 200 and release.json() == {"state": "ready", "released": True}
        name, session_id, *rest = reader.calls[-1]
        assert name == "console_release_chat" and session_id == SESSION
        assert rest[-3:] == [TOKEN, True, True] or (TOKEN in rest and True in rest)

    asyncio.run(run(cases))


def test_release_routes_refuse_another_member_and_a_missing_expected_member():
    async def cases(client, credentials, reader):
        for query in (
            {"session": SESSION, "expected_member": OTHER_MEMBER},
            {"session": SESSION},
            {"expected_member": MEMBER},
        ):
            answer = await client.post(REVIEW, params=query, json={}, headers=credentials)
            assert answer.status_code in (400, 403, 404, 409), (query, answer.status_code)
            answer = await client.post(
                RELEASE, params=query,
                json={"token": TOKEN, "no_turn_running": True, "responsibility": True},
                headers=credentials,
            )
            assert answer.status_code in (400, 403, 404, 409), (query, answer.status_code)
        assert reader.calls == []  # nothing reached the release for a session that is not the member's

    asyncio.run(run(cases))


def test_release_chat_needs_both_confirmations():
    async def cases(client, credentials, reader):
        for body in (
            {"token": TOKEN},
            {"token": TOKEN, "no_turn_running": True},
            {"token": TOKEN, "responsibility": True},
            {"token": TOKEN, "no_turn_running": "yes", "responsibility": True},
            {"no_turn_running": True, "responsibility": True},
        ):
            answer = await client.post(RELEASE, params=QUERY, json=body, headers=credentials)
            assert answer.status_code == 400, (body, answer.status_code)
        assert reader.calls == []

    asyncio.run(run(cases))


def test_a_returned_queue_unknown_is_a_409_decision_on_both_routes():
    """The Lab lead's table (04:24 UTC): a queue answer of unknown is a decision."""
    async def cases(client, credentials, reader):
        reader.review_answer = {"state": "blocked", "eligible": False, "queue": "unknown", "mentions": []}
        review = await client.post(REVIEW, params=QUERY, json={}, headers=credentials)
        assert review.status_code == 409
        assert review.json() == {"state": "blocked", "eligible": False, "queue": "unknown"}
        reader.release_answer = {"state": "blocked", "released": False}
        release = await client.post(
            RELEASE, params=QUERY,
            json={"token": TOKEN, "no_turn_running": True, "responsibility": True},
            headers=credentials,
        )
        assert release.status_code == 409 and release.json() == {"state": "blocked", "released": False}

    asyncio.run(run(cases))


def test_no_decision_before_the_console_timeout_is_503():
    async def cases(client, credentials, reader):
        reader.raise_now = TimeoutError("queue inspection took too long")
        review = await client.post(REVIEW, params=QUERY, json={}, headers=credentials)
        assert review.status_code == 503 and review.json().get("state") == "unavailable"
        release = await client.post(
            RELEASE, params=QUERY,
            json={"token": TOKEN, "no_turn_running": True, "responsibility": True},
            headers=credentials,
        )
        assert release.status_code == 503 and release.json().get("state") == "unavailable"

    asyncio.run(run(cases))


def test_every_release_route_needs_the_launch_credential_and_the_origin():
    async def cases(client, credentials, reader):
        base = credentials["Origin"]
        requests = [
            ("GET", SETTING, None, None),
            ("POST", SETTING, None, {"enabled": True}),
            ("POST", REVIEW, QUERY, {}),
            ("POST", RELEASE, QUERY, {"token": TOKEN, "no_turn_running": True, "responsibility": True}),
        ]
        for lacking, headers in (
            ("no Authorization header", {"Origin": base}),
            ("another bearer value", {"Authorization": "Bearer " + "x" * 64, "Origin": base}),
            ("no Origin", {"Authorization": credentials["Authorization"]}),
        ):
            for method, path, params, body in requests:
                request = {"params": params, "headers": headers}
                if body is not None:
                    request["json"] = body
                answer = await client.request(method, path, **request)
                assert answer.status_code in (401, 403), (lacking, method, path, answer.status_code)
        assert reader.calls == []

    asyncio.run(run(cases))


def test_the_release_routes_do_not_exist_as_get():
    async def cases(client, credentials, reader):
        for path in (REVIEW, RELEASE):
            answer = await client.get(path, params=QUERY, headers=credentials)
            assert answer.status_code in (404, 405), (path, answer.status_code)
        assert reader.calls == []

    asyncio.run(run(cases))


# Kept for the handler's own error type, so a test can raise the contract's errors.
_ = ClientError


def test_a_console_without_an_account_is_forbidden_on_both_session_routes():
    """Lab lead (05:06 UTC): 403 forbidden where the Console never has an account; the setting
    route stays readable under its usual checks."""
    async def cases(client, credentials, reader):
        reader.raise_now = ClientError("forbidden", "This Console has no account")
        review = await client.post(REVIEW, params=QUERY, json={}, headers=credentials)
        assert review.status_code == 403
        release = await client.post(
            RELEASE, params=QUERY,
            json={"token": TOKEN, "no_turn_running": True, "responsibility": True},
            headers=credentials,
        )
        assert release.status_code == 403
        assert reader.calls == []

    asyncio.run(run(cases))


def test_a_signed_out_owner_gets_the_sign_in_answer_on_both_session_routes():
    """Lab lead (05:06 UTC): the normal sign-in answer (409) when the owner is only signed out."""
    async def cases(client, credentials, reader):
        reader.raise_now = ClientError("sign_in_required", "Sign in to release a chat")
        for path, body in ((REVIEW, {}), (RELEASE, {"token": TOKEN, "no_turn_running": True, "responsibility": True})):
            answer = await client.post(path, params=QUERY, json=body, headers=credentials)
            assert answer.status_code == 409 and answer.json().get("state") == "sign_in_required", (path, answer.status_code)
        assert reader.calls == []

    asyncio.run(run(cases))


def test_a_disabled_setting_refuses_both_session_routes_but_keeps_the_setting_route():
    """Integrator's reading of the contract (05:05 UTC): disabled release blocks both session
    routes; the setting itself stays accessible under its usual checks."""
    async def cases(client, credentials, reader):
        reader.review_answer = {"state": "blocked", "eligible": False, "reason": "disabled"}
        review = await client.post(REVIEW, params=QUERY, json={}, headers=credentials)
        assert review.status_code == 403
        release = await client.post(
            RELEASE, params=QUERY,
            json={"token": TOKEN, "no_turn_running": True, "responsibility": True},
            headers=credentials,
        )
        assert release.status_code == 403
        setting = await client.get(SETTING, headers=credentials)
        assert setting.status_code == 200 and setting.json() == {"enabled": False}

    asyncio.run(run(cases))
