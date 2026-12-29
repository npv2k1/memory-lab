"""The three calls of the ezBookkeeping API that writing an expense needs.

Endpoints and fields as in https://ezbookkeeping.mayswind.net/httpapi/ and pkg/models of
github.com/mayswind/ezbookkeeping: amounts are whole hundredths in the currency of the account, ids are
strings, and ``clientSessionId`` makes the server answer a repeated addition with the first transaction
(for ``duplicate_submissions_interval``, 5 minutes by default).

The token only goes into the Authorization header. No error quotes it, the address or an answer.
"""

from __future__ import annotations

from typing import Any

import httpx

from memory_lab.core.config import Settings
from memory_lab.observability import action_log

# The dates of Vietnamese invoices.
TIMEZONE = "Asia/Ho_Chi_Minh"
UTC_OFFSET_MIN = 420
_EXPENSE = 2  # category type
_REDIRECTS = (301, 302, 303, 307, 308)
# Raised before anything of the request has reached the server.
_NEVER_SENT = (
    httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout, httpx.UnsupportedProtocol,
    httpx.LocalProtocolError, httpx.InvalidURL,
)


class EzBookkeepingError(RuntimeError):
    """The book did not answer as expected. For an addition: it may or may not have been written."""


class NotWritten(EzBookkeepingError):
    """Certainly nothing was written."""


class Refused(NotWritten):
    """The server answered that it will not do it."""


class EzBookkeepingClient:
    def __init__(
        self, base_url: str, token: str, *, timeout: float = 30.0, transport: httpx.BaseTransport | None = None
    ):
        self.base_url = base_url.strip().rstrip("/")
        self._token = token.strip()
        self.timeout = timeout
        self._transport = transport

    @classmethod
    def from_settings(cls, settings: Settings, **options: Any) -> EzBookkeepingClient:
        return cls(settings.ezbookkeeping_base_url, settings.ezbookkeeping_token, **options)

    @property
    def configured(self) -> bool:
        return bool(self.base_url and self._token)

    def accounts(self) -> list[dict[str, str]]:
        """Visible đồng accounts that can hold a transaction: an account with sub-accounts cannot."""
        found = []
        for account in self._list("accounts", "accounts/list.json"):
            if account.get("hidden"):
                continue
            children = account.get("subAccounts") or []
            prefix = f"{account.get('name')} › " if children else ""
            for leaf in children or [account]:
                if not leaf.get("hidden") and leaf.get("currency") == "VND":
                    found.append({"id": str(leaf.get("id")), "name": f"{prefix}{leaf.get('name')}"})
        return found

    def categories(self) -> list[dict[str, str]]:
        """Visible expense sub-categories: only those can be given to a transaction."""
        data = self._request("categories", "GET", "transaction/categories/list.json", params={"type": _EXPENSE})
        try:
            return [
                {"id": str(child["id"]), "name": f"{parent['name']} › {child['name']}"}
                for parent in data.get(str(_EXPENSE), []) if not parent.get("hidden")
                for child in parent.get("subCategories") or [] if not child.get("hidden")
            ]
        except (AttributeError, KeyError, TypeError) as exc:
            raise EzBookkeepingError("ezBookkeeping trả về danh mục không đúng định dạng") from exc

    def add(self, transaction: dict[str, Any]) -> str:
        """The id of the new transaction, "" when the server did not say it."""
        result = self._request("add", "POST", "transactions/add.json", json=transaction)
        return str(result.get("id") or "") if isinstance(result, dict) else ""

    def _list(self, name: str, path: str) -> list[dict]:
        data = self._request(name, "GET", path)
        if not isinstance(data, list) or not all(isinstance(item, dict) for item in data):
            raise EzBookkeepingError("ezBookkeeping trả về danh sách không đúng định dạng")
        return data

    def _request(self, name: str, method: str, path: str, **options: Any) -> Any:
        if not self.configured:
            raise NotWritten("Chưa cấu hình ezBookkeeping: đặt EZBOOKKEEPING_BASE_URL và EZBOOKKEEPING_TOKEN")
        if not (self._token.isascii() and self._token.isprintable()):  # httpx would quote it in its error
            raise NotWritten("EZBOOKKEEPING_TOKEN có ký tự không hợp lệ")
        headers = {
            "Authorization": f"Bearer {self._token}",
            "X-Timezone-Name": TIMEZONE,
            "X-Timezone-Offset": str(UTC_OFFSET_MIN),
        }
        with action_log.span("provider", f"ezbookkeeping_{name}", path=path) as span:
            try:
                # No proxy from the environment: the token goes to the configured server only.
                with httpx.Client(
                    timeout=self.timeout, headers=headers, transport=self._transport, trust_env=False
                ) as client:
                    response = client.request(method, f"{self.base_url}/api/v1/{path}", **options)
            except _NEVER_SENT as exc:
                raise NotWritten(f"Không kết nối được tới ezBookkeeping ({type(exc).__name__})") from None
            except httpx.HTTPError as exc:
                raise EzBookkeepingError(f"Mất liên lạc với ezBookkeeping ({type(exc).__name__})") from None
            status = span["http_status"] = response.status_code
        try:
            body = response.json()
        except ValueError:
            body = None
        body = body if isinstance(body, dict) else {}
        if status == 200 and body.get("success") is True:
            return body.get("result")
        if status in _REDIRECTS:
            raise NotWritten(f"Địa chỉ ezBookkeeping chuyển hướng (HTTP {status}): kiểm tra EZBOOKKEEPING_BASE_URL")
        refused = status in (401, 403, 404, 405) or (status != 408 and body.get("success") is False)
        if 400 <= status < 500 and refused:
            code = body.get("errorCode")
            detail = f", mã lỗi {code}" if isinstance(code, int) else ""
            raise Refused(f"ezBookkeeping từ chối (HTTP {status}{detail})")
        raise EzBookkeepingError(f"ezBookkeeping trả lời không rõ (HTTP {status})")
