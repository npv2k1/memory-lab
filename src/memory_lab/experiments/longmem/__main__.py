"""CLI: python -m memory_lab.experiments.longmem --dataset locomo --path data/locomo10.json"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from memory_lab.experiments.longmem.datasets import load_dataset
from memory_lab.experiments.longmem.runner import (
    BenchmarkConfig,
    HashingEmbeddings,
    format_report,
    run_benchmark,
    strip_per_question,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Retrieval benchmark on LongMemEval-S / LoCoMo")
    parser.add_argument("--dataset", choices=["longmemeval", "locomo"], required=True)
    parser.add_argument("--path", required=True, help="Path to the dataset JSON file")
    parser.add_argument("--strategy", choices=["zero_token", "graph", "vector", "hybrid"], default="zero_token")
    parser.add_argument("--k", default="5,10", help="Comma-separated cut-offs, e.g. 5,10")
    parser.add_argument("--limit", type=int, default=None, help="Max conversations to load")
    parser.add_argument("--questions", type=int, default=None, help="Max questions to ask in total")
    parser.add_argument(
        "--embedding",
        choices=["hashing", "settings"],
        default="hashing",
        help="hashing = offline hashing embedder; settings = EMBEDDING_* settings (OpenAI-compatible)",
    )
    parser.add_argument("--out", default=None, help="Write the full JSON report here")
    args = parser.parse_args(argv)

    embedding, identity = HashingEmbeddings(), "hashing-256"
    if args.embedding == "settings":
        from memory_lab.core.config import Settings
        from memory_lab.retrieval.embedding import OpenAIEmbeddings

        settings = Settings()
        embedding = OpenAIEmbeddings(settings.embedding_base_url, settings.embedding_api_key, settings.embedding_model)
        identity = f"{settings.embedding_base_url}:{settings.embedding_model}"

    conversations = load_dataset(args.dataset, args.path, limit=args.limit)
    config = BenchmarkConfig(
        strategy=args.strategy,
        ks=[int(k) for k in args.k.split(",") if k.strip()],
        embedding=embedding,
        embedding_identity=identity,
        question_limit=args.questions,
    )
    report = run_benchmark(conversations, config, progress=lambda msg: print(msg, file=sys.stderr))
    report["dataset"] = args.dataset
    if args.out:
        Path(args.out).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(strip_per_question(report), ensure_ascii=False, indent=2))
    print()
    print(format_report(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
