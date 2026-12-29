"""Action log: structured, request-correlated trace of API requests and outbound calls.

Every entry carries the current request_id / tenant (via contextvars), so one HTTP request
can be followed through its embedding, Qdrant, memory and MCP calls.
Entries live in an in-memory ring buffer and are appended to a JSONL file (size-rotated)
so they survive restarts.
"""
import json
import os
import threading
import time
from collections import deque
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator
from uuid import uuid4

_context: ContextVar[dict[str, str | None]] = ContextVar("action_log_context", default={})

TEXT_LIMIT = 300
SECRET_KEYS = {"api_key", "authorization", "password", "secret", "token", "x-api-key"}


def set_context(**values: str | None) -> None:
    """Merge values (request_id, tenant_id, actor) into the current context."""
    _context.set({**_context.get(), **values})


def get_context() -> dict[str, str | None]:
    return dict(_context.get())


def describe_error(exc: BaseException) -> str:
    """The type of an exception, and its message only when its class says it never quotes content
    (``safe_to_log``): libraries and servers echo their input in error messages."""
    name = type(exc).__name__
    return f"{name}: {exc}" if getattr(exc, "safe_to_log", False) else name


def _clean(value: Any, depth: int = 0) -> Any:
    if isinstance(value, str):
        return value if len(value) <= TEXT_LIMIT else f"{value[:TEXT_LIMIT]}… (+{len(value) - TEXT_LIMIT} chars)"
    if isinstance(value, dict):
        if depth > 3:
            return "{…}"
        return {
            str(k): "***" if str(k).lower() in SECRET_KEYS else _clean(v, depth + 1)
            for k, v in list(value.items())[:50]
        }
    if isinstance(value, (list, tuple, set)):
        items = [_clean(v, depth + 1) for v in list(value)[:20]]
        return items + [f"… (+{len(value) - 20} items)"] if len(value) > 20 else items
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return _clean(str(value), depth)


class ActionLog:
    def __init__(self, path: Path | None = None, *, max_entries: int = 5000, max_file_bytes: int = 20 * 1024 * 1024, enabled: bool = True):
        self._lock = threading.Lock()
        self.configure(path, max_entries=max_entries, max_file_bytes=max_file_bytes, enabled=enabled)

    def configure(self, path: Path | None, *, max_entries: int = 5000, max_file_bytes: int = 20 * 1024 * 1024, enabled: bool = True) -> None:
        with self._lock:
            self.enabled = enabled
            self.path = Path(path) if path else None
            self.max_file_bytes = max_file_bytes
            self._entries: deque[dict[str, Any]] = deque(maxlen=max(1, max_entries))
            if self.path:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                self._load_tail()

    def _load_tail(self) -> None:
        assert self.path is not None
        for candidate in (self.path.with_suffix(self.path.suffix + ".1"), self.path):
            if not candidate.exists():
                continue
            with candidate.open(encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    try:
                        self._entries.append(json.loads(line))
                    except json.JSONDecodeError:
                        continue

    def _write(self, entry: dict[str, Any]) -> None:
        if not self.path:
            return
        try:
            if self.path.exists() and self.path.stat().st_size > self.max_file_bytes:
                os.replace(self.path, self.path.with_suffix(self.path.suffix + ".1"))
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except OSError:
            pass  # logging must never break the request path

    def record(
        self,
        kind: str,
        action: str,
        *,
        status: str = "ok",
        duration_ms: float | None = None,
        error: str | None = None,
        **attrs: Any,
    ) -> dict[str, Any] | None:
        if not self.enabled:
            return None
        ctx = _context.get()
        entry = {
            "id": uuid4().hex[:12],
            "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "kind": kind,
            "action": action,
            "status": status,
            "duration_ms": round(duration_ms, 2) if duration_ms is not None else None,
            "request_id": ctx.get("request_id"),
            "tenant_id": attrs.pop("tenant_id", None) or ctx.get("tenant_id"),
            "actor": attrs.pop("actor", None) or ctx.get("actor"),
            "error": _clean(error) if error else None,
            "attrs": _clean(attrs),
        }
        with self._lock:
            self._entries.append(entry)
            self._write(entry)
        return entry

    @contextmanager
    def span(self, kind: str, action: str, *, quiet: bool = False, **attrs: Any) -> Iterator[dict[str, Any]]:
        """Time a block; callers may add result attrs to the yielded dict. Errors are logged and re-raised.
        ``quiet`` is for work on document content: see ``describe_error``."""
        started = time.perf_counter()
        try:
            yield attrs
        except Exception as exc:
            self.record(
                kind, action, status="error", duration_ms=(time.perf_counter() - started) * 1000,
                error=describe_error(exc) if quiet else f"{type(exc).__name__}: {exc}", **attrs,
            )
            raise
        self.record(kind, action, duration_ms=(time.perf_counter() - started) * 1000, **attrs)

    def query(
        self,
        *,
        tenant_id: str | None = None,
        kind: str | None = None,
        status: str | None = None,
        request_id: str | None = None,
        q: str | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        needle = (q or "").lower()
        with self._lock:
            snapshot = list(self._entries)
        out = []
        for entry in reversed(snapshot):
            if tenant_id and entry.get("tenant_id") not in {tenant_id, None}:
                continue
            if kind and entry.get("kind") != kind:
                continue
            if status and entry.get("status") != status:
                continue
            if request_id and entry.get("request_id") != request_id:
                continue
            if needle and needle not in json.dumps(entry, ensure_ascii=False).lower():
                continue
            out.append(entry)
            if len(out) >= limit:
                break
        return out

    def clear(self, tenant_id: str | None = None) -> int:
        """Drop entries (all, or only one tenant's) from memory and the JSONL file."""
        with self._lock:
            kept = [e for e in self._entries if tenant_id and e.get("tenant_id") not in {tenant_id, None}]
            removed = len(self._entries) - len(kept)
            self._entries.clear()
            self._entries.extend(kept)
            if self.path:
                self.path.with_suffix(self.path.suffix + ".1").unlink(missing_ok=True)
                try:
                    self.path.write_text("".join(json.dumps(e, ensure_ascii=False) + "\n" for e in kept), encoding="utf-8")
                except OSError:
                    pass
        return removed


action_log = ActionLog()
