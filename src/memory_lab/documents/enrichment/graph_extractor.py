"""Entity and relation extraction in the mode chosen by ``graph_extraction``: rule | decisions | llm.

Rules always run first. ``decisions`` lets the Decisions model clean their result and ``llm`` adds what
a chat model reads in the text; ``resolve`` runs last in every mode. A model error keeps the rule
result and is counted (GET /settings/providers), so storing and processing never fail because of it.

Text typed as a search query goes through ``extract_entities``, which stays rule-only.
"""

from __future__ import annotations

import contextvars
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING, Any

from memory_lab.core.models import (
    Chunk,
    EnrichedChunk,
    EnrichmentArtifact,
    Entity,
    GraphExtraction,
    Relation,
    TemporalAnchor,
)
from memory_lab.documents.enrichment.extractor import NonGenerativeExtractor
from memory_lab.documents.enrichment.resolution import resolve
from memory_lab.providers.fallback import FallbackTracker, warn_once
from memory_lab.providers.og import OGClient

if TYPE_CHECKING:
    from memory_lab.core.config import Settings

COMPONENT = "graph extraction"
MAX_WORKERS = 4  # chunks of one document sent to the model at once
FAILURE_LIMIT = 3  # consecutive failures after which the rest of a document is left to the rules


class _Breaker:
    """Stops calling a provider that keeps failing, so it cannot stall a long document."""

    def __init__(self, limit: int):
        self.limit = limit
        self._failures = 0
        self._lock = threading.Lock()

    @property
    def open(self) -> bool:
        with self._lock:
            return self._failures >= self.limit

    def report(self, ok: bool) -> None:
        with self._lock:
            if self._failures < self.limit:  # once open it stays open, whatever calls still in flight return
                self._failures = 0 if ok else self._failures + 1


def _merge_entities(entities: list[Entity]) -> list[Entity]:
    """One entity per id: the latest specific type wins over ``concept``, spellings are kept."""
    merged: dict[str, Entity] = {}
    for entity in entities:
        old = merged.get(entity.normalized_name)
        if old is None:
            merged[entity.normalized_name] = entity
            continue
        base = old if entity.type == "concept" else entity
        aliases = list(dict.fromkeys([*old.aliases, *entity.aliases]))
        merged[entity.normalized_name] = base.model_copy(update={"aliases": aliases})
    return list(merged.values())


def _merge_relations(rules: list[Relation], model: list[Relation]) -> list[Relation]:
    """The model's relations first; a rule co-occurrence is dropped for a pair the model has typed."""
    merged = {(r.subject, r.predicate, r.object): r for r in model}
    typed = {frozenset((r.subject, r.object)) for r in model if r.predicate != "co_occurs_with"}
    for relation in rules:
        if relation.predicate != "co_occurs_with" or frozenset((relation.subject, relation.object)) not in typed:
            merged.setdefault((relation.subject, relation.predicate, relation.object), relation)
    return list(merged.values())


class GraphExtractor(NonGenerativeExtractor):
    """``NonGenerativeExtractor`` whose stored results can be refined or extended by a model.

    ``refiner`` serves ``decisions`` and ``llm`` serves ``llm``. Without the one its mode needs,
    every text falls back to the rules with ``unavailable`` as the reason.
    """

    def __init__(
        self,
        mode: GraphExtraction = "rule",
        *,
        refiner: Any = None,  # DecisionRefiner
        llm: Any = None,  # LLMGraphExtractor
        client: OGClient | None = None,
        model: str | None = None,
        unavailable: str = "the graph extraction provider is not set up",
        max_workers: int = MAX_WORKERS,
        failure_limit: int = FAILURE_LIMIT,
    ):
        self.mode: GraphExtraction = mode
        self.refiner = refiner
        self.llm = llm
        self.client = client
        self.model = model
        self.unavailable = unavailable
        self.max_workers = max_workers
        self.failure_limit = failure_limit
        self.fallbacks = FallbackTracker(COMPONENT)

    def extract_text(
        self, text: str, *, evidence_id: str = "", reference_timestamp: str | None = None
    ) -> tuple[list[Entity], list[Relation], list[TemporalAnchor], list[str]]:
        return self._extract(text, evidence_id, reference_timestamp)

    def _extract(
        self,
        text: str,
        evidence_id: str,
        reference_timestamp: str | None = None,
        breaker: _Breaker | None = None,
        errors: list[str] | None = None,
    ) -> tuple[list[Entity], list[Relation], list[TemporalAnchor], list[str]]:
        entities, relations, temporal, keywords = super().extract_text(
            text, evidence_id=evidence_id, reference_timestamp=reference_timestamp
        )
        if self.mode != "rule" and text.strip():
            entities, relations = self._enhance(text, evidence_id, entities, relations, breaker, errors)
        entities, relations = resolve(entities, relations)
        return entities, relations, temporal, keywords

    def _enhance(
        self,
        text: str,
        evidence_id: str,
        entities: list[Entity],
        relations: list[Relation],
        breaker: _Breaker | None,
        errors: list[str] | None,
    ) -> tuple[list[Entity], list[Relation]]:
        """The model's result, or the rule result untouched when the model cannot be used."""

        def fall_back(reason: str) -> tuple[list[Entity], list[Relation]]:
            self.fallbacks.record(reason)
            if errors is not None:
                errors.append(reason)
            return entities, relations

        model = self.refiner if self.mode == "decisions" else self.llm
        if model is None:
            return fall_back(self.unavailable)
        if breaker is not None and breaker.open:
            return fall_back(f"not called after {breaker.limit} failures in a row")
        try:
            if self.mode == "decisions":  # copies: a refiner that fails half way must leave the rules intact
                found, links = model.refine(
                    text, [e.model_copy(deep=True) for e in entities], [r.model_copy() for r in relations]
                )
            else:
                new_entities, new_relations = model.extract(text)
                found = _merge_entities([*entities, *new_entities])
                links = _merge_relations(relations, new_relations)
        except Exception as exc:  # noqa: BLE001  provider down or an unusable answer: never block a store
            if breaker is not None:
                breaker.report(False)
            return fall_back(f"{type(exc).__name__}: {exc}")
        if breaker is not None:
            breaker.report(True)
        self.fallbacks.mark_ok()
        return found, [r if r.evidence_id else r.model_copy(update={"evidence_id": evidence_id}) for r in links]

    def extract_chunks(
        self,
        chunks: list[Chunk],
        *,
        pipeline_run_id: str,
        document_id: str,
        version: str,
        errors: list[str] | None = None,
    ) -> EnrichmentArtifact:
        """Model calls run a few chunks at a time, output in chunk order.

        ``errors`` receives one reason for every chunk that kept the rule result.
        """
        breaker = _Breaker(self.failure_limit)

        def one(chunk: Chunk):
            return self._extract(chunk.text, chunk.id, breaker=breaker, errors=errors)

        if self.mode == "rule" or len(chunks) < 2:
            results = [one(chunk) for chunk in chunks]
        else:
            with ThreadPoolExecutor(max_workers=self.max_workers, thread_name_prefix="graph-extract") as pool:
                # Each task gets the caller's context, which the action log reads.
                futures = [pool.submit(contextvars.copy_context().run, one, chunk) for chunk in chunks]
                results = [future.result() for future in futures]

        enriched: list[EnrichedChunk] = []
        entities: list[Entity] = []
        relations: dict[tuple[str, str, str, str], Relation] = {}
        temporal: dict[tuple[str, str], TemporalAnchor] = {}
        for chunk, (found, links, anchors, keywords) in zip(chunks, results, strict=True):
            enriched.append(
                EnrichedChunk(
                    chunk_id=chunk.id,
                    document_id=chunk.document_id,
                    version=chunk.version,
                    block_ids=chunk.block_ids,
                    entities=found,
                    relations=links,
                    temporal=anchors,
                    keywords=keywords,
                )
            )
            entities.extend(found)
            relations.update({(r.subject, r.predicate, r.object, r.evidence_id): r for r in links})
            temporal.update({(t.normalized, t.granularity): t for t in anchors})

        # Again over the whole document: two chunks may spell one entity differently.
        all_entities, all_relations = resolve(_merge_entities(entities), list(relations.values()))
        return EnrichmentArtifact(
            pipeline_run_id=pipeline_run_id,
            document_id=document_id,
            version=version,
            chunks=enriched,
            entities=sorted(all_entities, key=lambda e: e.normalized_name),
            relations=all_relations,
            temporal=sorted(temporal.values(), key=lambda t: (t.normalized, t.granularity)),
        )

    def status(self) -> dict[str, Any] | None:
        """Provider state for GET /settings/providers; None in rule mode, which has no provider."""
        if self.mode == "rule":
            return None
        key_configured = self.client.configured if self.client else False
        out = {
            "backend": self.mode,
            "model": self.model,
            "base_url": self.client.base_url if self.client else None,
            "key_configured": key_configured,
            **self.fallbacks.snapshot(),
        }
        # Known before the first call: no key, or no model to ask.
        out["degraded"] = out["degraded"] or not key_configured or (self.refiner is None and self.llm is None)
        return out


def build_graph_extractor(settings: Settings | None, mode: GraphExtraction) -> GraphExtractor:
    if mode == "rule" or settings is None:
        return GraphExtractor(mode)
    # Imported here: these modules use memory_lab.memory, which itself imports the enrichment package.
    og_base = settings.og_base_url.rstrip("/")
    if mode == "decisions":
        from memory_lab.documents.enrichment.refiner import DecisionRefiner
        from memory_lab.memory.classifier import DecisionsBackend

        key = settings.decisions_api_key or settings.og_api_key
        base = (settings.decisions_base_url or f"{og_base}/decision/v1").rstrip("/").removesuffix("/decisions")
        client = OGClient(base, key, timeout=settings.decisions_timeout_s)
        refiner = DecisionRefiner(
            DecisionsBackend(client, settings.decisions_model), min_confidence=settings.decisions_min_confidence
        )
        extractor = GraphExtractor(mode, refiner=refiner, client=client, model=settings.decisions_model)
    else:
        from memory_lab.documents.enrichment.llm import LLMGraphExtractor

        key = settings.graph_llm_api_key or settings.og_api_key
        base = (settings.graph_llm_base_url or f"{og_base}/v1").rstrip("/").removesuffix("/chat/completions")
        client = OGClient(base, key, timeout=settings.graph_llm_timeout_s)
        model = settings.graph_llm_model
        extractor = GraphExtractor(
            mode,
            llm=LLMGraphExtractor(client, model) if model else None,
            client=client,
            model=model or None,
            unavailable="GRAPH_LLM_MODEL is empty",
        )
    if not key:
        warn_once(COMPONENT, f"GRAPH_EXTRACTION={mode} but no API key is set for it")
    return extractor


class GraphExtractors:
    """One extractor per mode for one tenant, shared by its pipeline and memory so fallbacks are counted once."""

    def __init__(self, settings: Settings | None = None):
        self.settings = settings
        self._built: dict[str, GraphExtractor] = {}
        self._lock = threading.Lock()

    def get(self, mode: GraphExtraction) -> GraphExtractor:
        with self._lock:
            if mode not in self._built:
                self._built[mode] = build_graph_extractor(self.settings, mode)
            return self._built[mode]
