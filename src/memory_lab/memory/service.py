from typing import Any
from memory_lab.core.contracts import EmbeddingProvider, GraphStore, MemoryStrategy
from memory_lab.core.models import (
    InteractionTrace,
    MemoryRecord,
    MemorySearchHit,
    MemoryStrategyName,
    RerankCandidate,
    RerankMode,
)
from memory_lab.documents.enrichment.extractor import NonGenerativeExtractor
from memory_lab.memory.strategies import (
    GraphMemory,
    HybridMemory,
    MemoryRecordStore,
    VectorMemory,
    ZeroTokenMemory,
)
from memory_lab.memory.temporal import TemporalHierarchy
from memory_lab.memory.traces import TraceStore
from memory_lab.observability import action_log
from memory_lab.retrieval.rerank import RerankPipeline
from memory_lab.storage.filesystem.store import FileStore
from memory_lab.storage.graph.store import FileGraphStore


class MemoryService:
    """Unified service managing interaction traces, memory strategies, graph, and temporal hierarchy."""

    def __init__(
        self,
        store: FileStore,
        embedding: EmbeddingProvider,
        index: Any,
        embedding_identity: str,
        *,
        graph: GraphStore | None = None,
        extractor: NonGenerativeExtractor | None = None,
        default_strategy: MemoryStrategyName = "hybrid",
        rerank: RerankPipeline | None = None,
    ):
        self.store = store
        self.rerank = rerank or RerankPipeline()
        self.traces = TraceStore(store)
        self.records = MemoryRecordStore(store)
        self.extractor = extractor or NonGenerativeExtractor()
        self.graph: GraphStore = graph or FileGraphStore(store)
        self.temporal = TemporalHierarchy(store)
        self.default_strategy: MemoryStrategyName = default_strategy

        self.vector = VectorMemory(
            store, self.records, self.extractor, self.graph, self.temporal, embedding, index, embedding_identity
        )
        self.graph_strategy = GraphMemory(
            store, self.records, self.extractor, self.graph, self.temporal, self.vector.memory_namespace
        )
        self.zero_token = ZeroTokenMemory(
            store, self.records, self.extractor, self.graph, self.temporal, self.vector.memory_namespace
        )
        self.hybrid = HybridMemory(
            store,
            self.records,
            self.extractor,
            self.graph,
            self.temporal,
            self.vector,
            self.graph_strategy,
            self.zero_token,
            self.vector.memory_namespace,
        )
        self.strategies: dict[str, MemoryStrategy] = {
            "vector": self.vector,
            "graph": self.graph_strategy,
            "zero_token": self.zero_token,
            "hybrid": self.hybrid,
        }

    def configure_embedding(self, embedding: EmbeddingProvider, embedding_identity: str) -> None:
        """Hot-swap the active embedding provider and memory vector namespace at runtime."""
        from memory_lab.storage.filesystem.store import digest

        new_ns = f"mem_{digest(embedding_identity.encode())[:16]}"
        self.vector.embedding = embedding
        self.vector.memory_namespace = new_ns
        self.vector.namespace = new_ns
        self.graph_strategy.namespace = new_ns
        self.zero_token.namespace = new_ns
        self.hybrid.namespace = new_ns

    def _resolve_strategy(self, strategy: str | None) -> MemoryStrategy:
        name = strategy or self.default_strategy
        if name not in self.strategies:
            raise ValueError(f"Unsupported memory strategy: {name}")
        return self.strategies[name]

    def store_memory(
        self,
        *,
        content: str,
        session_id: str = "default",
        role: str = "user",
        strategy: MemoryStrategyName | None = None,
        timestamp: str | None = None,
        tags: list[str] | None = None,
        source_refs: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> MemoryRecord:
        if not content.strip():
            raise ValueError("Memory content must not be empty")
        with action_log.span(
            "memory", "store", strategy=strategy or self.default_strategy, session_id=session_id,
            role=role, chars=len(content), tags=tags, content=content,
        ) as span:
            trace = self.traces.append(
                content=content,
                session_id=session_id,
                role=role,
                timestamp=timestamp,
                source_refs=source_refs,
                metadata=metadata,
            )
            record = self._resolve_strategy(strategy).store(trace, tags=tags, metadata=metadata)
            span["memory_id"] = record.id
            return record

    def search_memory(
        self,
        query: str,
        *,
        strategy: MemoryStrategyName | None = None,
        limit: int = 5,
        session_id: str | None = None,
        temporal_bucket: str | None = None,
        rerank: RerankMode | None = None,
        rerank_top_n: int | None = None,
        mmr_lambda: float | None = None,
    ) -> list[MemorySearchHit]:
        mode = self.rerank.resolve(rerank)
        with action_log.span(
            "memory", "search", strategy=strategy or self.default_strategy, query=query, limit=limit,
            session_id=session_id, temporal_bucket=temporal_bucket, rerank=mode,
        ) as span:
            fetch = limit if mode == "none" and mmr_lambda is None and self.rerank.mmr_lambda is None else max(
                limit, rerank_top_n or self.rerank.top_n
            )
            hits = self._resolve_strategy(strategy).search(
                query, limit=fetch, session_id=session_id, temporal_bucket=temporal_bucket
            )
            hits = self._apply_rerank(query, hits, limit=limit, mode=mode, mmr_lambda=mmr_lambda, span=span)
            span["hits"] = len(hits)
            return hits

    def _apply_rerank(
        self,
        query: str,
        hits: list[MemorySearchHit],
        *,
        limit: int,
        mode: RerankMode,
        mmr_lambda: float | None,
        span: dict[str, Any],
    ) -> list[MemorySearchHit]:
        if not hits:
            return hits
        candidates = [
            RerankCandidate(
                id=hit.record.id,
                text=" ".join([hit.record.content, *hit.record.tags]),
                features={**hit.score_breakdown, **({"rrf": hit.score} if "rrf" not in hit.score_breakdown else {})},
                timestamp=hit.record.timestamp,
                entities=[e.normalized_name for e in hit.record.entities],
                memory_type=getattr(hit.record, "memory_type", None),
            )
            for hit in hits
        ]
        outcome = self.rerank.run(query, candidates, top_k=limit, mode=mode, mmr_lambda=mmr_lambda)
        span["rerank_used"] = outcome.mode
        span["low_confidence"] = outcome.low_confidence
        if outcome.fallback_reason:
            span["rerank_fallback"] = outcome.fallback_reason
        by_id = {hit.record.id: hit for hit in hits}
        reranked: list[MemorySearchHit] = []
        for result in outcome.results:
            hit = by_id[result.id]
            breakdown = dict(hit.score_breakdown)
            if outcome.mode in ("feature", "cross_encoder"):
                breakdown.setdefault("rrf", hit.score)
                breakdown.update(result.breakdown)
            reranked.append(
                hit.model_copy(
                    update={
                        "score": result.score if outcome.mode in ("feature", "cross_encoder") else hit.score,
                        "score_breakdown": breakdown,
                        "low_confidence": outcome.low_confidence,
                    }
                )
            )
        return reranked

    def get_memory(self, memory_id: str) -> MemoryRecord:
        return self.records.get(memory_id)

    def delete_memory(self, memory_id: str) -> bool:
        return self.hybrid.delete(memory_id)

    def list_records(
        self,
        *,
        session_id: str | None = None,
        temporal_bucket: str | None = None,
        limit: int = 100,
    ) -> list[MemoryRecord]:
        return self.records.list(session_id=session_id, temporal_bucket=temporal_bucket)[:limit]

    def list_traces(self, *, session_id: str | None = None, limit: int = 100) -> list[InteractionTrace]:
        return self.traces.list(session_id=session_id, limit=limit)

    def temporal_hierarchy(self) -> dict[str, list[dict]]:
        return self.temporal.load()

    def graph_snapshot(self, entity: str | None = None) -> dict[str, Any]:
        return self.graph.snapshot(entity=entity)
