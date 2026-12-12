"""Thin HTTP client for the OpenAI-like provider at og.vdaily.app (rerank, decisions, embeddings).

The API key comes from settings (OG_API_KEY in the environment). It is sent only as the
Authorization header and is never logged: action_log spans record the base URL, path,
status and sizes, not request bodies or headers.
"""

from __future__ import annotations

from typing import Any

import httpx

from memory_lab.observability import action_log


class OGProviderError(RuntimeError):
    """Raised when the provider is not configured, unreachable, or returns an unusable response."""


class OGClient:
    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        timeout: float = 10.0,
        transport: httpx.BaseTransport | None = None,
    ):
        self.base_url = base_url.rstrip("/")
        self._api_key = api_key
        self.timeout = timeout
        self._transport = transport

    @property
    def configured(self) -> bool:
        return bool(self._api_key and self.base_url)

    def post_json(self, path: str, body: dict[str, Any], *, action: str) -> Any:
        if not self.configured:
            raise OGProviderError("Provider is not configured: set OG_API_KEY")
        url = f"{self.base_url}/{path.lstrip('/')}"
        headers = {"Authorization": f"Bearer {self._api_key}"}
        with action_log.span("provider", action, base_url=self.base_url, path=path, model=body.get("model")) as span:
            try:
                with httpx.Client(timeout=self.timeout, headers=headers, transport=self._transport) as client:
                    response = client.post(url, json=body)
            except httpx.HTTPError as exc:
                raise OGProviderError(f"{action}: {type(exc).__name__}") from exc
            span["http_status"] = response.status_code
            if response.is_error:
                span["response_body"] = response.text[:300]
                raise OGProviderError(f"{action}: HTTP {response.status_code}")
            try:
                return response.json()
            except ValueError as exc:
                raise OGProviderError(f"{action}: response is not JSON") from exc
