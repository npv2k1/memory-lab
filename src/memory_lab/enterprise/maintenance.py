"""Daily upkeep of every tenant: empty expired trash, remove orphaned files, look for missing originals."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from memory_lab.core.models import utc_now_iso
from memory_lab.documents.pipeline.service import DocumentPipeline
from memory_lab.enterprise.jobs import JobQueue
from memory_lab.enterprise.tenant_registry import TenantContextRegistry

logger = logging.getLogger(__name__)
REPORT_KEY = "maintenance/report.json"  # per tenant; started_at also tells other workers the day is taken
INTERVAL = timedelta(hours=24)


def maintain(pipeline: DocumentPipeline) -> dict[str, Any]:
    purged = pipeline.purge_expired()
    return {"purged": purged, **pipeline.store.collect_garbage()}


def run_due(registry: TenantContextRegistry) -> int:
    """Maintain the tenants whose last run is a day old. Called often, by every worker."""
    root = registry.default_services.store.root
    tenants = [registry.settings.default_tenant_id, *(p.parent.name for p in root.glob("tenants/*/documents"))]
    done = 0
    for tenant_id in tenants:
        try:
            done += _run_if_due(registry.get(tenant_id).pipeline)
        except Exception:  # e.g. S3 is down: the other tenants still get their turn
            logger.exception("maintenance_failed", extra={"tenant_id": tenant_id})
    return done


def _run_if_due(pipeline: DocumentPipeline) -> bool:
    store = pipeline.store
    with store.lock("maintenance"):
        last = {}
        try:
            last = store.get(REPORT_KEY)
            if datetime.fromisoformat(last["started_at"]) > datetime.now(UTC) - INTERVAL:
                return False
        except (FileNotFoundError, ValueError, KeyError):  # never ran, or the report is damaged
            pass
        report = {**last, "started_at": utc_now_iso()}
        store.put(REPORT_KEY, report)
    store.put(REPORT_KEY, {**report, **maintain(pipeline), "finished_at": utc_now_iso()})
    return True


def register(queue: JobQueue) -> None:
    queue.periodic.append(run_due)


def missing_originals(root: Path) -> int:
    """Documents of all tenants whose original was gone at the last check."""
    total = 0
    for path in (root / REPORT_KEY, *root.glob(f"tenants/*/{REPORT_KEY}")):
        try:
            total += len(json.loads(path.read_text()).get("missing", []))
        except (OSError, ValueError):
            continue
    return total
