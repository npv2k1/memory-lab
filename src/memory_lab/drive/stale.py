"""When a "running" job is one whose worker has died."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from memory_lab.providers import swift_ml

AT_LEAST = timedelta(hours=1)


def limit() -> timedelta:
    """Longer than any call of a job can take."""
    return max(AT_LEAST, timedelta(seconds=2 * swift_ml.longest_media_timeout))


def died(job: dict[str, Any]) -> bool:
    """A running job that has not been touched for too long."""
    return job["status"] == "running" and datetime.fromisoformat(job["updated_at"]) <= datetime.now(UTC) - limit()
