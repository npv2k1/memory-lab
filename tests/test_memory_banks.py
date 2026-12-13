import json
import threading

import pytest
from fastapi.testclient import TestClient
from qdrant_client import QdrantClient

from apps.api.main import create_app
from memory_lab.core.config import Settings
from memory_lab.core.models import MemoryRecord, Entity
from memory_lab.documents.pipeline.service import DocumentPipeline
from memory_lab.memory.service import MemoryBankNotFound, MemoryService
from memory_lab.storage.filesystem.store import FileStore
from memory_lab.storage.graph.store import Neo4jGraphStore
from memory_lab.storage.qdrant.index import QdrantIndex


class HashEmbeddings:
    def embed(self, texts):
        return [[float(len(t) % 7 + 1), float(t.count("a") + 1), float(t.count("e") + 1)] for t in texts]


def _service(tmp_path, index=None) -> MemoryService:
    return MemoryService(FileStore(tmp_path), HashEmbeddings(), index, "hash-embed")


@pytest.mark.parametrize("strategy", ["vector", "graph", "zero_token", "hybrid"])
def test_banks_are_isolated_for_every_strategy(tmp_path, strategy):
    index = QdrantIndex(QdrantClient(":memory:"), "banktest")
    memory = _service(tmp_path, index)
    a = memory.store_memory(content="Alice deploys Qdrant on server alpha", bank_id="agent-a", strategy=strategy)
    b = memory.store_memory(content="Alice deploys Qdrant on server alpha", bank_id="agent-b", strategy=strategy)
    d = memory.store_memory(content="Alice deploys Qdrant on server alpha", strategy=strategy)

    for bank, own in (("agent-a", a.id), ("agent-b", b.id), (None, d.id)):
        hits = memory.search_memory("Alice Qdrant server", bank_id=bank, strategy=strategy, limit=10)
        assert {h.record.id for h in hits} <= {own}
        assert hits and hits[0].record.id == own
        assert all(h.bank_id == (bank or "default") for h in hits)

    assert a.bank_id == "agent-a" and d.bank_id == "default"
    assert memory.list_records(bank_id="agent-a")[0].id == a.id
    with pytest.raises(FileNotFoundError):
        memory.get_memory(a.id)  # not in default
    assert memory.get_memory(a.id, bank_id="agent-a").id == a.id


def test_default_bank_keeps_legacy_layout_and_new_banks_live_under_banks(tmp_path):
    memory = _service(tmp_path)
    d = memory.store_memory(content="default bank memory", strategy="zero_token")
    x = memory.store_memory(content="other bank memory", strategy="zero_token", bank_id="x")
    assert (tmp_path / "memory/records" / f"{d.id}.json").exists()
    assert (tmp_path / "memory/banks/x/records" / f"{x.id}.json").exists()
    assert (tmp_path / "memory/banks/x/graph/graph.json").exists()
    assert (tmp_path / "memory/banks/x/temporal/hierarchy.json").exists()
    assert [b.id for b in memory.list_banks()] == ["default", "x"]
    assert memory.total_record_count() == 2


def test_unknown_bank_reads_fail_and_delete_removes_everything(tmp_path):
    memory = _service(tmp_path)
    with pytest.raises(MemoryBankNotFound):
        memory.search_memory("anything", bank_id="ghost")
    with pytest.raises(ValueError):
        memory.search_memory("anything", bank_id="Bad/Id")
    memory.store_memory(content="temp memory", strategy="zero_token", bank_id="tmp")
    assert memory.delete_bank("tmp") is True
    assert not (tmp_path / "memory/banks/tmp").exists()
    assert memory.delete_bank("tmp") is False
    with pytest.raises(ValueError):
        memory.delete_bank("default")


def test_multi_bank_search_merges_by_rank(tmp_path):
    memory = _service(tmp_path)
    a = memory.store_memory(content="Postgres runs the billing service", strategy="zero_token", bank_id="a")
    b = memory.store_memory(content="Postgres backups run nightly", strategy="zero_token", bank_id="b")
    hits = memory.search_memory("Postgres", strategy="zero_token", bank_ids=["a", "b"], limit=5)
    assert {(h.bank_id, h.record.id) for h in hits} == {("a", a.id), ("b", b.id)}
    assert all("bank_rrf" in h.score_breakdown for h in hits)


def test_concurrent_stores_keep_temporal_hierarchy_complete(tmp_path):
    memory = _service(tmp_path)
    memory.create_bank("busy")
    # Another service instance on the same directory stands in for a second process.
    other = _service(tmp_path)
    errors: list[Exception] = []

    def worker(svc, n):
        try:
            for i in range(10):
                svc.store_memory(
                    content=f"event {n}-{i} happened", strategy="zero_token", bank_id="busy",
                    timestamp=f"2026-12-{(i % 9) + 1:02d}T00:00:00Z",
                )
        except Exception as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(svc, n)) for n, svc in enumerate([memory, other] * 3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    hierarchy = json.loads((tmp_path / "memory/banks/busy/temporal/hierarchy.json").read_text())
    assert sum(node["record_count"] for node in hierarchy["year"]) == 60
    graph = json.loads((tmp_path / "memory/banks/busy/graph/graph.json").read_text())
    assert graph is not None


def test_neo4j_statements_are_scoped_by_tenant_and_bank():
    sent: list[list[dict]] = []

    class Recording(Neo4jGraphStore):
        def _cypher(self, statements):
            sent.append(statements)
            return {"results": [{"data": []}], "errors": []}

    store = Recording("http://neo4j:7474", "u", "p", tenant_id="alpha", bank_id="agent-a")
    record = MemoryRecord(
        id="r1", strategy="graph", content="Nguyên uses Neo4j",
        entities=[Entity(name="Nguyên", normalized_name="nguyên", type="person")],
    )
    store.upsert_record(record)
    store.query_by_entities(["Nguyên"])
    store.delete_record("r1")
    store.delete_bank()
    for batch in sent:
        for stmt in batch:
            assert stmt["parameters"]["tenant_id"] == "alpha"
            assert stmt["parameters"]["bank_id"] == "agent-a"
            assert "tenant_id: $tenant_id" in stmt["statement"]


def test_api_and_mcp_accept_bank(tmp_path):
    store = FileStore(tmp_path)
    pipeline = DocumentPipeline(store, HashEmbeddings(), QdrantIndex(QdrantClient(":memory:"), "apibank"), "hash")
    with TestClient(create_app(Settings(data_dir=tmp_path), pipeline)) as api:
        assert api.post("/memory/banks", json={"id": "work", "name": "Work"}).status_code == 201
        assert api.post("/memory/banks", json={"id": "Bad Id"}).status_code == 422
        rec = api.post(
            "/memory/store", json={"content": "Kafka cluster lives in rack 7", "bank_id": "work", "strategy": "zero_token"}
        ).json()
        assert rec["bank_id"] == "work"
        assert api.post("/memory/search", json={"query": "Kafka rack", "strategy": "zero_token"}).json() == []
        hits = api.post("/memory/search", json={"query": "Kafka rack", "strategy": "zero_token", "bank_id": "work"}).json()
        assert hits[0]["record"]["id"] == rec["id"]
        assert api.get(f"/memory/records/{rec['id']}", params={"bank_id": "work"}).status_code == 200
        assert api.get("/memory/search", params={"q": "x", "bank_id": "nope"}).status_code == 404
        assert api.get("/memory/banks/work/stats").json()["records"] == 1
        assert [b["id"] for b in api.get("/memory/banks").json()] == ["default", "work"]

        call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "memory_search", "arguments": {"query": "Kafka rack", "strategy": "zero_token"}}}
        pinned = api.post("/mcp", json=call, headers={"X-Memory-Bank": "work"}).json()
        assert pinned["result"]["structuredContent"]["results"][0]["record"]["id"] == rec["id"]
        unpinned = api.post("/mcp", json=call).json()
        assert unpinned["result"]["structuredContent"]["results"] == []
        listing = api.post("/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                                         "params": {"name": "memory_bank_list", "arguments": {}}}).json()
        assert [b["id"] for b in listing["result"]["structuredContent"]["results"]] == ["default", "work"]
        assert api.delete("/memory/banks/work").status_code == 200
