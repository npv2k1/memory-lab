"""Maintenance commands for S3-backed documents: ``memory-lab migrate-blobs`` and ``reindex-catalog``."""

import argparse
import gzip
import io
import json
import sys

from memory_lab.core.config import Settings
from memory_lab.core.contracts import BlobStore
from memory_lab.core.models import Document
from memory_lab.enterprise.tenant_registry import tenant_blobs
from memory_lab.storage.blob import build_blob_store
from memory_lab.storage.filesystem.mime import sniff_mime
from memory_lab.storage.filesystem.store import FileStore, digest


def _open_store(settings: Settings, blob_store: BlobStore, tenant_id: str) -> FileStore:
    root = settings.data_dir
    if tenant_id != settings.default_tenant_id:
        root = root / "tenants" / tenant_id
    return FileStore(root, tenant_blobs(settings, blob_store, tenant_id))


def migrate_blobs(settings: Settings, blob_store: BlobStore, *, delete_local: bool = False) -> dict[str, int]:
    """Upload originals that are only on disk. Safe to run again: finished documents are skipped."""
    tenants = [settings.default_tenant_id, *(p.name for p in sorted(settings.data_dir.glob("tenants/*")) if p.is_dir())]
    counts = {"migrated": 0, "skipped": 0, "failed": 0}
    for tenant_id in tenants:
        store = _open_store(settings, blob_store, tenant_id)
        for row in store.documents("all"):
            doc = Document.model_validate(row)
            path = store.raw_path(doc) if doc.storage_key is None else None
            if path is None:
                counts["skipped"] += 1
                continue
            if not path.exists() or digest(content := path.read_bytes()) != doc.content_hash:
                print(f"{tenant_id}: {doc.filename} ({doc.id}): original missing or damaged", file=sys.stderr)
                counts["failed"] += 1
                continue
            store.store_original(
                doc.model_copy(
                    update={
                        "mime_type": doc.mime_type or sniff_mime(doc.filename, content),
                        "size_bytes": len(content),
                    }
                ),
                io.BytesIO(content),
            )
            if delete_local:
                path.unlink()
            counts["migrated"] += 1
    return counts


def reindex_catalog(settings: Settings, blob_store: BlobStore) -> dict[str, int]:
    """Rebuild document metadata, web sources and finished runs in DATA_DIR from the bucket.

    Restored runs are marked ``invalidated``: processing the document again with the same config
    reuses the stored parse and chunks, and only embeds and indexes.
    """
    prefix = "/".join(p for p in (settings.s3_prefix.strip("/"), "t") if p) + "/"
    tenants = sorted({key.removeprefix(prefix).split("/", 1)[0] for key in blob_store.list(prefix)})
    counts = {"documents": 0, "runs": 0, "sources": 0}
    for tenant_id in tenants:
        store = _open_store(settings, blob_store, tenant_id)
        assert store.blobs is not None
        for source_id, source in store.blobs.sources().items():
            if not store.path(f"sources/{source_id}.json").exists():
                store.put(f"sources/{source_id}.json", source)
                counts["sources"] += 1
        for doc in store.blobs.documents():
            key = f"documents/{doc.id}/{doc.version}/metadata.json"
            if not store.path(key).exists():
                store.put(key, doc.model_dump())
                counts["documents"] += 1
            for manifest_key in blob_store.list(f"{store.blobs.version_prefix(doc)}/runs/"):
                if not manifest_key.endswith("/manifest.json"):
                    continue
                remote = manifest_key.removesuffix("/manifest.json")
                local = f"runs/{remote.rsplit('/', 1)[-1]}"
                if store.path(f"{local}/manifest.json").exists():
                    continue
                parsed = json.loads(gzip.decompress(blob_store.get(f"{remote}/parsed.json.gz")))
                lines = gzip.decompress(blob_store.get(f"{remote}/chunks.jsonl.gz")).decode().split("\n")
                manifest = json.loads(blob_store.get(manifest_key))
                store.put(f"{local}/parsed_blocks.json", parsed)
                store.put(f"{local}/chunks.json", [json.loads(line) for line in lines if line])
                store.put(
                    f"{local}/manifest.json",
                    {**manifest, "status": "invalidated", "stages": {**manifest["stages"], "index": "invalidated"}},
                )
                counts["runs"] += 1
    return counts


def main() -> None:
    parser = argparse.ArgumentParser(prog="memory-lab", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    migrate = commands.add_parser("migrate-blobs", help="upload local originals to S3")
    migrate.add_argument("--delete-local", action="store_true", help="remove each local original once it is in S3")
    commands.add_parser("reindex-catalog", help="rebuild local metadata and runs from S3")
    args = parser.parse_args()

    settings = Settings()
    blob_store = build_blob_store(settings)
    if blob_store is None:
        parser.error("S3 is not configured: set S3_ENDPOINT_URL, S3_BUCKET, S3_ACCESS_KEY and S3_SECRET_KEY")
    if args.command == "migrate-blobs":
        counts = migrate_blobs(settings, blob_store, delete_local=args.delete_local)
    else:
        counts = reindex_catalog(settings, blob_store)
    print(json.dumps(counts))
    sys.exit(1 if counts.get("failed") else 0)


if __name__ == "__main__":
    main()
