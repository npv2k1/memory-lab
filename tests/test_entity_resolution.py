import pytest

from memory_lab.core.models import Entity, Relation
from memory_lab.documents.enrichment.resolution import canonical_name, resolve


def _entity(name: str, etype: str = "concept") -> Entity:
    return Entity(name=name, normalized_name=name.lower(), type=etype)


@pytest.mark.parametrize(
    ("spelling", "expected"),
    [
        ("Postgres", "postgresql"),
        ("Postgre SQL", "postgresql"),
        ("Scada", "scada"),
        ("Nguyên vật liệu", "nvl"),
        ("Bill of Materials", "bom"),
        ("Open-Gateway", "open gateway"),
        ("open_gateway", "open gateway"),
        ("nomic-embed-text", "nomic-embed-text"),
        ("MESX", "mesx"),
        ("Gateway", "gateway"),
    ],
)
def test_canonical_name_is_stable(spelling, expected):
    assert canonical_name(spelling) == expected
    assert canonical_name(expected) == expected


def test_resolve_merges_aliases_and_rewrites_relations():
    entities = [
        _entity("Postgres"),
        _entity("PostgreSQL", "technology"),
        _entity("OpenGateway"),
        _entity("Open Gateway", "system"),
        _entity("Gateway"),
        _entity("MES", "system"),
        _entity("MESX"),
    ]
    relations = [
        Relation(subject="opengateway", predicate="uses", object="postgres", confidence=0.6),
        Relation(subject="open gateway", predicate="uses", object="postgresql", confidence=0.9),
        Relation(subject="postgres", predicate="co_occurs_with", object="postgresql"),
        Relation(subject="mesx", predicate="depends_on", object="mes"),
    ]
    merged, rewritten = resolve(entities, relations)
    by_id = {e.normalized_name: e for e in merged}

    assert set(by_id) == {"postgresql", "open gateway", "gateway", "mes", "mesx"}
    assert by_id["postgresql"].name == "PostgreSQL"
    assert by_id["postgresql"].aliases == ["Postgres"]
    assert by_id["open gateway"].type == "system"
    assert by_id["open gateway"].aliases == ["OpenGateway"]
    assert [(r.subject, r.predicate, r.object, r.confidence) for r in rewritten] == [
        ("mesx", "depends_on", "mes", 1.0),
        ("open gateway", "uses", "postgresql", 0.9),
    ]
    # idempotent and independent of input order
    assert resolve(merged, rewritten) == (merged, rewritten)
    assert resolve(entities[::-1], relations[::-1]) == (merged, rewritten)


def test_resolve_keeps_history_and_provenance():
    relations = [
        Relation(subject="an", predicate="works_at", object="fpt", invalid_at="2026-01-01T00:00:00+00:00"),
        Relation(subject="an", predicate="works_at", object="fpt"),
        Relation(subject="an", predicate="works_at", object="fpt", evidence_id="chunk-2"),
    ]
    assert len(resolve([], relations)[1]) == 3


def test_resolve_does_not_ignore_spacing_in_vietnamese():
    merged, _ = resolve([_entity("Hà Nội"), _entity("Hàn ội")], [])
    assert len(merged) == 2
