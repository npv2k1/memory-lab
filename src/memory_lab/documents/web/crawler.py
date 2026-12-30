"""Fetch the pages of a web source, breadth first, and store them as document versions."""

from __future__ import annotations

import logging
import re
from collections import deque
from collections.abc import Callable
from functools import partial
from typing import Any
from urllib.parse import urlsplit

from memory_lab.core.models import Folder, PipelineConfig, utc_now_iso
from memory_lab.documents.pipeline.service import DocumentPipeline
from memory_lab.documents.web.extract import extract
from memory_lab.documents.web.fetcher import FetchError, FetchResult, SafeFetcher
from memory_lab.documents.web.sources import WebPage, WebSource, WebSourceStore, normalize_url, web_document_id
from memory_lab.drive import access
from memory_lab.storage.filesystem.folders import FolderStore, name_key
from memory_lab.storage.filesystem.store import FileStore

logger = logging.getLogger(__name__)
GONE_AFTER = 2  # 404/410 answers in a row before the document is deleted
WEB_FOLDER = "Trang web"  # where new pages land; a page the user moved stays where it is


class CrawlError(RuntimeError):
    """No page of the source could be read."""


def web_folder(records: FolderStore, bank_id: str, visibility: access.Visibility) -> Folder | None:
    """The oldest web folder at the root of a space that ``visibility`` may write to.

    Admins may write everywhere, but their pages do not belong in a folder someone else has restricted.
    """
    wanted = re.compile(rf"{re.escape(name_key(WEB_FOLDER))}( \(\d+\))?")
    folders, spaces = records.folders(), records.spaces()
    open_to_them = [
        folder for folder in folders.values()
        if folder.bank_id == bank_id and folder.parent_id is None and wanted.fullmatch(name_key(folder.name))
        and visibility.folder_level(folder, folders, spaces) == "edit"
        and (
            not visibility.full or folder.access is None or folder.access.everyone == "edit"
            or folder.created_by == visibility.actor
        )
    ]
    return min(open_to_them, key=lambda f: (f.created_at, f.id), default=None)


def _writable_web_folder(store: FileStore, bank_id: str, created_by: str | None) -> Folder:
    """The web folder for new pages of a source, made when none is open to its creator."""
    records = FolderStore(store)
    visibility = access.current(store)
    with records.lock(bank_id):
        if found := web_folder(records, bank_id, visibility):
            return found
        visibility.require_place(bank_id, None)
        folders, spaces = records.folders(), records.spaces()
        # Numbered only past names the creator can see: a clash must not tell of a hidden folder.
        taken = {
            name_key(f.name) for f in folders.values()
            if f.bank_id == bank_id and f.parent_id is None and visibility.folder_level(f, folders, spaces)
        }
        name, number = WEB_FOLDER, 1
        while name_key(name) in taken:
            number += 1
            name = f"{WEB_FOLDER} ({number})"
        return records.new(name, None, bank_id, created_by)


class WebCrawler:
    def __init__(self, pipeline: DocumentPipeline, fetcher: SafeFetcher, config: PipelineConfig):
        self.pipeline = pipeline
        self.store = pipeline.store
        self.sources = WebSourceStore(pipeline.store)
        self.fetcher = fetcher
        self.config = config

    def crawl(self, source_id: str, on_progress: Callable[[int], None] = lambda _percent: None) -> dict[str, Any]:
        source = self.sources.update(source_id, status="crawling", error=None)
        try:
            summary = self._crawl(source, on_progress)
        except Exception as exc:
            if self.sources.find(source_id):  # else it was deleted while the crawl ran
                self.sources.update(source_id, status="failed", error=str(exc), last_crawled_at=utc_now_iso())
            raise
        self.sources.update(source_id, status="ready", last_crawled_at=utc_now_iso())
        return summary

    def _crawl(self, source: WebSource, on_progress: Callable[[int], None]) -> dict[str, Any]:
        pages = dict(source.pages)
        counts = dict.fromkeys(("added", "updated", "unchanged", "missing", "deleted", "failed"), 0)
        errors: list[str] = []
        latest = self.pipeline.latest_runs()
        # Unchanged pages are already searchable in BM25, but need a dense retry
        # after the embedding provider recovers.
        self._processed = set(latest.runs) - latest.pending_dense
        trashed = self.store.trashed()
        host = urlsplit(source.root_url).netloc
        queue = deque([(source.root_url, 0)])
        known = deque(pages)  # pages no longer linked still need a check
        seen: set[str] = set()
        visited = 0

        while (queue or known) and visited < source.max_pages:
            # Links of a page found only in `known` are not followed: its depth is unknown.
            url, depth = queue.popleft() if queue else (known.popleft(), source.max_depth)
            if url in seen:
                continue
            seen.add(url)
            visited += 1
            page = pages.get(url)
            if page and (page.document_id, page.version) in trashed:  # by a user: leave it there
                counts["unchanged"] += 1
                if depth < source.max_depth:
                    queue.extend((link, depth + 1) for link in page.links)
                continue
            stored = page is not None and self._stored(page)
            try:
                result = self.fetcher.fetch(
                    url, etag=page.etag if stored else None, last_modified=page.last_modified if stored else None
                )
            except FetchError as exc:
                self._record_failure(pages, url, exc, counts, errors)
            else:
                final = normalize_url(result.url)
                if visited == 1:
                    host = urlsplit(final).netloc
                if urlsplit(final).netloc != host or (final != url and final in seen):
                    continue
                seen.add(final)
                try:
                    counts[self._store_page(source, final, result, pages, errors)] += 1
                except FetchError as exc:
                    self._record_failure(pages, final, exc, counts, errors)
                if depth < source.max_depth and final in pages:
                    queue.extend((link, depth + 1) for link in pages[final].links)
            self.sources.update(source.id, copy=False, pages=pages)  # raises when the source was deleted
            on_progress(min(95, 10 + 85 * visited // source.max_pages))

        self.sources.update(source.id, pages=pages)
        if errors and not any(counts[k] for k in ("added", "updated", "unchanged", "missing", "deleted")):
            raise CrawlError(errors[0])
        return {"source_id": source.id, "visited": visited, **counts, "errors": errors[:20]}

    def _stored(self, page: WebPage) -> bool:
        try:
            return self.store.document(page.document_id, page.version).status == "active"
        except FileNotFoundError:
            return False

    def _record_failure(
        self, pages: dict[str, WebPage], url: str, exc: FetchError, counts: dict[str, int], errors: list[str]
    ) -> None:
        page = pages.get(url)
        if page and exc.status in (404, 410):
            page = page.model_copy(update={"missing_count": page.missing_count + 1, "error": str(exc)})
            if page.missing_count >= GONE_AFTER:
                self._delete_document(page.document_id)
                del pages[url]
                counts["deleted"] += 1
            else:
                pages[url] = page
                counts["missing"] += 1
            return
        if page:
            pages[url] = page.model_copy(update={"error": str(exc)})
        errors.append(f"{url}: {exc}")
        counts["failed"] += 1

    def _delete_document(self, document_id: str) -> None:
        try:
            self.pipeline.trash_document(document_id)
        except FileNotFoundError:  # already deleted by hand
            pass

    def _store_page(
        self, source: WebSource, url: str, result: FetchResult, pages: dict[str, WebPage], errors: list[str]
    ) -> str:
        """Store one fetched page and process it unless this version is already searchable."""
        previous = pages.get(url)
        now = utc_now_iso()
        if result.not_modified:
            assert previous is not None
            page = previous.model_copy(update={"fetched_at": now, "missing_count": 0, "error": None})
            outcome = "unchanged"
        else:
            extracted = extract(result)
            if not extracted.content.strip():
                raise FetchError("Page is empty")
            identity = web_document_id(self.pipeline.tenant_id, source.bank_id, url)
            origin = {
                "source_uri": url,
                "source_id": source.id,
                "fetched_at": now,
                "etag": result.etag,
                "last_modified": result.last_modified,
            }
            store_page = partial(
                self.store.ingest, extracted.filename, extracted.content, identity, bank_id=source.bank_id,
                tags=source.tags, source="web", created_by=source.created_by, origin=origin,
            )
            if self.store.versions(identity):  # it stays where it is
                doc = store_page()
                self.pipeline.follow_source(doc.id)  # a trashed page that changed leaves the trash
            else:
                # A new page goes only where the one who added the source may write.
                role = "admin" if source.created_by_admin else "editor"
                with access.acting(self.store, source.created_by, role):
                    folder_id = _writable_web_folder(self.store, source.bank_id, source.created_by).id
                    doc = store_page(folder_id=folder_id)
            if doc.status == "trashed":
                self.pipeline.restore_document(doc.id, doc.version)
            page = WebPage(
                document_id=doc.id,
                version=doc.version,
                title=extracted.title,
                etag=result.etag,
                last_modified=result.last_modified,
                fetched_at=now,
                links=extracted.links,
            )
            outcome = "added" if previous is None else "unchanged" if previous.version == doc.version else "updated"
        if (page.document_id, page.version) not in self._processed:
            try:
                self.pipeline.process(page.document_id, page.version, self.config)
            except Exception as exc:  # stored; the next refresh tries again
                logger.warning("web_page_processing_failed", extra={"url": url})
                page = page.model_copy(update={"error": f"{type(exc).__name__}: {exc}"})
                errors.append(f"{url}: {page.error}")
                outcome = "failed"
        pages[url] = page
        return outcome
