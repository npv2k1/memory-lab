"""Search returns the newest processed version of each document unless told otherwise."""

import pytest
from fastapi.testclient import TestClient
from qdrant_client import QdrantClient

from apps.api.main import create_app
from memory_lab.core.config import Settings
from memory_lab.core.models import PipelineConfig
from memory_lab.documents.pipeline.service import DocumentPipeline
from memory_lab.storage.filesystem.store import FileStore
from memory_lab.storage.qdrant.index import CHUNK_PAYLOAD_INDEXES, QdrantIndex

DOC_ID = "3f0c9a52-6f0e-4d53-9a53-0d1f0f1f7a10"
CONFIG = PipelineConfig(parser="text", chunker="fixed", enrich=False)


class FakeEmbedding:
    def embed(self, texts):
        return [[1.0, len(t) / 1000, 0.5] for t in texts]


@pytest.fixture
def pipeline(tmp_path):
    index = QdrantIndex(QdrantClient(":memory:"), "docs")
    return DocumentPipeline(FileStore(tmp_path), FakeEmbedding(), index, "fake")


def add(pipeline, text, *, document_id=DOC_ID, process=True, created_at=None, **metadata):
    doc = pipeline.store.ingest("note.md", text.encode(), document_id, **metadata)
    if created_at:
        key = f"documents/{doc.id}/{doc.version}/metadata.json"
        pipeline.store.put(key, {**pipeline.store.get(key), "created_at": created_at})
    if process:
        pipeline.process(doc.id, doc.version, CONFIG)
    return doc


@pytest.mark.parametrize("mode", ["dense", "sparse", "hybrid"])
@pytest.mark.parametrize("dedupe", [True, False])
def test_only_latest_version_is_returned(pipeline, mode, dedupe):
    v1 = add(pipeline, "garage price is ten")
    v2 = add(pipeline, "garage price is twenty")

    def versions(**kwargs):
        return {h.chunk.version for h in pipeline.search("garage price", 10, mode=mode, dedupe=dedupe, **kwargs)}

    assert versions() == {v2.version}
    assert versions(document_id=DOC_ID) == {v2.version}
    assert versions(versions="all") == {v1.version, v2.version}
    assert versions(version=v1.version) == {v1.version}
    v1_run = pipeline.latest_runs().runs[(DOC_ID, v1.version)]
    assert versions(pipeline_run_id=v1_run) == {v1.version}


def test_upload_time_decides_the_latest_version_not_processing_time(pipeline):
    new = add(pipeline, "garage new text", created_at="2026-02-01T00:00:00Z")
    add(pipeline, "garage old text", created_at="2026-01-01T00:00:00Z")  # processed last
    assert {h.chunk.version for h in pipeline.search("garage", 5)} == {new.version}


def test_unprocessed_version_does_not_hide_the_processed_one(pipeline):
    v1 = add(pipeline, "garage first")
    add(pipeline, "garage second", process=False)
    assert {h.chunk.version for h in pipeline.search("garage", 5)} == {v1.version}


def test_old_versions_do_not_use_up_the_limit(pipeline):
    for i in range(12):
        add(pipeline, f"garage revision {i}", created_at=f"2026-01-{i + 1:02d}T00:00:00Z")
    other = add(pipeline, "garage from another document", document_id=None)
    hits = pipeline.search("garage", 2, mode="sparse")
    assert {h.chunk.document_id for h in hits} == {DOC_ID, other.id}


def test_payload_indexes_cover_every_filter():
    assert {"element_type", "language", "tenant_id", "version", "bank_id", "tags"} <= set(CHUNK_PAYLOAD_INDEXES)


def test_http_versions_and_knowledge_filters(tmp_path, pipeline):
    client = TestClient(create_app(Settings(_env_file=None, data_dir=tmp_path), pipeline))
    v1 = add(pipeline, "garage price is ten", tags=["old"])
    v2 = add(pipeline, "garage price is twenty", tags=["new"])
    work = add(pipeline, "garage at work", document_id=None, bank_id="work", tags=["infra"])

    def found(path, **params):
        response = client.get(path, params={"q": "garage", "limit": 10, **params})
        assert response.status_code == 200, response.text
        body = response.json()
        return {h["chunk"]["version"] for h in (body if path == "/search" else body["documents"])}

    assert found("/search") == {v2.version, work.version}
    assert found("/search", versions="all") == {v1.version, v2.version, work.version}
    for mode in ("sparse", "hybrid", "dense"):
        def knowledge(**params):
            return found("/knowledge/search", scope="documents", doc_mode=mode, **params)

        assert knowledge() == {v2.version, work.version}
        assert knowledge(versions="all") == {v1.version, v2.version, work.version}
        assert knowledge(bank_id="work") == {work.version}
        assert knowledge(tag="new") == {v2.version}
        assert knowledge(tag="new", bank_id="work") == set()
        assert knowledge(mime_type="text/plain") == set()
        assert knowledge(element_type="code") == set()
        assert knowledge(language="python") == set()
    assert client.get("/search", params={"q": "x", "versions": "newest"}).status_code == 422


def test_knowledge_filters_survive_the_sparse_fallback(tmp_path, pipeline, monkeypatch):
    client = TestClient(create_app(Settings(_env_file=None, data_dir=tmp_path), pipeline))
    add(pipeline, "garage at home")
    work = add(pipeline, "garage at work", document_id=None, bank_id="work")

    def down(_texts):
        raise RuntimeError("embedding server is down")

    monkeypatch.setattr(pipeline.embedding, "embed", down)
    body = client.get(
        "/knowledge/search", params={"q": "garage", "scope": "documents", "doc_mode": "dense", "bank_id": "work"}
    ).json()
    assert {h["chunk"]["version"] for h in body["documents"]} == {work.version}


def test_bank_with_documents_only_still_answers_scope_all(tmp_path, pipeline):
    client = TestClient(create_app(Settings(_env_file=None, data_dir=tmp_path), pipeline))
    work = add(pipeline, "garage at work", document_id=None, bank_id="work")
    client.post("/memory/store", json={"content": "garage memory in the default bank"})
    body = client.get("/knowledge/search", params={"q": "garage", "doc_mode": "sparse", "bank_id": "work"}).json()
    assert [h["chunk"]["version"] for h in body["documents"]] == [work.version]
    assert body["memories"] == []
