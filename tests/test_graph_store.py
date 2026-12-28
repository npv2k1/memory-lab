"""Memory graph: both stores rank alike, and ``rebuild-graph`` writes Neo4j again from the files,
optionally after extracting them again (``--reextract``).

The Neo4j cases run when NEO4J_TEST_URL is set. They remove the data of the tenants "graph-test" and
"graph-test-2", and the rebuild removes every node without tenant_id: use a disposable server.
"""

import json
import os
import sys

import pytest
from qdrant_client import QdrantClient

from memory_lab import cli
from memory_lab.core.config import Settings
from memory_lab.core.models import Entity, MemoryRecord, PipelineConfig, Relation, TemporalAnchor
from memory_lab.documents.pipeline.service import DocumentPipeline
from memory_lab.memory.strategies import MemoryRecordStore
from memory_lab.storage.filesystem.store import FileStore
from memory_lab.storage.graph.rebuild import rebuild_graph
from memory_lab.storage.graph.store import FileGraphStore, Neo4jGraphStore
from memory_lab.storage.qdrant.index import QdrantIndex

URL = os.getenv("NEO4J_TEST_URL", "")
PASSWORD = os.getenv("NEO4J_TEST_PASSWORD", "")
TENANT, OTHER = "graph-test", "graph-test-2"
CONFIG = PipelineConfig(parser="text", chunker="fixed", chunk_size=200, overlap=0)
needs_neo4j = pytest.mark.skipif(not URL, reason="NEO4J_TEST_URL")


class Embeddings:
    def embed(self, texts):
        return [[1.0, 0.5] for _ in texts]


def record(record_id, names, relations=(), **fields):
    return MemoryRecord(
        id=record_id, strategy="graph", content=" ".join(names),
        entities=[Entity(name=name, normalized_name=name.lower()) for name in names],
        relations=[Relation(**relation) for relation in relations], **fields,
    )


def rel(subject, predicate, obj, **fields):
    return {"subject": subject, "predicate": predicate, "object": obj, **fields}


RECORDS = [
    record("r1", ["Bob", "Alice"], [rel("Bob", "reports_to", "Alice", confidence=0.9)]),
    record("r2", ["Alice", "Drop Sync"], [rel("Alice", "works_on", "Drop Sync")]),
    record("r3", ["Drop Sync", "Qdrant"], [rel("Drop Sync", "uses", "Qdrant", confidence=0.8)]),
    record("r4", ["Qdrant", "Bob"], [rel("Qdrant", "co_occurs_with", "Bob")]),
    record("r5", ["Nguyên", "Acme"], [rel("Nguyên", "works_at", "Acme", invalid_at="2026-01-01T00:00:00Z")]),
    record("r6", ["Nguyên", "Globex"], [rel("Nguyên", "works_at", "Globex", valid_at="2026-01-01T00:00:00Z")]),
    record("r7", [], [rel("Carol", "uses", "Đà Nẵng server")]),  # ends that are not in the entities
    record("r8", ["Qdrant Cloud"]),
    record("r9", ["Bob"], [rel("Bob", "works_on", "Drop Sync"), rel("Bob", "works_on", "Drop Sync")]),
]
QUERIES = [
    (["bob"], None), (["Alice"], ["works_on"]), (["drop sync"], None), (["nguyen"], ["works_at"]),
    (["acme"], None), (["globex", "bob"], None), (["da nang"], None), (["carol"], ["uses"]),
    (["qdrant"], None), (["cloud"], None), (["nobody"], None), ([" "], None),
]


def neo4j_store(tenant=TENANT, bank="default"):
    return Neo4jGraphStore(URL, "neo4j", PASSWORD, tenant_id=tenant, bank_id=bank)  # no mirror: errors show


def cypher(statement, **parameters):
    payload = neo4j_store()._cypher([{"statement": statement, "parameters": parameters}])
    return [item["row"] for item in payload["results"][0]["data"]]


def wipe():
    cypher("MATCH (n) WHERE n.tenant_id IN $t OR n.tenant_id IS NULL DETACH DELETE n", t=[TENANT, OTHER])


def test_invalidated_relations_earn_nothing_but_are_kept(tmp_path):
    graph = FileGraphStore(FileStore(tmp_path))
    old = rel("Bob", "works_at", "Acme", invalid_at="2026-01-01T00:00:00Z", evidence="Bob works at Acme", source="llm")
    graph.upsert_record(record("old", ["Bob"], [old]))
    graph.upsert_record(record("other", ["Acme"]))

    assert graph.query_by_entities(["bob"]) == [("old", 1.0)]  # the mention only, nothing of Acme's
    (edge,) = graph.snapshot()["edges"]
    assert (edge["evidence"], edge["source"], edge["invalid_at"]) == ("Bob works at Acme", "llm", old["invalid_at"])


def test_edges_written_before_the_new_fields_still_rank(tmp_path):
    store = FileStore(tmp_path)
    nodes = {name: {"id": name, "name": name, "type": "concept", "record_ids": ["r1"]} for name in ("bob", "acme")}
    edge = {"subject": "bob", "predicate": "works_at", "object": "acme", "record_id": "r1", "confidence": 1.0}
    store.put("memory/graph/graph.json", {"nodes": nodes, "edges": [edge]})

    assert FileGraphStore(store).query_by_entities(["bob"]) == [("r1", 2.53)]


@needs_neo4j
def test_neo4j_ranks_like_files(tmp_path):
    wipe()
    files, graph = FileGraphStore(FileStore(tmp_path)), neo4j_store()
    for item in [*RECORDS, RECORDS[0]]:  # again: replaced, not added
        files.upsert_record(item)
        graph.upsert_record(item)
    # Neither another bank, another tenant nor a document relation changes the ranking.
    neo4j_store(bank="work").upsert_record(record("w", ["Bob", "Secret"], [rel("Bob", "uses", "Secret")]))
    neo4j_store(OTHER).upsert_record(record("t", ["Bob", "Secret"], [rel("Bob", "uses", "Secret")]))
    cypher(
        "MATCH (a:Entity {id: 'bob', tenant_id: $t, bank_id: 'default'}), "
        "(b:Entity {id: 'qdrant', tenant_id: $t, bank_id: 'default'}) "
        "CREATE (a)-[:RELATED {predicate: 'uses', chunk_id: 'c', run_id: 'x', tenant_id: $t, bank_id: 'default'}]->(b)",
        t=TENANT,
    )

    def compare():
        for entities, predicates in QUERIES:
            expected = files.query_by_entities(entities, 20, predicates=predicates)
            assert graph.query_by_entities(entities, 20, predicates=predicates) == expected, entities
            assert graph.query_by_entities(entities, 2, predicates=predicates) == expected[:2], entities

    compare()
    assert [rid for rid, _ in graph.query_by_entities(["bob"])] != []
    for record_id in ("r1", "r7"):
        files.delete_record(record_id)
        graph.delete_record(record_id)
    compare()

    graph.delete_bank()
    assert graph.query_by_entities(["bob"]) == []
    assert cypher("MATCH ()-[r:RELATED {tenant_id: $t, bank_id: 'default'}]->() RETURN r.run_id", t=TENANT) == [["x"]]


def build_data(tmp_path):
    """Two tenants on disk: records in two banks, a live, a trashed and a re-processed document."""
    store = FileStore(tmp_path)

    def save(root, prefix, item):
        root.put(f"{prefix}/records/{item.id}.json", item.model_dump())

    for item in RECORDS:
        save(store, "memory", item)
    save(store, "memory", record("gone", ["Bob"], deleted=True))
    store.put("memory/banks/work/bank.json", {"id": "work"})
    save(store, "memory/banks/work", record("w1", ["Redis"], bank_id="work"))
    save(FileStore(tmp_path / "tenants" / OTHER), "memory", record("t1", ["Redis"]))

    pipeline = DocumentPipeline(store, Embeddings(), QdrantIndex(QdrantClient(":memory:"), "d"), "fake", tenant_id=TENANT)
    docs = []
    for name, text in [("a.txt", "Qdrant stores vectors."), ("trash.txt", "Redis caches sessions.")]:
        doc = store.ingest(name, text.encode())
        pipeline.process(doc.id, doc.version, CONFIG)
        docs.append(doc)
    live, trashed = docs
    run_id = pipeline.process(live.id, live.version, CONFIG.model_copy(update={"chunk_size": 300}))["pipeline_run_id"]
    store.save_document(trashed.model_copy(update={"status": "trashed"}))
    enriched = store.get(f"runs/{run_id}/enriched.json")
    relation = rel("Qdrant", "stores", "Vectors", evidence="Qdrant stores vectors.")
    enriched["chunks"][0]["relations"] = [relation]
    store.put(f"runs/{run_id}/enriched.json", enriched)
    return run_id


def settings(tmp_path, **options):
    return Settings(
        _env_file=None, data_dir=tmp_path, default_tenant_id=TENANT,
        neo4j_url=URL, neo4j_password=PASSWORD, **options,
    )


@needs_neo4j
def test_rebuild_graph(tmp_path):
    wipe()
    run_id = build_data(tmp_path)
    cypher("CREATE (:MemoryRecord {id: 'legacy'})-[:MENTIONS]->(:Entity {id: 'bob'})")
    graph_json = (tmp_path / "memory/graph/graph.json")

    def state():
        return (
            sorted(cypher("MATCH (n) WHERE n.tenant_id IN $t RETURN labels(n)[0], n.tenant_id, n.bank_id, n.id",
                          t=[TENANT, OTHER]), key=json.dumps),
            sorted(cypher("MATCH (a)-[r]->(b) WHERE a.tenant_id IN $t RETURN a.id, type(r), properties(r), b.id",
                          t=[TENANT, OTHER]), key=json.dumps),
        )

    expected = {"records": 11, "runs": 1, "legacy_nodes": 2, "failed": 0}
    assert rebuild_graph(settings(tmp_path), dry_run=True) == expected
    assert state() == ([], []) and cypher("MATCH (n) WHERE n.tenant_id IS NULL RETURN count(n)") == [[2]]

    assert rebuild_graph(settings(tmp_path)) == expected
    assert cypher("MATCH (n) WHERE n.tenant_id IS NULL RETURN count(n)") == [[0]]
    first = state()
    assert rebuild_graph(settings(tmp_path)) == {**expected, "legacy_nodes": 0}
    assert state() == first
    assert not graph_json.exists()  # only Neo4j is written

    assert neo4j_store().query_by_entities(["redis"]) == []  # no record of this bank, trashed document skipped
    assert neo4j_store(bank="work").query_by_entities(["redis"]) == [("w1", 1.0)]
    assert neo4j_store(OTHER).query_by_entities(["redis"]) == [("t1", 1.0)]
    assert cypher("MATCH (:MemoryRecord {id: 'gone'}) RETURN 1") == []
    assert cypher("MATCH (c:Chunk {tenant_id: $t}) RETURN DISTINCT c.run_id", t=TENANT) == [[run_id]]
    query = "MATCH ()-[r:RELATED {run_id: $run}]->() RETURN r.document_id IS NOT NULL, r.chunk_id IS NOT NULL, r.evidence"
    assert cypher(query, run=run_id) == [[True, True, "Qdrant stores vectors."]]

    documents = neo4j_store()
    documents.delete_chunks(run_id=run_id)
    assert cypher(query, run=run_id) == []
    assert cypher("MATCH ()-[r:RELATED {tenant_id: $t}]->() WHERE r.record_id IS NOT NULL RETURN count(r) > 0",
                  t=TENANT) == [[True]]


@needs_neo4j
def test_rebuild_keeps_legacy_nodes_after_a_failure(tmp_path):
    wipe()
    FileStore(tmp_path).write("memory/records/broken.json", b"{")
    cypher("CREATE (:Entity {id: 'bob'})")

    assert rebuild_graph(settings(tmp_path)) == {"records": 0, "runs": 0, "legacy_nodes": 1, "failed": 1}
    assert cypher("MATCH (n) WHERE n.tenant_id IS NULL RETURN count(n)") == [[1]]
    wipe()


@needs_neo4j
def test_rebuild_keeps_legacy_nodes_when_the_data_dir_is_empty(tmp_path):
    wipe()
    cypher("CREATE (:Entity {id: 'bob'})")

    assert rebuild_graph(settings(tmp_path)) == {"records": 0, "runs": 0, "legacy_nodes": 1, "failed": 1}
    assert cypher("MATCH (n) WHERE n.tenant_id IS NULL RETURN count(n)") == [[1]]
    wipe()


NOISE = {"name": "Thao", "normalized_name": "thao", "type": "organization"}


def old_memory(record_id, content, month, relations=(), **fields):
    """A memory as the old rules left it: a noise entity, and whatever facts they read."""
    return MemoryRecord(
        id=record_id, strategy="hybrid", content=content, timestamp=f"2026-{month}-01T00:00:00Z",
        entities=[Entity(**NOISE)], relations=[Relation(**relation) for relation in relations],
        keywords=["kept"], tags=["kept"], metadata={"memory_type": "fact"},
        temporal=[TemporalAnchor(raw="today", normalized="2020-01-01", granularity="relative")], **fields,
    )


def build_old_data(tmp_path):
    """Memories and two processed documents (one by rules, one by a model), written by older rules."""
    store = FileStore(tmp_path)
    records = [
        old_memory("a1", "Alice works at Google. Thao tác nạp liệu đã xong.", "01",
                   [rel("alice", "works_at", "google. thao")]),
        old_memory("a2", "Alice works at Microsoft.", "02", [rel("alice", "works_at", "microsoft")]),
        old_memory("p1", "Shop is deployed on Postgres.", "01"),
        old_memory("p2", "Shop is deployed on PostgreSQL.", "02"),
        old_memory("model", "Carol works at Acme.", "01", [rel("carol", "works_at", "acme", source="llm")]),
        old_memory("gone", "Alice works at Acme.", "03", deleted=True),
    ]
    for item in records:
        store.put(f"memory/records/{item.id}.json", item.model_dump())
    FileGraphStore(store).upsert_record(records[0])  # a mirror holding the noise

    pipeline = DocumentPipeline(store, Embeddings(), QdrantIndex(QdrantClient(":memory:"), "d"), "fake", tenant_id=TENANT)
    runs = []
    for name, mode in [("rule.txt", "rule"), ("model.txt", "llm")]:
        doc = store.ingest(name, f"Thao tác nạp liệu đã xong. Qdrant stores vectors. Today is {name}.".encode())
        run_id = pipeline.process(doc.id, doc.version, CONFIG)["pipeline_run_id"]
        enriched = store.get(f"runs/{run_id}/enriched.json")
        enriched["entities"].append(NOISE)
        enriched["chunks"][0]["entities"].append(NOISE)
        enriched["temporal"] = enriched["chunks"][0]["temporal"] = [
            {"raw": "Today", "normalized": "2020-01-01", "granularity": "relative"}
        ]
        store.put(f"runs/{run_id}/enriched.json", enriched)
        manifest = store.get(f"runs/{run_id}/manifest.json")
        if mode == "rule":
            del manifest["config"]["graph_extraction"]  # written before the setting existed
        else:
            manifest["config"]["graph_extraction"] = mode
        store.put(f"runs/{run_id}/manifest.json", manifest)
        runs.append(run_id)
    return runs


def files(root):
    return {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


def graph_state():
    return (
        sorted(cypher("MATCH (n) WHERE n.tenant_id = $t RETURN labels(n)[0], n.bank_id, n.id, n.type, n.name", t=TENANT),
               key=json.dumps),
        sorted(cypher("MATCH (a)-[r]->(b) WHERE a.tenant_id = $t RETURN a.id, type(r), properties(r), b.id", t=TENANT),
               key=json.dumps),
    )


@needs_neo4j
def test_rebuild_reextracts_with_the_current_rules(tmp_path):
    wipe()
    rule_run, model_run = build_old_data(tmp_path)
    reader = MemoryRecordStore(FileStore(tmp_path))  # a running API that has the records cached
    before_records = {record.id: record for record in reader.list(include_deleted=True)}
    rebuild_graph(settings(tmp_path))  # the noise is in Neo4j
    assert cypher("MATCH (e:Entity {id: 'thao', tenant_id: $t}) RETURN count(e)", t=TENANT) == [[1]]

    expected = {"records": 5, "runs": 2, "legacy_nodes": 0, "failed": 0, "reextracted_records": 4, "reextracted_runs": 1}
    untouched, untouched_graph = files(tmp_path), graph_state()
    assert rebuild_graph(settings(tmp_path), dry_run=True, reextract=True) == expected
    assert files(tmp_path) == untouched and graph_state() == untouched_graph

    assert rebuild_graph(settings(tmp_path), reextract=True) == expected

    after = {record.id: record for record in reader.list(include_deleted=True)}
    assert after["gone"] == before_records["gone"]
    assert after["model"].entities == before_records["model"].entities
    assert after["model"].relations[0].source == "llm"
    for record_id, record in after.items():
        unchanged = record.model_dump(exclude={"entities", "relations"})
        assert unchanged == before_records[record_id].model_dump(exclude={"entities", "relations"}), record_id
        assert record_id in ("gone", "model") or "thao" not in {e.normalized_name for e in record.entities}
    (old,), (new,) = after["a1"].relations, after["a2"].relations
    assert (old.object, old.valid_at, old.invalid_at) == ("google", after["a1"].timestamp, after["a2"].timestamp)
    assert (new.object, new.invalid_at) == ("microsoft", None)
    assert [r.invalid_at for i in ("p1", "p2") for r in after[i].relations] == [None, None]  # one database

    store = FileStore(tmp_path)
    enriched = store.get(f"runs/{rule_run}/enriched.json")
    assert "thao" not in {e["normalized_name"] for e in [*enriched["entities"], *enriched["chunks"][0]["entities"]]}
    assert enriched["temporal"][0]["normalized"] == "2020-01-01"  # "today" is not moved to now
    assert store.get(f"runs/{rule_run}/manifest.json")["enrichment_summary"]["entity_count"] == len(enriched["entities"])
    assert store.get(f"runs/{model_run}/enriched.json") == json.loads(untouched[f"runs/{model_run}/enriched.json"])

    mirror = FileGraphStore(store).snapshot()
    in_neo4j = cypher("MATCH (:MemoryRecord {tenant_id: $t})-[:MENTIONS]->(e) RETURN DISTINCT e.id, e.name, e.type",
                      t=TENANT)
    assert sorted([n["id"], n["name"], n["type"]] for n in mirror["nodes"]) == sorted(in_neo4j)
    edges = cypher("MATCH (a)-[r:RELATED {tenant_id: $t}]->(b) WHERE r.record_id IS NOT NULL "
                   "RETURN a.id, r.predicate, b.id, r.record_id, r.invalid_at", t=TENANT)
    fields = ("subject", "predicate", "object", "record_id", "invalid_at")
    assert sorted(([e[f] for f in fields] for e in mirror["edges"]), key=json.dumps) == sorted(edges, key=json.dumps)
    assert cypher("MATCH (n:Entity {tenant_id: $t}) WHERE NOT (n)--() RETURN count(n)", t=TENANT) == [[0]]
    # "thao" stays only where a model's results are kept
    model_chunks = [chunk["id"] for chunk in store.get(f"runs/{model_run}/chunks.json")]
    mentioning = cypher("MATCH (x)-[:MENTIONS]->(:Entity {id: 'thao', tenant_id: $t}) RETURN x.id", t=TENANT)
    assert sorted(x for x, in mentioning) == sorted(["model", *model_chunks])
    assert "Alice" in store.get("memory/temporal/hierarchy.json")["year"][0]["entities"]

    first_files, first_graph = files(tmp_path), graph_state()
    assert rebuild_graph(settings(tmp_path), reextract=True) == expected
    assert files(tmp_path) == first_files and graph_state() == first_graph
    wipe()


@needs_neo4j
def test_reextract_deletes_nothing_from_neo4j_after_a_failure(tmp_path):
    wipe()
    FileStore(tmp_path).write("memory/records/broken.json", b"{")
    cypher("CREATE (:Entity {id: 'orphan', tenant_id: $t, bank_id: 'default'})", t=TENANT)

    assert rebuild_graph(settings(tmp_path), reextract=True)["failed"] == 1
    assert cypher("MATCH (n:Entity {tenant_id: $t}) RETURN n.id", t=TENANT) == [["orphan"]]
    assert not (tmp_path / "memory/graph").exists()
    wipe()


def test_rebuild_command_needs_neo4j_but_not_s3(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["memory-lab", "rebuild-graph", "--dry-run"])
    monkeypatch.setattr(cli, "Settings", lambda: Settings(_env_file=None, neo4j_url="http://neo4j:7474"))
    monkeypatch.setattr(cli, "rebuild_graph", lambda _settings, dry_run, reextract: {"records": 0, "dry_run": int(dry_run)})
    monkeypatch.setattr(cli, "build_blob_store", lambda _settings: pytest.fail("S3 is not needed"))
    with pytest.raises(SystemExit) as done:
        cli.main()
    assert done.value.code == 0 and json.loads(capsys.readouterr().out) == {"records": 0, "dry_run": 1}

    monkeypatch.setattr(cli, "Settings", lambda: Settings(_env_file=None, neo4j_url=""))
    with pytest.raises(SystemExit) as failed:
        cli.main()
    assert failed.value.code == 2 and "NEO4J_URL" in capsys.readouterr().err
