import json
import logging
import math
import os
import threading
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4
from memory_lab.core.contracts import EmbeddingProvider, GraphStore
from memory_lab.core.models import (
    InteractionTrace,
    MemoryRecord,
    MemorySearchHit,
    MemoryStrategyName,
    Relation,
)
from memory_lab.documents.enrichment.extractor import NonGenerativeExtractor, normalize_name, tokenize
from memory_lab.documents.enrichment.resolution import canonical_name
from memory_lab.memory.temporal import TemporalHierarchy, record_matches_bucket
from memory_lab.retrieval.fusion import reciprocal_rank_fusion
from memory_lab.retrieval.sparse import BM25Scorer
from memory_lab.storage.filesystem.store import FileStore, digest

logger = logging.getLogger(__name__)


def _cosine(a: list[float], b: list[float]) -> float:
    if len(a) != len(b) or not a:
        return 0.0
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


def _build_summary(text: str, max_len: int = 180) -> str:
    clean = " ".join(text.split())
    if len(clean) <= max_len:
        return clean
    return clean[: max_len - 1].rstrip() + "…"


def memory_namespace(embedding_identity: str, bank_id: str = "default") -> str:
    """Vector namespace for a bank; the default bank keeps the pre-bank namespace."""
    base = f"mem_{digest(embedding_identity.encode())[:16]}"
    return base if bank_id == "default" else f"{base}_b_{bank_id}"


# A subject has one object at a time for these; any other predicate can hold many.
SINGLE_VALUED_PREDICATES = frozenset({"works_at", "reports_to", "deployed_on"})

FactKey = tuple[str, str]  # (subject, predicate)


def _fact_keys(relations: list[Relation]) -> set[FactKey]:
    return {(canonical_name(r.subject), r.predicate) for r in relations if r.predicate in SINGLE_VALUED_PREDICATES}


def _moment(timestamp: str) -> datetime | None:
    try:
        moment = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def _with_validity(records: Iterable[MemoryRecord], keys: set[FactKey]) -> list[MemoryRecord]:
    """The records whose ``valid_at``/``invalid_at`` change for the facts ``keys``.

    A fact holds until the earliest later memory that names another object for it. Everything is
    derived from the memories given, so it does not matter in which order they were stored, and
    removing one gives back what it had replaced. A memory without a readable time is left alone.
    """
    dated = [(record, moment) for record in records if (moment := _moment(record.timestamp))]
    stated: dict[FactKey, list[tuple[datetime, str, str]]] = {}  # key -> (when, object, timestamp)
    for record, moment in dated:
        for r in record.relations:
            key = (canonical_name(r.subject), r.predicate)
            if key in keys:
                stated.setdefault(key, []).append((moment, canonical_name(r.object), record.timestamp))

    changed: list[MemoryRecord] = []
    for record, moment in dated:
        relations: list[Relation] = []
        for r in record.relations:
            key = (canonical_name(r.subject), r.predicate)
            if key in keys:
                obj = canonical_name(r.object)
                later = [(when, ts) for when, other, ts in stated[key] if when > moment and other != obj]
                r = r.model_copy(update={"valid_at": r.valid_at or record.timestamp,
                                         "invalid_at": min(later)[1] if later else None})
            relations.append(r)
        if relations != record.relations:
            changed.append(record.model_copy(update={"relations": relations}))
    return changed


class MemoryRecordStore:
    """Filesystem source-of-truth repository for MemoryRecord artifacts.

    Records are cached in process memory so that search does not re-read and re-parse every
    record file on each call. The cache stays coherent with writes from other processes
    (API, worker) sharing the same directory: each read stats the records directory and only
    re-parses files whose ``(mtime_ns, size)`` changed, dropping files that disappeared.
    Cached records are shared objects; callers must treat them as read-only.
    """

    def __init__(self, store: FileStore, *, prefix: str = "memory", bank_id: str = "default"):
        self.store = store
        self.prefix = prefix
        self.bank_id = bank_id
        self._lock = threading.RLock()
        self._records: dict[str, MemoryRecord] = {}
        self._stats: dict[str, tuple[int, int]] = {}
        self._dir_signature: tuple[int, int] | None = None
        self._sorted: list[MemoryRecord] | None = None

    def _key(self, memory_id: str) -> str:
        return f"{self.prefix}/records/{memory_id}.json"

    @property
    def _dir(self) -> Path:
        return self.store.path(f"{self.prefix}/records")

    def _signature(self) -> tuple[int, int] | None:
        try:
            st = os.stat(self._dir)
        except FileNotFoundError:
            return None
        return (st.st_mtime_ns, st.st_ino)

    def _refresh(self) -> None:
        """Bring the cache in line with the directory, parsing only changed files."""
        signature = self._signature()
        if signature is not None and signature == self._dir_signature:
            return
        seen: set[str] = set()
        changed = False
        if signature is not None:
            with os.scandir(self._dir) as entries:
                for entry in entries:
                    name = entry.name
                    if not name.endswith(".json") or name.startswith("."):
                        continue
                    memory_id = name[: -len(".json")]
                    seen.add(memory_id)
                    try:
                        st = entry.stat()
                    except FileNotFoundError:
                        continue
                    stat_key = (st.st_mtime_ns, st.st_size)
                    if self._stats.get(memory_id) == stat_key and memory_id in self._records:
                        continue
                    try:
                        record = MemoryRecord.model_validate(json.loads(Path(entry.path).read_text()))
                    except (FileNotFoundError, json.JSONDecodeError):
                        continue
                    self._records[memory_id] = record
                    self._stats[memory_id] = stat_key
                    changed = True
        for memory_id in list(self._records):
            if memory_id not in seen:
                self._records.pop(memory_id, None)
                self._stats.pop(memory_id, None)
                changed = True
        self._dir_signature = signature
        if changed:
            self._sorted = None

    def _remember(self, record: MemoryRecord) -> None:
        try:
            st = self.store.path(self._key(record.id)).stat()
            self._stats[record.id] = (st.st_mtime_ns, st.st_size)
        except FileNotFoundError:
            self._stats.pop(record.id, None)
        self._records[record.id] = record
        self._sorted = None

    def invalidate(self) -> None:
        """Drop the cache; the next read reloads from disk."""
        with self._lock:
            self._records.clear()
            self._stats.clear()
            self._dir_signature = None
            self._sorted = None

    def save(self, record: MemoryRecord) -> MemoryRecord:
        with self._lock:
            self.store.put(self._key(record.id), record.model_dump())
            # Leave the directory signature alone so a concurrent write from another
            # process is still noticed on the next read; only this file's stat is trusted.
            self._remember(record)
        return record

    def get(self, memory_id: str, *, include_deleted: bool = False) -> MemoryRecord:
        with self._lock:
            self._refresh()
            record = self._records.get(memory_id)
            if record is None:
                # Fall back to disk for ids that appeared after the last directory scan.
                record = MemoryRecord.model_validate(self.store.get(self._key(memory_id)))
                self._remember(record)
        if record.deleted and not include_deleted:
            raise FileNotFoundError(f"Memory not found: {memory_id}")
        return record

    def list(
        self,
        *,
        include_deleted: bool = False,
        session_id: str | None = None,
        temporal_bucket: str | None = None,
    ) -> list[MemoryRecord]:
        with self._lock:
            self._refresh()
            if self._sorted is None:
                self._sorted = sorted(
                    self._records.values(), key=lambda item: (item.timestamp, item.id), reverse=True
                )
            ordered = self._sorted
        records: list[MemoryRecord] = []
        for record in ordered:
            if record.deleted and not include_deleted:
                continue
            if session_id and record.session_id != session_id:
                continue
            if temporal_bucket and not record_matches_bucket(record, temporal_bucket):
                continue
            records.append(record)
        return records

    def write_lock(self):
        """Held while stored records are rewritten, also against other processes. Not reentrant."""
        return self.store.lock(f"{self.prefix.replace('/', '_')}_records")

    def load(self, memory_id: str) -> MemoryRecord | None:
        """The record as it is on disk now, to rewrite it; None when it is gone."""
        try:
            return MemoryRecord.model_validate(self.store.get(self._key(memory_id)))
        except FileNotFoundError:
            return None

    def update(self, memory_id: str, changes: dict[str, Any]) -> MemoryRecord:
        """Change some fields of a record, keeping what others wrote to the rest meanwhile."""
        with self.write_lock():
            record = MemoryRecord.model_validate(self.store.get(self._key(memory_id)))
            return self.save(record.model_copy(update=changes))

    def mark_deleted(self, memory_id: str) -> bool:
        key = self._key(memory_id)
        with self.write_lock(), self._lock:
            if not self.store.path(key).exists():
                return False
            record = MemoryRecord.model_validate(self.store.get(key))
            if record.deleted:
                return False
            record.deleted = True
            self.save(record)
        return True


class _BaseMemoryStrategy:
    name: MemoryStrategyName

    def __init__(
        self,
        file_store: FileStore,
        records: MemoryRecordStore,
        extractor: NonGenerativeExtractor,
        graph: GraphStore,
        temporal: TemporalHierarchy,
        namespace: str,
    ):
        self.file_store = file_store
        self.records = records
        self.extractor = extractor
        self.graph = graph
        self.temporal = temporal
        self.namespace = namespace

    def _create_record(
        self,
        trace: InteractionTrace,
        *,
        tags: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> MemoryRecord:
        record_id = str(uuid4())
        entities, relations, temporal, keywords = self.extractor.extract_text(
            trace.content, evidence_id=record_id, reference_timestamp=trace.timestamp
        )
        if _moment(trace.timestamp):
            relations = [r.model_copy(update={"valid_at": r.valid_at or trace.timestamp}) for r in relations]
        record = MemoryRecord(
            id=record_id,
            strategy=self.name,
            namespace=self.namespace,
            content=trace.content,
            summary=_build_summary(trace.content),
            trace_ids=[trace.id],
            session_id=trace.session_id,
            role=trace.role,
            timestamp=trace.timestamp,
            entities=entities,
            relations=relations,
            temporal=temporal,
            keywords=keywords,
            hierarchy_level="raw",
            bank_id=self.records.bank_id,
            tags=list(tags or []),
            source_refs=list(trace.source_refs),
            metadata={**trace.metadata, **dict(metadata or {})},
        )
        self.records.save(record)
        if keys := _fact_keys(record.relations):
            record = self._revalidate(keys, new=record)
        else:
            self.graph.upsert_record(record)
        self.temporal.refresh(self.records)
        return record

    def _revalidate(self, keys: set[FactKey], *, new: MemoryRecord | None = None) -> MemoryRecord | None:
        """Recompute which of the bank's memories still hold the facts ``keys``; write records and graph.

        ``new`` is a record just saved, put in the graph even if unchanged; returns its stored form.
        The graph is written under the lock too, so a slower store cannot put back what a later one ended.
        """
        with self.records.write_lock():
            # The cache finds the records that matter; only those are read again from disk.
            related = {r.id for r in self.records.list() if keys & _fact_keys(r.relations)}
            if new is not None:
                related.add(new.id)
            current = {i: record for i in related if (record := self.records.load(i)) and not record.deleted}
            write = {record.id: record for record in _with_validity(current.values(), keys)}
            for record in write.values():
                self.records.save(record)
            if new is not None and new.id in current:
                new = write.setdefault(new.id, current[new.id])
            for record in write.values():
                self.graph.upsert_record(record)
        return new

    def get(self, memory_id: str) -> MemoryRecord:
        return self.records.get(memory_id)

    def delete(self, memory_id: str) -> bool:
        deleted = self.records.mark_deleted(memory_id)
        if deleted:
            self.graph.delete_record(memory_id)
            removed = self.records.load(memory_id)
            if removed and (keys := _fact_keys(removed.relations)):
                self._revalidate(keys)  # what it had replaced holds again
            self.temporal.refresh(self.records)
        return deleted


class VectorMemory(_BaseMemoryStrategy):
    """Dense embedding memory backed by filesystem vector cache and Qdrant (with cosine fallback)."""

    name: MemoryStrategyName = "vector"

    def __init__(
        self,
        file_store: FileStore,
        records: MemoryRecordStore,
        extractor: NonGenerativeExtractor,
        graph: GraphStore,
        temporal: TemporalHierarchy,
        embedding: EmbeddingProvider,
        index: Any,
        embedding_identity: str,
    ):
        self.memory_namespace = memory_namespace(embedding_identity, records.bank_id)
        super().__init__(file_store, records, extractor, graph, temporal, self.memory_namespace)
        self.embedding = embedding
        self.index = index
        # Vectors are immutable per (namespace, record id), so they are safe to cache.
        self._vector_cache: dict[str, list[float]] = {}

    def _vector_key(self, record_id: str) -> str:
        return f"{self.records.prefix}/vectors/{self.memory_namespace}/{record_id}.json"

    def _cached_vector(self, record_id: str) -> list[float] | None:
        key = self._vector_key(record_id)
        vector = self._vector_cache.get(key)
        if vector is None:
            try:
                vector = self.file_store.get(key)
            except FileNotFoundError:
                return None
            self._vector_cache[key] = vector
        return vector

    def index_record(self, record: MemoryRecord) -> list[float]:
        key = self._vector_key(record.id)
        vector = self._cached_vector(record.id)
        if vector is None:
            vector = self.embedding.embed([record.content])[0]
            self.file_store.put(key, vector)
            self._vector_cache[key] = vector
        if self.index is not None and hasattr(self.index, "upsert_points"):
            payload = {
                "record_id": record.id,
                "bank_id": record.bank_id,
                "session_id": record.session_id,
                "strategy": record.strategy,
                "timestamp": record.timestamp,
            }
            self.index.upsert_points([record.id], [vector], [payload], self.memory_namespace)
        return vector

    def store(
        self,
        trace: InteractionTrace,
        *,
        tags: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> MemoryRecord:
        record = self._create_record(trace, tags=tags, metadata=metadata)
        self.index_record(record)
        return record

    def search_scored(
        self,
        query: str,
        *,
        limit: int = 5,
        session_id: str | None = None,
        temporal_bucket: str | None = None,
    ) -> list[tuple[MemoryRecord, float]]:
        query_vector = self.embedding.embed([query])[0]
        filters = {"session_id": session_id} if session_id else None

        candidates: list[tuple[str, float]] = []
        if self.index is not None and hasattr(self.index, "search_points"):
            hits = self.index.search_points(
                query_vector, max(limit * 4, 20), self.memory_namespace, filters=filters
            )
            candidates = [(pid, score) for pid, score, _payload in hits]
        else:
            # Filesystem cosine fallback when no vector store with point API is attached
            for record in self.records.list(session_id=session_id, temporal_bucket=temporal_bucket):
                vec = self._cached_vector(record.id)
                if vec is not None:
                    candidates.append((record.id, _cosine(query_vector, vec)))
            candidates.sort(key=lambda item: (-item[1], item[0]))

        results: list[tuple[MemoryRecord, float]] = []
        for record_id, score in candidates:
            try:
                record = self.records.get(record_id)
            except FileNotFoundError:
                continue
            if session_id and record.session_id != session_id:
                continue
            if temporal_bucket and not record_matches_bucket(record, temporal_bucket):
                continue
            results.append((record, round(float(score), 6)))
            if len(results) >= limit:
                break
        return results

    def search(
        self,
        query: str,
        *,
        limit: int = 5,
        session_id: str | None = None,
        temporal_bucket: str | None = None,
    ) -> list[MemorySearchHit]:
        scored = self.search_scored(
            query, limit=limit, session_id=session_id, temporal_bucket=temporal_bucket
        )
        return [
            MemorySearchHit(
                record=record,
                score=score,
                strategy=self.name,
                score_breakdown={"dense": score},
                evidence_trace_ids=record.trace_ids,
            )
            for record, score in scored
        ]

    def delete(self, memory_id: str) -> bool:
        deleted = super().delete(memory_id)
        self._vector_cache.pop(self._vector_key(memory_id), None)
        if deleted and self.index is not None and hasattr(self.index, "delete_points"):
            try:
                self.index.delete_points([memory_id], self.memory_namespace)
            except Exception:
                logger.warning("memory_vector_delete_failed", extra={"memory_id": memory_id})
        return deleted


_PREDICATE_HINTS: list[tuple[tuple[str, ...], tuple[str, ...]]] = [
    (("manager", "boss", "report", "reports", "lead", "leader", "director", "quản lý", "quan ly", "sếp", "sep", "báo cáo", "bao cao", "trưởng nhóm", "truong nhom"), ("reports_to", "manages")),
    (("project", "initiative", "dự án", "du an"), ("manages", "works_on")),
    (("work", "works", "company", "employer", "làm việc", "lam viec", "công ty", "cong ty"), ("works_at", "works_on")),
    (("deploy", "deployed", "host", "hosted", "server", "triển khai", "trien khai", "chạy trên", "chay tren"), ("deployed_on",)),
    (("prefer", "prefers", "like", "likes", "favorite", "thích", "thich", "ưa thích"), ("prefers",)),
    (("use", "uses", "using", "tool", "stack", "sử dụng", "su dung", "dùng", "dung"), ("uses", "depends_on")),
    (("connect", "integrate", "kết nối", "ket noi"), ("integrates_with",)),
    (("store", "stores", "save", "lưu", "luu"), ("stores",)),
    (("send", "sends", "gửi", "gui"), ("sends_to",)),
    (("create", "created", "build", "built", "author", "tạo", "xây dựng"), ("created",)),
]


def _infer_predicate_hints(query: str) -> list[str]:
    lower = query.lower()
    predicates: list[str] = []
    for cues, preds in _PREDICATE_HINTS:
        if any(cue in lower for cue in cues):
            for p in preds:
                if p not in predicates:
                    predicates.append(p)
    return predicates


class GraphMemory(_BaseMemoryStrategy):
    """Entity and relation graph memory with 1-hop and 2-hop neighborhood retrieval."""

    name: MemoryStrategyName = "graph"

    def store(
        self,
        trace: InteractionTrace,
        *,
        tags: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> MemoryRecord:
        return self._create_record(trace, tags=tags, metadata=metadata)

    def search_scored(
        self,
        query: str,
        *,
        limit: int = 5,
        session_id: str | None = None,
        temporal_bucket: str | None = None,
    ) -> list[tuple[MemoryRecord, float]]:
        entities = [e.normalized_name for e in self.extractor.extract_entities(query)]
        keywords = self.extractor.extract_keywords(query, limit=10)
        tokens = [tok for tok in tokenize(query, include_folded=True) if len(tok) >= 3]
        query_terms = list(dict.fromkeys([*entities, *keywords, *tokens]))
        # The graph holds canonical ids ("k8s" is stored as "kubernetes"); older data may not.
        query_terms = list(dict.fromkeys([*query_terms, *map(canonical_name, query_terms)]))
        predicates = _infer_predicate_hints(query)

        try:
            raw_hits = self.graph.query_by_entities(
                query_terms, limit=max(limit * 4, 20), predicates=predicates  # type: ignore[call-arg]
            )
        except TypeError:
            raw_hits = self.graph.query_by_entities(query_terms, limit=max(limit * 4, 20))

        results: list[tuple[MemoryRecord, float]] = []
        for record_id, score in raw_hits:
            try:
                record = self.records.get(record_id)
            except FileNotFoundError:
                continue
            if session_id and record.session_id != session_id:
                continue
            if temporal_bucket and not record_matches_bucket(record, temporal_bucket):
                continue
            results.append((record, round(float(score), 6)))
            if len(results) >= limit:
                break

        # Fallback: when graph nodes have zero direct entity matches (e.g. lowercase/natural-language query),
        # rank records via BM25 over entity/relation/keyword/content representations so graph search stays resilient.
        if not results:
            candidates = self.records.list(session_id=session_id, temporal_bucket=temporal_bucket)
            if candidates:
                scorer = BM25Scorer()
                docs = [
                    (
                        r.id,
                        " ".join(
                            [
                                *(e.name for e in r.entities),
                                *(f"{rel.subject} {rel.predicate} {rel.object}" for rel in r.relations),
                                *r.keywords,
                                r.content,
                            ]
                        ),
                    )
                    for r in candidates
                ]
                by_id = {r.id: r for r in candidates}
                for rid, score in scorer.score(query, docs, limit=limit):
                    rec = by_id.get(rid)
                    if rec is not None:
                        results.append((rec, round(float(score) * 0.25, 6)))
        return results

    def search(
        self,
        query: str,
        *,
        limit: int = 5,
        session_id: str | None = None,
        temporal_bucket: str | None = None,
    ) -> list[MemorySearchHit]:
        scored = self.search_scored(
            query, limit=limit, session_id=session_id, temporal_bucket=temporal_bucket
        )
        return [
            MemorySearchHit(
                record=record,
                score=score,
                strategy=self.name,
                score_breakdown={"graph": score},
                evidence_trace_ids=record.trace_ids,
            )
            for record, score in scored
        ]


class ZeroTokenMemory(_BaseMemoryStrategy):
    """Zero-LLM, zero-embedding-token memory using BM25 + entity/tag overlap + temporal hierarchy."""

    name: MemoryStrategyName = "zero_token"

    def __init__(
        self,
        store: FileStore,
        records: MemoryRecordStore,
        extractor: NonGenerativeExtractor,
        graph: GraphStore,
        temporal: TemporalHierarchy,
        namespace: str,
    ):
        super().__init__(store, records, extractor, graph, temporal, namespace)
        self.bm25 = BM25Scorer()

    def store(
        self,
        trace: InteractionTrace,
        *,
        tags: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> MemoryRecord:
        return self._create_record(trace, tags=tags, metadata=metadata)

    def search_signals(
        self,
        query: str,
        *,
        limit: int = 5,
        session_id: str | None = None,
        temporal_bucket: str | None = None,
    ) -> tuple[dict[str, MemoryRecord], list[tuple[str, float]], list[tuple[str, float]], list[tuple[str, float]]]:
        candidates = self.records.list(session_id=session_id, temporal_bucket=temporal_bucket)
        by_id = {r.id: r for r in candidates}
        if not candidates:
            return by_id, [], [], []

        candidate_limit = max(limit * 4, 20)
        # 1. BM25 lexical signal over content + tags + entity names
        bm25_docs = [
            (
                r.id,
                " ".join([r.content, *r.tags, *(e.name for e in r.entities)]),
            )
            for r in candidates
        ]
        bm25_ranked = self.bm25.score(query, bm25_docs, limit=candidate_limit)

        # 2. Non-generative entity/keyword overlap signal
        query_entities = {e.normalized_name for e in self.extractor.extract_entities(query)}
        query_tokens = set(tokenize(query))
        entity_ranked: list[tuple[str, float]] = []
        for record in candidates:
            rec_entities = {e.normalized_name for e in record.entities}
            rec_tags = {normalize_name(t) for t in record.tags}
            overlap = len(query_entities & rec_entities) * 1.5 + len(query_tokens & (rec_entities | rec_tags)) * 0.6
            if overlap > 0:
                entity_ranked.append((record.id, round(overlap, 6)))
        entity_ranked.sort(key=lambda item: (-item[1], item[0]))
        entity_ranked = entity_ranked[:candidate_limit]

        # 3. Temporal signal
        query_temporal = self.extractor.extract_temporal(query)
        temporal_ranked = self.temporal.score_records(
            candidates, query_temporal=query_temporal, temporal_bucket=temporal_bucket
        )[:candidate_limit]

        return by_id, bm25_ranked, entity_ranked, temporal_ranked

    def search(
        self,
        query: str,
        *,
        limit: int = 5,
        session_id: str | None = None,
        temporal_bucket: str | None = None,
    ) -> list[MemorySearchHit]:
        by_id, bm25_ranked, entity_ranked, temporal_ranked = self.search_signals(
            query, limit=limit, session_id=session_id, temporal_bucket=temporal_bucket
        )
        fused = reciprocal_rank_fusion(
            {
                "sparse_bm25": bm25_ranked,
                "entity_overlap": entity_ranked,
                "temporal": temporal_ranked,
            },
            weights={"sparse_bm25": 1.2, "entity_overlap": 0.9, "temporal": 0.7},
        )
        hits: list[MemorySearchHit] = []
        for record_id, score, breakdown in fused[:limit]:
            record = by_id.get(record_id)
            if not record:
                continue
            hits.append(
                MemorySearchHit(
                    record=record,
                    score=score,
                    strategy=self.name,
                    score_breakdown=breakdown,
                    evidence_trace_ids=record.trace_ids,
                )
            )
        return hits


class HybridMemory(_BaseMemoryStrategy):
    """Fuses VectorMemory (dense), GraphMemory (relational), BM25 (sparse), and TemporalHierarchy via RRF."""

    name: MemoryStrategyName = "hybrid"

    def __init__(
        self,
        store: FileStore,
        records: MemoryRecordStore,
        extractor: NonGenerativeExtractor,
        graph: GraphStore,
        temporal: TemporalHierarchy,
        vector_strategy: VectorMemory,
        graph_strategy: GraphMemory,
        zero_token_strategy: ZeroTokenMemory,
        namespace: str,
    ):
        super().__init__(store, records, extractor, graph, temporal, namespace)
        self.vector_strategy = vector_strategy
        self.graph_strategy = graph_strategy
        self.zero_token_strategy = zero_token_strategy

    def store(
        self,
        trace: InteractionTrace,
        *,
        tags: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> MemoryRecord:
        record = self._create_record(trace, tags=tags, metadata=metadata)
        try:
            self.vector_strategy.index_record(record)
        except Exception:
            logger.warning("hybrid_memory_vector_index_skipped", extra={"memory_id": record.id})
        return record

    def search(
        self,
        query: str,
        *,
        limit: int = 5,
        session_id: str | None = None,
        temporal_bucket: str | None = None,
    ) -> list[MemorySearchHit]:
        candidate_limit = max(limit * 4, 20)
        by_id, bm25_ranked, _entity_ranked, temporal_ranked = self.zero_token_strategy.search_signals(
            query, limit=candidate_limit, session_id=session_id, temporal_bucket=temporal_bucket
        )
        graph_hits = self.graph_strategy.search_scored(
            query, limit=candidate_limit, session_id=session_id, temporal_bucket=temporal_bucket
        )
        graph_ranked = [(r.id, s) for r, s in graph_hits]
        for r, _ in graph_hits:
            by_id.setdefault(r.id, r)

        dense_ranked: list[tuple[str, float]] = []
        try:
            dense_hits = self.vector_strategy.search_scored(
                query, limit=candidate_limit, session_id=session_id, temporal_bucket=temporal_bucket
            )
            dense_ranked = [(r.id, s) for r, s in dense_hits]
            for r, _ in dense_hits:
                by_id.setdefault(r.id, r)
        except Exception:
            logger.warning("hybrid_memory_dense_search_skipped")

        fused = reciprocal_rank_fusion(
            {
                "dense": dense_ranked,
                "sparse_bm25": bm25_ranked,
                "graph": graph_ranked,
                "temporal": temporal_ranked,
            },
            weights={"dense": 1.2, "sparse_bm25": 1.0, "graph": 0.9, "temporal": 0.6},
        )
        hits: list[MemorySearchHit] = []
        for record_id, score, breakdown in fused[:limit]:
            record = by_id.get(record_id)
            if not record:
                continue
            hits.append(
                MemorySearchHit(
                    record=record,
                    score=score,
                    strategy=self.name,
                    score_breakdown=breakdown,
                    evidence_trace_ids=record.trace_ids,
                )
            )
        return hits

    def delete(self, memory_id: str) -> bool:
        return self.vector_strategy.delete(memory_id)
