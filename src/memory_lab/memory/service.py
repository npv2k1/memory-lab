import re
import shutil
import threading
from typing import Any
from memory_lab.core.contracts import EmbeddingProvider, GraphStore, MemoryStrategy
from memory_lab.core.models import (
    InteractionTrace,
    MemoryBank,
    MemoryRecord,
    MemorySearchHit,
    MEMORY_TYPES,
    MemoryDecision,
    MemoryStrategyName,
    MemoryType,
    RerankCandidate,
    RerankMode,
)
from memory_lab.documents.enrichment.extractor import NonGenerativeExtractor
from memory_lab.documents.enrichment.graph_extractor import GraphExtractor
from memory_lab.memory.classifier import MemoryClassifier
from memory_lab.memory.strategies import (
    GraphMemory,
    HybridMemory,
    MemoryRecordStore,
    VectorMemory,
    ZeroTokenMemory,
    memory_namespace,
)
from memory_lab.retrieval.fusion import reciprocal_rank_fusion
from memory_lab.memory.temporal import TemporalHierarchy
from memory_lab.memory.traces import TraceStore
from memory_lab.observability import action_log
from memory_lab.retrieval.rerank import RerankPipeline
from memory_lab.storage.filesystem.store import FileStore
from memory_lab.storage.graph.store import FileGraphStore


DEFAULT_BANK = "default"
_BANK_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")


class MemoryBankNotFound(LookupError):
    pass


def validate_bank_id(bank_id: str) -> str:
    if not _BANK_ID_RE.fullmatch(bank_id or ""):
        raise ValueError("bank_id must match ^[a-z0-9][a-z0-9_-]{0,63}$")
    return bank_id


def bank_prefix(bank_id: str) -> str:
    """Storage prefix of a bank. The default bank keeps the pre-bank ``memory/`` layout."""
    return "memory" if bank_id == DEFAULT_BANK else f"memory/banks/{bank_id}"


class MemoryService:
    """Unified service managing interaction traces, memory strategies, graph, and temporal hierarchy.

    One instance serves one memory bank. The instance built by the app is the ``default`` bank
    and doubles as the bank registry: ``bank(bank_id)`` returns (and caches) the service of
    another bank, and every public method takes an optional ``bank_id`` that routes to it.
    Banks have their own records, traces, graph, temporal hierarchy and vector namespace.
    """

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
        classifier: MemoryClassifier | None = None,
        classifier_mode: str = "off",
        bank_id: str = DEFAULT_BANK,
    ):
        self.store = store
        self.classifier = classifier
        self.classifier_mode = classifier_mode
        self.rerank = rerank or RerankPipeline()
        self.bank_id = validate_bank_id(bank_id)
        self.prefix = bank_prefix(self.bank_id)
        self.embedding_identity = embedding_identity
        self.traces = TraceStore(store, prefix=self.prefix)
        self.records = MemoryRecordStore(store, prefix=self.prefix, bank_id=self.bank_id)
        self.extractor = extractor or GraphExtractor()
        self.graph: GraphStore = graph or FileGraphStore(store, prefix=self.prefix)
        self.temporal = TemporalHierarchy(store, prefix=self.prefix)
        self.default_strategy: MemoryStrategyName = default_strategy
        self._banks: dict[str, "MemoryService"] = {}
        self._banks_lock = threading.RLock()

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
        new_ns = memory_namespace(embedding_identity, self.bank_id)
        self.embedding_identity = embedding_identity
        self.vector.embedding = embedding
        self.vector.memory_namespace = new_ns
        self.vector.namespace = new_ns
        self.graph_strategy.namespace = new_ns
        self.zero_token.namespace = new_ns
        self.hybrid.namespace = new_ns
        with self._banks_lock:
            for child in self._banks.values():
                child.configure_embedding(embedding, embedding_identity)

    def configure_features(
        self, default_strategy: MemoryStrategyName, classifier: MemoryClassifier | None, classifier_mode: str
    ) -> None:
        """Switch strategy and classifier at runtime; a bank's own default strategy still wins."""
        self.default_strategy = default_strategy
        self.classifier, self.classifier_mode = classifier, classifier_mode
        with self._banks_lock:
            for bank_id, child in self._banks.items():
                own = self.get_bank(bank_id).default_strategy if self.bank_exists(bank_id) else None
                child.configure_features(own or default_strategy, classifier, classifier_mode)

    def configure_graph_extraction(self, extractor: NonGenerativeExtractor) -> None:
        """Switch how later memories are turned into graph facts; queries stay rule-based."""
        self.extractor = extractor
        for strategy in self.strategies.values():
            strategy.extractor = extractor  # type: ignore[attr-defined]
        with self._banks_lock:
            for child in self._banks.values():
                child.configure_graph_extraction(extractor)

    # --- Banks -------------------------------------------------------------------------

    def _bank_meta_key(self, bank_id: str) -> str:
        return f"memory/banks/{bank_id}/bank.json"

    def bank_exists(self, bank_id: str) -> bool:
        return bank_id == DEFAULT_BANK or self.store.path(self._bank_meta_key(bank_id)).exists()

    def get_bank(self, bank_id: str) -> MemoryBank:
        validate_bank_id(bank_id)
        if bank_id == DEFAULT_BANK:
            return MemoryBank(id=DEFAULT_BANK, name="Default", default_strategy=self.default_strategy)
        if not self.bank_exists(bank_id):
            raise MemoryBankNotFound(f"Memory bank not found: {bank_id}")
        return MemoryBank.model_validate(self.store.get(self._bank_meta_key(bank_id)))

    def list_banks(self) -> list[MemoryBank]:
        banks = [self.get_bank(DEFAULT_BANK)]
        for path in sorted(self.store.root.glob("memory/banks/*/bank.json")):
            banks.append(MemoryBank.model_validate(self.store.get(str(path.relative_to(self.store.root)))))
        return banks

    def create_bank(
        self,
        bank_id: str,
        *,
        name: str = "",
        description: str = "",
        default_strategy: MemoryStrategyName | None = None,
    ) -> MemoryBank:
        validate_bank_id(bank_id)
        if bank_id == DEFAULT_BANK:
            return self.get_bank(DEFAULT_BANK)
        with self.store.lock(f"memory_bank_{bank_id}"):
            if self.bank_exists(bank_id):
                return self.get_bank(bank_id)
            bank = MemoryBank(
                id=bank_id, name=name or bank_id, description=description, default_strategy=default_strategy
            )
            self.store.put(self._bank_meta_key(bank_id), bank.model_dump())
            return bank

    def bank(self, bank_id: str | None, *, create: bool = False) -> "MemoryService":
        """Service for ``bank_id`` (``None`` = this bank). ``create`` makes a missing bank."""
        if bank_id is None or bank_id == self.bank_id:
            return self
        validate_bank_id(bank_id)
        if bank_id == DEFAULT_BANK:
            raise ValueError("The default bank is the root service")
        with self._banks_lock:
            existing = self._banks.get(bank_id)
            if existing is not None and self.bank_exists(bank_id):
                return existing
            if not self.bank_exists(bank_id):
                if not create:
                    self._banks.pop(bank_id, None)
                    raise MemoryBankNotFound(f"Memory bank not found: {bank_id}")
                self.create_bank(bank_id)
            meta = self.get_bank(bank_id)
            prefix = bank_prefix(bank_id)
            graph: GraphStore
            if hasattr(self.graph, "for_bank"):
                graph = self.graph.for_bank(bank_id, self.store, prefix)  # type: ignore[attr-defined]
            else:
                graph = FileGraphStore(self.store, prefix=prefix)
            child = MemoryService(
                self.store,
                self.vector.embedding,
                self.vector.index,
                self.embedding_identity,
                graph=graph,
                extractor=self.extractor,
                default_strategy=meta.default_strategy or self.default_strategy,
                rerank=self.rerank,
                classifier=self.classifier,
                classifier_mode=self.classifier_mode,
                bank_id=bank_id,
            )
            self._banks[bank_id] = child
            return child

    def delete_bank(self, bank_id: str) -> bool:
        validate_bank_id(bank_id)
        if bank_id == DEFAULT_BANK:
            raise ValueError("The default bank cannot be deleted")
        if not self.bank_exists(bank_id):
            return False
        child = self.bank(bank_id)
        index = child.vector.index
        if index is not None and hasattr(index, "delete_points"):
            ids = [r.id for r in child.records.list(include_deleted=True)]
            if ids:
                try:
                    index.delete_points(ids, child.vector.memory_namespace)
                except Exception:
                    pass
        if hasattr(child.graph, "delete_bank"):
            child.graph.delete_bank()  # type: ignore[attr-defined]
        with self.store.lock(f"memory_bank_{bank_id}"):
            shutil.rmtree(self.store.path(bank_prefix(bank_id)), ignore_errors=True)
        with self._banks_lock:
            self._banks.pop(bank_id, None)
        return True

    def total_record_count(self) -> int:
        """Active records across every bank (tenant quotas count all banks)."""
        total = len(self.records.list())
        for meta in self.list_banks():
            if meta.id != DEFAULT_BANK:
                total += len(self.bank(meta.id).records.list())
        return total

    def bank_stats(self, bank_id: str | None = None) -> dict[str, Any]:
        svc = self.bank(bank_id)
        records = svc.records.list(include_deleted=True)
        active = [r for r in records if not r.deleted]
        sessions = {r.session_id for r in active}
        return {
            "bank": self.get_bank(svc.bank_id).model_dump(),
            "records": len(active),
            "deleted_records": len(records) - len(active),
            "sessions": len(sessions),
            "vector_namespace": svc.vector.memory_namespace,
        }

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
        memory_type: MemoryType | None = None,
        bank_id: str | None = None,
    ) -> MemoryRecord:
        if not content.strip():
            raise ValueError("Memory content must not be empty")
        target = self.bank(bank_id, create=True)
        if target is not self:
            return target.store_memory(
                content=content, session_id=session_id, role=role, strategy=strategy, timestamp=timestamp,
                tags=tags, source_refs=source_refs, metadata=metadata, memory_type=memory_type,
            )
        with action_log.span(
            "memory", "store", strategy=strategy or self.default_strategy, session_id=session_id, bank_id=self.bank_id,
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
            decision = self._classify(content, role=role, session_id=session_id, timestamp=trace.timestamp,
                                      memory_type=memory_type)
            record = self._resolve_strategy(strategy).store(trace, tags=tags, metadata=metadata)
            if decision is not None:
                status = "manual" if decision.backend == "manual" else ("fallback" if decision.fallback_reason else "done")
                record = self.records.update(
                    record.id,
                    {"memory_type": decision.memory_type, "decision": decision, "classification_status": status},
                )
                span["memory_type"] = decision.memory_type
                span["classifier"] = decision.backend
                if decision.fallback_reason:
                    span["classifier_fallback"] = decision.fallback_reason
            span["memory_id"] = record.id
            return record

    def _classify(
        self, content: str, *, role: str, session_id: str, timestamp: str | None, memory_type: MemoryType | None
    ) -> MemoryDecision | None:
        if memory_type is not None:
            return MemoryDecision(memory_type=memory_type, type_scores={memory_type: 1.0}, backend="manual")
        if self.classifier is None:
            return None
        recent = [
            {"content": r.content, "timestamp": r.timestamp} for r in self.records.list(session_id=session_id)[:5]
        ]
        return self.classifier.classify(content, role=role, timestamp=timestamp, recent=recent)

    def memory_type_stats(self, *, bank_id: str | None = None) -> dict[str, Any]:
        counts: dict[str, int] = {}
        status: dict[str, int] = {}
        for record in self.bank(bank_id).records.list():
            counts[record.memory_type] = counts.get(record.memory_type, 0) + 1
            status[record.classification_status] = status.get(record.classification_status, 0) + 1
        return {"types": counts, "classification_status": status, "total": sum(counts.values())}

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
        memory_types: list[MemoryType] | None = None,
        bank_id: str | None = None,
        bank_ids: list[str] | None = None,
    ) -> list[MemorySearchHit]:
        rerank_kwargs = {
            "rerank": rerank, "rerank_top_n": rerank_top_n, "mmr_lambda": mmr_lambda, "memory_types": memory_types,
        }
        if bank_ids:
            return self._search_banks(
                query, bank_ids, strategy=strategy, limit=limit, session_id=session_id,
                temporal_bucket=temporal_bucket, **rerank_kwargs,
            )
        target = self.bank(bank_id)
        if target is not self:
            return target.search_memory(
                query, strategy=strategy, limit=limit, session_id=session_id, temporal_bucket=temporal_bucket,
                **rerank_kwargs,
            )
        mode = self.rerank.resolve(rerank)
        with action_log.span(
            "memory", "search", strategy=strategy or self.default_strategy, query=query, limit=limit,
            session_id=session_id, temporal_bucket=temporal_bucket, bank_id=self.bank_id, rerank=mode,
        ) as span:
            plain = mode == "none" and mmr_lambda is None and self.rerank.mmr_lambda is None and not memory_types
            fetch = limit if plain else max(limit, rerank_top_n or self.rerank.top_n)
            hits = self._resolve_strategy(strategy).search(
                query, limit=fetch, session_id=session_id, temporal_bucket=temporal_bucket
            )
            if memory_types:
                allowed = set(memory_types)
                unknown = allowed - set(MEMORY_TYPES)
                if unknown:
                    raise ValueError(f"Unsupported memory type: {', '.join(sorted(unknown))}")
                hits = [hit for hit in hits if hit.record.memory_type in allowed]
            hits = self._apply_rerank(query, hits, limit=limit, mode=mode, mmr_lambda=mmr_lambda, span=span)
            for hit in hits:
                hit.bank_id = self.bank_id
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

    def _search_banks(
        self,
        query: str,
        bank_ids: list[str],
        *,
        strategy: MemoryStrategyName | None,
        limit: int,
        session_id: str | None,
        temporal_bucket: str | None,
        rerank: RerankMode | None = None,
        rerank_top_n: int | None = None,
        mmr_lambda: float | None = None,
        memory_types: list[MemoryType] | None = None,
    ) -> list[MemorySearchHit]:
        """Search several banks and merge by rank (RRF): raw scores are not comparable across banks."""
        per_bank: dict[str, list[MemorySearchHit]] = {}
        for bid in dict.fromkeys(bank_ids):
            per_bank[bid] = self.bank(None if bid == self.bank_id else bid).search_memory(
                query, strategy=strategy, limit=limit, session_id=session_id, temporal_bucket=temporal_bucket,
                rerank=rerank, rerank_top_n=rerank_top_n, mmr_lambda=mmr_lambda, memory_types=memory_types,
            )
        by_key = {f"{bid}:{hit.record.id}": hit for bid, hits in per_bank.items() for hit in hits}
        fused = reciprocal_rank_fusion(
            {bid: [(f"{bid}:{h.record.id}", h.score) for h in hits] for bid, hits in per_bank.items()}
        )
        merged: list[MemorySearchHit] = []
        for key, score, _breakdown in fused[:limit]:
            hit = by_key[key].model_copy()
            hit.score_breakdown = {**hit.score_breakdown, "bank_rrf": score}
            hit.score = score
            merged.append(hit)
        return merged

    def get_memory(self, memory_id: str, *, bank_id: str | None = None) -> MemoryRecord:
        return self.bank(bank_id).records.get(memory_id)

    def delete_memory(self, memory_id: str, *, bank_id: str | None = None) -> bool:
        return self.bank(bank_id).hybrid.delete(memory_id)

    def list_records(
        self,
        *,
        session_id: str | None = None,
        temporal_bucket: str | None = None,
        limit: int = 100,
        bank_id: str | None = None,
    ) -> list[MemoryRecord]:
        records = self.bank(bank_id).records
        return records.list(session_id=session_id, temporal_bucket=temporal_bucket)[:limit]

    def list_traces(
        self, *, session_id: str | None = None, limit: int = 100, bank_id: str | None = None
    ) -> list[InteractionTrace]:
        return self.bank(bank_id).traces.list(session_id=session_id, limit=limit)

    def temporal_hierarchy(self, *, bank_id: str | None = None) -> dict[str, list[dict]]:
        return self.bank(bank_id).temporal.load()

    def graph_snapshot(self, entity: str | None = None, *, bank_id: str | None = None) -> dict[str, Any]:
        return self.bank(bank_id).graph.snapshot(entity=entity)
