"""Key layout of one tenant's documents in the object store (#34).

    {prefix}/t/{tenant}/blobs/sha256/{ab}/{sha256}                      original file, deduplicated per tenant
    {prefix}/t/{tenant}/b/{bank}/docs/{doc}/v/{sha256}/meta.json        document metadata
    {prefix}/t/{tenant}/b/{bank}/docs/{doc}/v/{sha256}/runs/{run_id}/   manifest, parsed, chunks
    {prefix}/t/{tenant}/sources/{source_id}.json                        web sources
    {prefix}/t/{tenant}/drive/{folders|spaces}/{id}.json                Drive folders and space settings
"""

from __future__ import annotations

import gzip
import json
import re
from datetime import datetime
from typing import Any, BinaryIO

from memory_lab.core.config import Settings
from memory_lab.core.contracts import BlobStore
from memory_lab.core.models import Document
from memory_lab.storage.blob.s3 import S3BlobStore

_SAFE_SEGMENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")


def _segment(value: str) -> str:
    if not _SAFE_SEGMENT.fullmatch(value):
        raise ValueError("Invalid character in object key")
    return value


def build_blob_store(settings: Settings) -> S3BlobStore | None:
    """The configured object store, or None when originals stay in DATA_DIR."""
    required = {
        "S3_ENDPOINT_URL": settings.s3_endpoint_url,
        "S3_BUCKET": settings.s3_bucket,
        "S3_ACCESS_KEY": settings.s3_access_key,
        "S3_SECRET_KEY": settings.s3_secret_key,
    }
    missing = [name for name, value in required.items() if not value]
    if settings.blob_backend == "local" or (settings.blob_backend == "auto" and missing):
        return None
    if missing:
        raise RuntimeError(f"BLOB_BACKEND=s3 needs {', '.join(missing)}")
    return S3BlobStore(
        endpoint_url=settings.s3_endpoint_url,
        public_endpoint_url=settings.s3_public_endpoint_url,
        bucket=settings.s3_bucket,
        access_key=settings.s3_access_key,
        secret_key=settings.s3_secret_key,
        region=settings.s3_region,
        force_path_style=settings.s3_force_path_style,
        timeout=settings.s3_timeout_s,
    )


class DocumentBlobs:
    def __init__(self, store: BlobStore, tenant_id: str, *, prefix: str = "", cache_max_bytes: int = 2 * 1024**3):
        self.store = store
        self.root = "/".join(p for p in (prefix.strip("/"), "t", _segment(tenant_id)) if p)
        self.cache_max_bytes = cache_max_bytes

    def blob_key(self, sha256: str) -> str:
        return f"{self.root}/blobs/sha256/{sha256[:2]}/{_segment(sha256)}"

    def version_prefix(self, doc: Document) -> str:
        return f"{self.root}/b/{_segment(doc.bank_id)}/docs/{_segment(doc.id)}/v/{_segment(doc.version)}"

    def put_original(self, sha256: str, content: BinaryIO, size: int, mime_type: str) -> None:
        key = self.blob_key(sha256)
        if self.store.head(key) != size:
            self.store.put_stream(key, content, size, mime_type or "application/octet-stream")

    def put_metadata(self, doc: Document) -> None:
        self.store.put(f"{self.version_prefix(doc)}/meta.json", doc.model_dump_json().encode(), "application/json")

    def put_run(self, doc: Document, run_id: str, manifest: dict, parsed: Any, chunks: list[dict]) -> None:
        prefix = f"{self.version_prefix(doc)}/runs/{_segment(run_id)}"
        lines = "".join(json.dumps(chunk, ensure_ascii=False) + "\n" for chunk in chunks)
        self.store.put(f"{prefix}/chunks.jsonl.gz", gzip.compress(lines.encode()), "application/gzip")
        self.store.put(
            f"{prefix}/parsed.json.gz", gzip.compress(json.dumps(parsed, ensure_ascii=False).encode()), "application/gzip"
        )
        # Written last: a manifest means the run's other files are complete.
        self.store.put(f"{prefix}/manifest.json", json.dumps(manifest, ensure_ascii=False).encode(), "application/json")

    def delete_prefix(self, prefix: str) -> None:
        for key in self.store.list(f"{prefix}/"):
            self.store.delete(key)

    def delete_run(self, doc: Document, run_id: str) -> None:
        self.delete_prefix(f"{self.version_prefix(doc)}/runs/{_segment(run_id)}")

    def _source_key(self, source_id: str) -> str:
        return f"{self.root}/sources/{_segment(source_id)}.json"

    def put_source(self, source_id: str, data: bytes) -> None:
        self.store.put(self._source_key(source_id), data, "application/json")

    def delete_source(self, source_id: str) -> None:
        self.store.delete(self._source_key(source_id))

    def sources(self) -> dict[str, dict]:
        keys = self.store.list(f"{self.root}/sources/")
        return {key.rsplit("/", 1)[-1].removesuffix(".json"): json.loads(self.store.get(key)) for key in keys}

    def _record_key(self, kind: str, record_id: str) -> str:
        return f"{self.root}/drive/{_segment(kind)}/{_segment(record_id)}.json"

    def put_record(self, kind: str, record_id: str, data: bytes) -> None:
        self.store.put(self._record_key(kind, record_id), data, "application/json")

    def delete_record(self, kind: str, record_id: str) -> None:
        self.store.delete(self._record_key(kind, record_id))

    def records(self, kind: str) -> dict[str, dict]:
        keys = self.store.list(f"{self.root}/drive/{_segment(kind)}/")
        return {key.rsplit("/", 1)[-1].removesuffix(".json"): json.loads(self.store.get(key)) for key in keys}

    def originals(self) -> dict[str, datetime]:
        """Object key of every stored original and when it was uploaded."""
        return self.store.list_modified(f"{self.root}/blobs/sha256/")

    def referenced(self) -> set[str]:
        """Keys of the originals that a document version in the bucket needs (its version is the hash)."""
        keys = (key.split("/") for key in self.store.list(f"{self.root}/b/"))
        return {self.blob_key(parts[-2]) for parts in keys if parts[-1] == "meta.json"}

    def documents(self) -> list[Document]:
        """Every document version recorded in the bucket for this tenant."""
        keys = [k for k in self.store.list(f"{self.root}/b/") if k.endswith("/meta.json")]
        return [Document.model_validate_json(self.store.get(key)) for key in keys]
