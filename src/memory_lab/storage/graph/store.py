from collections import Counter, defaultdict
from collections.abc import Callable, Iterable
from typing import Any
import httpx
from memory_lab.core.config import Settings
from memory_lab.core.models import Chunk, Document, Entity, EnrichmentArtifact, MemoryRecord, Relation
from memory_lab.documents.enrichment.extractor import fold_ascii, normalize_name
from memory_lab.storage.filesystem.store import FileStore


CHUNK_FILTERS = ("run_id", "document_id", "version")
# Bounds on what one Neo4j memory query fetches; a larger neighbourhood is cut off.
MAX_MATCHED_ENTITIES = 500
MAX_EDGES = 5000
MAX_RECORDS_PER_ENTITY = 1000


def build_graph_store(settings: Settings, store: FileStore, tenant_id: str) -> "FileGraphStore | Neo4jGraphStore":
    """The tenant's graph of memories and document chunks: Neo4j when NEO4J_URL is set, else files."""
    files = FileGraphStore(store)
    if not settings.neo4j_url:
        return files
    return Neo4jGraphStore(
        settings.neo4j_url,
        settings.neo4j_user,
        settings.neo4j_password,
        settings.neo4j_database,
        mirror=files,
        tenant_id=tenant_id,
    )


def _query_names(entities: list[str]) -> tuple[set[str], set[str]]:
    """The queried names, normalized and then also without accents."""
    norms = {norm for norm in (normalize_name(raw) for raw in entities) if norm}
    return norms, {fold_ascii(norm) for norm in norms}


def rank_records(
    nodes: dict[str, dict[str, Any]],
    edges: list[dict[str, Any]],
    entities: list[str],
    *,
    predicates: list[str] | None = None,
    limit: int = 10,
) -> list[tuple[str, float]]:
    """(record id, score) for the records around the queried entities, best first.

    Both stores rank with this. ``nodes`` maps an entity id to its ``record_ids`` and ``edges`` holds the
    memory relations; both need to cover only two hops around the matching entities. A relation with
    ``invalid_at`` no longer holds, so it counts for nothing.
    """
    if not nodes or not entities:
        return []
    query_norms, query_folded = _query_names(entities)

    matched_nodes: dict[str, float] = {}
    for node_id in nodes:
        node_folded = fold_ascii(node_id)
        if node_id in query_norms or node_folded in query_folded:
            matched_nodes[node_id] = 1.0
        elif any(
            (q in node_id or node_id in q or q in node_folded or node_folded in q)
            for q in query_folded
            if len(q) >= 3 and len(node_folded) >= 3
        ):
            matched_nodes[node_id] = 0.75

    if not matched_nodes:
        return []

    edges = [edge for edge in edges if not edge.get("invalid_at")]
    pred_set = set(predicates or [])
    scores: dict[str, float] = defaultdict(float)

    # 1-hop direct entity matches
    for node_id, match_weight in matched_nodes.items():
        for record_id in nodes[node_id].get("record_ids", []):
            scores[record_id] += 1.0 * match_weight

    # 1-hop & 2-hop graph neighbor expansion through edges
    neighbor_weights: dict[str, float] = defaultdict(float)
    for edge in edges:
        subj, obj = edge["subject"], edge["object"]
        pred = edge.get("predicate", "")
        is_explicit = pred != "co_occurs_with"
        base_weight = 0.85 if is_explicit else 0.35
        if pred_set and pred in pred_set:
            base_weight += 0.9
        conf = float(edge.get("confidence", 1.0))

        if subj in matched_nodes:
            edge_score = base_weight * conf * matched_nodes[subj]
            scores[edge["record_id"]] += edge_score
            neighbor_weights[obj] = max(neighbor_weights[obj], edge_score)
        if obj in matched_nodes:
            edge_score = base_weight * conf * matched_nodes[obj]
            scores[edge["record_id"]] += edge_score
            neighbor_weights[subj] = max(neighbor_weights[subj], edge_score)

    # Pull 2-hop records attached to neighbor nodes & neighbor edges (for multi-hop queries like Bob -> Alice -> Project)
    hop2_nodes = {nid: w for nid, w in neighbor_weights.items() if nid not in matched_nodes}
    for neighbor_id, weight in hop2_nodes.items():
        neighbor = nodes.get(neighbor_id)
        if not neighbor:
            continue
        for record_id in neighbor.get("record_ids", []):
            scores[record_id] += 0.45 * weight

    for edge in edges:
        subj, obj = edge["subject"], edge["object"]
        pred = edge.get("predicate", "")
        if pred == "co_occurs_with":
            continue
        hop2_w = max(hop2_nodes.get(subj, 0.0), hop2_nodes.get(obj, 0.0))
        if hop2_w > 0.0:
            bonus = 0.7 if (pred_set and pred in pred_set) else 0.35
            scores[edge["record_id"]] += bonus * hop2_w * float(edge.get("confidence", 1.0))

    # Rounded before sorting: the order of addition must not decide ties.
    ranked = [(rid, round(score, 6)) for rid, score in scores.items()]
    return sorted(ranked, key=lambda item: (-item[1], item[0]))[:limit]


class FileGraphStore:
    """Filesystem-backed property graph for entities, relations, and memory record provenance."""

    def __init__(self, store: FileStore, *, prefix: str = "memory"):
        self.store = store
        self.prefix = prefix
        self._key = f"{prefix}/graph/graph.json"
        self._lock_name = f"{prefix.replace('/', '_')}_graph"

    def for_bank(self, bank_id: str, store: FileStore, prefix: str) -> "FileGraphStore":
        return FileGraphStore(store, prefix=prefix)

    def delete_bank(self) -> None:
        """Nothing to do: the bank directory (holding graph.json) is removed by the caller."""

    # Document chunks: ``runs/{run_id}/enriched.json`` already links each chunk to its entities.

    def upsert_document(self, doc: Document, run_id: str, chunks: list[Chunk], enriched: EnrichmentArtifact) -> None:
        """Nothing to do: the pipeline has written enriched.json."""

    def delete_chunks(self, **filters: str) -> None:
        """Nothing to do: enriched.json goes with its run."""

    def search_chunks(self, entities: list[str], run_ids: list[str], limit: int) -> list[tuple[str, float]]:
        """(chunk id, number of the given entities it mentions), best first."""
        wanted = {normalize_name(e) for e in entities}
        scores: dict[str, float] = {}
        for run_id in run_ids:
            key = f"runs/{run_id}/enriched.json"
            if not self.store.path(key).exists():
                continue
            for chunk in self.store.get(key)["chunks"]:
                matched = wanted & {e["normalized_name"] for e in chunk["entities"]}
                if matched:
                    scores[chunk["chunk_id"]] = float(len(matched))
        return sorted(scores.items(), key=lambda item: (-item[1], item[0]))[:limit]

    def _load(self) -> dict[str, Any]:
        if not self.store.path(self._key).exists():
            return {"nodes": {}, "edges": []}
        return self.store.get(self._key)

    def _save(self, data: dict[str, Any]) -> None:
        self.store.put(self._key, data)

    def upsert_record(self, record: MemoryRecord) -> None:
        with self.store.lock(self._lock_name):
            data = self._load()
            self._remove_record_unlocked(data, record.id)
            self._add_record_unlocked(data, record)
            self._save(data)

    def replace_records(self, records: Callable[[], Iterable[MemoryRecord]]) -> None:
        """Write graph.json anew from ``records()``, named and typed as Neo4j holds them after ``rebuild-graph``.

        ``records`` is called under the graph lock, so a memory stored meanwhile is not lost.
        """
        with self.store.lock(self._lock_name):
            data: dict[str, Any] = {"nodes": {}, "edges": []}
            for record in sorted(records(), key=lambda item: (item.timestamp, item.id)):
                self._add_record_unlocked(data, record)
                for entity in record.entities:  # the newest record names an entity
                    data["nodes"][entity.normalized_name].update(name=entity.name, type=entity.type)
            self._save(data)

    def _add_record_unlocked(self, data: dict[str, Any], record: MemoryRecord) -> None:
        nodes: dict[str, dict[str, Any]] = data["nodes"]
        edges: list[dict[str, Any]] = data["edges"]

        for entity in record.entities:
            key = entity.normalized_name
            node = nodes.setdefault(
                key,
                {"id": key, "name": entity.name, "type": entity.type, "record_ids": []},
            )
            if entity.type != "concept" and node.get("type") == "concept":
                node["type"] = entity.type
            if record.id not in node["record_ids"]:
                node["record_ids"].append(record.id)

        for relation in record.relations:
            for endpoint in (relation.subject, relation.object):
                key = normalize_name(endpoint)
                node = nodes.setdefault(
                    key,
                    {"id": key, "name": endpoint, "type": "concept", "record_ids": []},
                )
                if record.id not in node["record_ids"]:
                    node["record_ids"].append(record.id)
            edges.append(
                {
                    "subject": normalize_name(relation.subject),
                    "predicate": relation.predicate,
                    "object": normalize_name(relation.object),
                    "record_id": record.id,
                    "evidence_id": relation.evidence_id or record.id,
                    "confidence": relation.confidence,
                    "evidence": relation.evidence,
                    "source": relation.source,
                    "valid_at": relation.valid_at,
                    "invalid_at": relation.invalid_at,
                }
            )

    def _remove_record_unlocked(self, data: dict[str, Any], record_id: str) -> None:
        data["edges"] = [edge for edge in data["edges"] if edge.get("record_id") != record_id]
        to_delete: list[str] = []
        for node_id, node in data["nodes"].items():
            node["record_ids"] = [rid for rid in node.get("record_ids", []) if rid != record_id]
            if not node["record_ids"]:
                to_delete.append(node_id)
        for node_id in to_delete:
            del data["nodes"][node_id]

    def delete_record(self, record_id: str) -> None:
        with self.store.lock(self._lock_name):
            data = self._load()
            self._remove_record_unlocked(data, record_id)
            self._save(data)

    def query_by_entities(
        self,
        entities: list[str],
        limit: int = 10,
        *,
        predicates: list[str] | None = None,
    ) -> list[tuple[str, float]]:
        data = self._load()
        return rank_records(data["nodes"], data["edges"], entities, predicates=predicates, limit=limit)

    def snapshot(self, entity: str | None = None) -> dict[str, Any]:
        data = self._load()
        nodes = data["nodes"]
        edges = data["edges"]
        if entity:
            target = normalize_name(entity)
            target_folded = fold_ascii(target)
            matched_targets = {
                nid for nid in nodes
                if nid == target or fold_ascii(nid) == target_folded
            }
            if not matched_targets:
                matched_targets = {target}
            matched_edges = [
                e for e in edges
                if e["subject"] in matched_targets or e["object"] in matched_targets
            ]
            related_ids = set(matched_targets)
            for e in matched_edges:
                related_ids.add(e["subject"])
                related_ids.add(e["object"])
            sub_nodes = [nodes[nid] for nid in sorted(related_ids) if nid in nodes]
            return {
                "entity": target,
                "nodes": sub_nodes,
                "edges": matched_edges,
                "node_count": len(sub_nodes),
                "edge_count": len(matched_edges),
            }

        degree = Counter()
        for e in edges:
            degree[e["subject"]] += 1
            degree[e["object"]] += 1
        node_list = [
            {**node, "degree": degree.get(nid, 0)}
            for nid, node in sorted(nodes.items())
        ]
        return {
            "nodes": node_list,
            "edges": edges,
            "node_count": len(node_list),
            "edge_count": len(edges),
        }


def _relation_row(relation: Relation) -> dict[str, Any]:
    """A relation as Cypher parameters: the ends, the predicate and the other relationship properties."""
    subject, obj = normalize_name(relation.subject), normalize_name(relation.object)
    return {
        "subject": subject,
        "subject_name": relation.subject,
        "subject_folded": fold_ascii(subject),
        "object": obj,
        "object_name": relation.object,
        "object_folded": fold_ascii(obj),
        "predicate": relation.predicate,
        "properties": relation.model_dump(
            include={"confidence", "evidence_id", "evidence", "source", "valid_at", "invalid_at"}
        ),
    }


class Neo4jGraphStore:
    """Optional Neo4j HTTP Query API adapter backed by a FileGraphStore mirror."""

    def __init__(
        self,
        url: str,
        user: str,
        password: str,
        database: str = "neo4j",
        *,
        mirror: FileGraphStore | None = None,
        tenant_id: str = "default",
        bank_id: str = "default",
    ):
        self.url = url.rstrip("/")
        self.auth = (user, password)
        self.database = database
        self.mirror = mirror
        # Every node and relationship carries (tenant_id, bank_id) and every MERGE/MATCH is
        # keyed on them, so tenants and banks never share Entity nodes or see each other's ids.
        self.tenant_id = tenant_id
        self.bank_id = bank_id
        self._user = user
        self._password = password
        self._indexed = False

    def _scope(self) -> dict[str, str]:
        return {"tenant_id": self.tenant_id, "bank_id": self.bank_id}

    def for_bank(self, bank_id: str, store: FileStore, prefix: str) -> "Neo4jGraphStore":
        return Neo4jGraphStore(
            self.url,
            self._user,
            self._password,
            self.database,
            mirror=FileGraphStore(store, prefix=prefix),
            tenant_id=self.tenant_id,
            bank_id=bank_id,
        )

    def delete_bank(self) -> None:
        """Remove the memories of this bank; documents can use the same bank and keep their nodes."""
        self._cypher(
            [
                {"statement": statement, "parameters": self._scope()}
                for statement in (
                    "MATCH (m:MemoryRecord {tenant_id: $tenant_id, bank_id: $bank_id}) DETACH DELETE m",
                    "MATCH ()-[r:RELATED {tenant_id: $tenant_id, bank_id: $bank_id}]->() "
                    "WHERE r.record_id IS NOT NULL DELETE r",
                    "MATCH (e:Entity {tenant_id: $tenant_id, bank_id: $bank_id}) WHERE NOT (e)--() DELETE e",
                )
            ]
        )

    # --- Document chunks: (:Document)-[:HAS_CHUNK]->(:Chunk)-[:MENTIONS]->(:Entity) ---------------

    def _ensure_indexes(self) -> None:
        if self._indexed:
            return
        # Schema changes cannot share a transaction with data.
        self._cypher(
            [
                {"statement": f"CREATE INDEX IF NOT EXISTS FOR (n:{label}) ON (n.{field})", "parameters": {}}
                for label, field in (("Document", "id"), ("Chunk", "id"), ("Chunk", "run_id"), ("Entity", "id"))
            ]
        )
        self._indexed = True

    def upsert_document(self, doc: Document, run_id: str, chunks: list[Chunk], enriched: EnrichmentArtifact) -> None:
        """Replace the chunks and relations of one pipeline run."""
        self._ensure_indexes()
        scope = {"tenant_id": self.tenant_id, "bank_id": doc.bank_id, "document_id": doc.id, "run_id": run_id}
        rows = [
            {
                "id": chunk.id,
                "page_start": chunk.page_start,
                "heading": chunk.heading_path[-1] if chunk.heading_path else None,
            }
            for chunk in chunks
        ]
        mentions = [
            {
                "chunk_id": chunk.chunk_id, "id": entity.normalized_name, "name": entity.name, "type": entity.type,
                "folded": fold_ascii(entity.normalized_name),
            }
            for chunk in enriched.chunks
            for entity in chunk.entities
        ]
        relations = [
            {**_relation_row(relation), "chunk_id": chunk.chunk_id}
            for chunk in enriched.chunks
            for relation in chunk.relations
        ]
        self._cypher(
            [
                {
                    "statement": (
                        "MATCH (c:Chunk {run_id: $run_id, tenant_id: $tenant_id, bank_id: $bank_id}) DETACH DELETE c"
                    ),
                    "parameters": scope,
                },
                {
                    "statement": (
                        "MATCH ()-[r:RELATED {run_id: $run_id, tenant_id: $tenant_id, bank_id: $bank_id}]->() DELETE r"
                    ),
                    "parameters": scope,
                },
                {
                    "statement": (
                        "MERGE (d:Document {id: $document_id, tenant_id: $tenant_id, bank_id: $bank_id}) "
                        "SET d.filename = $filename, d.source_uri = $source_uri "
                        "WITH d UNWIND $rows AS row "
                        "CREATE (d)-[:HAS_CHUNK]->(:Chunk {id: row.id, document_id: $document_id, version: $version, "
                        "run_id: $run_id, page_start: row.page_start, heading: row.heading, "
                        "tenant_id: $tenant_id, bank_id: $bank_id})"
                    ),
                    "parameters": {
                        **scope, "version": doc.version, "filename": doc.filename, "source_uri": doc.source_uri,
                        "rows": rows,
                    },
                },
                {
                    "statement": (
                        "UNWIND $mentions AS row "
                        "MATCH (c:Chunk {id: row.chunk_id, run_id: $run_id, tenant_id: $tenant_id, bank_id: $bank_id}) "
                        "MERGE (e:Entity {id: row.id, tenant_id: $tenant_id, bank_id: $bank_id}) "
                        "ON CREATE SET e.name = row.name, e.type = row.type, e.folded = row.folded "
                        "MERGE (c)-[:MENTIONS]->(e)"
                    ),
                    "parameters": {**scope, "mentions": mentions},
                },
                {
                    "statement": (
                        "UNWIND $relations AS row "
                        "MERGE (s:Entity {id: row.subject, tenant_id: $tenant_id, bank_id: $bank_id}) "
                        "ON CREATE SET s.name = row.subject_name, s.type = 'concept', s.folded = row.subject_folded "
                        "MERGE (o:Entity {id: row.object, tenant_id: $tenant_id, bank_id: $bank_id}) "
                        "ON CREATE SET o.name = row.object_name, o.type = 'concept', o.folded = row.object_folded "
                        "CREATE (s)-[r:RELATED {predicate: row.predicate, chunk_id: row.chunk_id, run_id: $run_id, "
                        "document_id: $document_id, version: $version, tenant_id: $tenant_id, bank_id: $bank_id}]->(o) "
                        "SET r += row.properties"
                    ),
                    "parameters": {**scope, "version": doc.version, "relations": relations},
                },
            ]
        )

    def retype_entities(self, bank_id: str, entities: list[Entity]) -> None:
        """Rename and retype entities only documents mention; ``upsert_document`` leaves an existing node as it is."""
        self._cypher(
            [
                {
                    "statement": (
                        "UNWIND $rows AS row "
                        "MATCH (e:Entity {id: row.id, tenant_id: $tenant_id, bank_id: $bank_id}) "
                        "WHERE NOT (e)<-[:MENTIONS]-(:MemoryRecord) SET e.name = row.name, e.type = row.type"
                    ),
                    "parameters": {
                        "tenant_id": self.tenant_id,
                        "bank_id": bank_id,
                        "rows": [{"id": e.normalized_name, "name": e.name, "type": e.type} for e in entities],
                    },
                }
            ]
        )

    def delete_chunks(self, **filters: str) -> None:
        """Remove the chunks and relations matching run_id, document_id or version, then nodes nothing points to."""
        if not filters or not filters.keys() <= set(CHUNK_FILTERS):
            raise ValueError(f"delete_chunks needs one of {', '.join(CHUNK_FILTERS)}")
        match = ", ".join(f"{name}: ${name}" for name in sorted(filters))
        scope = {"tenant_id": self.tenant_id}
        self._cypher(
            [
                {
                    "statement": f"MATCH (c:Chunk {{tenant_id: $tenant_id, {match}}}) DETACH DELETE c",
                    "parameters": {**scope, **filters},
                },
                {  # memory relations have none of these properties
                    "statement": f"MATCH ()-[r:RELATED {{tenant_id: $tenant_id, {match}}}]->() DELETE r",
                    "parameters": {**scope, **filters},
                },
                {
                    "statement": "MATCH (d:Document {tenant_id: $tenant_id}) WHERE NOT (d)--() DELETE d",
                    "parameters": scope,
                },
                {
                    "statement": "MATCH (e:Entity {tenant_id: $tenant_id}) WHERE NOT (e)--() DELETE e",
                    "parameters": scope,
                },
            ]
        )

    def search_chunks(self, entities: list[str], run_ids: list[str], limit: int) -> list[tuple[str, float]]:
        try:
            payload = self._cypher(
                [
                    {
                        "statement": (
                            "MATCH (c:Chunk {tenant_id: $tenant_id})-[:MENTIONS]->(e:Entity {tenant_id: $tenant_id}) "
                            "WHERE e.id IN $entities AND c.run_id IN $run_ids "
                            "RETURN c.id AS id, count(DISTINCT e.id) * 1.0 AS score ORDER BY score DESC, id LIMIT $limit"
                        ),
                        "parameters": {
                            "tenant_id": self.tenant_id,
                            "entities": sorted({normalize_name(e) for e in entities}),
                            "run_ids": run_ids,
                            "limit": limit,
                        },
                    }
                ]
            )
            return [(row["row"][0], float(row["row"][1])) for row in payload["results"][0]["data"]]
        except Exception:
            if self.mirror:
                return self.mirror.search_chunks(entities, run_ids, limit)
            raise

    def _cypher(self, statements: list[dict[str, Any]]) -> dict[str, Any]:
        endpoint = f"{self.url}/db/{self.database}/tx/commit"
        with httpx.Client(timeout=15, auth=self.auth) as client:
            response = client.post(endpoint, json={"statements": statements})
            response.raise_for_status()
            payload = response.json()
            if payload.get("errors"):
                raise RuntimeError(f"Neo4j error: {payload['errors']}")
            return payload

    def upsert_record(self, record: MemoryRecord) -> None:
        """Replace the record's node links and relations, in one transaction."""
        if self.mirror:
            self.mirror.upsert_record(record)
        scope = {"mid": record.id, **self._scope()}
        match_record = "MATCH (m:MemoryRecord {id: $mid, tenant_id: $tenant_id, bank_id: $bank_id}) "
        stmts: list[dict[str, Any]] = [
            {
                "statement": (
                    "MATCH ()-[r:RELATED {record_id: $mid, tenant_id: $tenant_id, bank_id: $bank_id}]->() DELETE r"
                ),
                "parameters": scope,
            },
            {"statement": match_record + "MATCH (m)-[x:MENTIONS]->() DELETE x", "parameters": scope},
            {
                "statement": (
                    "MERGE (m:MemoryRecord {id: $mid, tenant_id: $tenant_id, bank_id: $bank_id}) "
                    "SET m.session_id = $session_id, m.timestamp = $ts"
                ),
                "parameters": {"session_id": record.session_id, "ts": record.timestamp, **scope},
            },
        ]
        for entity in record.entities:
            stmts.append(
                {
                    "statement": (
                        "MERGE (e:Entity {id: $eid, tenant_id: $tenant_id, bank_id: $bank_id}) "
                        "SET e.name = $name, e.type = $etype, e.folded = $folded "
                        "WITH e " + match_record + "MERGE (m)-[:MENTIONS]->(e)"
                    ),
                    "parameters": {
                        "eid": entity.normalized_name,
                        "name": entity.name,
                        "etype": entity.type,
                        "folded": fold_ascii(entity.normalized_name),
                        **scope,
                    },
                }
            )
        for rel in record.relations:
            # The record also mentions both ends, as in FileGraphStore, even when they are not in its entities.
            stmts.append(
                {
                    "statement": (
                        "MERGE (s:Entity {id: $row.subject, tenant_id: $tenant_id, bank_id: $bank_id}) "
                        "ON CREATE SET s.name = $row.subject_name, s.type = 'concept', s.folded = $row.subject_folded "
                        "MERGE (o:Entity {id: $row.object, tenant_id: $tenant_id, bank_id: $bank_id}) "
                        "ON CREATE SET o.name = $row.object_name, o.type = 'concept', o.folded = $row.object_folded "
                        "CREATE (s)-[r:RELATED {predicate: $row.predicate, record_id: $mid, "
                        "tenant_id: $tenant_id, bank_id: $bank_id}]->(o) "
                        "SET r += $row.properties "
                        "WITH s, o " + match_record + "MERGE (m)-[:MENTIONS]->(s) MERGE (m)-[:MENTIONS]->(o)"
                    ),
                    "parameters": {"row": _relation_row(rel), **scope},
                }
            )
        self._cypher(stmts)

    def delete_record(self, record_id: str) -> None:
        if self.mirror:
            self.mirror.delete_record(record_id)
        self._cypher(
            [
                {
                    "statement": (
                        "MATCH (m:MemoryRecord {id: $id, tenant_id: $tenant_id, bank_id: $bank_id}) "
                        "DETACH DELETE m "
                        "WITH $id AS rid "
                        "MATCH ()-[r:RELATED {record_id: rid, tenant_id: $tenant_id, bank_id: $bank_id}]-() "
                        "DELETE r"
                    ),
                    "parameters": {"id": record_id, **self._scope()},
                }
            ]
        )

    def query_by_entities(
        self,
        entities: list[str],
        limit: int = 10,
        *,
        predicates: list[str] | None = None,
    ) -> list[tuple[str, float]]:
        norms, folded = _query_names(entities)
        if not norms:
            return []
        try:
            nodes, edges = self._neighbourhood(sorted(norms), sorted(folded))
        except Exception:
            if self.mirror:
                return self.mirror.query_by_entities(entities, limit=limit, predicates=predicates)
            raise
        return rank_records(nodes, edges, entities, predicates=predicates, limit=limit)

    def _rows(self, *statements: tuple[str, dict[str, Any]]) -> list[list[list[Any]]]:
        payload = self._cypher(
            [{"statement": text, "parameters": {**params, **self._scope()}} for text, params in statements]
        )
        return [[item["row"] for item in result["data"]] for result in payload["results"]]

    def _neighbourhood(
        self, norms: list[str], folded: list[str]
    ) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
        """The part of the memory graph ``rank_records`` needs: two hops around the matching entities.

        The name match here only has to include everything ``rank_records`` would match.
        """
        (rows,) = self._rows(
            (
                "MATCH (e:Entity {tenant_id: $tenant_id, bank_id: $bank_id}) "
                "WITH e, coalesce(e.folded, e.id) AS name "
                "WITH e, name, CASE WHEN e.id IN $norms OR name IN $folded THEN 0 ELSE 1 END AS partial "
                "WHERE (partial = 0 OR (size(name) >= 3 AND "
                "any(q IN $folded WHERE size(q) >= 3 AND (name CONTAINS q OR q CONTAINS name)))) "
                "AND (EXISTS { (e)<-[:MENTIONS]-(:MemoryRecord) } "
                "OR EXISTS { MATCH (e)-[r:RELATED]-() WHERE r.record_id IS NOT NULL }) "
                "RETURN e.id ORDER BY partial, e.id LIMIT $cap",
                {"norms": norms, "folded": folded, "cap": MAX_MATCHED_ENTITIES},
            )
        )
        matched = {row[0] for row in rows}
        if not matched:
            return {}, []

        adjacent = (
            "MATCH (e:Entity {tenant_id: $tenant_id, bank_id: $bank_id}) WHERE e.id IN $ids "
            "MATCH (e)-[r:RELATED {tenant_id: $tenant_id, bank_id: $bank_id}]-() "
            "WHERE r.record_id IS NOT NULL AND r.invalid_at IS NULL "
            "AND (NOT $explicit OR r.predicate <> 'co_occurs_with') "
            "WITH DISTINCT r "
            "RETURN elementId(r), startNode(r).id, endNode(r).id, r.predicate, r.record_id, r.confidence "
            "ORDER BY r.predicate = 'co_occurs_with', r.record_id DESC, elementId(r) LIMIT $cap"
        )
        (hop1,) = self._rows((adjacent, {"ids": sorted(matched), "explicit": False, "cap": MAX_EDGES}))
        neighbours = {node_id for row in hop1 for node_id in row[1:3]} - matched
        hop2, mentions = self._rows(
            (adjacent, {"ids": sorted(neighbours), "explicit": True, "cap": MAX_EDGES}),
            (
                "MATCH (e:Entity {tenant_id: $tenant_id, bank_id: $bank_id}) WHERE e.id IN $ids "
                "OPTIONAL MATCH (e)<-[:MENTIONS]-(m:MemoryRecord {tenant_id: $tenant_id, bank_id: $bank_id}) "
                "WITH e, m ORDER BY m.timestamp DESC, m.id "
                "RETURN e.id, collect(m.id)[..$cap]",
                {"ids": sorted(matched | neighbours), "cap": MAX_RECORDS_PER_ENTITY},
            ),
        )
        edges = {
            row[0]: {
                "subject": row[1], "object": row[2], "predicate": row[3], "record_id": row[4],
                "confidence": 1.0 if row[5] is None else row[5],
            }
            for row in [*hop1, *hop2]
        }
        return {node_id: {"record_ids": record_ids} for node_id, record_ids in mentions}, list(edges.values())

    def snapshot(self, entity: str | None = None) -> dict[str, Any]:
        if self.mirror:
            return self.mirror.snapshot(entity=entity)
        return {"nodes": [], "edges": [], "node_count": 0, "edge_count": 0}
