"""Slack Web API for a single internal application conversation."""

import json
from html import unescape

import httpx

from ..communication import Change, HistoryRoom, Page, ProviderError, TextMessage


class Slack(HistoryRoom):
    def __init__(
        self, http: httpx.AsyncClient, token: str, workspace: str, channel: str
    ):
        self.http = http
        self._token = token
        self.workspace = workspace
        self.channel = channel
        self._author = ""

    @property
    def author_id(self) -> str:
        return self._author

    async def _call(self, method: str, **kwargs) -> dict:
        sending = method == "chat.postMessage"
        failure = "outcome_unknown" if sending else "unavailable"
        try:
            response = await self.http.request(
                "GET" if method == "conversations.history" else "POST",
                f"https://slack.com/api/{method}",
                headers={"Authorization": f"Bearer {self._token}"},
                **kwargs,
            )
            if response.status_code == 429:
                raise ProviderError("rate_limited")
            response.raise_for_status()
            data = response.json()
            if not isinstance(data, dict) or type(data.get("ok")) is not bool:
                raise ProviderError(failure)
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
            raise ProviderError("not_sent" if sending else "unavailable") from None
        except (httpx.HTTPError, ValueError):
            raise ProviderError(failure) from None
        return self._checked(data, failure)

    @staticmethod
    def _checked(data, failure):
        if not data["ok"]:
            error = data.get("error")
            if error in ("ratelimited", "rate_limited"):
                raise ProviderError("rate_limited")
            if error in (
                "invalid_auth",
                "token_revoked",
                "token_expired",
                "not_authed",
                "missing_scope",
                "not_in_channel",
                "channel_not_found",
                "account_inactive",
            ):
                raise ProviderError("access_denied")
            raise ProviderError(failure)
        return data

    async def authorize(self) -> None:
        # The configured app is fixed for this Client. Each history read and post
        # still checks the bot's current permissions at Slack.
        if self._author:
            return
        data = await self._call("auth.test")
        if (
            data.get("team_id") != self.workspace
            or not isinstance(data.get("bot_id"), str)
            or not data["bot_id"]
        ):
            raise ProviderError("access_denied")

        self._author = data["bot_id"]

    async def send_message(self, message: TextMessage) -> str:
        if message.conversation != self.channel or message.targets:
            raise ProviderError("invalid_request")
        data = await self._call(
            "chat.postMessage",
            json={
                "channel": self.channel,
                "text": message.text,
                "mrkdwn": False,
                "parse": "none",
                "unfurl_links": False,
                "unfurl_media": False,
            },
        )
        ref = data.get("ts")
        if not isinstance(ref, str) or not ref or data.get("channel") != self.channel:
            raise ProviderError("outcome_unknown")
        return ref

    async def read_changes(self, checkpoint: str | None) -> Page[str, str]:
        params = {"channel": self.channel, "limit": "100"}
        if checkpoint:
            params["cursor"] = checkpoint
        data = await self._call("conversations.history", params=params)
        rows = data.get("messages")
        meta = data.get("response_metadata", {})
        if not isinstance(rows, list) or not isinstance(meta, dict):
            raise ProviderError("invalid_page")
        cursor = meta.get("next_cursor", "")
        if cursor is None and not data.get("has_more"):
            cursor = ""
        if not isinstance(cursor, str) or (data.get("has_more") and not cursor):
            raise ProviderError("history_gap")
        changes = []
        for row in rows:
            if (
                not isinstance(row, dict)
                or not isinstance(row.get("ts"), str)
                or not row["ts"]
            ):
                raise ProviderError("invalid_page")
            author = row.get("bot_id") or row.get("user")
            text = row.get("text", "")
            if not isinstance(text, str):
                raise ProviderError("invalid_page")
            ref = row["ts"]
            changes.append(
                Change(
                    ref,
                    "message",
                    self.channel,
                    ref,
                    author if isinstance(author, str) else None,
                    unescape(text) if row.get("type") == "message" else "",
                )
            )
        return Page(tuple(changes), cursor or None)


class SlackCLI(Slack):
    def __init__(self, run, app, workspace, channel):
        self.workspace = workspace
        self.channel = channel
        self._author = ""
        self.app = app
        self.run = run

    async def _call(self, method: str, **kwargs) -> dict:
        send = method == "chat.postMessage"
        failure = "outcome_unknown" if send else "unavailable"
        args = ["api", method, "--app=" + self.app, "--no-color", "--skip-update"]
        if send:
            args.extend(["--json", json.dumps(kwargs["json"])])
        elif method == "conversations.history":
            args.extend(
                ["--method", "GET", *[f"{k}={v}" for k, v in kwargs["params"].items()]]
            )
        try:
            status, raw = await self.run(self.app, self.workspace, self.channel, args)
            data = json.loads(raw)
        except FileNotFoundError:
            raise ProviderError("invalid_configuration") from None
        except (OSError, ValueError):
            raise ProviderError(failure) from None
        if (
            not isinstance(data, dict)
            or type(data.get("ok")) is not bool
            or (status and data["ok"])
        ):
            raise ProviderError(failure)
        return self._checked(data, failure)


SETTINGS = {
    "id": "slack",
    "label": "Slack",
    "mode": "chat",
    "help": "Use a bot token or a linked Slack CLI app. CLI mode is for synthetic test data only.",
    "fields": [
        {"id": "workspace", "label": "Workspace ID", "placeholder": "T…"},
        {"id": "room", "label": "Channel ID", "placeholder": "C…"},
        {"id": "agent", "label": "Local agent label", "placeholder": "reviewer"},
        {
            "id": "profile",
            "label": "Linked CLI app ID",
            "optional": True,
            "placeholder": "A…",
        },
        {
            "id": "credential",
            "optional": True,
            "label": "Bot token",
            "type": "password",
            "placeholder": "xoxb-…",
        },
    ],
}


async def connect_room(resources, fields, run):
    token, profile = fields.get("credential", ""), fields.get("profile", "")
    if not (
        fields["workspace"].startswith("T") and fields["room"].startswith(("C", "G"))
    ):
        raise ProviderError("invalid_configuration")
    if profile and token:
        raise ProviderError("ambiguous_configuration")
    if profile:
        return SlackCLI(run, profile, fields["workspace"], fields["room"])
    if not token.startswith("xoxb-"):
        raise ProviderError("invalid_configuration")
    http = await resources.enter_async_context(httpx.AsyncClient(timeout=15))
    return Slack(http, fields["credential"], fields["workspace"], fields["room"])
