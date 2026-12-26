"""Create, refresh and schedule web sources. The crawl itself runs in a worker as a ``web_crawl`` job."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from memory_lab.core.config import Settings
from memory_lab.core.models import utc_iso, utc_now_iso
from memory_lab.documents.pipeline.service import DocumentPipeline
from memory_lab.documents.web.crawler import web_folder
from memory_lab.documents.web.fetcher import FetchError
from memory_lab.documents.web.sources import (
    WebSource,
    WebSourceCreate,
    WebSourceStore,
    WebSourceUpdate,
    normalize_url,
    web_source_id,
)
from memory_lab.drive import access
from memory_lab.enterprise.jobs import JobQueue
from memory_lab.enterprise.tenant_registry import TenantContextRegistry
from memory_lab.memory.service import validate_bank_id
from memory_lab.storage.filesystem.folders import FolderStore
from memory_lab.storage.filesystem.store import FileStore

logger = logging.getLogger(__name__)
STALE_JOB_S = 3600  # a running job updates its row after every page; older means its worker died


def require_source_change(store: FileStore, bank_id: str, source: WebSource | None) -> None:
    """A source adds files under the web folder of its space, and changes the files of its pages."""
    caller = access.current(store)
    if caller.full:
        return
    if web_folder(FolderStore(store), bank_id, caller) is None:
        caller.require_place(bank_id, None)  # the crawl makes one at the root of the space
    for page in (source.pages.values() if source else []):
        if not store.versions(page.document_id):
            continue
        try:
            caller.require_file(page.document_id, edit=True)
        except (FileNotFoundError, access.Forbidden):
            raise access.Forbidden("Nguồn này có tệp mà bạn không được sửa") from None


class WebSourceService:
    def __init__(self, queue: JobQueue):
        self.queue = queue
        queue.periodic.append(self.enqueue_due)

    def create(
        self, pipeline: DocumentPipeline, settings: Settings, request: WebSourceCreate, *, created_by: str | None = None
    ) -> dict[str, Any]:
        """Idempotent: the same URL in the same bank updates that source and crawls it again."""
        url = normalize_url(request.url)
        with self.queue.fetcher_factory(settings) as fetcher:
            try:
                fetcher.check(url)  # tell the user now instead of in a failed job
            except FetchError as exc:
                raise ValueError(str(exc)) from exc
        bank_id = validate_bank_id(request.bank_id or "default")
        source_id = web_source_id(pipeline.tenant_id, bank_id, url)
        sources = WebSourceStore(pipeline.store)
        options = request.model_dump(include={"max_depth", "max_pages", "tags", "refresh_interval_hours"})
        with sources.lock(source_id):
            existing = sources.find(source_id)
            require_source_change(pipeline.store, bank_id, existing)
            sources.save(
                existing.model_copy(update=options)
                if existing
                else WebSource(id=source_id, root_url=url, bank_id=bank_id, created_by=created_by,
                               created_by_admin=access.current(pipeline.store).role == "admin", **options)
            )
        return self.refresh(pipeline, source_id)

    def refresh(self, pipeline: DocumentPipeline, source_id: str) -> dict[str, Any]:
        """Queue a crawl, or return the one that is already queued or running."""
        sources = WebSourceStore(pipeline.store)
        with sources.lock(source_id):
            source = sources.get(source_id)
            job = self._active_job(source)
            if job is None:
                source = source.model_copy(update={"status": "queued", "error": None, "next_crawl_at": self._next(source)})
                job = self.queue.store.create_job(pipeline.tenant_id, "web_crawl", {"source_id": source_id})
                source = sources.save(source.model_copy(update={"last_job_id": job["id"]}))
        self.queue.wake(job["id"])
        return {"source": source.public(), "job": job}

    def update(self, pipeline: DocumentPipeline, source_id: str, request: WebSourceUpdate) -> WebSource:
        sources = WebSourceStore(pipeline.store)
        with sources.lock(source_id):
            source = sources.get(source_id).model_copy(update=request.model_dump(exclude_unset=True))
            if "refresh_interval_hours" in request.model_fields_set:
                source = source.model_copy(update={"next_crawl_at": self._next(source)})
            return sources.save(source)

    def delete(self, pipeline: DocumentPipeline, source_id: str, *, delete_documents: bool) -> dict[str, Any]:
        sources = WebSourceStore(pipeline.store)
        source = sources.get(source_id)
        sources.delete(source_id)
        deleted: list[str] = []
        if delete_documents:
            shared = {p.document_id for s in sources.list() for p in s.pages.values()}
            own = {p.document_id for p in source.pages.values()} - shared
            deleted = sorted(i for i in own if pipeline.store.versions(i))  # some are already deleted by hand
            pipeline.trash_files(deleted)
        return {"deleted": True, "source_id": source_id, "deleted_documents": deleted}

    def enqueue_due(self, registry: TenantContextRegistry) -> int:
        """Queue a crawl for every source of every tenant whose refresh time has come."""
        root = registry.default_services.store.root
        tenants = [registry.settings.default_tenant_id, *(p.parent.name for p in root.glob("tenants/*/sources"))]
        queued = 0
        for tenant_id in tenants:
            pipeline = registry.get(tenant_id).pipeline
            for source in WebSourceStore(pipeline.store).list():
                if source.next_crawl_at and source.next_crawl_at <= utc_now_iso():
                    self.refresh(pipeline, source.id)
                    queued += 1
        return queued

    @staticmethod
    def _next(source: WebSource) -> str | None:
        hours = source.refresh_interval_hours
        return utc_iso(datetime.now(UTC) + timedelta(hours=hours)) if hours else None

    def _active_job(self, source: WebSource) -> dict[str, Any] | None:
        job = self.queue.store.get_job(source.last_job_id) if source.last_job_id else None
        if job is None or job["status"] not in ("queued", "running"):
            return None
        stale = utc_iso(datetime.now(UTC) - timedelta(seconds=STALE_JOB_S))
        return None if job["status"] == "running" and job["updated_at"] < stale else job
