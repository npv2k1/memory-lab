"""A web source: a root URL, how far to follow links, and what was stored for each page."""

from __future__ import annotations

from typing import Any, Literal
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from uuid import NAMESPACE_URL, uuid5

from pydantic import BaseModel, Field

from memory_lab.core.models import BANK_ID_PATTERN, utc_now_iso
from memory_lab.storage.filesystem.store import FileStore

MAX_DEPTH = 3
MAX_PAGES = 200
MAX_INTERVAL_HOURS = 24 * 365


def normalize_url(url: str) -> str:
    """One spelling per page: no fragment, no utm_* parameters, sorted query, no default port."""
    parts = urlsplit(url.strip())
    if parts.scheme not in ("http", "https"):
        raise ValueError("Only http and https URLs are supported")
    if parts.username is not None or parts.password is not None:
        raise ValueError("URLs with a user name or password are not supported")
    host = (parts.hostname or "").rstrip(".")
    if not host:
        raise ValueError("The URL has no host")
    host = f"[{host}]" if ":" in host else host
    if parts.port and parts.port != {"http": 80, "https": 443}[parts.scheme]:
        host = f"{host}:{parts.port}"
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if not k.lower().startswith("utm_")]
    return urlunsplit((parts.scheme, host, parts.path or "/", urlencode(sorted(query)), ""))


def web_document_id(tenant_id: str, bank_id: str, url: str) -> str:
    """Stable per page, so changed content becomes a new version of the same document."""
    return str(uuid5(NAMESPACE_URL, f"{tenant_id}:{bank_id}:{normalize_url(url)}"))


def web_source_id(tenant_id: str, bank_id: str, url: str) -> str:
    return str(uuid5(NAMESPACE_URL, f"source:{tenant_id}:{bank_id}:{normalize_url(url)}"))


class WebPage(BaseModel):
    document_id: str
    version: str
    title: str = ""
    etag: str | None = None
    last_modified: str | None = None
    fetched_at: str | None = None
    missing_count: int = 0  # 404/410 answers in a row
    error: str | None = None  # why the last fetch or processing failed
    links: list[str] = Field(default_factory=list)  # to keep crawling when the server answers 304


class WebSourceOptions(BaseModel):
    max_depth: int = Field(default=0, ge=0, le=MAX_DEPTH)
    max_pages: int = Field(default=20, ge=1, le=MAX_PAGES)
    tags: list[str] = Field(default_factory=list, max_length=20)
    refresh_interval_hours: int | None = Field(default=None, ge=1, le=MAX_INTERVAL_HOURS)  # None = by hand only


class WebSourceCreate(WebSourceOptions):
    url: str = Field(min_length=1, max_length=2048)
    bank_id: str | None = Field(default=None, pattern=BANK_ID_PATTERN)


class WebSourceUpdate(WebSourceOptions):
    """Only the fields sent change; ``refresh_interval_hours: null`` turns the schedule off."""


class WebSource(WebSourceOptions):
    id: str
    root_url: str
    bank_id: str = "default"
    status: Literal["queued", "crawling", "ready", "failed"] = "queued"
    error: str | None = None
    created_at: str = Field(default_factory=utc_now_iso)
    created_by: str | None = None
    created_by_admin: bool = False
    last_crawled_at: str | None = None
    next_crawl_at: str | None = None
    last_job_id: str | None = None
    pages: dict[str, WebPage] = Field(default_factory=dict)

    def public(self, *, pages: bool = True) -> dict[str, Any]:
        out = {**self.model_dump(exclude={"pages"}), "page_count": len(self.pages)}
        if pages:
            out["pages"] = {url: page.model_dump(exclude={"links"}) for url, page in self.pages.items()}
        return out


class WebSourceStore:
    """``sources/{id}.json`` on disk, with a copy in S3 when documents are stored there."""

    def __init__(self, store: FileStore):
        self.store = store

    @staticmethod
    def _key(source_id: str) -> str:
        return f"sources/{source_id}.json"

    def get(self, source_id: str) -> WebSource:
        return WebSource.model_validate(self.store.get(self._key(source_id)))

    def find(self, source_id: str) -> WebSource | None:
        try:
            return self.get(source_id)
        except FileNotFoundError:
            return None

    def list(self) -> list[WebSource]:
        sources = (self.find(path.stem) for path in self.store.path("sources").glob("[!.]*.json"))
        return sorted((s for s in sources if s), key=lambda s: s.created_at, reverse=True)

    def lock(self, source_id: str):
        return self.store.lock(f"source_{source_id}")

    def save(self, source: WebSource, *, copy: bool = True) -> WebSource:
        if copy and self.store.blobs:
            self.store.blobs.put_source(source.id, source.model_dump_json().encode())
        self.store.put(self._key(source.id), source.model_dump())
        return source

    def update(self, source_id: str, *, copy: bool = True, **changes: Any) -> WebSource:
        """Change some fields without losing what another process wrote to the others."""
        with self.lock(source_id):
            return self.save(self.get(source_id).model_copy(update=changes), copy=copy)

    def delete(self, source_id: str) -> None:
        with self.lock(source_id):
            if self.store.blobs:
                self.store.blobs.delete_source(source_id)
            self.store.path(self._key(source_id)).unlink()
