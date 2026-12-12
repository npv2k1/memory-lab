"""Loaders that map LongMemEval and LoCoMo files onto one conversation/question model.

The files are not shipped with the repo. Download them yourself:

- LongMemEval-S: ``longmemeval_s_cleaned.json`` from the Hugging Face dataset
  ``xiaowu0162/longmemeval-cleaned`` (or ``longmemeval_s.json`` from the original release).
- LoCoMo: ``data/locomo10.json`` from github.com/snap-research/locomo.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

DatasetName = Literal["longmemeval", "locomo"]

# LoCoMo QA categories as used by the LoCoMo authors and later papers (Mem0, Zep...).
LOCOMO_CATEGORIES = {
    1: "multi_hop",
    2: "temporal",
    3: "open_domain",
    4: "single_hop",
    5: "adversarial",
}


@dataclass
class BenchTurn:
    id: str
    role: str
    content: str
    has_answer: bool = False


@dataclass
class BenchSession:
    id: str
    timestamp: str  # ISO-8601 UTC
    turns: list[BenchTurn] = field(default_factory=list)


@dataclass
class BenchQuestion:
    id: str
    question: str
    question_type: str
    answer: str
    question_date: str | None = None
    evidence_session_ids: list[str] = field(default_factory=list)
    evidence_turn_ids: list[str] = field(default_factory=list)
    abstention: bool = False


@dataclass
class BenchConversation:
    id: str
    sessions: list[BenchSession]
    questions: list[BenchQuestion]

    @property
    def turn_count(self) -> int:
        return sum(len(s.turns) for s in self.sessions)


def _iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def parse_longmemeval_date(value: str | None) -> str | None:
    """'2023/05/20 (Sat) 02:21' -> '2023-05-20T02:21:00Z'."""
    if not value:
        return None
    clean = re.sub(r"\s*\([A-Za-z]{3}\)\s*", " ", value).strip()
    for fmt in ("%Y/%m/%d %H:%M", "%Y/%m/%d"):
        try:
            return _iso(datetime.strptime(clean, fmt))
        except ValueError:
            continue
    return None


def parse_locomo_date(value: str | None) -> str | None:
    """'1:56 pm on 8 May, 2023' -> '2023-05-08T13:56:00Z'."""
    if not value:
        return None
    clean = " ".join(value.replace(",", "").split())
    for fmt in ("%I:%M %p on %d %B %Y", "%I:%M %p on %d %b %Y", "%d %B %Y"):
        try:
            return _iso(datetime.strptime(clean, fmt))
        except ValueError:
            continue
    return None


def load_longmemeval(path: str | Path, *, limit: int | None = None) -> list[BenchConversation]:
    """One conversation per question: LongMemEval gives each question its own haystack."""
    items = json.loads(Path(path).read_text(encoding="utf-8"))
    conversations: list[BenchConversation] = []
    for item in items[: limit or None]:
        qid = str(item["question_id"])
        sessions: list[BenchSession] = []
        session_ids = item.get("haystack_session_ids") or []
        dates = item.get("haystack_dates") or []
        for idx, raw_turns in enumerate(item.get("haystack_sessions") or []):
            sid = str(session_ids[idx]) if idx < len(session_ids) else f"s{idx}"
            ts = parse_longmemeval_date(dates[idx] if idx < len(dates) else None) or "2023-01-01T00:00:00Z"
            turns = [
                BenchTurn(
                    id=f"{sid}:{t_idx}",
                    role=turn.get("role", "user"),
                    content=str(turn.get("content", "")),
                    has_answer=bool(turn.get("has_answer")),
                )
                for t_idx, turn in enumerate(raw_turns)
                if str(turn.get("content", "")).strip()
            ]
            sessions.append(BenchSession(id=sid, timestamp=ts, turns=turns))
        evidence_turns = [t.id for s in sessions for t in s.turns if t.has_answer]
        question = BenchQuestion(
            id=qid,
            question=str(item["question"]),
            question_type=str(item.get("question_type", "unknown")),
            answer=str(item.get("answer", "")),
            question_date=parse_longmemeval_date(item.get("question_date")),
            evidence_session_ids=[str(s) for s in item.get("answer_session_ids") or []],
            evidence_turn_ids=evidence_turns,
            abstention=qid.endswith("_abs"),
        )
        conversations.append(BenchConversation(id=qid, sessions=sessions, questions=[question]))
    return conversations


def load_locomo(path: str | Path, *, limit: int | None = None) -> list[BenchConversation]:
    """One conversation per LoCoMo sample; all of its QA pairs share the ingested memory."""
    samples = json.loads(Path(path).read_text(encoding="utf-8"))
    conversations: list[BenchConversation] = []
    for sample in samples[: limit or None]:
        conv = sample["conversation"]
        speaker_a = conv.get("speaker_a")
        session_keys = sorted(
            (k for k in conv if re.fullmatch(r"session_\d+", k)), key=lambda k: int(k.split("_")[1])
        )
        sessions: list[BenchSession] = []
        for key in session_keys:
            number = key.split("_")[1]
            ts = parse_locomo_date(conv.get(f"{key}_date_time")) or "2023-01-01T00:00:00Z"
            turns: list[BenchTurn] = []
            for turn in conv.get(key) or []:
                text = str(turn.get("text", "")).strip()
                caption = turn.get("blip_caption")
                if caption:
                    text = f"{text} [shared image: {caption}]".strip()
                if not text:
                    continue
                speaker = turn.get("speaker", "")
                turns.append(
                    BenchTurn(
                        id=str(turn.get("dia_id")),
                        role="user" if speaker == speaker_a else "assistant",
                        content=f"{speaker}: {text}" if speaker else text,
                    )
                )
            sessions.append(BenchSession(id=f"D{number}", timestamp=ts, turns=turns))

        questions: list[BenchQuestion] = []
        for q_idx, qa in enumerate(sample.get("qa") or []):
            evidence = [str(e).strip() for e in qa.get("evidence") or [] if str(e).strip()]
            category = int(qa.get("category", 0) or 0)
            questions.append(
                BenchQuestion(
                    id=f"{sample.get('sample_id', len(conversations))}:{q_idx}",
                    question=str(qa["question"]),
                    question_type=LOCOMO_CATEGORIES.get(category, f"category_{category}"),
                    answer=str(qa.get("answer", qa.get("adversarial_answer", ""))),
                    evidence_session_ids=sorted({e.split(":")[0] for e in evidence if ":" in e}),
                    evidence_turn_ids=evidence,
                    abstention=category == 5,
                )
            )
        conversations.append(
            BenchConversation(id=str(sample.get("sample_id", len(conversations))), sessions=sessions, questions=questions)
        )
    return conversations


def load_dataset(name: DatasetName, path: str | Path, *, limit: int | None = None) -> list[BenchConversation]:
    if name == "longmemeval":
        return load_longmemeval(path, limit=limit)
    if name == "locomo":
        return load_locomo(path, limit=limit)
    raise ValueError(f"Unknown dataset: {name}")
