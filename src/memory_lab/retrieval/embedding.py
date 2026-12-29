import re

import httpx
from memory_lab.observability import action_log

_ERROR_CODE = re.compile(r"[A-Za-z][A-Za-z0-9_.-]{0,63}")


def _error_code(response: httpx.Response) -> str | None:
    """A short code or type of the provider's error. The rest of the body may quote the input."""
    try:
        error = response.json()["error"]
        code = error.get("code") or error.get("type")
    except (ValueError, KeyError, TypeError, AttributeError):
        return None
    return code if isinstance(code, str) and _ERROR_CODE.fullmatch(code) else None


class OpenAIEmbeddings:
    def __init__(self, base_url: str, api_key: str, model: str):
        self.base_url, self.api_key, self.model = base_url.rstrip("/"), api_key, model

    def embed(self, texts: list[str]) -> list[list[float]]:
        if not self.model:
            raise ValueError("Set EMBEDDING_MODEL before processing/searching")
        vectors = []
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        with httpx.Client(timeout=120, headers=headers) as client:
            for offset in range(0, len(texts), 32):
                batch = texts[offset:offset + 32]
                with action_log.span(
                    "embedding", "embed", quiet=True, base_url=self.base_url, model=self.model, batch_size=len(batch),
                    batch_offset=offset, total_texts=len(texts), chars=sum(len(t) for t in batch),
                ) as span:
                    response = client.post(f"{self.base_url}/embeddings", json={"model": self.model, "input": batch})
                    span["http_status"] = response.status_code
                    if response.is_error:
                        span["error_code"] = _error_code(response)
                    response.raise_for_status()
                    items = sorted(response.json()["data"], key=lambda row: row["index"])
                    if [item["index"] for item in items] != list(range(len(batch))):
                        raise ValueError("Invalid embedding batch response")
                    span["dimension"] = len(items[0]["embedding"]) if items else 0
                    vectors.extend(item["embedding"] for item in items)
        if any(not vector for vector in vectors) or len({len(v) for v in vectors}) > 1:
            raise ValueError("Invalid embedding dimensions")
        return vectors
