"""Part D of docs/graph-memory.md: extraction modes, settings, run ids and facts that replace each other.

``resolve`` (part B), ``DecisionRefiner`` and ``LLMGraphExtractor`` (part C) are replaced by fakes here.
"""

import json
import subprocess
import sys
import threading
import time

import pytest
from fastapi.testclient import TestClient
from qdrant_client import QdrantClient

from apps.api.main import create_app
from memory_lab.core.config import Settings
from memory_lab.core.models import Chunk, Entity, MemoryRecord, PipelineConfig, Relation
from memory_lab.documents.enrichment import graph_extractor, llm, refiner
from memory_lab.documents.enrichment.graph_extractor import GraphExtractor, GraphExtractors
from memory_lab.documents.parsers.adapters import TextParser
from memory_lab.documents.parsers.service import ParsingService
from memory_lab.documents.pipeline.service import DocumentPipeline
from memory_lab.memory.service import MemoryService
from memory_lab.memory.strategies import _fact_keys, _with_validity
from memory_lab.storage.filesystem.store import FileStore, digest
from memory_lab.storage.graph.store import FileGraphStore
from memory_lab.storage.qdrant.index import QdrantIndex
from tests.test_blob_storage import Embeddings


@pytest.fixture(autouse=True)
def identity_resolve(monkeypatch):
    """Part B's ``resolve`` is a stub in this branch."""
    monkeypatch.setattr(graph_extractor, "resolve", lambda entities, relations: (entities, relations))


def entity(name, kind="concept"):
    return Entity(name=name, normalized_name=name.lower(), type=kind)


class FakeLLM:
    def __init__(self, *, fail=False, delay=lambda text: 0.0):
        self.fail, self.delay, self.calls = fail, delay, []
        self._lock = threading.Lock()

    def extract(self, text):
        with self._lock:
            self.calls.append(text)
        time.sleep(self.delay(text))
        if self.fail:
            raise RuntimeError("provider down")
        relation = Relation(subject="alice", predicate="manages", object="atlas", source="llm")
        return [entity("Alice", "person"), entity("Atlas", "system")], [relation]


class FakeRefiner:
    def __init__(self):
        self.calls = []

    def refine(self, text, entities, relations):
        self.calls.append(text)
        kept = [e for e in entities if e.normalized_name != "atlas"]
        return kept, [Relation(subject="alice", predicate="uses", object="qdrant", source="decisions")]


class Extractors(GraphExtractors):
    """Modes served by the given fakes."""

    def __init__(self, *, llm=None, refiner=None):
        super().__init__()
        self.llm, self.refiner = llm or FakeLLM(), refiner or FakeRefiner()
        self._built = {
            "rule": GraphExtractor(),
            "llm": GraphExtractor("llm", llm=self.llm),
            "decisions": GraphExtractor("decisions", refiner=self.refiner),
        }


def chunk(number, text):
    return Chunk(id=f"c{number}", document_id="d", version="v", text=text, block_ids=[], pipeline_run_id="r")


def extract(extractor, chunks, **kwargs):
    return extractor.extract_chunks(chunks, pipeline_run_id="r", document_id="d", version="v", **kwargs)


# --- modes ------------------------------------------------------------------------------------


def test_llm_results_are_merged_with_the_rules():
    fake = FakeLLM()
    entities, relations, _, _ = GraphExtractor("llm", llm=fake).extract_text(
        "Alice works at Google, next to Atlas.", evidence_id="m1"
    )
    by_name = {e.normalized_name: e.type for e in entities}
    assert by_name["google"] == "organization" and by_name["alice"] == "person" and by_name["atlas"] == "system"
    triples = {(r.subject, r.predicate, r.object) for r in relations}
    assert {("alice", "works_at", "google"), ("alice", "manages", "atlas")} <= triples
    assert ("alice", "co_occurs_with", "atlas") not in triples  # the model typed this pair
    assert all(r.evidence_id == "m1" for r in relations)


def test_decisions_refines_the_rule_result():
    fake = FakeRefiner()
    entities, relations, _, _ = GraphExtractor("decisions", refiner=fake).extract_text(
        "Alice uses Qdrant with Atlas.", evidence_id="m1"
    )
    assert "atlas" not in {e.normalized_name for e in entities}
    assert [(r.source, r.evidence_id) for r in relations] == [("decisions", "m1")]


@pytest.mark.parametrize("mode", ["decisions", "llm"])
def test_queries_never_reach_a_model(mode):
    extractors = Extractors()
    extractors.get(mode).extract_entities("who manages Atlas")
    assert extractors.llm.calls == [] and extractors.refiner.calls == []


def test_a_model_error_keeps_the_rule_result_and_is_counted():
    text = "Alice works at Google."
    extractor = GraphExtractor("llm", llm=FakeLLM(fail=True))
    assert extractor.extract_text(text) == GraphExtractor().extract_text(text)
    status = extractor.status()
    assert status["fallback_count"] == 1 and "provider down" in status["last_fallback_reason"] and status["degraded"]


def test_chunks_are_sent_concurrently_and_keep_their_order():
    together = threading.Barrier(4, timeout=5)  # breaks unless four calls are in flight at once

    class Slow(FakeLLM):
        def extract(self, text):
            together.wait()
            time.sleep(0.02 * (8 - int(text.split()[-1])))  # later chunks finish first
            return super().extract(text)

    chunks = [chunk(i, f"Note {i}") for i in range(8)]
    artifact = extract(GraphExtractor("llm", llm=Slow()), chunks)
    assert [c.chunk_id for c in artifact.chunks] == [c.id for c in chunks]
    assert [r.evidence_id for r in artifact.relations] == [c.id for c in chunks]


def test_a_dead_provider_is_not_called_for_every_chunk():
    fake, errors = FakeLLM(fail=True), []
    extractor = GraphExtractor("llm", llm=fake, max_workers=4, failure_limit=3)
    artifact = extract(extractor, [chunk(i, f"Alice works at Google {i}.") for i in range(400)], errors=errors)
    assert len(fake.calls) <= 3 + 4 - 1
    assert len(errors) == 400 and len(artifact.chunks) == 400 and artifact.relations


def test_llm_without_a_model_falls_back(tmp_path):
    settings = Settings(_env_file=None, data_dir=tmp_path, og_api_key="test-key", graph_llm_model="")
    extractor = graph_extractor.build_graph_extractor(settings, "llm")
    extractor.extract_text("Alice works at Google.")
    assert extractor.status()["last_fallback_reason"] == "GRAPH_LLM_MODEL is empty"


@pytest.mark.parametrize(
    "extra, base, key",
    [
        ({}, "https://p.example/v1", "shared"),
        (
            {"graph_llm_base_url": "http://llm.local/v1/chat/completions", "graph_llm_api_key": "own"},
            "http://llm.local/v1",
            "own",
        ),
    ],
)
def test_llm_endpoint_and_key(tmp_path, monkeypatch, extra, base, key):
    built = []
    monkeypatch.setattr(llm, "LLMGraphExtractor", lambda client, model: built.append((client, model)) or object())
    settings = Settings(
        _env_file=None, data_dir=tmp_path, og_base_url="https://p.example", og_api_key="shared",
        graph_llm_model="m", **extra,
    )
    graph_extractor.build_graph_extractor(settings, "llm")
    client, model = built[0]
    assert (client.base_url, client._api_key, model) == (base, key, "m")


# --- run ids and document processing ------------------------------------------------------------


class CountingParser(TextParser):
    def __init__(self):
        self.calls = 0

    def parse(self, path):
        self.calls += 1
        return super().parse(path)


def make_pipeline(tmp_path, extractors):
    store, parser = FileStore(tmp_path), CountingParser()
    pipeline = DocumentPipeline(
        store, Embeddings(), QdrantIndex(QdrantClient(":memory:"), "t"), "e",
        parsing=ParsingService(store, {"text": parser}), graph_extractors=extractors,
    )
    doc = store.ingest("team.md", b"Alice works at Google.")
    return pipeline, doc, parser


def config(mode="rule", **extra):
    return PipelineConfig(parser="text", graph_extraction=mode, **extra)


def test_run_ids_are_unchanged_for_rule_and_differ_per_mode(tmp_path):
    pipeline, doc, _ = make_pipeline(tmp_path, Extractors())
    run_id = lambda c: pipeline._validate_and_spec(doc.id, doc.version, c)[3]  # noqa: E731
    # The id as computed before graph_extraction existed.
    spec = {
        "parser": "text", "chunker": "fixed", "size_unit": "tokens", "chunk_size": 512, "overlap": 64,
        "enrich": True, "contextual_header": False, "embedding_namespace": pipeline.namespace,
        "pipeline_revision": pipeline.revision, "parser_version": pipeline.parsing.version("text"),
        "tokenizer": pipeline._validate_and_spec(doc.id, doc.version, config())[2]["tokenizer"],
    }
    before = digest(json.dumps([doc.id, doc.version, spec], sort_keys=True).encode())
    assert run_id(config()) == before
    assert len({before, run_id(config("decisions")), run_id(config("llm"))}) == 3
    assert run_id(config("llm", enrich=False)) == run_id(config(enrich=False))


def test_a_new_mode_extracts_again_without_parsing_again(tmp_path):
    extractors = Extractors()
    pipeline, doc, parser = make_pipeline(tmp_path, extractors)
    rule = pipeline.process(doc.id, doc.version, config())
    llm_run = pipeline.process(doc.id, doc.version, config("llm"))
    assert parser.calls == 1 and len(extractors.llm.calls) == 1
    assert llm_run["pipeline_run_id"] != rule["pipeline_run_id"]
    enriched = pipeline.store.get(f"runs/{llm_run['pipeline_run_id']}/enriched.json")
    assert "llm" in {r["source"] for r in enriched["relations"]}

    pipeline.invalidate(llm_run["pipeline_run_id"], ["parse"])  # asked for: parse again
    pipeline.process(doc.id, doc.version, config("llm"))
    assert parser.calls == 2


def test_processing_again_retries_a_model_that_failed(tmp_path):
    extractors = Extractors(llm=FakeLLM(fail=True))
    pipeline, doc, _ = make_pipeline(tmp_path, extractors)
    run = pipeline.process(doc.id, doc.version, config("llm"))["pipeline_run_id"]
    extractors.llm.fail = False
    pipeline.process(doc.id, doc.version, config("llm"))
    pipeline.process(doc.id, doc.version, config("llm"))
    assert len(extractors.llm.calls) == 2  # once failed, once answered, then cached
    assert not pipeline.store.path(f"runs/{run}/enrich_fallback.json").exists()


# --- settings ----------------------------------------------------------------------------------


@pytest.fixture
def fake_models(monkeypatch):
    fake = FakeLLM()
    monkeypatch.setattr(llm, "LLMGraphExtractor", lambda client, model: fake)
    monkeypatch.setattr(refiner, "DecisionRefiner", lambda backend, **kwargs: FakeRefiner())
    return fake


def make_api(tmp_path, **settings):
    pipeline = DocumentPipeline(FileStore(tmp_path), Embeddings(), QdrantIndex(QdrantClient(":memory:"), "t"), "e")
    return TestClient(create_app(Settings(data_dir=tmp_path, _env_file=None, **settings), pipeline))


def test_the_setting_applies_at_once_to_every_bank_and_is_saved(tmp_path, fake_models):
    env = {"og_api_key": "test-key", "graph_llm_model": "m"}
    api = make_api(tmp_path, **env)
    api.post("/memory/store", json={"content": "first", "bank_id": "work"})
    assert fake_models.calls == []
    assert api.get("/settings/providers").json()["graph_extraction"] is None

    saved = api.put("/settings/features", json={"graph_extraction": "llm"}).json()
    assert saved["settings"]["graph_extraction"] == "llm" and saved["provider_keys"]["graph_llm"] is True
    api.post("/memory/store", json={"content": "second", "bank_id": "work"})
    api.post("/memory/search", json={"query": "Atlas", "bank_id": "work"})
    assert fake_models.calls == ["second"]
    assert api.get("/settings/providers").json()["graph_extraction"]["backend"] == "llm"

    make_api(tmp_path, **env).post("/memory/store", json={"content": "third"})  # a restarted server
    assert fake_models.calls == ["second", "third"]

    api.delete("/settings/features")
    api.post("/memory/store", json={"content": "fourth", "bank_id": "work"})
    assert fake_models.calls == ["second", "third"]


def test_environment_default_and_tenants(tmp_path, fake_models):
    api = make_api(tmp_path, graph_extraction="llm", og_api_key="test-key", graph_llm_model="m")
    registry = api.app.state.registry
    assert registry.get("default").memory.extractor.mode == "llm"
    acme = registry.get("acme")
    assert acme.memory.extractor.mode == "llm"
    assert acme.memory.extractor is not registry.get("default").memory.extractor

    api.put("/settings/features", json={"graph_extraction": "rule"}, headers={"X-Tenant-ID": "acme"})
    assert acme.memory.extractor.mode == "rule"
    assert registry.get("default").memory.extractor.mode == "llm"


# --- facts that replace each other -------------------------------------------------------------


class SpyGraph(FileGraphStore):
    """Records what the graph is given: storing ``invalid_at`` there is part A's work."""

    def __init__(self, store):
        super().__init__(store)
        self.seen = {}

    def upsert_record(self, record):
        self.seen[record.id] = record
        super().upsert_record(record)


def make_memory(tmp_path, **kwargs):
    store = FileStore(tmp_path)
    return MemoryService(store, Embeddings(), None, "e", graph=SpyGraph(store), **kwargs)


def remember(memory, text, day, **kwargs):
    stamp = day if "T" in day else f"2026-01-{day}T00:00:00Z"
    return memory.store_memory(content=text, timestamp=stamp, **kwargs)


def fact(memory, record, predicate="works_at", bank=None):
    relations = memory.get_memory(record.id, bank_id=bank).relations
    return next(r for r in relations if r.predicate == predicate)


def test_a_newer_fact_ends_the_older_one(tmp_path):
    memory = make_memory(tmp_path)
    old = remember(memory, "Alice works at Google.", "01")
    assert fact(memory, old).valid_at == "2026-01-01T00:00:00Z" and fact(memory, old).invalid_at is None

    new = remember(memory, "Alice works at Microsoft.", "05")
    assert fact(memory, old).invalid_at == "2026-01-05T00:00:00Z" and fact(memory, new).invalid_at is None
    assert memory.graph.seen[old.id] == memory.get_memory(old.id)  # the graph got the same


@pytest.mark.parametrize(
    "first, second, predicate",
    [("Alice reports to Bob.", "Alice reports to Carol.", "reports_to"),
     ("Qdrant is deployed on Linux.", "Qdrant is deployed on Kubernetes.", "deployed_on")],
)
def test_other_single_valued_predicates(tmp_path, first, second, predicate):
    memory = make_memory(tmp_path)
    old = remember(memory, first, "01")
    remember(memory, second, "02")
    assert fact(memory, old, predicate).invalid_at == "2026-01-02T00:00:00Z"


def test_an_older_memory_stored_later_does_not_override(tmp_path):
    memory = make_memory(tmp_path)
    new = remember(memory, "Alice works at Microsoft.", "05")
    old = remember(memory, "Alice works at Google.", "01")
    assert old.relations[0].invalid_at == "2026-01-05T00:00:00Z"  # already in what store returns
    assert fact(memory, old).invalid_at == "2026-01-05T00:00:00Z" and fact(memory, new).invalid_at is None
    assert memory.graph.seen[old.id].relations == memory.get_memory(old.id).relations


def test_times_are_compared_as_datetimes(tmp_path):
    memory = make_memory(tmp_path)
    # 09:00 in +07:00 is 02:00Z: earlier than 03:00Z although it sorts after it as text.
    first = remember(memory, "Alice works at Google.", "2026-01-01T09:00:00+07:00")
    second = remember(memory, "Alice works at Microsoft.", "2026-01-01T03:00:00Z")
    assert fact(memory, first).invalid_at == "2026-01-01T03:00:00Z" and fact(memory, second).invalid_at is None


def test_stating_the_same_fact_again_ends_nothing(tmp_path):
    memory = make_memory(tmp_path)
    old = remember(memory, "Alice works at Google.", "01")
    again = remember(memory, "Alice works at Google.", "02")
    assert fact(memory, old).invalid_at is None and fact(memory, again).invalid_at is None
    other = remember(memory, "Alice works at Microsoft.", "03")
    assert {fact(memory, r).invalid_at for r in (old, again)} == {"2026-01-03T00:00:00Z"}
    back = remember(memory, "Alice works at Google.", "04")
    assert fact(memory, other).invalid_at == "2026-01-04T00:00:00Z" and fact(memory, back).invalid_at is None


def test_deleting_the_newer_memory_gives_the_older_fact_back(tmp_path):
    memory = make_memory(tmp_path)
    first = remember(memory, "Alice works at Google.", "01")
    second = remember(memory, "Alice works at Microsoft.", "02")
    third = remember(memory, "Alice works at Apple.", "03")
    memory.delete_memory(second.id)  # something else still replaces the first
    assert fact(memory, first).invalid_at == "2026-01-03T00:00:00Z"
    memory.delete_memory(third.id)
    assert fact(memory, first).invalid_at is None
    assert memory.graph.seen[first.id].relations[0].invalid_at is None
    assert memory.records.get(second.id, include_deleted=True).deleted


def test_other_predicates_and_subjects_replace_nothing(tmp_path):
    memory = make_memory(tmp_path)
    first = remember(memory, "Alice uses Qdrant.", "01")
    remember(memory, "Alice uses Redis.", "02")
    job = remember(memory, "Alice works at Google.", "03")
    remember(memory, "Bob works at Microsoft.", "04")
    remember(memory, "Alice and Microsoft.", "05")  # co-occurrence only
    assert fact(memory, first, "uses").invalid_at is None and fact(memory, job).invalid_at is None


def test_banks_and_tenants_are_never_crossed(tmp_path):
    memory = make_memory(tmp_path / "one")
    default = remember(memory, "Alice works at Google.", "01")
    banked = remember(memory, "Alice works at Apple.", "01", bank_id="work")
    remember(memory, "Alice works at Microsoft.", "02", bank_id="other")
    other_tenant = make_memory(tmp_path / "one" / "tenants" / "acme")
    remember(other_tenant, "Alice works at Microsoft.", "02")
    assert fact(memory, default).invalid_at is None
    assert fact(memory, banked, bank="work").invalid_at is None


def test_classification_keeps_the_validity(tmp_path):
    from memory_lab.memory.classifier import CascadeClassifier

    memory = make_memory(tmp_path, classifier=CascadeClassifier(None))
    remember(memory, "Alice works at Microsoft.", "05")
    old = remember(memory, "Alice works at Google.", "01")
    assert old.classification_status == "done"
    assert fact(memory, old).invalid_at == old.relations[0].invalid_at == "2026-01-05T00:00:00Z"


def stored_fact(memory, subject, predicate, obj, timestamp):
    """A memory holding one fact spelled as given, as data written before names were resolved."""
    record = MemoryRecord(
        id=f"{obj}-{timestamp}", strategy="graph", content=obj, timestamp=timestamp,
        relations=[Relation(subject=subject, predicate=predicate, object=obj)],
    )
    memory.records.save(record)
    return record


def test_two_spellings_of_one_object_end_nothing(tmp_path):
    memory = make_memory(tmp_path)
    old = stored_fact(memory, "api", "deployed_on", "postgres", "2025-01-01T00:00:00Z")
    new = stored_fact(memory, "api", "deployed_on", "PostgreSQL", "2026-01-01T00:00:00Z")
    records = [memory.records.get(old.id), memory.records.get(new.id)]
    assert _fact_keys(records[0].relations) == _fact_keys(records[1].relations)
    changed = _with_validity(records, _fact_keys(records[0].relations))
    assert [r.invalid_at for record in changed for r in record.relations] == [None, None]


def test_two_spellings_of_one_subject_are_one_fact(tmp_path):
    memory = make_memory(tmp_path)
    old = stored_fact(memory, "k8s", "deployed_on", "ubuntu", "2025-01-01T00:00:00Z")
    new = stored_fact(memory, "kubernetes", "deployed_on", "linux", "2026-01-01T00:00:00Z")
    changed = _with_validity([old, new], _fact_keys(new.relations))
    assert {record.id: record.relations[0].invalid_at for record in changed} == {
        old.id: new.timestamp, new.id: None,
    }


def test_queries_also_look_up_canonical_ids(tmp_path):
    memory = make_memory(tmp_path)
    memory.records.save(MemoryRecord(id="k", strategy="graph", content="cluster notes"))
    asked: list[list[str]] = []
    memory.graph.query_by_entities = lambda names, **_: asked.append(names) or [("k", 1.0)]
    memory.graph_strategy.search_scored("where does k8s run")
    assert {"k8s", "kubernetes"} <= set(asked[0])

    pipeline = DocumentPipeline(
        FileStore(tmp_path / "docs"), Embeddings(), QdrantIndex(QdrantClient(":memory:"), "d"), "fake",
    )
    doc = pipeline.store.ingest("a.txt", b"Kubernetes runs the workers.")
    pipeline.process(doc.id, doc.version, PipelineConfig(parser="text", chunker="fixed"))
    assert [hit.chunk.document_id for hit in pipeline.search("k8s", 5, mode="graph")] == [doc.id]


@pytest.mark.parametrize("first", ["memory_lab.documents.enrichment.resolution", "memory_lab.memory"])
def test_enrichment_and_memory_import_in_either_order(first):
    second = "memory_lab.memory" if "enrichment" in first else "memory_lab.documents.enrichment.graph_extractor"
    subprocess.run([sys.executable, "-c", f"import {first}; import {second}"], check=True)
