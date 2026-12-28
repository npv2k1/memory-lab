"""Write the Neo4j graph again from the files in DATA_DIR (``memory-lab rebuild-graph``)."""

import json
import os
import sys
import time
from collections.abc import Iterator
from contextlib import nullcontext

from memory_lab.core.config import Settings
from memory_lab.core.models import Chunk, EnrichmentArtifact, MemoryRecord, Relation
from memory_lab.documents.enrichment.graph_extractor import GraphExtractor
from memory_lab.memory.service import DEFAULT_BANK, bank_prefix
from memory_lab.memory.strategies import MemoryRecordStore, _fact_keys, _moment, _with_validity
from memory_lab.memory.temporal import TemporalHierarchy
from memory_lab.storage.filesystem.store import FileStore
from memory_lab.storage.graph.store import FileGraphStore, Neo4jGraphStore

# Nodes written before banks have no tenant_id, so no query ever returns them.
UNSCOPED = "MATCH (n:MemoryRecord|Entity|Document|Chunk) WHERE n.tenant_id IS NULL "
# Entities the old rules made up, once nothing mentions them.
ORPHANS = "MATCH (e:Entity) WHERE e.tenant_id IN $tenants AND NOT (e)--() DELETE e"


def rebuild_graph(settings: Settings, *, dry_run: bool = False, reextract: bool = False) -> dict[str, int]:
    """Upsert every live memory record and the latest runs of every document, then drop unscoped nodes.

    ``reextract`` first applies the current rules to the stored memories and to the runs that used
    ``graph_extraction="rule"``, rewrites their files and each bank's graph.json, and drops entities
    nothing mentions any more. Results of a model are kept.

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
    if reextract:
        counts |= {"reextracted_records": 0, "reextracted_runs": 0}
    extractor = GraphExtractor("rule")  # never calls a model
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
            prefix = bank_prefix(bank_id)
            memories = MemoryRecordStore(store, prefix=prefix, bank_id=bank_id)
            failed_before = counts["failed"]
            # Held for the whole bank, so that a memory deleted meanwhile is not written back.
            with memories.write_lock() if reextract and not dry_run else nullcontext():
                records = []
                for path in sorted(root.glob(f"{prefix}/records/[!.]*.json")):
                    try:
                        records.append(MemoryRecord.model_validate(json.loads(path.read_text())))
                    except FileNotFoundError:  # deleted since the listing
                        continue
                    except (OSError, ValueError) as exc:
                        print(f"{tenant_id}/{bank_id}: {path.name}: {exc}", file=sys.stderr)
                        counts["failed"] += 1
                if reextract:
                    records = _reextract_records(memories, records, extractor, counts, dry_run=dry_run)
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
                # The graph.json mirror and the temporal summaries hold entities too.
                if (
                    reextract and not dry_run and counts["failed"] == failed_before
                    and (records or store.path(f"{prefix}/graph/graph.json").exists())
                ):
                    FileGraphStore(store, prefix=prefix).replace_records(memories.list)
                    TemporalHierarchy(store, prefix=prefix).refresh(memories)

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
                redone = False
                with store.lock(run_id) if reextract and not dry_run else nullcontext():
                    chunks = [Chunk.model_validate(row) for row in store.get(f"runs/{run_id}/chunks.json")]
                    enriched = EnrichmentArtifact.model_validate(store.get(f"runs/{run_id}/enriched.json"))
                    if reextract:
                        enriched, redone = _reextract_run(store, run_id, chunks, enriched, extractor, dry_run=dry_run)
                    if not dry_run:
                        graph.upsert_document(doc, run_id, chunks, enriched)
                        if redone:
                            graph.retype_entities(doc.bank_id, enriched.entities)
                counts["runs"] += 1
                if redone:
                    counts["reextracted_runs"] += 1
            except Exception as exc:
                print(f"{tenant_id}: run {run_id}: {exc}", file=sys.stderr)
                counts["failed"] += 1

    if counts["legacy_nodes"] and not (counts["records"] or counts["runs"] or counts["failed"]):
        # Most likely the wrong DATA_DIR: removing the old nodes would leave an empty graph.
        print(f"nothing to write in {settings.data_dir}: the old nodes are kept", file=sys.stderr)
        counts["failed"] += 1
    if not dry_run and not counts["failed"]:
        admin._cypher([{"statement": UNSCOPED + "DETACH DELETE n", "parameters": {}}])
        if reextract and (counts["records"] or counts["runs"]):
            tenant_ids = [tenant_id for tenant_id, _ in tenants]
            admin._cypher([{"statement": ORPHANS, "parameters": {"tenants": tenant_ids}}])
    return counts


def _from_model(relations: list[Relation]) -> bool:
    return any(relation.source != "rule" for relation in relations)


def _reextract_records(
    memories: MemoryRecordStore,
    records: list[MemoryRecord],
    extractor: GraphExtractor,
    counts: dict[str, int],
    *,
    dry_run: bool,
) -> list[MemoryRecord]:
    """The bank's live records with the facts the current rules give, saved when they changed."""
    stored = {record.id: record for record in records if not record.deleted}
    current = dict(stored)
    for record in stored.values():
        if _from_model(record.relations):
            continue
        try:
            entities, relations, _, _ = extractor.extract_text(
                record.content, evidence_id=record.id, reference_timestamp=record.timestamp
            )
            if _moment(record.timestamp):
                relations = [r.model_copy(update={"valid_at": record.timestamp}) for r in relations]
            current[record.id] = record.model_copy(update={"entities": entities, "relations": relations})
            counts["reextracted_records"] += 1
        except Exception as exc:
            print(f"{memories.prefix}: record {record.id}: {exc}", file=sys.stderr)
            counts["failed"] += 1
    keys = {key for record in current.values() for key in _fact_keys(record.relations)}
    current.update({record.id: record for record in _with_validity(current.values(), keys)})

    changed = [record for record in current.values() if record != stored[record.id]]
    if changed and not dry_run:
        for record in changed:
            memories.save(record)
        # A running API notices changes by the directory's time, which the kernel advances in steps of
        # a few ms: touch it a step later, in case the API listed the records between two of the writes.
        time.sleep(0.05)
        os.utime(memories.store.path(f"{memories.prefix}/records"))
    return list(current.values())


def _reextract_run(
    store: FileStore,
    run_id: str,
    chunks: list[Chunk],
    enriched: EnrichmentArtifact,
    extractor: GraphExtractor,
    *,
    dry_run: bool,
) -> tuple[EnrichmentArtifact, bool]:
    """(the run's enrichment, whether the current rules made it); ``enriched.json`` is saved when it changed.

    Temporal anchors and keywords are kept: "today" means the day the document was processed.
    """
    manifest_path = store.path(f"runs/{run_id}/manifest.json")
    manifest = store.get(f"runs/{run_id}/manifest.json")
    mode = (manifest.get("config") or {}).get("graph_extraction") or "rule"
    relations = [*enriched.relations, *(r for chunk in enriched.chunks for r in chunk.relations)]
    if mode != "rule" or _from_model(relations):
        return enriched, False

    found = extractor.extract_chunks(
        chunks, pipeline_run_id=enriched.pipeline_run_id, document_id=enriched.document_id, version=enriched.version
    )
    kept = {chunk.chunk_id: {"temporal": chunk.temporal, "keywords": chunk.keywords} for chunk in enriched.chunks}
    found = found.model_copy(
        update={
            "chunks": [chunk.model_copy(update=kept.get(chunk.chunk_id, {})) for chunk in found.chunks],
            "temporal": enriched.temporal,
        }
    )
    if not dry_run:
        if found != enriched:
            store.put(f"runs/{run_id}/enriched.json", found.model_dump())
        summary = {
            "entity_count": len(found.entities),
            "relation_count": len(found.relations),
            "temporal_count": len(found.temporal),
        }
        if manifest.get("enrichment_summary") not in (None, summary):
            # The file time orders runs completed within the same second (``_latest_runs``).
            before = manifest_path.stat()
            store.put(f"runs/{run_id}/manifest.json", {**manifest, "enrichment_summary": summary})
            os.utime(manifest_path, ns=(before.st_atime_ns, before.st_mtime_ns))
    return found, True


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
