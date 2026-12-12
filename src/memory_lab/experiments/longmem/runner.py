"""Retrieval-only benchmark runner over LongMemEval/LoCoMo conversations."""

from __future__ import annotations

import hashlib
import math
import statistics
import tempfile
import time
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from memory_lab.core.contracts import EmbeddingProvider
from memory_lab.core.models import MemorySearchHit, MemoryStrategyName
from memory_lab.experiments.longmem.datasets import BenchConversation, BenchQuestion
from memory_lab.memory.service import MemoryService
from memory_lab.storage.filesystem.store import FileStore

TURN_ID_KEY = "bench_turn_id"


class HashingEmbeddings:
    """Deterministic bag-of-words hashing embedder: no network, good enough for smoke runs."""

    def __init__(self, dims: int = 256):
        self.dims = dims

    def embed(self, texts: list[str]) -> list[list[float]]:
        vectors = []
        for text in texts:
            vec = [0.0] * self.dims
            for token in text.lower().split():
                h = int.from_bytes(hashlib.blake2b(token.encode(), digest_size=4).digest(), "little")
                vec[h % self.dims] += 1.0
            norm = math.sqrt(sum(v * v for v in vec)) or 1.0
            vectors.append([v / norm for v in vec])
        return vectors


@dataclass
class BenchmarkConfig:
    strategy: MemoryStrategyName = "zero_token"
    ks: list[int] = field(default_factory=lambda: [5, 10])
    embedding: EmbeddingProvider | None = None
    embedding_identity: str = "hashing-256"
    work_dir: Path | None = None  # temp stores go here; default: system temp dir
    question_limit: int | None = None


def _turn_timestamp(session_ts: str, offset: int) -> str:
    """Spread a session's turns one second apart so their order survives timestamp sorting."""
    try:
        base = datetime.fromisoformat(session_ts.replace("Z", "+00:00"))
    except ValueError:
        return session_ts
    return (base + timedelta(seconds=offset)).isoformat().replace("+00:00", "Z")


def _ingest(memory: MemoryService, conversation: BenchConversation, strategy: MemoryStrategyName) -> None:
    for session in conversation.sessions:
        for offset, turn in enumerate(session.turns):
            memory.store_memory(
                content=turn.content,
                session_id=session.id,
                role=turn.role if turn.role in {"user", "assistant", "system", "tool"} else "user",
                strategy=strategy,
                timestamp=_turn_timestamp(session.timestamp, offset),
                metadata={TURN_ID_KEY: turn.id},
            )


def _ndcg(flags: list[bool], total_relevant: int, k: int) -> float:
    if total_relevant <= 0:
        return 0.0
    dcg = sum(1.0 / math.log2(rank + 1) for rank, rel in enumerate(flags[:k], start=1) if rel)
    ideal = sum(1.0 / math.log2(rank + 1) for rank in range(1, min(total_relevant, k) + 1))
    return dcg / ideal if ideal else 0.0


def score_question(question: BenchQuestion, hits: list[MemorySearchHit], ks: list[int]) -> dict[str, float]:
    """Session- and turn-level retrieval metrics for one question."""
    hit_sessions = [h.record.session_id for h in hits]
    hit_turns = [str(h.record.metadata.get(TURN_ID_KEY, "")) for h in hits]
    evidence_sessions = set(question.evidence_session_ids)
    evidence_turns = set(question.evidence_turn_ids)
    scores: dict[str, float] = {}
    for k in ks:
        top_sessions = set(hit_sessions[:k])
        if evidence_sessions:
            scores[f"session_recall_any@{k}"] = float(bool(top_sessions & evidence_sessions))
            scores[f"session_recall_all@{k}"] = float(evidence_sessions <= top_sessions)
        if evidence_turns:
            found = evidence_turns & set(hit_turns[:k])
            scores[f"turn_recall@{k}"] = len(found) / len(evidence_turns)
            scores[f"turn_recall_all@{k}"] = float(found == evidence_turns)
            scores[f"turn_ndcg@{k}"] = _ndcg([t in evidence_turns for t in hit_turns], len(evidence_turns), k)
        elif evidence_sessions:
            flags = [s in evidence_sessions for s in hit_sessions]
            scores[f"session_ndcg@{k}"] = _ndcg(flags, len(evidence_sessions), k)
    return scores


def _mean(values: list[float]) -> float:
    return round(sum(values) / len(values), 4) if values else 0.0


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, math.ceil(pct / 100 * len(ordered)) - 1))
    return round(ordered[idx], 2)


def run_benchmark(
    conversations: list[BenchConversation],
    config: BenchmarkConfig,
    *,
    progress: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Ingest each conversation into its own temporary store, ask its questions, aggregate."""
    embedding = config.embedding or HashingEmbeddings()
    max_k = max(config.ks)
    per_question: list[dict[str, Any]] = []
    search_ms: list[float] = []
    ingest_s = 0.0
    asked = 0

    for conversation in conversations:
        if config.question_limit is not None and asked >= config.question_limit:
            break
        with tempfile.TemporaryDirectory(dir=config.work_dir, prefix="longmem-") as tmp:
            memory = MemoryService(
                FileStore(Path(tmp)), embedding, None, config.embedding_identity, default_strategy=config.strategy
            )
            started = time.perf_counter()
            _ingest(memory, conversation, config.strategy)
            ingest_s += time.perf_counter() - started
            for question in conversation.questions:
                if config.question_limit is not None and asked >= config.question_limit:
                    break
                asked += 1
                t0 = time.perf_counter()
                hits = memory.search_memory(question.question, strategy=config.strategy, limit=max_k)
                search_ms.append((time.perf_counter() - t0) * 1000.0)
                row: dict[str, Any] = {
                    "conversation_id": conversation.id,
                    "question_id": question.id,
                    "question_type": question.question_type,
                    "abstention": question.abstention,
                    "retrieved_sessions": [h.record.session_id for h in hits],
                    "retrieved_turns": [str(h.record.metadata.get(TURN_ID_KEY, "")) for h in hits],
                    "scores": {} if question.abstention else score_question(question, hits, config.ks),
                }
                per_question.append(row)
        if progress:
            progress(f"{conversation.id}: {conversation.turn_count} turns, {asked} questions so far")

    by_type: dict[str, dict[str, list[float]]] = defaultdict(lambda: defaultdict(list))
    overall: dict[str, list[float]] = defaultdict(list)
    counts: dict[str, int] = defaultdict(int)
    abstentions = 0
    for row in per_question:
        if row["abstention"]:
            abstentions += 1
            continue
        counts[row["question_type"]] += 1
        for metric, value in row["scores"].items():
            by_type[row["question_type"]][metric].append(value)
            overall[metric].append(value)

    return {
        "config": {
            "strategy": config.strategy,
            "ks": config.ks,
            "embedding_identity": config.embedding_identity,
        },
        "conversations": len({row["conversation_id"] for row in per_question}),
        "questions": len(per_question),
        "scored_questions": len(per_question) - abstentions,
        "abstention_questions_skipped": abstentions,
        "overall": {m: _mean(v) for m, v in sorted(overall.items())},
        "by_question_type": {
            qtype: {"count": counts[qtype], **{m: _mean(v) for m, v in sorted(metrics.items())}}
            for qtype, metrics in sorted(by_type.items())
        },
        "latency": {
            "ingest_seconds": round(ingest_s, 2),
            "search_ms_p50": round(statistics.median(search_ms), 2) if search_ms else 0.0,
            "search_ms_p95": _percentile(search_ms, 95),
        },
        "per_question": per_question,
    }


def format_report(report: dict[str, Any], *, metrics: list[str] | None = None) -> str:
    """Markdown table: one row per question type plus overall."""
    names = metrics or [m for m in report["overall"] if "recall" in m]
    header = "| question type | n | " + " | ".join(names) + " |"
    lines = [header, "|" + "---|" * (len(names) + 2)]
    for qtype, row in report["by_question_type"].items():
        lines.append(f"| {qtype} | {row['count']} | " + " | ".join(f"{row.get(m, 0.0):.3f}" for m in names) + " |")
    lines.append(
        f"| **overall** | {report['scored_questions']} | "
        + " | ".join(f"{report['overall'].get(m, 0.0):.3f}" for m in names)
        + " |"
    )
    return "\n".join(lines)


def strip_per_question(report: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in report.items() if k != "per_question"}


__all__ = ["BenchmarkConfig", "HashingEmbeddings", "format_report", "run_benchmark", "score_question", "asdict"]
