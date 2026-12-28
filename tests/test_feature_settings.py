import pytest
from fastapi.testclient import TestClient
from qdrant_client import QdrantClient

from apps.api.main import create_app
from memory_lab.core.config import Settings
from memory_lab.documents.pipeline.service import DocumentPipeline
from memory_lab.storage.filesystem.store import FileStore
from memory_lab.storage.qdrant.index import QdrantIndex
from tests.test_blob_storage import Embeddings


def make_api(tmp_path, client, **settings):
    pipeline = DocumentPipeline(FileStore(tmp_path), Embeddings(), QdrantIndex(client, "t"), "e")
    return TestClient(create_app(Settings(data_dir=tmp_path, _env_file=None, **settings), pipeline))


@pytest.fixture
def qdrant():
    client = QdrantClient(":memory:")
    yield client
    client.close()


def test_defaults_come_from_the_environment(tmp_path, qdrant):
    api = make_api(tmp_path, qdrant, default_reranker="none", default_chunk_size=800)
    data = api.get("/settings/features").json()
    assert data["settings"]["reranker"] == "none" and data["settings"]["chunk_size"] == 800
    assert data["overridden"] == [] and data["provider_keys"] == {"cross_encoder": False, "decisions": False, "graph_llm": False}


def test_switches_apply_at_once_persist_and_reset(tmp_path, qdrant):
    api = make_api(tmp_path, qdrant)
    services = api.app.state.registry.get("default")
    api.post("/memory/store", json={"content": "in a bank", "bank_id": "work"})

    response = api.put("/settings/features", json={
        "reranker": "none", "mmr_lambda": 0.7, "memory_classifier": "rule", "memory_strategy": "zero_token",
    })
    assert response.status_code == 200
    assert services.pipeline.rerank.default_mode == "none" and services.pipeline.rerank.mmr_lambda == 0.7
    record = api.post("/memory/store", json={"content": "I prefer Garage", "bank_id": "work"}).json()
    assert record["memory_type"] == "preference" and record["strategy"] == "zero_token"
    assert api.get("/settings/providers").json()["memory_classifier_mode"] == "rule"

    restarted = make_api(tmp_path, qdrant)
    assert restarted.post("/memory/store", json={"content": "I prefer tea"}).json()["memory_type"] == "preference"

    # A change made through one replica reaches the other on its next request.
    restarted.delete("/settings/features")
    record = api.post("/memory/store", json={"content": "I prefer coffee", "bank_id": "work"}).json()
    assert record["classification_status"] == "unclassified" and record["strategy"] == "hybrid"
    assert services.pipeline.rerank.default_mode == "feature" and services.pipeline.rerank.mmr_lambda is None


def test_unsaved_fields_keep_following_the_environment(tmp_path, qdrant):
    make_api(tmp_path, qdrant).put("/settings/features", json={"reranker": "none"})
    data = make_api(tmp_path, qdrant, default_chunk_size=500).get("/settings/features").json()
    assert data["settings"]["chunk_size"] == 500 and data["overridden"] == ["reranker"]


@pytest.mark.parametrize("payload", [
    {"reranker": "magic"}, {"reranker": None}, {"overlap": 5000}, {"unknown": 1}, {"chunker": "hybrid", "parser": "text"},
])
def test_invalid_settings_are_rejected_and_not_saved(tmp_path, qdrant, payload):
    api = make_api(tmp_path, qdrant)
    assert api.put("/settings/features", json=payload).status_code == 422
    assert api.get("/settings/features").json()["overridden"] == []


def test_document_settings_fill_missing_process_fields(tmp_path, qdrant):
    api = make_api(tmp_path, qdrant)
    api.put("/settings/features", json={"chunk_size": 300, "overlap": 20, "enrich": False, "contextual_header": False})
    doc = api.post("/documents", files={"file": ("a.md", b"# A\n\ntext")}).json()
    base = f"/documents/{doc['id']}/versions/{doc['version']}/process"
    config = api.post(base).json()["config"]
    assert (config["chunker"], config["chunk_size"], config["enrich"], config["contextual_header"]) == (
        "heading", 300, False, False)
    explicit = api.post(base, json={"chunker": "fixed"}).json()["config"]
    assert explicit["chunker"] == "fixed" and explicit["chunk_size"] == 300
    job = api.post("/jobs/process", json={"document_id": doc["id"], "version": doc["version"]}).json()
    assert job["payload"]["config"]["chunk_size"] == 300


def test_search_mode_setting_drives_knowledge_search(tmp_path, qdrant):
    api = make_api(tmp_path, qdrant)
    api.put("/settings/features", json={"search_mode": "sparse", "memory_strategy": "graph"})
    data = api.get("/knowledge/search", params={"q": "x"}).json()
    assert (data["doc_mode"], data["memory_strategy"]) == ("sparse", "graph")
    assert api.get("/knowledge/search", params={"q": "x", "doc_mode": "dense"}).json()["doc_mode"] == "dense"


def test_invalid_combination_has_a_readable_error(tmp_path, qdrant):
    response = make_api(tmp_path, qdrant).put("/settings/features", json={"overlap": 5000})
    assert response.json()["detail"] == "overlap must be smaller than chunk_size"


def test_saved_values_that_clash_with_new_defaults_do_not_break_the_api(tmp_path, qdrant):
    make_api(tmp_path, qdrant).put("/settings/features", json={"chunker": "hybrid"})
    api = make_api(tmp_path, qdrant, default_parser="text")
    assert api.get("/settings/features").json()["settings"]["chunker"] == "auto"
    assert api.delete("/settings/features").status_code == 200
