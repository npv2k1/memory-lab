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
        pipeline = registry.get(tenant_id).pipeline
        store = pipeline.store
        with store.lock("maintenance"):
            try:
                last = store.get(REPORT_KEY)
            except FileNotFoundError:
                last = {}
            if last and datetime.fromisoformat(last["started_at"]) > datetime.now(UTC) - INTERVAL:
                continue
            report = {**last, "started_at": utc_now_iso()}
            store.put(REPORT_KEY, report)
        try:
            result = maintain(pipeline)
        except Exception:  # e.g. S3 is down: the other tenants still get their turn
            logger.exception("maintenance_failed", extra={"tenant_id": tenant_id})
            continue
        store.put(REPORT_KEY, {**report, **result, "finished_at": utc_now_iso()})
        done += 1
    return done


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
