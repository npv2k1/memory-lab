import fcntl
import hashlib
import json
import os
import shutil
import time
from collections.abc import Callable
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from io import BytesIO
from pathlib import Path
from typing import Any, BinaryIO, Literal
from uuid import uuid4
from memory_lab.core.models import AccessPolicy, Document, DocumentSource, DocumentStatus, utc_now_iso
from memory_lab.drive import access as drive_access
from memory_lab.storage.blob.documents import DocumentBlobs
from memory_lab.storage.filesystem.mime import clean_filename, extension_of, sniff_mime

CACHE_DIR = "cache/blobs"
CHUNK_BYTES = 1024 * 1024
ORPHAN_MIN_AGE_S = 24 * 3600
TRASH_COUNTS = " (documents in the trash count until they are purged)"
CACHE_MIN_AGE_S = 600  # a file used this recently may still be open in a parser


# {store root: (document ids, object sizes)}: one quota scan per request, however many files it adds.
_usage_seen: ContextVar[dict | None] = ContextVar("quota_usage", default=None)


def reuse_usage() -> None:
    """From here on in this context, scan the stored documents for the quota only once."""
    _usage_seen.set({})


def forget_usage() -> None:
    _usage_seen.set(None)


def digest(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


class Busy(RuntimeError):
    """The locks could not all be taken in time."""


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

    @contextmanager
    def _replacing(self, path: Path):
        """A file to write into that takes the place of ``path`` only when the block succeeds."""
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(f".tmp.{uuid4().hex}")  # the real name may already be as long as allowed
        try:
            with temporary.open("wb") as target:
                yield target
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)

    def write(self, key: str, value: bytes | BinaryIO) -> None:
        with self._replacing(self.path(key)) as target:
            shutil.copyfileobj(BytesIO(value) if isinstance(value, bytes) else value, target, CHUNK_BYTES)

    def put(self, key: str, value: dict | list) -> None:
        self.write(key, json.dumps(value, ensure_ascii=False).encode())

    def get(self, key: str):
        return json.loads(self.path(key).read_text())

    @contextmanager
    def lock(self, key: str, *, wait: bool = True):
        """``wait=False`` raises ``BlockingIOError`` when someone else holds it."""
        path = self.path(f"locks/{key}.lock")
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                yield
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)

    @contextmanager
    def lock_all(self, keys: list[str], *, patience: float | None = None):
        """Several locks at once: all of them or none, raising ``Busy`` after ``patience`` seconds.

        It never waits for one while holding another, so it cannot deadlock with code that takes the same
        locks one inside another, in whatever order. Whoever needs a space (``drive_{bank}``) and a
        document together uses this.
        """
        deadline = None if patience is None else time.monotonic() + patience
        pause = 0.001
        while True:
            with ExitStack() as held:
                try:
                    for key in keys:
                        held.enter_context(self.lock(key, wait=False))
                except BlockingIOError:
                    pass
                else:
                    yield
                    return
            if deadline is not None and time.monotonic() > deadline:
                raise Busy(f"Still in use: {keys}")
            time.sleep(pause)
            pause = min(pause * 2, 0.05)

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
        folder_id: str | None = None,
        access: AccessPolicy | None = None,
    ) -> Document:
        """``origin`` holds the web fields of ``Document``; they are refreshed when the content is already stored.

        ``folder_id`` and ``access`` apply to a new document. A new version of an existing one stays in
        its folder and keeps its sharing, and its tags unless ``tags`` are given.
        """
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
        first_choice = content_hash if bank_id == "default" else digest(f"{bank_id}:{content_hash}".encode())
        filename = clean_filename(filename) or "document"
        # Every way of adding a file comes through here (upload, extract, new version), so the rules
        # for a caller who may not see or change what is already there are applied here.
        caller = drive_access.current(self)

        def identify() -> str:
            return document_id or caller.upload_identity(first_choice, bank_id, content_hash)

        def stored(identity: str) -> Document | None:
            """Under the lock of ``identity``: may the caller add this, and is it already there?"""
            existing = self.versions(identity)
            if document_id is not None and existing:
                caller.require_file(identity, edit=True)
            if document_id is None or not existing:
                caller.require_place(bank_id, folder_id)
            if any(version.bank_id != bank_id for version in existing):
                raise ValueError("document_id already belongs to another bank")
            if not self.path(f"documents/{identity}/{content_hash}/metadata.json").exists():
                return None
            doc = self.document(identity, content_hash)
            stream.seek(0)
            self._repair_original(doc, stream)
            return self.save_document(doc.model_copy(update=origin)) if origin else doc

        while True:
            identity = identify()
            with self.lock(identity):
                if found := stored(identity):
                    return found
            doc = Document(
                id=identity,
                version=content_hash,
                filename=filename,
                content_hash=content_hash,
                bank_id=bank_id,
                mime_type=sniff_mime(filename, head),
                size_bytes=size,
                source=source,
                tags=list(dict.fromkeys(t.strip() for t in tags or [] if t.strip())),
                folder_id=folder_id,
                access=access,
                created_by=created_by,
                created_at=utc_now_iso(),
                **(origin or {}),
            )
            self._check_limits(doc)  # before anything is copied
            stream.seek(0)
            # The slow copy of the original happens in ``_staged``, while the folders of the space stay free.
            with self._staged(doc, stream) as staged, self.lock_all([f"drive_{bank_id}", identity]):
                if identify() != identity:
                    continue  # someone else took this identity meanwhile
                if found := stored(identity):  # also: the caller may still write here
                    return found
                return self._commit(self._placed(doc), stream, staged)

    def _placed(self, doc: Document) -> Document:
        """Where a new version goes, decided under the lock of the space so no folder can vanish meanwhile."""
        existing = self.versions(doc.id)
        if existing:
            current = ([v for v in existing if v.status == "active"] or existing)[-1]
            folder_id = current.folder_id if self._has_folder(current.folder_id, doc.bank_id) else None
            return doc.model_copy(
                update={"folder_id": folder_id, "access": current.access, "tags": doc.tags or current.tags}
            )
        if doc.folder_id is None or self._has_folder(doc.folder_id, doc.bank_id):
            return doc
        if doc.access is None:  # it would have inherited the sharing of a folder that is gone
            raise FileNotFoundError(f"Folder not found: {doc.folder_id}")
        return doc.model_copy(update={"folder_id": None})

    def _has_folder(self, folder_id: str | None, bank_id: str) -> bool:
        if folder_id is None:
            return False
        try:
            return self.get(f"drive/folders/{folder_id}.json")["bank_id"] == bank_id
        except FileNotFoundError:
            return False

    @contextmanager
    def _staged(self, doc: Document, content: BinaryIO):
        """Copy the original to where nothing refers to it yet: the object store, or a temporary file."""
        if self.blobs:
            with self.lock(f"blob_{doc.content_hash}"):
                self.blobs.put_original(doc.content_hash, content, doc.size_bytes or 0, doc.mime_type)
            yield None
            return
        folder = f"staging/{uuid4().hex}"
        try:
            self.write(f"{folder}/raw", content)
            yield self.path(f"{folder}/raw")
        finally:
            shutil.rmtree(self.path(folder), ignore_errors=True)

    def _commit(self, doc: Document, content: BinaryIO, staged: Path | None) -> Document:
        if staged is None:
            content.seek(0)
            doc = self.store_original(doc, content)  # uploads again only if the object is gone
        else:
            key = f"documents/{doc.id}/{doc.version}"
            raw = self.path(f"{key}/raw{extension_of(doc.filename).lower()}")
            raw.parent.mkdir(parents=True, exist_ok=True)
            os.replace(staged, raw)
            self.put(f"{key}/metadata.json", doc.model_dump())
        seen = _usage_seen.get()
        if seen is not None and self.root in seen:
            ids, sizes = seen[self.root]
            ids.add(doc.id)
            sizes[doc.storage_key or f"{doc.id}/{doc.version}"] = doc.size_bytes or 0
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
        seen = _usage_seen.get()
        if seen is None:
            ids, sizes = self.usage()
        else:
            ids, sizes = seen[self.root] = seen.get(self.root) or self.usage()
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

    def save_document(self, doc: Document, *, keep_order: bool = False) -> Document:
        """Rewrite the metadata of a stored version.

        The file time orders versions uploaded within the same second; ``keep_order`` leaves it as it was,
        for changes that are not an upload (rename, move, trash).
        """
        if self.blobs and doc.storage_key:
            self.blobs.put_metadata(doc)
        key = f"documents/{doc.id}/{doc.version}/metadata.json"
        before = self.path(key).stat() if keep_order else None
        self.put(key, doc.model_dump())
        if before:
            os.utime(self.path(key), ns=(before.st_atime_ns, before.st_mtime_ns))
        return doc

    def _ordered(self, paths) -> list[Document]:
        """Documents of these metadata files, oldest version first (``Document.current_since``)."""
        found = []
        for path in paths:
            try:
                doc = Document.model_validate_json(path.read_text())
                found.append((doc.current_since, path.stat().st_mtime_ns, doc.version, doc))
            except FileNotFoundError:  # deleted since the listing
                continue
        return [row[-1] for row in sorted(found, key=lambda row: row[:-1])]

    def versions(self, identity: str) -> list[Document]:
        """Every stored version of one document, trashed ones included, oldest first."""
        return self._ordered(self.path(f"documents/{identity}").glob("*/metadata.json"))

    def files(self) -> dict[str, list[Document]]:
        """``versions`` of every document, in one scan."""
        grouped: dict[str, list[Document]] = {}
        for doc in self._ordered(self.root.glob("documents/*/*/metadata.json")):
            grouped.setdefault(doc.id, []).append(doc)
        return grouped

    def document(self, identity: str, version: str) -> Document:
        return Document.model_validate(self.get(f"documents/{identity}/{version}/metadata.json"))

    def _local_raw_path(self, document: Document) -> Path:
        return self.path(f"documents/{document.id}/{document.version}/raw{extension_of(document.filename).lower()}")

    def raw_path(self, document: Document) -> Path:
        """Local path of the original; downloads it into the read cache when it lives in S3."""
        local = self._local_raw_path(document)
        if document.storage_key is None or local.exists():
            return local
        cache_key = f"{CACHE_DIR}/{document.content_hash}{extension_of(document.filename).lower()}"
        cached = self.path(cache_key)
        if cached.exists():
            os.utime(cached)
            return cached
        if self.blobs is None:
            raise RuntimeError("This document is stored in S3, but no S3 backend is configured (BLOB_BACKEND, S3_*)")
        sha256 = hashlib.sha256()
        with self._replacing(cached) as target:
            for block in self.blobs.store.stream(document.storage_key):
                sha256.update(block)
                target.write(block)
            if sha256.hexdigest() != document.content_hash:
                raise RuntimeError("Stored object does not match the document hash")
        self._evict_cache()
        return cached

    def _evict_cache(self) -> None:
        """Drop least recently used cached originals above the size limit."""
        entries = []
        for path in self.path(CACHE_DIR).glob("[!.]*"):  # not files still being written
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
        self.delete_versions([document])

    def delete_versions(self, documents: list[Document]) -> None:
        """Remove versions. S3 first, local metadata last, so a failed delete can be retried."""
        doomed = {(d.id, d.version) for d in documents}
        with ExitStack() as locks:
            for content_hash in sorted({d.content_hash for d in documents}):
                locks.enter_context(self.lock(f"blob_{content_hash}"))
            if self.blobs and (stored := [d for d in documents if d.storage_key]):
                for document in stored:
                    self.blobs.delete_prefix(self.blobs.version_prefix(document))
                kept = {
                    row["content_hash"] for row in self.documents("all")
                    if row.get("storage_key") and (row["id"], row["version"]) not in doomed
                }
                # Local metadata can be incomplete (new DATA_DIR before reindex-catalog), so ask the bucket too.
                referenced = self.blobs.referenced()
                for document in {d.storage_key: d for d in stored}.values():
                    if document.content_hash not in kept and document.storage_key not in referenced:
                        self.blobs.store.delete(document.storage_key)
                        for cached in self.path(CACHE_DIR).glob(f"{document.content_hash}.*"):
                            cached.unlink(missing_ok=True)
            for document in documents:
                shutil.rmtree(self.path(f"documents/{document.id}/{document.version}"), ignore_errors=True)
        seen = _usage_seen.get()
        if seen is not None:
            seen.pop(self.root, None)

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

        for path in self.root.glob("staging/*"):  # left by an upload that was killed
            if path.stat().st_mtime < cutoff:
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
