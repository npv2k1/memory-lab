"""Write the Neo4j graph again from the files in DATA_DIR (``memory-lab rebuild-graph``)."""

import json
import sys
from collections.abc import Iterator

from memory_lab.core.config import Settings
from memory_lab.core.models import Chunk, EnrichmentArtifact, MemoryRecord
from memory_lab.memory.service import DEFAULT_BANK, bank_prefix
from memory_lab.storage.filesystem.store import FileStore
from memory_lab.storage.graph.store import Neo4jGraphStore

# Nodes written before banks have no tenant_id, so no query ever returns them.
UNSCOPED = "MATCH (n:MemoryRecord|Entity|Document|Chunk) WHERE n.tenant_id IS NULL "


def rebuild_graph(settings: Settings, *, dry_run: bool = False) -> dict[str, int]:
    """Upsert every live memory record and the latest runs of every document, then drop unscoped nodes.

    Safe to run again. The unscoped nodes stay when anything could not be written or nothing was found. ``dry_run`` only counts.
    """
    if not settings.neo4j_url:
        raise ValueError("NEO4J_URL is not set")

    def connect(tenant_id: str, bank_id: str = DEFAULT_BANK) -> Neo4jGraphStore:
        # No mirror: the files are the source here, and a failed write must not be hidden.
        return Neo4jGraphStore(
            settings.neo4j_url, settings.neo4j_user, settings.neo4j_password, settings.neo4j_database,
            tenant_id=tenant_id, bank_id=bank_id,
        )

    admin = connect(settings.default_tenant_id)
    found = admin._cypher([{"statement": UNSCOPED + "RETURN count(n)", "parameters": {}}])
    counts = {"records": 0, "runs": 0, "legacy_nodes": found["results"][0]["data"][0]["row"][0], "failed": 0}
    if not dry_run:
        admin._ensure_indexes()

    tenants = [(settings.default_tenant_id, settings.data_dir)] + [
        (path.name, path) for path in sorted(settings.data_dir.glob("tenants/*")) if path.is_dir()
    ]
    for tenant_id, root in tenants:
        store = FileStore(root)
        banks = [DEFAULT_BANK, *(path.parent.name for path in sorted(root.glob("memory/banks/*/bank.json")))]
        for bank_id in banks:
            graph = connect(tenant_id, bank_id)
            records = []
            for path in sorted(root.glob(f"{bank_prefix(bank_id)}/records/[!.]*.json")):
                try:
                    records.append(MemoryRecord.model_validate(json.loads(path.read_text())))
                except FileNotFoundError:  # deleted since the listing
                    continue
                except (OSError, ValueError) as exc:
                    print(f"{tenant_id}/{bank_id}: {path.name}: {exc}", file=sys.stderr)
                    counts["failed"] += 1
            # Oldest first, so that the newest record names an entity.
            for record in sorted(records, key=lambda item: (item.timestamp, item.id)):
                if record.deleted:
                    continue
                try:
                    if not dry_run:
                        graph.upsert_record(record)
                    counts["records"] += 1
                except Exception as exc:
                    print(f"{tenant_id}/{bank_id}: record {record.id}: {exc}", file=sys.stderr)
                    counts["failed"] += 1

        graph = connect(tenant_id)
        for run_id, document_id, version in _latest_runs(store):
            try:
                if not store.path(f"runs/{run_id}/enriched.json").exists():  # processed without enrichment
                    continue
                try:
                    doc = store.document(document_id, version)
                except FileNotFoundError:  # deleted document
                    continue
                if doc.status == "trashed":
                    continue
                chunks = [Chunk.model_validate(row) for row in store.get(f"runs/{run_id}/chunks.json")]
                enriched = EnrichmentArtifact.model_validate(store.get(f"runs/{run_id}/enriched.json"))
                if not dry_run:
                    graph.upsert_document(doc, run_id, chunks, enriched)
                counts["runs"] += 1
            except Exception as exc:
                print(f"{tenant_id}: run {run_id}: {exc}", file=sys.stderr)
                counts["failed"] += 1

    if counts["legacy_nodes"] and not (counts["records"] or counts["runs"] or counts["failed"]):
        # Most likely the wrong DATA_DIR: removing the old nodes would leave an empty graph.
        print(f"nothing to write in {settings.data_dir}: the old nodes are kept", file=sys.stderr)
        counts["failed"] += 1
    if not dry_run and not counts["failed"]:
        admin._cypher([{"statement": UNSCOPED + "DETACH DELETE n", "parameters": {}}])
    return counts


def _latest_runs(store: FileStore) -> Iterator[tuple[str, str, str]]:
    """(run id, document id, version): the newest completed run of each document version.

    One per embedding namespace, because search reads the runs of whichever namespace is active.
    """
    newest: dict[tuple[str, str, str], tuple[str, float, str]] = {}
    for path in store.path("runs").glob("*/manifest.json"):
        try:
            manifest = json.loads(path.read_text(encoding="utf-8"))
            mtime = path.stat().st_mtime
        except (OSError, ValueError):
            continue
        document_id, version = manifest.get("document_id"), manifest.get("version")
        if manifest.get("status") != "completed" or not document_id or not version:
            continue
        key = (document_id, version, str((manifest.get("config") or {}).get("embedding_namespace") or ""))
        stamp = str(manifest.get("completed_at") or manifest.get("updated_at") or "")
        candidate = (stamp, mtime, path.parent.name)
        newest[key] = max(candidate, newest.get(key, candidate))
    for (document_id, version, _), (_, _, run_id) in sorted(newest.items()):
        yield run_id, document_id, version
