"""Memory type classification and admission scoring (#23).

``DecisionsBackend`` asks the provider's Decisions endpoint (OpenAI-like, og.vdaily.app,
model ``auto-classifier``) a set of typed questions about one observation and gets calibrated
probabilities back. ``RuleBasedClassifier`` is the offline fallback. ``CascadeClassifier``
tries the backend and falls back to rules on any error, missing key, invalid response or low
confidence, so storing a memory never fails because of the classifier.

Question kinds follow the provider request body (Gemini Decisions protocol, which the gateway
proxies at ``{OG_BASE_URL}/decision/v1/decisions``). Answers come back under ``answers`` keyed by
question name:
* ``noul``: yes/no, ``{"type": "noul", "noul": p, "confidence": max(p, 1 - p)}`` where ``noul``
  is P(yes). Example for a "no": ``{"confidence": 0.87, "noul": 0.13, "type": "noul"}``.
* ``choice``: one of the ``criteria`` labels, ``probabilities`` is a distribution over labels.
* ``score``: ordered levels, ``score`` is the expected level and ``probabilities`` is keyed by
  level index (``"0"``, ``"1"``, ...); indexes are mapped back to our level labels.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from memory_lab.core.models import MEMORY_TYPES, MemoryDecision
from memory_lab.documents.enrichment.extractor import fold_ascii
from memory_lab.providers.fallback import FallbackTracker, warn_once
from memory_lab.providers.og import OGClient, OGProviderError

QUESTIONS_VERSION = "2026-12-12.1"
TYPE_KEYS = ("episodic", "semantic", "procedural", "preference", "decision")
IMPORTANCE_LEVELS = ["trivial", "minor", "moderate", "important", "critical"]
ADMISSION_WEIGHTS = {"future_utility": 0.4, "importance": 0.3, "novelty": 0.3, "redundancy": 0.2}


@dataclass(frozen=True)
class Question:
    type: Literal["noul", "choice", "score"]
    instructions: str
    criteria: dict[str, str] | list[str] | None = None

    def to_body(self) -> dict[str, Any]:
        body: dict[str, Any] = {"type": self.type, "instructions": self.instructions}
        if self.criteria is not None:
            body["criteria"] = self.criteria
        return body


@dataclass
class Answer:
    kind: str
    p_yes: float | None = None
    probabilities: dict[str, float] = field(default_factory=dict)
    choice: str | None = None
    expected: float | None = None  # score questions: expected level index in [0, n-1]
    confidence: float = 0.0


def _noul(instructions: str) -> Question:
    return Question("noul", instructions)


MEMORY_QUESTIONS: dict[str, Question] = {
    "type_episodic": _noul(
        "Does `observation.content` describe a specific event or experience that happened (who/what/when)? "
        "Yes for a concrete happening; no for general facts, opinions, instructions or small talk."
    ),
    "type_semantic": _noul(
        "Does `observation.content` state a lasting fact about a person, entity or the world (role, attribute, "
        "relationship)? No for one-off events, opinions, how-to steps or small talk."
    ),
    "type_procedural": _noul(
        "Does `observation.content` describe how to do something (steps, a rule, a command, a workflow)? "
        "No if it only reports that something was done."
    ),
    "type_preference": _noul(
        "Does `observation.content` state a like, dislike, habit or preferred choice of the speaker or someone else?"
    ),
    "type_decision": _noul(
        "Does `observation.content` state a settled decision (chose A over B, will use X, agreed on Y), "
        "with or without a reason? No for options still being considered."
    ),
    "should_store": _noul(
        "Does `observation.content` contain any detail worth remembering later? "
        "No for greetings, thanks, acknowledgements or filler."
    ),
    "future_utility": _noul(
        "Could a detail in `observation.content` help answer a future question about the user or their work?"
    ),
    "importance": Question(
        "score",
        "How important is `observation.content` to remember for the long term?",
        list(IMPORTANCE_LEVELS),
    ),
    "novelty": _noul(
        "Does `observation.content` add information that is not already in `recent_memories`? "
        "Yes if `recent_memories` is empty."
    ),
    "redundancy": _noul(
        "Is everything in `observation.content` already stated in `recent_memories`? No if `recent_memories` is empty."
    ),
    "is_sensitive": _noul(
        "Does `observation.content` contain sensitive personal data (health, finances, credentials, secrets)?"
    ),
}


class DecisionBackend(Protocol):
    name: str
    model: str

    def evaluate(self, input_text: str, questions: dict[str, Question]) -> dict[str, Answer]: ...


class MemoryClassifier(Protocol):
    def classify(
        self, content: str, *, role: str = "user", timestamp: str | None = None, recent: list[dict[str, str]] | None = None
    ) -> MemoryDecision: ...


# --- response parsing -------------------------------------------------------------------------

# "noul" is the Gemini Decisions field for P(yes); the others cover earlier/alternative shapes.
_PROB_KEYS = ("noul", "probability", "p_yes", "yes", "prob", "p", "score", "value")
_CONTAINER_KEYS = ("answers", "results", "decisions", "outputs", "questions", "data")


def _prob(value: Any) -> float:
    p = float(value)
    if not 0.0 <= p <= 1.0:
        raise OGProviderError("decisions: probability out of range")
    return p


def _distribution(raw: Any, labels: list[str] | None) -> dict[str, float]:
    if isinstance(raw, list) and labels and len(raw) == len(labels) and all(not isinstance(x, dict) for x in raw):
        raw = dict(zip(labels, raw, strict=True))
    if isinstance(raw, list):
        raw = {str(item.get("label", item.get("option", item.get("name")))): item.get("probability", item.get("p"))
               for item in raw if isinstance(item, dict)}
    if not isinstance(raw, dict) or not raw:
        raise OGProviderError("decisions: missing probabilities")
    if labels and all(str(k).isdigit() for k in raw) and not set(map(str, raw)) & set(labels):
        # score answers key levels by index ("0".."n-1"); map them to our labels.
        if any(int(k) >= len(labels) for k in raw):
            raise OGProviderError("decisions: level index out of range")
        raw = {labels[int(k)]: v for k, v in raw.items()}
    dist = {str(k): _prob(v) for k, v in raw.items()}
    if abs(sum(dist.values()) - 1.0) > 0.05:
        raise OGProviderError("decisions: probabilities do not sum to 1")
    if labels and set(dist) - set(labels):
        raise OGProviderError("decisions: unknown option in probabilities")
    return dist


def _labels(question: Question) -> list[str] | None:
    if isinstance(question.criteria, dict):
        return list(question.criteria)
    if isinstance(question.criteria, list):
        return [str(x) for x in question.criteria]
    return None


def parse_answer(raw: Any, question: Question) -> Answer:
    labels = _labels(question)
    if question.type == "noul":
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            p = _prob(raw)
        elif isinstance(raw, dict):
            if isinstance(raw.get("probabilities"), dict) and "yes" in raw["probabilities"]:
                p = _prob(raw["probabilities"]["yes"])
            else:
                key = next((k for k in _PROB_KEYS if isinstance(raw.get(k), (int, float))), None)
                if key is None:
                    raise OGProviderError("decisions: noul answer without probability")
                p = _prob(raw[key])
        else:
            raise OGProviderError("decisions: unexpected noul answer")
        return Answer("noul", p_yes=p, confidence=max(p, 1.0 - p))

    if not isinstance(raw, dict):
        raise OGProviderError(f"decisions: unexpected {question.type} answer")
    dist = _distribution(raw.get("probabilities", raw.get("distribution")), labels) if (
        "probabilities" in raw or "distribution" in raw
    ) else {}
    if question.type == "choice":
        choice = raw.get("choice", raw.get("label"))
        if dist:
            best = max(dist, key=dist.__getitem__)
            if choice is not None and str(choice) != best:
                raise OGProviderError("decisions: choice is not the most likely option")
            choice = best
        if choice is None or (labels and str(choice) not in labels):
            raise OGProviderError("decisions: invalid choice")
        conf = raw.get("confidence", dist.get(str(choice), 0.0) if dist else 0.0)
        return Answer("choice", choice=str(choice), probabilities=dist, confidence=_prob(conf))

    # score
    expected: float | None = None
    if dist and labels:
        expected = sum(labels.index(k) * v for k, v in dist.items())
    elif isinstance(raw.get("expected", raw.get("score", raw.get("value"))), (int, float)):
        expected = float(raw.get("expected", raw.get("score", raw.get("value"))))
    if expected is None or (labels and not 0.0 <= expected <= len(labels) - 1):
        raise OGProviderError("decisions: invalid score answer")
    conf = raw.get("confidence", max(dist.values()) if dist else 0.0)
    return Answer("score", probabilities=dist, expected=expected, confidence=_prob(conf))


def parse_decisions(payload: Any, questions: dict[str, Question]) -> dict[str, Answer]:
    container: Any = payload
    if isinstance(payload, dict):
        for key in _CONTAINER_KEYS:
            if isinstance(payload.get(key), (dict, list)):
                container = payload[key]
                break
    if isinstance(container, list):
        container = {
            str(item.get("key", item.get("name", item.get("id")))): item for item in container if isinstance(item, dict)
        }
    if not isinstance(container, dict):
        raise OGProviderError("decisions: unexpected response shape")
    missing = [k for k in questions if k not in container]
    if missing:
        raise OGProviderError(f"decisions: missing answers for {', '.join(sorted(missing))}")
    return {key: parse_answer(container[key], q) for key, q in questions.items()}


# --- backends ---------------------------------------------------------------------------------


class DecisionsBackend:
    """``POST {base}/decisions`` with ``{model, input, questions}``; LRU-cached by request hash."""

    name = "decisions"

    def __init__(self, client: OGClient, model: str = "auto-classifier", *, cache_size: int = 512):
        self.client = client
        self.model = model
        self.cache_size = cache_size
        self._cache: OrderedDict[str, dict[str, Answer]] = OrderedDict()

    def evaluate(self, input_text: str, questions: dict[str, Question]) -> dict[str, Answer]:
        body = {"model": self.model, "input": input_text, "questions": {k: q.to_body() for k, q in questions.items()}}
        key = hashlib.sha256(json.dumps(body, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        if key in self._cache:
            self._cache.move_to_end(key)
            return self._cache[key]
        answers = parse_decisions(self.client.post_json("decisions", body, action="decisions"), questions)
        self._cache[key] = answers
        if len(self._cache) > self.cache_size:
            self._cache.popitem(last=False)
        return answers


# --- rules ------------------------------------------------------------------------------------

_CUES: dict[str, tuple[str, ...]] = {
    "preference": (
        "prefer", "favorite", "favourite", "i like", "i love", "i hate", "dislike", "enjoy", "rather",
        "thich", "ua thich", "ghet", "khong thich", "yeu thich", "hay dung",
    ),
    "decision": (
        "decided", "decide to", "we chose", "i chose", "going with", "will use", "agreed", "settled on", "switch to",
        "quyet dinh", "chot", "da chon", "chon dung", "thong nhat", "se dung", "chuyen sang",
    ),
    "procedural": (
        "how to", "step ", "steps", "first,", "then run", "run `", "to deploy", "workflow", "procedure", "make sure to",
        "cach ", "buoc ", "quy trinh", "huong dan", "chay lenh", "de trien khai",
    ),
    "episodic": (
        "yesterday", "today", "last week", "last month", "this morning", "met ", "went ", "visited", "happened",
        "hom qua", "hom nay", "tuan truoc", "thang truoc", "sang nay", "da gap", "da di", "vua ",
    ),
    "semantic": (
        " is a ", " is the ", " works at ", " works on ", " lives in ", " born ", " manages ", " reports to ",
        " la ", " lam viec tai ", " lam o ", " song o ", " quan ly ",
    ),
}
_CHITCHAT = re.compile(
    r"^\s*(hi|hello|hey|thanks?( you)?|thank you|ok(ay)?|cool|great|bye|good (morning|night)|"
    r"chao( ban)?|xin chao|cam on|ok nhe|vang|da|uh|u)\W*$",
    re.IGNORECASE,
)
_SENSITIVE = ("password", "mat khau", "api key", "credit card", "the tin dung", "salary", "luong", "diagnos", "benh ")


class RuleBasedClassifier:
    """Keyword/cue rules over accent-folded text (Vietnamese and English)."""

    def classify(
        self, content: str, *, role: str = "user", timestamp: str | None = None, recent: list[dict[str, str]] | None = None
    ) -> MemoryDecision:
        folded = f" {fold_ascii(content.lower())} "
        if _CHITCHAT.match(fold_ascii(content)):
            scores = {t: 0.05 for t in TYPE_KEYS}
            return MemoryDecision(
                memory_type="chitchat", type_scores=scores, admission={"should_store": 0.1}, admission_score=0.0,
                admitted=False, backend="rule", questions_version=QUESTIONS_VERSION,
            )
        scores = {t: (0.8 if any(cue in folded for cue in _CUES[t]) else 0.2) for t in TYPE_KEYS}
        order = ("decision", "preference", "procedural", "episodic", "semantic")
        best = next((t for t in order if scores[t] >= 0.8), "episodic")
        duplicate = any(fold_ascii(r.get("content", "").lower()).strip() == folded.strip() for r in recent or [])
        sensitive = 0.8 if any(cue in folded for cue in _SENSITIVE) else 0.1
        return MemoryDecision(
            memory_type=best,  # type: ignore[arg-type]
            type_scores=scores,
            admission={"should_store": 0.9, "redundancy": 0.9 if duplicate else 0.1},
            admission_score=None,
            admitted=not duplicate,
            is_sensitive=sensitive,
            backend="rule",
            questions_version=QUESTIONS_VERSION,
        )


# --- cascade ----------------------------------------------------------------------------------


def admission_score(answers: dict[str, Answer], weights: dict[str, float] | None = None) -> float:
    w = weights or ADMISSION_WEIGHTS
    should = answers["should_store"].p_yes or 0.0
    importance = (answers["importance"].expected or 0.0) / (len(IMPORTANCE_LEVELS) - 1)
    pos = w["future_utility"] * (answers["future_utility"].p_yes or 0.0) + w["importance"] * importance
    pos += w["novelty"] * (answers["novelty"].p_yes or 0.0)
    pos /= w["future_utility"] + w["importance"] + w["novelty"]
    return round(should * max(0.0, pos - w["redundancy"] * (answers["redundancy"].p_yes or 0.0)), 6)


class CascadeClassifier:
    def __init__(
        self,
        backend: DecisionBackend | None,
        *,
        rules: RuleBasedClassifier | None = None,
        min_confidence: float = 0.6,
        admission_threshold: float = 0.6,
        questions: dict[str, Question] | None = None,
    ):
        self.backend = backend
        self.rules = rules or RuleBasedClassifier()
        self.min_confidence = min_confidence
        self.admission_threshold = admission_threshold
        self.questions = questions or MEMORY_QUESTIONS
        self.fallbacks = FallbackTracker("memory classifier")

    @staticmethod
    def build_input(content: str, role: str, timestamp: str | None, recent: list[dict[str, str]] | None) -> str:
        recent = recent or []
        state = {
            "observation": {"content": content, "role": role, "timestamp": timestamp},
            "recent_memories": [{"content": r.get("content", ""), "timestamp": r.get("timestamp")} for r in recent],
            "exact_duplicate": any(r.get("content", "").strip() == content.strip() for r in recent),
        }
        return json.dumps(state, ensure_ascii=False)

    def _fallback(
        self,
        content: str,
        role: str,
        timestamp: str | None,
        recent: list[dict[str, str]] | None,
        reason: str,
        *,
        error: bool = True,
    ) -> MemoryDecision:
        self.fallbacks.record(reason, error=error)
        decision = self.rules.classify(content, role=role, timestamp=timestamp, recent=recent)
        return decision.model_copy(update={"fallback_reason": reason})

    def classify(
        self, content: str, *, role: str = "user", timestamp: str | None = None, recent: list[dict[str, str]] | None = None
    ) -> MemoryDecision:
        if self.backend is None:
            return self.rules.classify(content, role=role, timestamp=timestamp, recent=recent)
        try:
            answers = self.backend.evaluate(self.build_input(content, role, timestamp, recent), self.questions)
        except Exception as exc:  # noqa: BLE001  provider down, schema change, missing key: never block a store
            return self._fallback(content, role, timestamp, recent, f"{type(exc).__name__}: {exc}")

        type_scores = {t: round(answers[f"type_{t}"].p_yes or 0.0, 6) for t in TYPE_KEYS}
        confidence = sum(a.confidence for a in answers.values()) / len(answers)
        if confidence < self.min_confidence:
            # The provider answered; low confidence is an expected fallback, not misconfiguration.
            return self._fallback(content, role, timestamp, recent, f"low confidence {confidence:.2f}", error=False)
        self.fallbacks.mark_ok()

        should = answers["should_store"].p_yes or 0.0
        best = max(type_scores, key=type_scores.__getitem__)
        memory_type = "chitchat" if should < 0.3 and type_scores[best] < 0.5 else best
        score = admission_score(answers)
        return MemoryDecision(
            memory_type=memory_type,  # type: ignore[arg-type]
            type_scores=type_scores,
            admission={k: round(answers[k].p_yes or 0.0, 6) for k in ("should_store", "future_utility", "novelty", "redundancy")},
            admission_score=score,
            admitted=score >= self.admission_threshold,
            importance=round(1.0 + (answers["importance"].expected or 0.0), 3),
            is_sensitive=round(answers["is_sensitive"].p_yes or 0.0, 6),
            backend="decisions",
            model=getattr(self.backend, "model", None),
            questions_version=QUESTIONS_VERSION,
        )

    def status(self) -> dict[str, Any]:
        client = getattr(self.backend, "client", None)
        key_configured = bool(getattr(client, "configured", False)) if client is not None else None
        out = {
            "backend": getattr(self.backend, "name", None) or "rule",
            "model": getattr(self.backend, "model", None),
            "base_url": getattr(client, "base_url", None),
            "key_configured": key_configured,
            **self.fallbacks.snapshot(),
        }
        out["degraded"] = out["degraded"] or key_configured is False  # known before the first call
        return out


def build_memory_classifier(settings: Any) -> CascadeClassifier | None:
    mode = getattr(settings, "memory_classifier", "off")
    if mode == "off":
        return None
    backend = None
    if mode == "decisions":
        key = getattr(settings, "decisions_api_key", "") or getattr(settings, "og_api_key", "")
        base = (getattr(settings, "decisions_base_url", "") or (
            f"{getattr(settings, 'og_base_url', '').rstrip('/')}/decision/v1"
        )).rstrip("/")
        # The backend POSTs to "{base}/decisions"; accept a base that already ends with it
        # (e.g. copied from the provider's curl example) instead of calling .../decisions/decisions.
        base = base.removesuffix("/decisions")
        # Without a key the backend still exists, fails fast, and every record falls back to rules
        # with fallback_reason saying so. Say it once at startup too.
        if not key:
            warn_once("memory classifier", "MEMORY_CLASSIFIER=decisions but DECISIONS_API_KEY and OG_API_KEY are empty")
        backend = DecisionsBackend(
            OGClient(base, key, timeout=float(getattr(settings, "decisions_timeout_s", 5.0))),
            getattr(settings, "decisions_model", "auto-classifier"),
        )
    return CascadeClassifier(
        backend,
        min_confidence=float(getattr(settings, "decisions_min_confidence", 0.6)),
        admission_threshold=float(getattr(settings, "admission_threshold", 0.6)),
    )


__all__ = [
    "MEMORY_QUESTIONS",
    "MEMORY_TYPES",
    "Answer",
    "CascadeClassifier",
    "DecisionsBackend",
    "Question",
    "RuleBasedClassifier",
    "build_memory_classifier",
    "parse_decisions",
]
