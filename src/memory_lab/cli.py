"""Maintenance commands: ``memory-lab migrate-blobs`` and ``reindex-catalog`` (S3), ``rebuild-graph`` (Neo4j)
and ``rebuild-photos`` (the Qdrant collection of image fingerprints)."""

import argparse
import gzip
import hashlib
import json
import sys
from pathlib import Path

from memory_lab.core.config import Settings
from memory_lab.core.contracts import BlobStore
from memory_lab.core.models import Document
from memory_lab.drive import photos
from memory_lab.enterprise.tenant_registry import tenant_blobs
from memory_lab.storage.blob import build_blob_store
from memory_lab.storage.filesystem.mime import sniff_mime
from memory_lab.storage.filesystem.folders import FolderStore
from memory_lab.storage.filesystem.store import FileStore
from memory_lab.storage.graph.rebuild import rebuild_graph
from memory_lab.storage.qdrant.index import QdrantIndex, create_qdrant_client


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
            if not path.exists() or _sha256(path) != doc.content_hash:
                print(f"{tenant_id}: {doc.filename} ({doc.id}): original missing or damaged", file=sys.stderr)
                counts["failed"] += 1
                continue
            with path.open("rb") as content:  # originals can be large: never read one whole
                mime_type = doc.mime_type or sniff_mime(doc.filename, content.read(1024 * 1024))
                content.seek(0)
                update = {"mime_type": mime_type, "size_bytes": path.stat().st_size}
                store.store_original(doc.model_copy(update=update), content)
            if delete_local:
                path.unlink()
            counts["migrated"] += 1
        FolderStore(store).copy_to_blobs()
    return counts


def _sha256(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def reindex_catalog(settings: Settings, blob_store: BlobStore) -> dict[str, int]:
    """Rebuild document metadata, Drive folders, web sources and finished runs in DATA_DIR from the bucket.

    Restored runs are marked ``invalidated``: processing the document again with the same config
    reuses the stored parse and chunks, and only embeds and indexes.
    """
    prefix = "/".join(p for p in (settings.s3_prefix.strip("/"), "t") if p) + "/"
    tenants = sorted({key.removeprefix(prefix).split("/", 1)[0] for key in blob_store.list(prefix)})
    counts = {"documents": 0, "runs": 0, "sources": 0, "folders": 0, "spaces": 0}
    for tenant_id in tenants:
        store = _open_store(settings, blob_store, tenant_id)
        assert store.blobs is not None
        for source_id, source in store.blobs.sources().items():
            if not store.path(f"sources/{source_id}.json").exists():
                store.put(f"sources/{source_id}.json", source)
                counts["sources"] += 1
        for name, restored in FolderStore(store).restore_from_blobs().items():
            counts[name] += restored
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


def rebuild_photos(settings: Settings) -> dict[str, int]:
    """Fill the image fingerprint collections from the records in DATA_DIR, without calling swift-ml."""
    client = create_qdrant_client(settings.qdrant_url)
    tenants = [settings.default_tenant_id, *(p.name for p in sorted(settings.data_dir.glob("tenants/*")) if p.is_dir())]
    counts = {"photos": 0}
    for tenant_id in tenants:
        default = tenant_id == settings.default_tenant_id
        store = FileStore(settings.data_dir if default else settings.data_dir / "tenants" / tenant_id)
        collection = settings.qdrant_collection if default else f"{settings.qdrant_collection}_t_{tenant_id}"
        counts["photos"] += photos.restore(store, QdrantIndex(client, collection), tenant_id)
    client.close()
    return counts


def main() -> None:
    parser = argparse.ArgumentParser(prog="memory-lab", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    migrate = commands.add_parser("migrate-blobs", help="upload local originals to S3")
    migrate.add_argument("--delete-local", action="store_true", help="remove each local original once it is in S3")
    commands.add_parser("reindex-catalog", help="rebuild local metadata and runs from S3")
    rebuild = commands.add_parser("rebuild-graph", help="write the Neo4j graph again from DATA_DIR")
    rebuild.add_argument("--dry-run", action="store_true", help="only count what would be written and removed")
    rebuild.add_argument(
        "--reextract",
        action="store_true",
        help="first apply the current extraction rules to stored memories and rule-mode documents (no model calls); "
        "results of a model are kept. The API needs no stop or restart, it re-reads changed files, but it must "
        "already run this version; storing memories waits while a bank is rewritten",
    )
    commands.add_parser("rebuild-photos", help="fill the image fingerprint collections again from DATA_DIR")
    args = parser.parse_args()

    settings = Settings()
    if args.command == "rebuild-graph":
        if not settings.neo4j_url:
            parser.error("Neo4j is not configured: set NEO4J_URL")
        counts = rebuild_graph(settings, dry_run=args.dry_run, reextract=args.reextract)
    elif args.command == "rebuild-photos":
        counts = rebuild_photos(settings)
    else:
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
