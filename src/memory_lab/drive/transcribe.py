"""Speech to text through an OpenAI-like ``POST {base_url}/audio/transcriptions``.

As in providers/og.py, the key only goes into the Authorization header and is never logged.
"""

from pathlib import Path

import httpx

from memory_lab.observability import action_log


class TranscriptionError(RuntimeError):
    """Not configured, unreachable, or an unusable answer."""


class TranscriptionClient:
    def __init__(
        self,
        base_url: str,
        model: str,
        api_key: str = "",
        timeout: float = 600.0,
        *,
        transport: httpx.BaseTransport | None = None,
    ):
        self.base_url = base_url.strip().rstrip("/")
        self.model = model.strip()
        self._api_key = api_key.strip()
        self.timeout = timeout
        self._transport = transport

    @property
    def configured(self) -> bool:
        """A self-hosted server may need no key."""
        return bool(self.base_url and self.model)

    def transcribe(self, path: Path, *, filename: str, mime_type: str) -> str:
        if not self.configured:
            raise TranscriptionError("Chưa cấu hình chép lời: đặt TRANSCRIBE_BASE_URL và TRANSCRIBE_MODEL")
        headers = {"Authorization": f"Bearer {self._api_key}"} if self._api_key else {}
        with action_log.span(
            "provider", "transcribe", base_url=self.base_url, path="audio/transcriptions",
            model=self.model, bytes=path.stat().st_size,
        ) as span:
            try:
                with path.open("rb") as handle, httpx.Client(
                    timeout=self.timeout, headers=headers, transport=self._transport
                ) as client:
                    response = client.post(
                        f"{self.base_url}/audio/transcriptions",
                        data={"model": self.model, "response_format": "json"},
                        files={"file": (filename, handle, mime_type or "application/octet-stream")},
                    )
            except httpx.HTTPError as exc:
                raise TranscriptionError(f"Không gọi được dịch vụ chép lời: {type(exc).__name__}") from exc
            span["http_status"] = response.status_code
            if response.is_error:
                span["response_body"] = response.text[:300]
                raise TranscriptionError(f"Dịch vụ chép lời trả về HTTP {response.status_code}")
            try:
                text = response.json()["text"].strip()
            except (ValueError, KeyError, TypeError, AttributeError) as exc:
                raise TranscriptionError("Dịch vụ chép lời trả về dữ liệu không đúng định dạng") from exc
            if not text:
                raise TranscriptionError("Không nhận được lời nào từ bản ghi")
            span["chars"] = len(text)
            return text
