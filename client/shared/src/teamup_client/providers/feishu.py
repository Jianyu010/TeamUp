"""Feishu internal app, scoped to one group chat."""

import json
import re
from abc import abstractmethod
from collections.abc import Awaitable, Callable
from json import dumps
from time import monotonic

import httpx

from ..communication import Change, HistoryRoom, Page, ProviderError, TextMessage

_API = "https://open.feishu.cn/open-apis"
_TOKEN_PATH = "/auth/v3/tenant_access_token/internal"


class _FeishuRoom(HistoryRoom):
    # The rows this adapter reads in one provider page. The declared `order none`
    # makes no ordering claim, so the Mailbox keeps today's best-effort head and
    # reports `ordering: unsupported`; the lookback window is declared for the
    # record and is not applied to an `order none` scan.
    lookback_window = 50

    def __init__(self, app_id: str, chat: str):
        self.app_id = app_id
        self.chat = chat

    @property
    def author_id(self) -> str:
        return self.app_id

    @abstractmethod
    async def _messages(
        self, method: str, *, params: dict, json: dict | None = None
    ) -> dict: ...

    async def send_message(self, message: TextMessage) -> str:
        if (
            message.conversation != self.chat
            or message.targets
            or re.search(r"<at(?:\s[^>]*)?>", message.text, re.IGNORECASE)
        ):
            raise ProviderError("invalid_request")
        result = await self._messages(
            "POST",
            params={"receive_id_type": "chat_id"},
            json={
                "receive_id": self.chat,
                "msg_type": "text",
                "uuid": message.request_id,
                "content": json.dumps({"text": message.text}, ensure_ascii=False),
            },
        )
        data = result.get("data")
        if (
            not isinstance(data, dict)
            or data.get("chat_id") != self.chat
            or not isinstance(data.get("message_id"), str)
            or not data["message_id"]
        ):
            raise ProviderError("outcome_unknown")
        return data["message_id"]

    async def read_changes(self, checkpoint: str | None) -> Page[str, str]:
        params = {
            "container_id_type": "chat",
            "container_id": self.chat,
            "sort_type": "ByCreateTimeDesc",
            "page_size": "50",
        }
        if checkpoint:
            params["page_token"] = checkpoint
        result = await self._messages("GET", params=params)
        data = result.get("data")
        if (
            not isinstance(data, dict)
            or not isinstance(data.get("items"), list)
            or type(data.get("has_more")) is not bool
        ):
            raise ProviderError("invalid_page")
        cursor = data.get("page_token") if data["has_more"] else None
        if data["has_more"] and (not isinstance(cursor, str) or not cursor):
            raise ProviderError("history_gap")
        changes = []
        for row in data["items"]:
            if not isinstance(row, dict) or row.get("chat_id") != self.chat:
                raise ProviderError("invalid_page")
            ref = row.get("message_id")
            if not isinstance(ref, str) or not ref:
                raise ProviderError("invalid_page")
            sender = row.get("sender")
            author = sender.get("id") if isinstance(sender, dict) else None
            text = ""
            if row.get("msg_type") == "text" and not row.get("deleted"):
                try:
                    text = json.loads(row["body"]["content"])["text"]
                except (KeyError, TypeError, ValueError):
                    raise ProviderError("invalid_page") from None
                if not isinstance(text, str):
                    raise ProviderError("invalid_page")
            changes.append(
                Change(
                    ref,
                    "message",
                    self.chat,
                    ref,
                    author if isinstance(author, str) else None,
                    text,
                )
            )
        return Page(tuple(changes), cursor, "none")


class Feishu(_FeishuRoom):
    def __init__(self, http: httpx.AsyncClient, secret: str, app_id: str, chat: str):
        self.http = http
        self._secret = secret
        super().__init__(app_id, chat)
        self._token = ""
        self._expires = 0.0

    async def _call(self, method: str, path: str, **kwargs) -> dict:
        sending = method == "POST" and path == "/im/v1/messages"
        failure = "outcome_unknown" if sending else "unavailable"
        try:
            response = await self.http.request(method, _API + path, **kwargs)
            if response.status_code == 429:
                raise ProviderError("rate_limited")
            if path == _TOKEN_PATH and response.status_code in (400, 401, 403):
                failure = "access_denied"
            if response.status_code >= 500:
                raise ProviderError(failure)
            data = response.json()
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
            raise ProviderError("not_sent" if sending else "unavailable") from None
        except (ValueError, httpx.HTTPError):
            raise ProviderError(failure) from None
        if not isinstance(data, dict) or type(data.get("code")) is not int:
            raise ProviderError(failure)
        if data["code"] in (99991400, 230020):
            raise ProviderError("rate_limited")
        if data["code"] != 0 or not response.is_success:
            self._expires = 0
            if path == _TOKEN_PATH and data["code"] in (10003, 10014, 10016):
                raise ProviderError("invalid_configuration")
            if response.status_code in (401, 403) or data["code"] in (
                99991663,
                99991664,
                99991668,
                99991672,
                230002,
                230027,
            ):
                raise ProviderError("access_denied")
            raise ProviderError(failure)
        return data

    async def authorize(self) -> None:
        if monotonic() < self._expires:
            return
        data = await self._call(
            "POST",
            _TOKEN_PATH,
            json={"app_id": self.app_id, "app_secret": self._secret},
        )
        token, ttl = data.get("tenant_access_token"), data.get("expire")
        if not isinstance(token, str) or not token or type(ttl) is not int or ttl < 1:
            raise ProviderError("access_denied")
        self._token = token
        self._expires = monotonic() + ttl - 60

    async def _messages(
        self, method: str, *, params: dict, json: dict | None = None
    ) -> dict:
        return await self._call(
            method,
            "/im/v1/messages",
            params=params,
            json=json,
            headers={"Authorization": f"Bearer {self._token}"},
        )


class FeishuProfile(_FeishuRoom):
    def __init__(
        self,
        run: Callable[[list[str], bytes | None], Awaitable[tuple[int, bytes]]],
        profile: str,
        app_id: str,
        chat: str,
    ):
        super().__init__(app_id, chat)
        self._run = run
        self._profile = profile

    async def _invoke(self, args: list[str], body: bytes | None = None) -> dict:
        failure = "outcome_unknown" if body is not None else "unavailable"
        try:
            status, raw = await self._run([*args, "--profile", self._profile], body)
            result = json.loads(raw)
        except FileNotFoundError:
            raise ProviderError("not_sent" if body is not None else "unavailable") from None
        except (ValueError, OSError, TimeoutError):
            raise ProviderError(failure) from None
        if not isinstance(result, dict):
            raise ProviderError(failure)
        if status or result.get("ok") is False:
            error = result.get("error")
            if isinstance(error, dict):
                if error.get("type") in ("authorization", "authentication"):
                    raise ProviderError("access_denied")
                if error.get("code") in (99991400, 230020):
                    raise ProviderError("rate_limited")
            raise ProviderError(failure)
        return result

    async def authorize(self) -> None:
        state = await self._invoke(["whoami"])
        if (
            state.get("brand") != "feishu"
            or state.get("profile") != self._profile
            or state.get("appId") != self.app_id
            or state.get("available") is not True
            or state.get("identity") != "bot"
            or state.get("tokenStatus") != "ready"
        ):
            raise ProviderError("access_denied")

    async def _messages(
        self, method: str, *, params: dict, json: dict | None = None
    ) -> dict:
        args = [
            "api",
            method,
            "/open-apis/im/v1/messages",
            "--as",
            "bot",
            "--params",
            dumps(params),
        ]
        body = None
        if json is not None:
            args.extend(["--data", "-"])
            body = dumps(json).encode()
        result = await self._invoke(args, body)
        if result.get("identity") != "bot" or result.get("ok") is not True:
            raise ProviderError(
                "outcome_unknown" if body is not None else "invalid_page"
            )
        return result


SETTINGS = {
    "id": "feishu",
    "label": "Feishu",
    "mode": "chat",
    "help": "Use a named Feishu CLI bot profile or an app secret. Group history requires im:message.group_msg.",
    "fields": [
        {"id": "workspace", "label": "App ID", "placeholder": "cli_…"},
        {"id": "room", "label": "Group chat ID", "placeholder": "oc_…"},
        {"id": "agent", "label": "Local agent label", "placeholder": "reviewer"},
        {
            "id": "profile",
            "label": "CLI profile",
            "optional": True,
            "placeholder": "Named bot profile",
        },
        {
            "id": "credential",
            "label": "App secret",
            "type": "password",
            "optional": True,
            "placeholder": "Only without a CLI profile",
        },
    ],
}


async def connect_room(resources, fields, run):
    app, room = fields["workspace"], fields["room"]
    profile, token = fields.get("profile", ""), fields.get("credential", "")
    if (
        not app.startswith("cli_")
        or not room.startswith("oc_")
        or token.startswith("xox")
    ):
        raise ProviderError("invalid_configuration")
    if profile and token:
        raise ProviderError("ambiguous_configuration")
    if profile:
        return FeishuProfile(run, profile, app, room)
    if not token:
        raise ProviderError("missing_configuration")
    http = await resources.enter_async_context(httpx.AsyncClient(timeout=15))
    return Feishu(http, token, app, room)
