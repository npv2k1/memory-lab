"""Clean rule-based entities and relations with the provider's Decisions model."""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, NamedTuple

from memory_lab.core.models import Entity, Relation
from memory_lab.documents.enrichment.extractor import PREDICATE_LABELS_VI, normalize_name
from memory_lab.providers.og import OGProviderError

# memory.classifier is imported only when refining: importing it loads the whole memory package,
# which itself imports document enrichment.
if TYPE_CHECKING:
    from memory_lab.memory.classifier import Answer, DecisionBackend, Question

MIN_CONFIDENCE = 0.6
MAX_ENTITIES = 40  # typed per text; the rest keep the rule result
MAX_PAIR_QUESTIONS = 60
MAX_SENTENCES_PER_PAIR = 2
MAX_QUESTIONS_PER_REQUEST = 20
MAX_SENTENCE_CHARS = 500  # longer sentences are cut before matching and sending

NOT_ENTITY = "not_entity"
NONE = "none"
CO_OCCURS = "co_occurs_with"
SYMMETRIC_PREDICATES = frozenset({"integrates_with"})
PREDICATES = tuple(p for p in PREDICATE_LABELS_VI if p != CO_OCCURS)

TYPE_DESCRIPTIONS: dict[str, str] = {
    "person": "người / a person",
    "organization": "tổ chức, công ty, phòng ban / an organization, company or team",
    "technology": "công nghệ, công cụ, ngôn ngữ / a technology, tool or language",
    "location": "địa điểm, khu vực / a place or area",
    "date": "ngày, mốc thời gian / a date or time",
    "concept": "khái niệm, quy trình, hoạt động / a concept, process or activity",
    "other": "thực thể khác / some other named thing",
    "system": "hệ thống phần mềm hoặc thiết bị điều khiển (MES, WMS, PLC) / a software or control system",
    "document": "chứng từ, phiếu, lệnh, danh mục (LSX, BOM) / a document, order, form or list",
    "material": "vật tư, nguyên liệu, bán thành phẩm, thành phẩm / a material or product",
    "attribute": "thuộc tính, đại lượng (số lượng, khối lượng) / an attribute or measure",
    NOT_ENTITY: (
        "không phải thực thể: từ thường, mảnh của một cụm từ dài hơn / "
        "not an entity: an ordinary word or a fragment of a longer phrase"
    ),
}

class _Pair(NamedTuple):
    a: str  # normalized names
    b: str
    sentence: str


def _sentences(text: str) -> list[str]:
    parts = (p.strip()[:MAX_SENTENCE_CHARS] for p in re.split(r"(?<=[.!?])\s+|\n+", text))
    return list(dict.fromkeys(p for p in parts if p))


def _mentions(entity: Entity, lowered: str) -> bool:
    names = {entity.normalized_name, *(normalize_name(a) for a in entity.aliases)}
    return any(n and re.search(rf"(?<!\w){re.escape(n)}(?!\w)", lowered) for n in names)


class DecisionRefiner:
    def __init__(self, backend: DecisionBackend, *, min_confidence: float = MIN_CONFIDENCE):
        self.backend = backend
        self.min_confidence = min_confidence

    def refine(
        self, text: str, entities: list[Entity], relations: list[Relation]
    ) -> tuple[list[Entity], list[Relation]]:
        """Drop noise, correct types, replace co-occurrence with a real predicate. Raises OGProviderError."""
        sentences = _sentences(text)
        present = {
            sentence: [e for e in entities if _mentions(e, re.sub(r"['’]s\b", "", " ".join(sentence.lower().split())))]
            for sentence in sentences
        }
        entities, noise = self._type_entities(entities, present)
        relations = [r for r in relations if r.subject not in noise and r.object not in noise]
        return entities, self._relate(entities, relations, present)

    def _type_entities(
        self, entities: list[Entity], present: dict[str, list[Entity]]
    ) -> tuple[list[Entity], set[str]]:
        from memory_lab.memory.classifier import Question

        first_sentence: dict[str, str] = {}
        for sentence, found in present.items():
            for entity in found:
                first_sentence.setdefault(entity.normalized_name, sentence)
        asked = [e for e in entities if e.normalized_name in first_sentence][:MAX_ENTITIES]
        items = []
        for entity in asked:
            sentence = first_sentence[entity.normalized_name]
            question = Question(
                "choice",
                f"What kind of entity is {json.dumps(entity.name, ensure_ascii=False)} in the sentence "
                f"{json.dumps(sentence, ensure_ascii=False)}?",
                TYPE_DESCRIPTIONS,
            )
            items.append((question, sentence))

        types: dict[str, str] = {}
        for entity, answer in zip(asked, self._ask(items), strict=True):
            if answer.confidence >= self.min_confidence and answer.choice in TYPE_DESCRIPTIONS:
                types[entity.normalized_name] = answer.choice
        noise = {name for name, kind in types.items() if kind == NOT_ENTITY}
        kept = [
            e.model_copy(update={"type": types.get(e.normalized_name, e.type)})
            for e in entities
            if e.normalized_name not in noise
        ]
        return kept, noise

    def _relate(
        self, entities: list[Entity], relations: list[Relation], present: dict[str, list[Entity]]
    ) -> list[Relation]:
        from memory_lab.memory.classifier import Question

        kept_names = {e.normalized_name: e.name for e in entities}
        explicit = {frozenset((r.subject, r.object)) for r in relations if r.predicate != CO_OCCURS}
        cooccurring = {frozenset((r.subject, r.object)): r for r in relations if r.predicate == CO_OCCURS}

        candidates: dict[frozenset[str], list[_Pair]] = {}
        for sentence, found in present.items():
            names = [e.normalized_name for e in found if e.normalized_name in kept_names]
            for i, a in enumerate(names):
                for b in names[i + 1 :]:
                    key = frozenset((a, b))
                    if a != b and key not in explicit:
                        candidates.setdefault(key, []).append(_Pair(a, b, sentence))
        # Pairs the rules already linked come first, so the limit cuts new pairs before them.
        ordered = sorted(candidates, key=lambda key: key not in cooccurring)
        pairs = [p for key in ordered for p in candidates[key][:MAX_SENTENCES_PER_PAIR]][:MAX_PAIR_QUESTIONS]

        items, options = [], []
        for pair in pairs:
            criteria, meaning = self._predicate_options(pair, kept_names)
            question = Question(
                "choice",
                f"Which relation between {json.dumps(kept_names[pair.a], ensure_ascii=False)} and "
                f"{json.dumps(kept_names[pair.b], ensure_ascii=False)} does the sentence "
                f"{json.dumps(pair.sentence, ensure_ascii=False)} state? Mind the direction. "
                f"Choose {NONE} if it states none of them.",
                criteria,
            )
            items.append((question, pair.sentence))
            options.append(meaning)

        found_relations: dict[tuple[str, str, str], Relation] = {}
        denied: dict[frozenset[str], int] = {}
        for pair, meaning, answer in zip(pairs, options, self._ask(items), strict=True):
            if answer.confidence < self.min_confidence:
                continue
            key = frozenset((pair.a, pair.b))
            if answer.choice == NONE:
                denied[key] = denied.get(key, 0) + 1
                continue
            if answer.choice not in meaning:
                continue
            subject, predicate, obj = meaning[answer.choice]
            previous = found_relations.get((subject, predicate, obj))
            if previous is None or answer.confidence > previous.confidence:
                found_relations[(subject, predicate, obj)] = Relation(
                    subject=subject,
                    predicate=predicate,
                    object=obj,
                    evidence_id=self._evidence_id(key, cooccurring, relations),
                    confidence=answer.confidence,
                    evidence=pair.sentence,
                    source="decisions",
                )

        replaced = {frozenset((r.subject, r.object)) for r in found_relations.values()}
        # "none" removes a co-occurrence only when every sentence holding the pair said so.
        replaced |= {key for key, count in denied.items() if count == len(candidates[key])}
        kept = [r for r in relations if r.predicate != CO_OCCURS or frozenset((r.subject, r.object)) not in replaced]
        return kept + list(found_relations.values())

    @staticmethod
    def _predicate_options(
        pair: _Pair, names: dict[str, str]
    ) -> tuple[dict[str, str], dict[str, tuple[str, str, str]]]:
        """Option labels for both directions of a pair, and what each label stands for."""
        criteria: dict[str, str] = {}
        meaning: dict[str, tuple[str, str, str]] = {}
        for predicate in PREDICATES:
            directions = [("ab", pair.a, pair.b)]
            if predicate not in SYMMETRIC_PREDICATES:
                directions.append(("ba", pair.b, pair.a))
            for direction, subject, obj in directions:
                label = f"{predicate}_{direction}"
                criteria[label] = (
                    f"{json.dumps(names[subject], ensure_ascii=False)} {predicate.replace('_', ' ')} "
                    f"{json.dumps(names[obj], ensure_ascii=False)} ({PREDICATE_LABELS_VI[predicate]})"
                )
                meaning[label] = (subject, predicate, obj)
        criteria[NONE] = "không có quan hệ nào ở trên / none of these relations is stated"
        return criteria, meaning

    @staticmethod
    def _evidence_id(
        pair: frozenset[str], cooccurring: dict[frozenset[str], Relation], relations: list[Relation]
    ) -> str:
        if pair in cooccurring:
            return cooccurring[pair].evidence_id
        # A new pair: take the id of a relation on either entity, else of the text's other relations.
        touching = [r for r in relations if pair & {r.subject, r.object}]
        return next((r.evidence_id for r in touching + relations if r.evidence_id), "")

    def _ask(self, items: list[tuple[Question, str]]) -> list[Answer]:
        """Answer the questions in order, ``MAX_QUESTIONS_PER_REQUEST`` per request."""
        answers: list[Answer] = []
        for start in range(0, len(items), MAX_QUESTIONS_PER_REQUEST):
            batch = items[start : start + MAX_QUESTIONS_PER_REQUEST]
            questions = {f"q{i}": question for i, (question, _) in enumerate(batch)}
            input_text = "\n".join(dict.fromkeys(sentence for _, sentence in batch))
            try:
                result = self.backend.evaluate(input_text, questions)
                answers.extend(result[name] for name in questions)
            except (AttributeError, KeyError, TypeError, ValueError) as exc:  # malformed provider answer
                raise OGProviderError(f"decisions: unusable answer ({type(exc).__name__})") from exc
        return answers
