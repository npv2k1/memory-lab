"""Merge different spellings of one entity ("Postgres" and "PostgreSQL") into one node.

Only the alias table and safe spelling variants (case, hyphens, spaces) merge names,
never string similarity: "MES" and "MESX" stay two entities.
"""

import re
import unicodedata

from memory_lab.core.models import Entity, Relation
from memory_lab.documents.enrichment.extractor import KNOWN_TECH, MANUFACTURING_GLOSSARY, normalize_name

_SEPARATORS = re.compile(r"[\s_-]+")

# compact spelling -> id, and id -> (display name, type) for the ids of the table
_ALIASES: dict[str, str] = {}
_KNOWN: dict[str, tuple[str, str]] = {}


def _compact(name: str) -> str:
    return _SEPARATORS.sub("", name)


for _spelling, (_name, _type) in KNOWN_TECH.items():
    _id = normalize_name(_name)
    _KNOWN[_id] = (_name, _type)
    _ALIASES[_compact(_spelling)] = _ALIASES[_compact(_id)] = _id
for _id, (_name, _type, _full_names) in MANUFACTURING_GLOSSARY.items():
    _KNOWN[_id] = (_name, _type)
    for _spelling in (_id, *_full_names):
        _ALIASES[_compact(_spelling)] = _id
_ALIASES["k8s"] = "kubernetes"

# When two spellings disagree, the type listed first wins
_TYPE_RANK = (
    "person", "system", "document", "material", "attribute", "location", "date",
    "organization", "technology", "concept", "other",
)


def canonical_name(name: str) -> str:
    """The normalized id every spelling of an entity maps to."""
    spaced = normalize_name(_SEPARATORS.sub(" ", unicodedata.normalize("NFC", name)))
    return _ALIASES.get(_compact(spaced), spaced)


def _variant_key(ident: str) -> str:
    # Spacing carries meaning in Vietnamese syllables, so only ASCII names ignore it
    return _compact(ident) if ident.isascii() else ident


def resolve(entities: list[Entity], relations: list[Relation]) -> tuple[list[Entity], list[Relation]]:
    """Merge duplicate entities and point relations at the merged ids."""
    groups: dict[str, list[tuple[str, Entity]]] = {}
    for entity in entities:
        ident = canonical_name(entity.normalized_name or entity.name)
        if ident:
            groups.setdefault(_variant_key(ident), []).append((ident, entity))

    merged: list[Entity] = []
    ids: dict[str, str] = {}  # variant key -> id of the merged entity
    for key, members in groups.items():
        # the table's id, else the spelling with the most words ("open gateway" over "opengateway")
        ident = max((i for i, _ in members), key=lambda i: (i in _KNOWN, i.count(" "), i))
        ids[key] = ident
        spellings = {s for _, e in members for s in (e.name, *e.aliases)}
        if ident in _KNOWN:
            name, etype = _KNOWN[ident]
        else:
            name = min((e.name for _, e in members), key=lambda n: (normalize_name(n) != ident, n))
            etype = min((e.type for _, e in members), key=_TYPE_RANK.index)
        merged.append(
            Entity(name=name, normalized_name=ident, type=etype, aliases=sorted(spellings - {name}))  # type: ignore[arg-type]
        )

    def target(endpoint: str) -> str:
        ident = canonical_name(endpoint)
        return ids.get(_variant_key(ident), ident)

    unique: dict[tuple, Relation] = {}
    for relation in relations:
        subject, obj = target(relation.subject), target(relation.object)
        if relation.predicate == "co_occurs_with":  # symmetric
            subject, obj = sorted((subject, obj))
        if not subject or not obj or subject == obj:
            continue
        candidate = relation.model_copy(update={"subject": subject, "object": obj})
        # one per chunk and validity period: provenance and history must survive
        key = (subject, relation.predicate, obj, relation.evidence_id, relation.valid_at or "", relation.invalid_at or "")
        best = unique.get(key)
        if best is None or (candidate.confidence, candidate.evidence, candidate.source) > (
            best.confidence, best.evidence, best.source
        ):
            unique[key] = candidate

    return sorted(merged, key=lambda e: e.normalized_name), [unique[key] for key in sorted(unique)]
