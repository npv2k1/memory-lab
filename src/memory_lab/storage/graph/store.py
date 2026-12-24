from collections import Counter, defaultdict
from typing import Any
import httpx
from memory_lab.core.config import Settings
from memory_lab.core.models import Chunk, Document, EnrichmentArtifact, MemoryRecord
from memory_lab.documents.enrichment.extractor import fold_ascii, normalize_name
from memory_lab.storage.filesystem.store import FileStore


CHUNK_FILTERS = ("run_id", "document_id", "version")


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
                    }
                )
            self._save(data)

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
        nodes: dict[str, dict[str, Any]] = data["nodes"]
        edges: list[dict[str, Any]] = data["edges"]
        if not nodes or not entities:
            return []

        query_norms: set[str] = set()
        query_folded: set[str] = set()
        for raw in entities:
            norm = normalize_name(raw)
            if norm:
                query_norms.add(norm)
                query_folded.add(fold_ascii(norm))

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

        ranked = sorted(scores.items(), key=lambda item: (-item[1], item[0]))
        return [(rid, round(score, 6)) for rid, score in ranked[:limit]]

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
                    "MATCH ()-[r:RELATED {tenant_id: $tenant_id, bank_id: $bank_id}]->() DELETE r",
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
        """Replace the chunks of one pipeline run."""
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
            {"chunk_id": chunk.chunk_id, "id": entity.normalized_name, "name": entity.name, "type": entity.type}
            for chunk in enriched.chunks
            for entity in chunk.entities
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
                        "ON CREATE SET e.name = row.name, e.type = row.type "
                        "MERGE (c)-[:MENTIONS]->(e)"
                    ),
                    "parameters": {**scope, "mentions": mentions},
                },
            ]
        )

    def delete_chunks(self, **filters: str) -> None:
        """Remove the chunks matching run_id, document_id or version, then nodes nothing points to."""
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
        if self.mirror:
            self.mirror.upsert_record(record)
        stmts: list[dict[str, Any]] = [
            {
                "statement": (
                    "MERGE (m:MemoryRecord {id: $id, tenant_id: $tenant_id, bank_id: $bank_id}) "
                    "SET m.session_id = $session_id, m.timestamp = $ts"
                ),
                "parameters": {
                    "id": record.id,
                    "session_id": record.session_id,
                    "ts": record.timestamp,
                    **self._scope(),
                },
            }
        ]
        for entity in record.entities:
            stmts.append(
                {
                    "statement": (
                        "MERGE (e:Entity {id: $eid, tenant_id: $tenant_id, bank_id: $bank_id}) "
                        "SET e.name = $name, e.type = $etype "
                        "WITH e MATCH (m:MemoryRecord {id: $mid, tenant_id: $tenant_id, bank_id: $bank_id}) "
                        "MERGE (m)-[:MENTIONS]->(e)"
                    ),
                    "parameters": {
                        "eid": entity.normalized_name,
                        "name": entity.name,
                        "etype": entity.type,
                        "mid": record.id,
                        **self._scope(),
                    },
                }
            )
        for rel in record.relations:
            stmts.append(
                {
                    "statement": (
                        "MERGE (s:Entity {id: $subj, tenant_id: $tenant_id, bank_id: $bank_id}) "
                        "MERGE (o:Entity {id: $obj, tenant_id: $tenant_id, bank_id: $bank_id}) "
                        "MERGE (s)-[r:RELATED {predicate: $pred, record_id: $mid, "
                        "tenant_id: $tenant_id, bank_id: $bank_id}]->(o) "
                        "SET r.confidence = $conf"
                    ),
                    "parameters": {
                        "subj": normalize_name(rel.subject),
                        "obj": normalize_name(rel.object),
                        "pred": rel.predicate,
                        "mid": record.id,
                        "conf": rel.confidence,
                        **self._scope(),
                    },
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
        norms = [normalize_name(e) for e in entities if e.strip()]
        if not norms:
            return []
        try:
            payload = self._cypher(
                [
                    {
                        "statement": (
                            "MATCH (m:MemoryRecord {tenant_id: $tenant_id, bank_id: $bank_id})"
                            "-[:MENTIONS]->(e:Entity {tenant_id: $tenant_id, bank_id: $bank_id}) "
                            "WHERE e.id IN $entities "
                            "RETURN m.id AS id, count(DISTINCT e) * 1.0 AS score "
                            "ORDER BY score DESC LIMIT $limit"
                        ),
                        "parameters": {"entities": norms, "limit": limit, **self._scope()},
                    }
                ]
            )
            rows = payload["results"][0]["data"]
            return [(row["row"][0], float(row["row"][1])) for row in rows]
        except Exception:
            if self.mirror:
                return self.mirror.query_by_entities(entities, limit=limit, predicates=predicates)
            raise

    def snapshot(self, entity: str | None = None) -> dict[str, Any]:
        if self.mirror:
            return self.mirror.snapshot(entity=entity)
        return {"nodes": [], "edges": [], "node_count": 0, "edge_count": 0}
