"""Make provider fallbacks visible instead of silent.

The classifier and the cross-encoder reranker fall back to local logic whenever the provider
fails (missing or rejected key, wrong URL, timeout, bad response). That keeps stores and searches
working, but it also hid misconfiguration: the API looked healthy while every call used rules.

``FallbackTracker`` counts fallbacks, keeps the last reason, and logs one warning per component
per process the first time a provider error forces a fallback. Reasons never contain the API key
(``OGClient`` errors carry only the action and HTTP status).
"""

from __future__ import annotations

import logging
import threading
from datetime import UTC, datetime
from typing import Any

logger = logging.getLogger("memory_lab.providers")

_warned: set[str] = set()
_warned_lock = threading.Lock()


def warn_once(component: str, reason: str) -> None:
    with _warned_lock:
        if component in _warned:
            return
        _warned.add(component)
    logger.warning(
        "%s: provider call failed, falling back (%s). Later fallbacks are counted, not logged; "
        "see GET /settings/providers.",
        component,
        reason,
    )


def reset_fallback_warnings() -> None:
    """Forget which components already warned (tests)."""
    with _warned_lock:
        _warned.clear()


class FallbackTracker:
    def __init__(self, component: str):
        self.component = component
        self.count = 0
        self.last_reason: str | None = None
        self.last_at: str | None = None
        self.last_was_error = False
        self._lock = threading.Lock()

    def record(self, reason: str, *, error: bool = True) -> None:
        """``error=False`` is for expected fallbacks (e.g. low confidence): counted, not warned."""
        with self._lock:
            self.count += 1
            self.last_reason = reason
            self.last_at = datetime.now(UTC).isoformat()
            self.last_was_error = error
        if error:
            warn_once(self.component, reason)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "fallback_count": self.count,
                "last_fallback_reason": self.last_reason,
                "last_fallback_at": self.last_at,
                "degraded": self.last_was_error,
            }

    def mark_ok(self) -> None:
        """A successful provider call clears ``degraded``; count and last reason stay for history."""
        with self._lock:
            self.last_was_error = False
