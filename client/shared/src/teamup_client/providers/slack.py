"""Slack Web API for a single internal application conversation."""

import json
import re
from html import unescape

import httpx

from ..communication import (
    Change,
    FoldEvidence,
    HistoryRoom,
    Page,
    ProviderError,
    TextMessage,
)

_LIMIT = 100


def _microseconds(ts: str) -> int | None:
    """Slack `ts` as an integer number of microseconds, or None.

    Slack guarantees a sortable `ts`. A row whose `ts` cannot be read as decimal
    seconds carries no timestamp, which is not an error: under
    `contract_newest_first` its page position is still evidence.
    """
    if not ts.isascii():
        return None
    whole, dot, fraction = ts.partition(".")
    if not whole.isdigit() or (dot and not fraction.isdigit()):
        return None
    return int(whole) * 1_000_000 + int(fraction.ljust(6, "0")[:6])


class Slack(HistoryRoom):
    # The rows this adapter reads behind the stored head, in rows.
    lookback_window = _LIMIT
    _user = ""
    additional: tuple["Slack", ...] = ()

    def fold_evidence(self) -> FoldEvidence:
        # Policy and sharing evidence are unverified until the live gate.
        return FoldEvidence(self.workspace, self._user, self.channel)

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
                "GET"
                if method in ("conversations.history", "users.conversations")
                else "POST",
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
        if (
            method == "users.conversations"
            and not data["ok"]
            and data.get("error") == "missing_scope"
        ):
            denial = ProviderError("access_denied")
            denial.missing_scope = "groups:read"
            raise denial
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
        user = data.get("user_id")
        self._user = user if isinstance(user, str) and user.strip() else ""

        for binding in self.additional:
            binding._author, binding._user = self._author, self._user

    async def private_memberships(self, cursor: str | None = None):
        """Return one page of names and IDs. Only a later fold can prove admission."""
        params = {"types": "private_channel", "limit": str(_LIMIT)}
        if cursor:
            params["cursor"] = cursor
        data = await self._call("users.conversations", params=params)
        channels = data.get("channels")
        metadata = data.get("response_metadata", {})
        if not isinstance(channels, list) or not isinstance(metadata, dict):
            raise ProviderError("invalid_page")
        next_cursor = metadata.get("next_cursor", "")
        if not isinstance(next_cursor, str) or (cursor and next_cursor == cursor):
            raise ProviderError("invalid_page")
        result = []
        for row in channels:
            if not isinstance(row, dict) or not all(
                isinstance(row.get(key), str) and row[key] for key in ("id", "name")
            ):
                raise ProviderError("invalid_page")
            result.append((row["id"], row["name"]))
        return tuple(result), next_cursor or None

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

    @staticmethod
    def _continues(data: dict, raw_rows: int) -> bool:
        """Whether the walk continues behind this page.

        An explicit boolean `has_more` decides it, whatever `next_cursor`
        holds. An absent or null `has_more` is read as absent and falls back to
        the hints: a non-blank string `next_cursor`, or a full raw page at the
        requested limit, counted before the inclusive duplicate row is dropped.
        An unusable hint field is ignored and never refuses a page; a `has_more`
        that is present and not a boolean is a malformed page.
        """
        has_more = data.get("has_more")
        if has_more is None:
            metadata = data.get("response_metadata")
            cursor = metadata.get("next_cursor") if isinstance(metadata, dict) else None
            hint = isinstance(cursor, str) and bool(cursor.strip())
            return hint or raw_rows >= _LIMIT
        if type(has_more) is not bool:
            raise ProviderError("invalid_page")
        return has_more

    async def read_changes(self, checkpoint: str | None) -> Page[str, str]:
        # Only the `oldest`/`latest` form contracts newest-first pages, so the
        # adapter reads that form and declares `contract_newest_first` for it.
        # The walk is by `latest` alone: the first page omits `latest` and lets
        # Slack apply its own default, every continuation asks for the rows
        # behind the boundary the previous page ended on, and no request ever
        # carries a cursor. The provider's `next_cursor` is never stored, never
        # returned and never sent: the continuation token is the boundary `ts`.
        boundary = checkpoint or None
        if boundary is not None and (
            not isinstance(boundary, str) or _microseconds(boundary) is None
        ):
            # An unvalidated reference is never sent as `latest`.
            raise ProviderError("invalid_page")
        params = {
            "channel": self.channel,
            "limit": str(_LIMIT),
            "oldest": "0",
            "inclusive": "true",
        }
        if boundary:
            params["latest"] = boundary
        data = await self._call("conversations.history", params=params)
        rows = data.get("messages")
        if not isinstance(rows, list):
            raise ProviderError("invalid_page")
        # The raw row count decides the full-page hint, before the inclusive
        # duplicate row is dropped below.
        more = self._continues(data, len(rows))
        changes = []
        newest = boundary
        for row in rows:
            if (
                not isinstance(row, dict)
                or not isinstance(row.get("ts"), str)
                or not row["ts"]
            ):
                raise ProviderError("invalid_page")
            ref = row["ts"]
            newest = ref
            if boundary is not None and ref == boundary:
                # With `latest` at the boundary and `inclusive` true the provider
                # returns the boundary row again. It was already delivered on
                # the previous page of this chain, so it is dropped here.
                continue
            author = row.get("bot_id") or row.get("user")
            text = row.get("text", "")
            if not isinstance(text, str):
                raise ProviderError("invalid_page")
            changes.append(
                Change(
                    ref,
                    "message",
                    self.channel,
                    ref,
                    author if isinstance(author, str) else None,
                    unescape(text) if row.get("type") == "message" else "",
                    ordered_at=_microseconds(ref),
                    sender_user=row.get("user")
                    if isinstance(row.get("user"), str)
                    else None,
                    sender_team=(
                        row["team"]
                        if isinstance(row.get("team"), str)
                        else ""
                        if "team" in row
                        else None
                    ),
                    thread="thread_ts" in row and row["thread_ts"] != ref,
                    edited="edited" in row,
                )
            )
        if more:
            if not newest:
                # The provider offers more but the page gave no boundary to walk
                # from.
                raise ProviderError("history_gap")
            if _microseconds(newest) is None:
                # The walk would have to send this reference as `latest`.
                raise ProviderError("invalid_page")
        if boundary is not None and more:
            if not changes:
                # The provider answered with the boundary row alone.
                raise ProviderError("history_gap")
            walked = _microseconds(newest) if newest else None
            asked = _microseconds(boundary)
            if walked is not None and asked is not None and walked >= asked:
                # A non-decreasing `latest` is no progress behind the boundary
                # the walk asked for.
                raise ProviderError("history_gap")
        return Page(
            tuple(changes),
            newest if more else None,
            "contract_newest_first",
        )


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
        elif method in ("conversations.history", "users.conversations"):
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
        {
            "id": "room",
            "label": "Primary channel ID (changing it resets bindings)",
            "placeholder": "C...",
        },
        {
            "id": "additional_channels",
            "optional": True,
            "label": "Additional verified channel IDs (up to 20, bot token only)",
            "placeholder": "C123, C456",
        },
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
    extra = fields.get("additional_channels", "").strip()
    channels = [part.strip() for part in extra.split(",")] if extra else []
    if channels and (
        profile
        or len(channels) > 20
        or len({fields["room"], *channels}) != len(channels) + 1
        or any(
            not re.fullmatch(r"[CG][A-Za-z0-9]*", item)
            for item in [fields["room"], *channels]
        )
    ):
        raise ProviderError("invalid_configuration")
    if profile and token:
        raise ProviderError("ambiguous_configuration")
    if profile:
        return SlackCLI(run, profile, fields["workspace"], fields["room"])
    if not token.startswith("xoxb-"):
        raise ProviderError("invalid_configuration")
    http = await resources.enter_async_context(httpx.AsyncClient(timeout=15))
    primary = Slack(http, token, fields["workspace"], fields["room"])
    primary.additional = tuple(
        Slack(http, token, primary.workspace, c) for c in channels
    )
    return primary
