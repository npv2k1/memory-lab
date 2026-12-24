import fcntl
import hashlib
import json
import os
import shutil
import time
from collections.abc import Callable
from contextlib import contextmanager
from io import BytesIO
from pathlib import Path
from typing import Any, BinaryIO, Literal
from uuid import uuid4
from memory_lab.core.models import Document, DocumentSource, DocumentStatus, utc_now_iso
from memory_lab.storage.blob.documents import DocumentBlobs
from memory_lab.storage.filesystem.mime import SUPPORTED_SUFFIXES, sniff_mime

CACHE_DIR = "cache/blobs"
CHUNK_BYTES = 1024 * 1024
ORPHAN_MIN_AGE_S = 24 * 3600
TRASH_COUNTS = " (documents in the trash count until they are purged)"
CACHE_MIN_AGE_S = 600  # a file used this recently may still be open in a parser


def digest(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


class QuotaExceeded(RuntimeError):
    """The tenant may not store this document."""


class FileStore:
    """Artifacts and document metadata on disk; originals too, unless ``blobs`` puts them in S3."""

    def __init__(self, root: Path, blobs: DocumentBlobs | None = None):
        self.root = root
        self.blobs = blobs
        # Returns the tenant row with max_documents and max_storage_bytes; None = no limits.
        self.limits: Callable[[], dict[str, Any] | None] = lambda: None
        root.mkdir(parents=True, exist_ok=True)

    def path(self, key: str) -> Path:
        # Keys hold ids from requests; "documents/.." or "documents/." would name a parent folder.
        if any(part in ("", ".", "..") for part in key.split("/")):
            raise ValueError("Invalid artifact path")
        result = (self.root / key).resolve()
        if not result.is_relative_to(self.root.resolve()):
            raise ValueError("Invalid artifact path")
        return result

    def write(self, key: str, value: bytes | BinaryIO) -> None:
        path = self.path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(f".{path.name}.{uuid4().hex}")
        try:
            with temporary.open("wb") as target:
                shutil.copyfileobj(BytesIO(value) if isinstance(value, bytes) else value, target, CHUNK_BYTES)
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)

    def put(self, key: str, value: dict | list) -> None:
        self.write(key, json.dumps(value, ensure_ascii=False).encode())

    def get(self, key: str):
        return json.loads(self.path(key).read_text())

    @contextmanager
    def lock(self, key: str):
        path = self.path(f"locks/{key}.lock")
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)

    def ingest(
        self,
        filename: str,
        content: bytes | BinaryIO,
        document_id: str | None = None,
        *,
        bank_id: str = "default",
        tags: list[str] | None = None,
        source: DocumentSource = "upload",
        created_by: str | None = None,
        origin: dict[str, Any] | None = None,
    ) -> Document:
        """``origin`` holds the web fields of ``Document``; they are refreshed when the content is already stored."""
        stream = BytesIO(content) if isinstance(content, bytes) else content
        sha256, size, head = hashlib.sha256(), 0, b""
        while block := stream.read(CHUNK_BYTES):
            sha256.update(block)
            size += len(block)
            head = head or block
        stream.seek(0)
        content_hash = sha256.hexdigest()
        # Exact upload retries share identity; explicit ID adds a content-addressed version.
        # Other banks get their own identity so the same file can live in two banks.
        identity = document_id or (
            content_hash if bank_id == "default" else digest(f"{bank_id}:{content_hash}".encode())
        )
        suffix = Path(filename).suffix.lower()
        if suffix not in SUPPORTED_SUFFIXES:
            raise ValueError("Supported formats: PDF, DOCX, Markdown, text, HTML, code (py, js, ts, go, rs, java)")
        with self.lock(identity):
            for path in self.path(f"documents/{identity}").glob("*/metadata.json"):
                if Document.model_validate_json(path.read_text()).bank_id != bank_id:
                    raise ValueError("document_id already belongs to another bank")
            key = f"documents/{identity}/{content_hash}"
            if self.path(f"{key}/metadata.json").exists():
                doc = self.document(identity, content_hash)
                self._repair_original(doc, stream)
                return self.save_document(doc.model_copy(update=origin)) if origin else doc
            doc = Document(
                id=identity,
                version=content_hash,
                filename=Path(filename).name,
                content_hash=content_hash,
                bank_id=bank_id,
                mime_type=sniff_mime(filename, head),
                size_bytes=size,
                source=source,
                tags=list(dict.fromkeys(t.strip() for t in tags or [] if t.strip())),
                created_by=created_by,
                created_at=utc_now_iso(),
                **(origin or {}),
            )
            self._check_limits(doc)
            if self.blobs:
                return self.store_original(doc, stream)
            self.write(f"{key}/raw{suffix}", stream)
            self.put(f"{key}/metadata.json", doc.model_dump())
            return doc

    def usage(self) -> tuple[set[str], dict[str, int]]:
        """(document ids, size of every stored original), trash included; in S3 equal files share one object."""
        docs = [Document.model_validate(row) for row in self.documents("all")]
        sizes = {doc.storage_key or f"{doc.id}/{doc.version}": self.raw_info(doc)[0] for doc in docs}
        return {doc.id for doc in docs}, sizes

    def _check_limits(self, doc: Document) -> None:
        limits = self.limits()
        if limits is None:
            return
        ids, sizes = self.usage()
        if doc.id not in ids and len(ids) >= int(limits["max_documents"]):
            raise QuotaExceeded(f"Tenant max_documents quota reached{TRASH_COUNTS}")
        stored = self.blobs is not None and self.blobs.blob_key(doc.content_hash) in sizes
        if not stored and sum(sizes.values()) + (doc.size_bytes or 0) > int(limits["max_storage_bytes"]):
            raise QuotaExceeded(f"Tenant max_storage_bytes quota reached{TRASH_COUNTS}")

    def store_original(self, doc: Document, content: BinaryIO) -> Document:
        """Upload to the object store, then commit metadata. A failure leaves no visible document."""
        assert self.blobs is not None
        doc = doc.model_copy(update={"storage_key": self.blobs.blob_key(doc.content_hash)})
        # Same lock as delete_original: a delete must not drop a blob this upload just found.
        with self.lock(f"blob_{doc.content_hash}"):
            self.blobs.put_original(doc.content_hash, content, doc.size_bytes or 0, doc.mime_type)
            self.blobs.put_metadata(doc)
            self.put(f"documents/{doc.id}/{doc.version}/metadata.json", doc.model_dump())
        return doc

    def _repair_original(self, doc: Document, content: BinaryIO) -> None:
        """Put back a lost original when its file is uploaded again."""
        with self.lock(f"blob_{doc.content_hash}"):
            if doc.storage_key is None:
                if not self._local_raw_path(doc).exists():
                    self.write(str(self._local_raw_path(doc).relative_to(self.root.resolve())), content)
            elif self.blobs:
                self.blobs.put_original(doc.content_hash, content, doc.size_bytes or 0, doc.mime_type)

    def save_document(self, doc: Document) -> Document:
        """Rewrite the metadata of a stored version."""
        if self.blobs and doc.storage_key:
            self.blobs.put_metadata(doc)
        self.put(f"documents/{doc.id}/{doc.version}/metadata.json", doc.model_dump())
        return doc

    def document(self, identity: str, version: str) -> Document:
        return Document.model_validate(self.get(f"documents/{identity}/{version}/metadata.json"))

    def _local_raw_path(self, document: Document) -> Path:
        return self.path(f"documents/{document.id}/{document.version}/raw{Path(document.filename).suffix.lower()}")

    def raw_path(self, document: Document) -> Path:
        """Local path of the original; downloads it into the read cache when it lives in S3."""
        local = self._local_raw_path(document)
        if document.storage_key is None or local.exists():
            return local
        cache_key = f"{CACHE_DIR}/{document.content_hash}{Path(document.filename).suffix.lower()}"
        cached = self.path(cache_key)
        if cached.exists():
            os.utime(cached)
            return cached
        if self.blobs is None:
            raise RuntimeError("This document is stored in S3, but no S3 backend is configured (BLOB_BACKEND, S3_*)")
        content = self.blobs.store.get(document.storage_key)
        if digest(content) != document.content_hash:
            raise RuntimeError("Stored object does not match the document hash")
        self.write(cache_key, content)
        self._evict_cache()
        return cached

    def _evict_cache(self) -> None:
        """Drop least recently used cached originals above the size limit."""
        entries = []
        for path in self.path(CACHE_DIR).glob("[!.]*"):
            try:
                entries.append((path, path.stat()))
            except FileNotFoundError:  # evicted by another process
                continue
        total = sum(stat.st_size for _path, stat in entries)
        for path, stat in sorted(entries, key=lambda e: e[1].st_mtime):
            if total <= self.blobs.cache_max_bytes or stat.st_mtime > time.time() - CACHE_MIN_AGE_S:
                return
            path.unlink(missing_ok=True)
            total -= stat.st_size

    def raw_info(self, document: Document) -> tuple[int, float]:
        """(size in bytes, upload time) of the original without downloading it."""
        raw = self._local_raw_path(document)
        stat = (raw if raw.exists() else self.path(f"documents/{document.id}/{document.version}/metadata.json")).stat()
        size = document.size_bytes if document.size_bytes is not None else (stat.st_size if raw.exists() else 0)
        return size, stat.st_mtime

    def delete_version(self, document: Document) -> None:
        """Remove one version. S3 first, local metadata last, so a failed delete can be retried."""
        with self.lock(f"blob_{document.content_hash}"):
            if self.blobs and document.storage_key:
                self.blobs.delete_prefix(self.blobs.version_prefix(document))
                shared = any(
                    d["content_hash"] == document.content_hash and d.get("storage_key") and d["id"] != document.id
                    for d in self.documents("all")
                )
                # Local metadata can be incomplete (new DATA_DIR before reindex-catalog), so ask the bucket too.
                if not shared and document.storage_key not in self.blobs.referenced():
                    self.blobs.store.delete(document.storage_key)
                    for cached in self.path(CACHE_DIR).glob(f"{document.content_hash}.*"):
                        cached.unlink(missing_ok=True)
            shutil.rmtree(self.path(f"documents/{document.id}/{document.version}"), ignore_errors=True)

    def documents(self, status: DocumentStatus | Literal["all"] = "active") -> list[dict]:
        rows = []
        for path in sorted(self.root.glob("documents/*/*/metadata.json")):
            try:
                rows.append(json.loads(path.read_text()))
            except FileNotFoundError:  # deleted since the listing
                continue
        return [row for row in rows if status in ("all", row.get("status", "active"))]

    def trashed(self) -> set[tuple[str, str]]:
        return {(row["id"], row["version"]) for row in self.documents("trashed")}

    def collect_garbage(self, min_age_s: float = ORPHAN_MIN_AGE_S) -> dict[str, Any]:
        """Delete originals no document refers to, and list documents whose original is gone.

        An upload stores the file before its metadata, so only files older than ``min_age_s`` go.
        """
        cutoff = time.time() - min_age_s
        docs = [Document.model_validate(row) for row in self.documents("all")]
        stored: set[str] = set()
        removed = 0
        if self.blobs:
            originals = self.blobs.originals()
            stored = set(originals)
            # The bucket's own metadata decides, so an empty DATA_DIR never empties the bucket.
            for key in stored - self.blobs.referenced():
                if originals[key].timestamp() > cutoff:
                    continue
                sha256 = key.rsplit("/", 1)[-1]
                with self.lock(f"blob_{sha256}"):  # same lock as store_original
                    if not any(d["content_hash"] == sha256 for d in self.documents("all")):
                        self.blobs.store.delete(key)
                        removed += 1
        for path in self.root.glob("documents/*/*"):
            if path.is_dir() and not (path / "metadata.json").exists() and path.stat().st_mtime < cutoff:
                shutil.rmtree(path, ignore_errors=True)
                removed += 1

        def gone(doc: Document) -> bool:
            if self._local_raw_path(doc).exists() or doc.storage_key in stored:
                return False
            if doc.storage_key and self.blobs and self.blobs.store.head(doc.storage_key) is not None:
                return False  # uploaded after the listing
            return self.path(f"documents/{doc.id}/{doc.version}/metadata.json").exists()

        missing = [{"document_id": d.id, "version": d.version, "filename": d.filename} for d in docs if gone(d)]
        return {"orphans_removed": removed, "missing": missing}
