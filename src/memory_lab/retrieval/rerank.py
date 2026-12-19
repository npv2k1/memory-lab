"""Rerank step that runs after RRF fusion (#24).

RRF only looks at ranks, so it never re-reads the query or the candidate text. This module
re-scores the fused top-N with:

* ``NoopReranker``: keeps the RRF order (baseline for experiments).
* ``FeatureReranker``: zero-LLM, zero-network linear blend of the channel scores already in
  ``score_breakdown`` (min-max normalised per channel inside the candidate set) plus cheap
  query/text features: query-term coverage, query-entity coverage, phrase match, recency and
  a length prior.
* ``CrossEncoderReranker``: calls an OpenAI-like ``/rerank`` endpoint (default: the og.vdaily.app
  ``decision-rerank`` model). Any error falls back to ``FeatureReranker``.

``RerankPipeline`` glues them together: reranker -> optional MMR -> top-k, and computes the
``low_confidence`` flag from absolute evidence (term/entity coverage, raw dense cosine).
"""

from __future__ import annotations

import math
from itertools import pairwise
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from memory_lab.core.contracts import Reranker  # noqa: F401  (re-exported for callers)
from memory_lab.core.models import RerankCandidate, RerankMode, RerankResult
from memory_lab.documents.enrichment.extractor import (
    STOPWORDS,
    NonGenerativeExtractor,
    fold_ascii,
    tokenize,
)
from memory_lab.observability import action_log
from memory_lab.providers.fallback import FallbackTracker, warn_once
from memory_lab.providers.og import OGClient, OGProviderError

# Channel scores produced by the strategies / RRF. Raw scales differ, so they are min-max
# normalised inside the candidate set before weighting.
CHANNEL_FEATURES = ("rrf", "dense", "sparse_bm25", "sparse", "graph", "temporal", "entity_overlap", "bank_rrf")

DEFAULT_FEATURE_WEIGHTS: dict[str, float] = {
    "rrf": 0.35,
    "dense": 0.10,
    "sparse_bm25": 0.10,
    "sparse": 0.10,  # document BM25 channel name
    "graph": 0.05,
    "temporal": 0.05,
    "entity_overlap": 0.05,
    "term_coverage": 0.15,
    "entity_coverage": 0.10,
    "phrase": 0.05,
    "recency": 0.03,
    "length": 0.02,
}


def _content_tokens(text: str) -> list[str]:
    """Lower-cased, accent-folded tokens without stopwords, in order."""
    out: list[str] = []
    for token in tokenize(text, include_folded=False):
        folded = fold_ascii(token)
        if token in STOPWORDS or folded in STOPWORDS:
            continue
        out.append(folded)
    return out


def _parse_ts(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _minmax(values: dict[str, float]) -> dict[str, float]:
    if not values:
        return {}
    lo, hi = min(values.values()), max(values.values())
    if hi - lo < 1e-12:
        return {key: 1.0 for key in values}
    return {key: (val - lo) / (hi - lo) for key, val in values.items()}


@dataclass
class QueryFeatures:
    tokens: list[str]
    entities: list[str]
    bigrams: set[tuple[str, str]]


class FeatureReranker:
    """Linear blend of normalised channel scores and cheap lexical/temporal features."""

    name = "feature"

    def __init__(
        self,
        weights: dict[str, float] | None = None,
        *,
        recency_half_life_days: float = 30.0,
        extractor: NonGenerativeExtractor | None = None,
    ):
        self.weights = dict(weights or DEFAULT_FEATURE_WEIGHTS)
        self.recency_half_life_days = max(recency_half_life_days, 1e-6)
        self.extractor = extractor or NonGenerativeExtractor()

    def query_features(self, query: str) -> QueryFeatures:
        tokens = list(dict.fromkeys(_content_tokens(query)))
        ordered = _content_tokens(query)
        entities = sorted({fold_ascii(e.normalized_name) for e in self.extractor.extract_entities(query)})
        return QueryFeatures(tokens=tokens, entities=entities, bigrams=set(pairwise(ordered)))

    def evidence(self, qf: QueryFeatures, candidate: RerankCandidate) -> dict[str, float]:
        """Absolute (not set-relative) features in [0, 1]."""
        text_tokens = _content_tokens(candidate.text)
        token_set = set(text_tokens)
        feats: dict[str, float] = {}
        if qf.tokens:
            feats["term_coverage"] = sum(1 for t in qf.tokens if t in token_set) / len(qf.tokens)
        if qf.entities:
            folded_text = fold_ascii(candidate.text.lower())
            cand_entities = {fold_ascii(e.lower()) for e in candidate.entities}
            hit = sum(1 for e in qf.entities if e in cand_entities or e in folded_text)
            feats["entity_coverage"] = hit / len(qf.entities)
        if qf.bigrams:
            text_bigrams = set(pairwise(text_tokens))
            feats["phrase"] = len(qf.bigrams & text_bigrams) / len(qf.bigrams)
        feats["length"] = min(1.0, len(text_tokens) / 8.0)
        return feats

    def rerank(self, query: str, candidates: list[RerankCandidate], *, top_k: int) -> list[RerankResult]:
        if not candidates:
            return []
        qf = self.query_features(query)

        normalised: dict[str, dict[str, float]] = {}
        for channel in CHANNEL_FEATURES:
            raw = {c.id: float(c.features[channel]) for c in candidates if channel in c.features}
            if raw:
                normalised[channel] = _minmax(raw)

        timestamps = {c.id: _parse_ts(c.timestamp) for c in candidates}
        known = [ts for ts in timestamps.values() if ts is not None]
        reference = max(known) if known else None

        results: list[RerankResult] = []
        for candidate in candidates:
            feats: dict[str, float] = {}
            for channel, values in normalised.items():
                # A candidate missing from a channel gets 0 for it (it was not retrieved there).
                feats[channel] = values.get(candidate.id, 0.0)
            feats.update(self.evidence(qf, candidate))
            ts = timestamps[candidate.id]
            if reference is not None and ts is not None:
                age_days = max(0.0, (reference - ts).total_seconds() / 86400.0)
                feats["recency"] = 0.5 ** (age_days / self.recency_half_life_days)
            if candidate.memory_type and "type_prior" in candidate.features:
                feats["type_prior"] = float(candidate.features["type_prior"])

            used = {name: w for name, w in self.weights.items() if name in feats and w}
            total_w = sum(used.values()) or 1.0
            score = sum(w * feats[name] for name, w in used.items()) / total_w
            breakdown = {f"f_{name}": round(val, 6) for name, val in feats.items()}
            breakdown["rerank"] = round(score, 6)
            results.append(RerankResult(id=candidate.id, score=round(score, 6), breakdown=breakdown))

        order = {c.id: i for i, c in enumerate(candidates)}
        results.sort(key=lambda r: (-r.score, order[r.id]))
        return results[:top_k]


class NoopReranker:
    """Keeps the incoming (RRF) order; scores decrease by rank so MMR still has a relevance signal."""

    name = "none"

    def rerank(self, query: str, candidates: list[RerankCandidate], *, top_k: int) -> list[RerankResult]:
        n = len(candidates)
        return [
            RerankResult(id=c.id, score=round(1.0 - i / max(n, 1), 6), breakdown={"rerank": round(1.0 - i / max(n, 1), 6)})
            for i, c in enumerate(candidates[:top_k])
        ]


class CrossEncoderReranker:
    """OpenAI/Cohere/Jina-style ``POST {base}/rerank`` with ``{model, query, documents}``.

    The response schema is parsed leniently: ``results`` or ``data`` items with ``index`` and
    ``relevance_score`` (or ``score``), or a top-level ``scores`` list aligned with documents.
    """

    name = "cross_encoder"

    def __init__(self, client: OGClient, model: str, *, max_chars: int = 2000):
        self.client = client
        self.model = model
        self.max_chars = max_chars

    def score(self, query: str, documents: list[str]) -> list[float]:
        body = {"model": self.model, "query": query, "documents": [d[: self.max_chars] for d in documents]}
        payload = self.client.post_json("rerank", body, action="rerank")
        return parse_rerank_scores(payload, len(documents))

    def rerank(self, query: str, candidates: list[RerankCandidate], *, top_k: int) -> list[RerankResult]:
        if not candidates:
            return []
        scores = self.score(query, [c.text for c in candidates])
        order = {c.id: i for i, c in enumerate(candidates)}
        results = [
            RerankResult(id=c.id, score=round(s, 6), breakdown={"rerank": round(s, 6), "cross_encoder": round(s, 6)})
            for c, s in zip(candidates, scores, strict=True)
        ]
        results.sort(key=lambda r: (-r.score, order[r.id]))
        return results[:top_k]


def parse_rerank_scores(payload: Any, n_documents: int) -> list[float]:
    """Return one finite score per document, or raise OGProviderError."""
    if isinstance(payload, dict) and isinstance(payload.get("scores"), list):
        raw = payload["scores"]
        if len(raw) != n_documents:
            raise OGProviderError("rerank: scores length mismatch")
        scores = [float(x) for x in raw]
    else:
        items = None
        if isinstance(payload, dict):
            items = payload.get("results", payload.get("data"))
        elif isinstance(payload, list):
            items = payload
        if not isinstance(items, list):
            raise OGProviderError("rerank: unexpected response shape")
        scores = [float("-inf")] * n_documents
        seen: set[int] = set()
        for item in items:
            if not isinstance(item, dict) or "index" not in item:
                raise OGProviderError("rerank: result item without index")
            idx = int(item["index"])
            value = item.get("relevance_score", item.get("score"))
            if value is None or not 0 <= idx < n_documents or idx in seen:
                raise OGProviderError("rerank: invalid result item")
            seen.add(idx)
            scores[idx] = float(value)
        if not seen:
            raise OGProviderError("rerank: empty results")
    if any(math.isnan(s) for s in scores):
        raise OGProviderError("rerank: NaN score")
    return scores


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def mmr(
    results: list[RerankResult],
    texts: dict[str, str],
    *,
    lambda_: float,
    top_k: int,
) -> list[RerankResult]:
    """Maximal Marginal Relevance over token-set Jaccard similarity (no vectors needed)."""
    if not results:
        return []
    rel = _minmax({r.id: r.score for r in results})
    token_sets = {r.id: set(_content_tokens(texts.get(r.id, ""))) for r in results}
    remaining = list(results)
    selected: list[RerankResult] = []
    while remaining and len(selected) < top_k:
        best, best_val = None, float("-inf")
        for r in remaining:
            redundancy = max((_jaccard(token_sets[r.id], token_sets[s.id]) for s in selected), default=0.0)
            val = lambda_ * rel[r.id] - (1.0 - lambda_) * redundancy
            if val > best_val:
                best, best_val = r, val
        assert best is not None
        remaining.remove(best)
        selected.append(
            RerankResult(id=best.id, score=best.score, breakdown={**best.breakdown, "mmr": round(best_val, 6)})
        )
    return selected


@dataclass
class RerankOutcome:
    results: list[RerankResult]
    mode: str
    low_confidence: bool
    fallback_reason: str | None = None
    info: dict[str, Any] = field(default_factory=dict)


class RerankPipeline:
    """reranker -> optional MMR -> top-k, with fallback to the feature reranker on provider errors."""

    def __init__(
        self,
        *,
        default_mode: RerankMode = "feature",
        top_n: int = 50,
        mmr_lambda: float | None = None,
        low_confidence_threshold: float = 0.2,
        feature: FeatureReranker | None = None,
        cross_encoder: CrossEncoderReranker | None = None,
    ):
        self.default_mode: RerankMode = default_mode
        self.top_n = top_n
        self.mmr_lambda = mmr_lambda
        self.low_confidence_threshold = low_confidence_threshold
        self.feature = feature or FeatureReranker()
        self.cross_encoder = cross_encoder
        self.noop = NoopReranker()
        self.fallbacks = FallbackTracker("cross_encoder reranker")

    def resolve(self, mode: RerankMode | str | None) -> RerankMode:
        resolved = mode or self.default_mode
        if resolved not in ("none", "feature", "cross_encoder"):
            raise ValueError(f"Unsupported rerank mode: {resolved}")
        return resolved  # type: ignore[return-value]

    def low_confidence(self, query: str, candidates: list[RerankCandidate], top: RerankResult | None) -> bool:
        """Weak absolute evidence on the best hit: little query-term/entity overlap and no strong dense match."""
        if top is None:
            return True
        by_id = {c.id: c for c in candidates}
        candidate = by_id.get(top.id)
        if candidate is None:
            return False
        ev = self.feature.evidence(self.feature.query_features(query), candidate)
        signals = [ev.get("term_coverage", 0.0), ev.get("entity_coverage", 0.0)]
        dense = candidate.features.get("dense")
        if dense is not None:
            signals.append(float(dense))
        return max(signals) < self.low_confidence_threshold

    def run(
        self,
        query: str,
        candidates: list[RerankCandidate],
        *,
        top_k: int,
        mode: RerankMode | None = None,
        mmr_lambda: float | None = None,
    ) -> RerankOutcome:
        mode = self.resolve(mode)
        lam = self.mmr_lambda if mmr_lambda is None else mmr_lambda
        fallback_reason: str | None = None
        used = mode
        pool = top_k if lam is None else min(len(candidates), max(top_k * 3, top_k))

        if mode == "none" or len(candidates) < 3:
            # Too few candidates for stable per-channel normalisation: keep the RRF order.
            used = "none" if mode == "none" else f"{mode}:skipped"
            results = self.noop.rerank(query, candidates, top_k=pool)
        elif mode == "cross_encoder":
            try:
                if self.cross_encoder is None:
                    raise OGProviderError("cross_encoder reranker is not configured")
                results = self.cross_encoder.rerank(query, candidates, top_k=pool)
                self.fallbacks.mark_ok()
            except Exception as exc:  # noqa: BLE001  network, schema, missing key: never fail the search
                fallback_reason = f"{type(exc).__name__}: {exc}"
                self.fallbacks.record(fallback_reason)
                action_log.record("rerank", "cross_encoder.fallback", status="error", error=fallback_reason)
                used = "feature"
                results = self.feature.rerank(query, candidates, top_k=pool)
        else:
            results = self.feature.rerank(query, candidates, top_k=pool)

        if lam is not None and results:
            results = mmr(results, {c.id: c.text for c in candidates}, lambda_=lam, top_k=top_k)
        results = results[:top_k]
        return RerankOutcome(
            results=results,
            mode=used,
            low_confidence=self.low_confidence(query, candidates, results[0] if results else None),
            fallback_reason=fallback_reason,
        )


    def status(self) -> dict[str, Any]:
        client = getattr(self.cross_encoder, "client", None)
        out = {
            "default_mode": self.default_mode,
            "cross_encoder_configured": self.cross_encoder is not None,
            "model": getattr(self.cross_encoder, "model", None),
            "base_url": getattr(client, "base_url", None),
            **self.fallbacks.snapshot(),
        }
        # cross_encoder asked for by default but not built (no key): every search uses feature.
        out["degraded"] = out["degraded"] or (self.default_mode == "cross_encoder" and self.cross_encoder is None)
        return out


def build_rerank_pipeline(settings: Any) -> RerankPipeline:
    """Build the pipeline from Settings; the provider reranker is created only when a key is set."""
    api_key = getattr(settings, "reranker_api_key", "") or getattr(settings, "og_api_key", "")
    base = getattr(settings, "reranker_base_url", "") or f"{getattr(settings, 'og_base_url', '').rstrip('/')}/rerank/v1"
    cross = None
    if api_key:
        client = OGClient(base, api_key, timeout=float(getattr(settings, "reranker_timeout_s", 10.0)))
        cross = CrossEncoderReranker(client, getattr(settings, "reranker_model", "decision-rerank"))
    elif getattr(settings, "default_reranker", "feature") == "cross_encoder":
        warn_once("cross_encoder reranker", "DEFAULT_RERANKER=cross_encoder but RERANKER_API_KEY and OG_API_KEY are empty")
    return RerankPipeline(
        default_mode=getattr(settings, "default_reranker", "feature"),
        top_n=int(getattr(settings, "rerank_top_n", 50)),
        mmr_lambda=getattr(settings, "mmr_lambda", None),
        low_confidence_threshold=float(getattr(settings, "rerank_low_confidence_threshold", 0.2)),
        feature=FeatureReranker(recency_half_life_days=float(getattr(settings, "recency_half_life_days", 30.0))),
        cross_encoder=cross,
    )
