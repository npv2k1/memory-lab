"""Document chunks in the entity graph (#34).

The behaviour tests also run on a real Neo4j when NEO4J_TEST_URL is set (any data of tenant "graph-test" is removed).
"""

import os

import pytest
from fastapi.testclient import TestClient
from qdrant_client import QdrantClient

from apps.api.main import create_app
from memory_lab.core.config import Settings
from memory_lab.core.models import Entity, MemoryRecord, PipelineConfig
from memory_lab.documents.pipeline.service import DocumentPipeline
from memory_lab.storage.filesystem.store import FileStore
from memory_lab.storage.graph.store import FileGraphStore, Neo4jGraphStore
from memory_lab.storage.qdrant.index import QdrantIndex

URL = os.getenv("NEO4J_TEST_URL", "")
TENANT = "graph-test"
CONFIG = PipelineConfig(parser="text", chunker="fixed", chunk_size=200, overlap=0)


class Embeddings:
    def embed(self, texts):
        return [[1.0, 0.5] for _ in texts]


@pytest.fixture(params=["files", pytest.param("neo4j", marks=pytest.mark.skipif(not URL, reason="NEO4J_TEST_URL"))])
def pipeline(request, tmp_path):
    store = FileStore(tmp_path)
    graph = FileGraphStore(store)
    if request.param == "neo4j":
        graph = Neo4jGraphStore(URL, "neo4j", os.getenv("NEO4J_TEST_PASSWORD", ""), tenant_id=TENANT)  # no mirror: errors show
        graph._cypher([{"statement": "MATCH (n {tenant_id: $t}) DETACH DELETE n", "parameters": {"t": TENANT}}])
    index = QdrantIndex(QdrantClient(":memory:"), "docs")
    return DocumentPipeline(store, Embeddings(), index, "fake", tenant_id=TENANT, graph=graph)


def add(pipeline, name, text, document_id=None, **metadata):
    doc = pipeline.store.ingest(name, text.encode(), document_id, **metadata)
    manifest = pipeline.process(doc.id, doc.version, CONFIG)
    assert "graph_error" not in manifest, manifest
    return doc


def found(pipeline, query, **options):
    return [hit.chunk.filename for hit in pipeline.search(query, 10, mode="graph", **options)]


def test_chunks_are_found_by_the_entities_they_mention(pipeline):
    add(pipeline, "both.txt", "Memory Lab uses Qdrant and Neo4j for retrieval.")
    add(pipeline, "one.txt", "PostgreSQL and Qdrant run on one server.", bank_id="work", tags=["ops"])
    add(pipeline, "none.txt", "Hôm nay trời đẹp.")

    assert found(pipeline, "how do Qdrant, neo4j work together?") == ["both.txt", "one.txt"]
    assert found(pipeline, "qdrant", filters={"bank_id": "work", "tags": "ops"}) == ["one.txt"]
    assert found(pipeline, "chuyện khác") == []


def test_filters_and_repeated_text(pipeline):
    small = PipelineConfig(parser="text", chunker="fixed", size_unit="chars", chunk_size=100, overlap=0)

    def store(name, text, **metadata):
        doc = pipeline.store.ingest(name, text.encode(), **metadata)
        pipeline.process(doc.id, doc.version, small)

    store("big.txt", "\n\n".join(f"Qdrant and Redis store item {i} " + "w" * 60 for i in range(520)))
    store("b.txt", "Qdrant is here.", bank_id="work")
    store("same.txt", ("Neo4j stores nodes. " + "filler " * 11 + "\n\n") * 4)
    assert found(pipeline, "Qdrant Redis", filters={"bank_id": "work"}) == ["b.txt"]
    assert found(pipeline, "neo4j") == ["same.txt"]
    assert len(found(pipeline, "neo4j", dedupe=False)) == 4
    assert [found(pipeline, "neo4j", pipeline_run_id=i) for i in ("a" * 300, "../../x", "\x00")] == [[], [], []]


def test_only_the_newest_version_and_run_count(pipeline):
    old = add(pipeline, "a.txt", "Qdrant stores vectors.", "family")
    new = add(pipeline, "a.txt", "PostgreSQL stores rows.", "family")
    pipeline.process(new.id, new.version, CONFIG)  # the same run again must not duplicate nodes

    assert found(pipeline, "qdrant") == []
    assert found(pipeline, "qdrant", versions="all") == found(pipeline, "qdrant", version=old.version) == ["a.txt"]
    assert found(pipeline, "postgresql") == ["a.txt"]


def test_deleting_a_run_or_document_removes_its_chunks(pipeline):
    doc = add(pipeline, "a.txt", "Qdrant stores vectors.")
    add(pipeline, "b.txt", "Qdrant is fast.")
    run_id = pipeline.latest_runs().runs[(doc.id, doc.version)]
    pipeline.delete_run(run_id)
    assert pipeline.graph.search_chunks(["qdrant"], [run_id], 10) == []
    assert found(pipeline, "qdrant") == ["b.txt"]

    other = add(pipeline, "c.txt", "Redis caches sessions.")
    run_id = pipeline.latest_runs().runs[(other.id, other.version)]
    pipeline.delete_document(other.id)
    assert pipeline.graph.search_chunks(["redis"], [run_id], 10) == []


@pytest.mark.skipif(not URL, reason="NEO4J_TEST_URL")
@pytest.mark.parametrize("pipeline", ["neo4j"], indirect=True)
def test_neo4j_document_relations(pipeline):
    def relations(key="chunk_id"):
        rows = pipeline.graph._cypher(
            [{
                "statement": f"MATCH ()-[r:RELATED {{tenant_id: $t}}]->() RETURN r.{key}",
                "parameters": {"t": TENANT},
            }]
        )
        return [row["row"][0] for row in rows["results"][0]["data"]]

    record = MemoryRecord(
        id="r1", strategy="graph", content="Qdrant", entities=[Entity(name="Qdrant", normalized_name="qdrant")]
    )
    pipeline.graph.upsert_record(record)
    before = pipeline.graph.query_by_entities(["qdrant"])
    doc = add(pipeline, "a.txt", "Alice uses Qdrant. Qdrant stores vectors.")
    written = relations()
    assert written and all(written)
    assert set(relations("document_id")) == {doc.id} and all(relations("run_id"))
    pipeline.process(doc.id, doc.version, CONFIG)  # the same run again must not duplicate relations
    assert sorted(relations()) == sorted(written)

    assert pipeline.graph.query_by_entities(["qdrant"]) == before
    pipeline.graph.delete_record("r1")
    assert len(relations()) == len(written)
    pipeline.delete_run(pipeline.latest_runs().runs[(doc.id, doc.version)])
    assert relations() == []


@pytest.mark.skipif(not URL, reason="NEO4J_TEST_URL")
@pytest.mark.parametrize("pipeline", ["neo4j"], indirect=True)
def test_neo4j_nodes_after_deletes(pipeline):
    def count(label):
        rows = pipeline.graph._cypher(
            [{"statement": f"MATCH (n:{label} {{tenant_id: $t}}) RETURN count(n)", "parameters": {"t": TENANT}}]
        )
        return rows["results"][0]["data"][0]["row"][0]

    record = MemoryRecord(
        id="r1", strategy="graph", content="Qdrant", entities=[Entity(name="Qdrant", normalized_name="qdrant")]
    )
    pipeline.graph.upsert_record(record)
    doc = add(pipeline, "a.txt", "Qdrant and Redis.")
    assert (count("Document"), count("Chunk")) == (1, 1) and count("Entity") >= 2
    pipeline.graph.delete_bank()  # the memory bank "default"; its documents stay
    assert (count("MemoryRecord"), count("Chunk")) == (0, 1) and found(pipeline, "qdrant") == ["a.txt"]
    pipeline.graph.upsert_record(record)
    pipeline.delete_document(doc.id)
    assert [count(label) for label in ("Document", "Chunk", "Entity", "MemoryRecord")] == [0, 0, 1, 1]


class Recording(Neo4jGraphStore):
    fail = False

    def _cypher(self, statements):
        if self.fail:
            raise RuntimeError("offline")
        self.sent = [*getattr(self, "sent", []), *statements]
        return {"results": [{"data": []}], "errors": []}


def test_neo4j_statements_are_scoped(tmp_path):
    store = FileStore(tmp_path)
    graph = Recording("http://neo4j:7474", "u", "p", tenant_id="alpha", mirror=FileGraphStore(store))
    pipeline = DocumentPipeline(
        store, Embeddings(), QdrantIndex(QdrantClient(":memory:"), "d"), "fake", tenant_id="alpha", graph=graph
    )
    doc = add(pipeline, "a.txt", "Qdrant stores vectors.", bank_id="work")
    found(pipeline, "qdrant")
    pipeline.delete_document(doc.id)
    data = [s for s in graph.sent if not s["statement"].startswith("CREATE INDEX")]
    assert len(graph.sent) - len(data) == 4  # once, not per document
    assert any("$relations" in s["statement"] for s in data)
    for statement in data:
        assert "tenant_id: $tenant_id" in statement["statement"] and statement["parameters"]["tenant_id"] == "alpha"
    assert data[1]["parameters"]["bank_id"] == "work"
    with pytest.raises(ValueError):
        graph.delete_chunks(filename="a.txt")


def test_neo4j_down_does_not_fail_the_run(tmp_path):
    store = FileStore(tmp_path)
    graph = Recording("http://neo4j:7474", "u", "p", mirror=FileGraphStore(store))
    graph.fail = True
    pipeline = DocumentPipeline(store, Embeddings(), QdrantIndex(QdrantClient(":memory:"), "d"), "fake", graph=graph)
    doc = store.ingest("a.txt", b"Qdrant stores vectors.")
    manifest = pipeline.process(doc.id, doc.version, CONFIG)
    assert manifest["status"] == "completed" and "offline" in manifest["graph_error"]
    assert found(pipeline, "qdrant") == ["a.txt"]  # answered from files
    assert pipeline.delete_document(doc.id)["deleted"] is True


def test_api_returns_passages_from_the_graph(tmp_path):
    index = QdrantIndex(QdrantClient(":memory:"), "docs")
    pipeline = DocumentPipeline(FileStore(tmp_path), Embeddings(), index, "fake")
    api = TestClient(create_app(Settings(_env_file=None, data_dir=tmp_path), pipeline))
    doc = add(pipeline, "a.txt", "Qdrant stores vectors.")
    add(pipeline, "b.txt", "Redis caches sessions.")

    hits = api.get("/knowledge/search", params={"q": "qdrant", "scope": "documents", "doc_mode": "graph"}).json()
    assert [hit["filename"] for hit in hits["documents"]] == ["a.txt"]
    (chunk,) = api.get("/knowledge/graph", params={"entity": "Qdrant"}).json()["chunks"]
    assert chunk["document_id"] == doc.id and chunk["source_url"].startswith(f"/documents/{doc.id}")
    assert api.get("/knowledge/graph").json()["chunks"] == []
