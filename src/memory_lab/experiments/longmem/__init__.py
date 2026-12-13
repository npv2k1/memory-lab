"""Long-term conversational memory benchmarks (LongMemEval-S, LoCoMo).

Each conversation is ingested into a fresh, temporary memory store, so benchmark runs never
touch live memory and are reproducible. Scoring is retrieval-only (no LLM): recall_any@k,
recall_all@k and nDCG@k against the evidence sessions/turns, broken down by question type.
"""

from memory_lab.experiments.longmem.datasets import (
    BenchConversation,
    BenchQuestion,
    BenchSession,
    BenchTurn,
    load_dataset,
    load_locomo,
    load_longmemeval,
)
from memory_lab.experiments.longmem.runner import BenchmarkConfig, run_benchmark

__all__ = [
    "BenchConversation",
    "BenchQuestion",
    "BenchSession",
    "BenchTurn",
    "BenchmarkConfig",
    "load_dataset",
    "load_locomo",
    "load_longmemeval",
    "run_benchmark",
]
