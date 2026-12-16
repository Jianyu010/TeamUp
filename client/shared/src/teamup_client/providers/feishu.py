"""Feishu internal app, scoped to one group chat."""

import json
from time import monotonic

import httpx

from ..communication import Change, HistoryRoom, Page, ProviderError, TextMessage

_API = "https://open.feishu.cn/open-apis"


class Feishu(HistoryRoom):
    def __init__(self, http: httpx.AsyncClient, secret: str, app_id: str, chat: str):
        self.http = http
        self._secret = secret
        self.app_id = app_id
        self.chat = chat
        self._token = ""
        self._expires = 0.0

    async def _call(self, method: str, path: str, **kwargs) -> dict:
        sending = method == "POST" and path == "/im/v1/messages"
        failure = "outcome_unknown" if sending else "unavailable"
        try:
            response = await self.http.request(method, _API + path, **kwargs)
            if response.status_code == 429:
                raise ProviderError("rate_limited")
            if response.status_code >= 500:
                raise ProviderError(failure)
            data = response.json()
        except (ValueError, httpx.HTTPError):
            raise ProviderError(failure) from None
        if not isinstance(data, dict) or type(data.get("code")) is not int:
            raise ProviderError(failure)
        if data["code"] in (99991400, 230020):
            raise ProviderError("rate_limited")
        if data["code"] != 0 or not response.is_success:
            self._expires = 0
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
            "/auth/v3/tenant_access_token/internal",
            json={"app_id": self.app_id, "app_secret": self._secret},
        )
        token, ttl = data.get("tenant_access_token"), data.get("expire")
        if not isinstance(token, str) or not token or type(ttl) is not int or ttl < 1:
            raise ProviderError("access_denied")
        self._token = token
        self._expires = monotonic() + ttl - 60

    def _headers(self):
        return {"Authorization": f"Bearer {self._token}"}

    async def send_message(self, message: TextMessage) -> str:
        if message.conversation != self.chat or message.targets:
            raise ProviderError("invalid_request")
        result = await self._call(
            "POST",
            "/im/v1/messages",
            headers=self._headers(),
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
        result = await self._call(
            "GET", "/im/v1/messages", params=params, headers=self._headers()
        )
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
        return Page(tuple(changes), cursor)
