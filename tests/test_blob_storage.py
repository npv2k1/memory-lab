import os

import pytest
from fastapi.testclient import TestClient
from qdrant_client import QdrantClient

from apps.api.main import create_app
from memory_lab.cli import migrate_blobs, reindex_catalog
from memory_lab.core.config import Settings
from memory_lab.core.models import PipelineConfig
from memory_lab.documents.pipeline.service import DocumentPipeline
from memory_lab.storage.blob import BlobStoreError, build_blob_store
from memory_lab.storage.filesystem.store import FileStore, digest
from memory_lab.storage.qdrant.index import QdrantIndex
from tests.s3_fake import FakeS3


class Embeddings:
    model = "fixture"

    def __init__(self):
        self.texts: list[str] = []

    def embed(self, texts):
        self.texts += texts
        return [[1.0, float(len(t) % 7), 0.5] for t in texts]


@pytest.fixture
def s3():
    return FakeS3()


@pytest.fixture
def app(tmp_path, s3):
    client = QdrantClient(":memory:")
    pipeline = DocumentPipeline(FileStore(tmp_path, s3.blobs()), Embeddings(), QdrantIndex(client, "t"), "e")
    with TestClient(create_app(Settings(data_dir=tmp_path, _env_file=None), pipeline)) as api:
        api.pipeline = pipeline
        yield api
    client.close()


def upload(api, name="a.txt", content=b"Garage stores the original file.", **params):
    return api.post("/documents", files={"file": (name, content, "image/png")}, params=params)


def test_upload_stores_original_and_metadata_in_s3_only(app, s3, tmp_path):
    doc = upload(app, tags=["infra", " infra ", "s3"]).json()
    sha = doc["content_hash"]
    assert doc["storage_key"] == f"t/default/blobs/sha256/{sha[:2]}/{sha}"
    assert s3.objects[doc["storage_key"]] == b"Garage stores the original file."
    assert f"t/default/b/default/docs/{sha}/v/{sha}/meta.json" in s3.objects
    assert doc["mime_type"] == "text/plain"  # not the client's image/png
    assert doc["size_bytes"] == 32 and doc["tags"] == ["infra", "s3"]
    assert not list(tmp_path.glob("documents/**/raw.*"))

    app.get("/documents")
    assert ("GET", doc["storage_key"]) not in s3.requests  # listing never downloads originals
    url = f"/documents/{doc['id']}/versions/{doc['version']}/source"
    assert app.get(url).content == b"Garage stores the original file."
    redirect = app.get(url, params={"presign": True}, follow_redirects=False)
    assert redirect.status_code == 307
    assert "X-Amz-Signature=" in redirect.headers["location"] and "secret-value" not in redirect.headers["location"]


def test_same_content_is_uploaded_once_and_deleted_with_its_last_reference(app, s3):
    first = upload(app).json()
    second = upload(app, bank_id="work").json()
    assert first["id"] != second["id"] and first["storage_key"] == second["storage_key"]
    assert s3.requests.count(("PUT", first["storage_key"])) == 1

    app.delete(f"/documents/{first['id']}", params={"purge": True})
    assert first["storage_key"] in s3.objects
    app.delete(f"/documents/{second['id']}", params={"purge": True})
    assert s3.objects == {}


def test_s3_outage_returns_503_and_leaves_no_half_document(app, s3, tmp_path):
    doc = upload(app).json()
    s3.down = True
    failed = upload(app, "b.txt", b"other")
    assert failed.status_code == 503 and "secret" not in failed.text
    assert len(app.get("/documents").json()) == 1
    assert app.delete(f"/documents/{doc['id']}", params={"purge": True}).status_code == 503
    assert app.get("/ready").json()["status"] == "degraded"
    assert app.get("/settings/storage").json()["ok"] is False

    s3.down = False
    assert app.delete(f"/documents/{doc['id']}", params={"purge": True}).status_code == 200  # the failed delete can be retried
    assert s3.objects == {}
    assert app.get("/ready").json()["status"] == "ready"


def test_document_id_cannot_move_between_banks(app):
    identity = "7b0e8f0a-52a5-4a0b-9d0f-1c8f0f3f1a11"
    assert upload(app, document_id=identity, bank_id="a").status_code == 201
    assert upload(app, content=b"v2", document_id=identity, bank_id="b").status_code == 422
    assert app.post("/documents", files={"file": ("x.txt", b"x")}, headers={"X-Memory-Bank": "../x"}).status_code == 422


def test_run_is_copied_to_s3_and_catalog_can_be_rebuilt_without_reparsing(app, s3, tmp_path_factory):
    doc = upload(app, "guide.md", b"# Guide\n\nHow to run Garage.").json()
    url = f"/documents/{doc['id']}/versions/{doc['version']}/process"
    run = app.post(url, json={}).json()
    assert run["stored_in_s3"] is True

    fresh = tmp_path_factory.mktemp("restored")
    settings = Settings(data_dir=fresh, _env_file=None)
    empty = {"documents": 0, "runs": 0, "sources": 0, "folders": 0, "spaces": 0}
    assert reindex_catalog(settings, s3.store()) == {**empty, "documents": 1, "runs": 1}
    assert reindex_catalog(settings, s3.store()) == empty

    class NoParsing:
        version = "2"

        def parse(self, path):
            raise AssertionError("must reuse the stored parse")

    client = QdrantClient(":memory:")
    pipeline = DocumentPipeline(FileStore(fresh, s3.blobs()), Embeddings(), QdrantIndex(client, "t"), "e")
    pipeline.parsing.parsers = {"text": NoParsing()}
    config = PipelineConfig.model_validate({k: run["config"][k] for k in PipelineConfig.model_fields})
    again = pipeline.process(doc["id"], doc["version"], config)
    assert again["pipeline_run_id"] == run["pipeline_run_id"] and again["status"] == "completed"
    assert pipeline.search("garage", 5)[0].chunk.title == "Guide"
    client.close()


def test_run_copy_failure_is_reported_in_the_manifest(app, s3, monkeypatch):
    doc = upload(app).json()

    def fail(*_args):
        raise BlobStoreError("s3 PUT: HTTP 507")

    monkeypatch.setattr(app.pipeline.store.blobs, "put_run", fail)
    run = app.post(f"/documents/{doc['id']}/versions/{doc['version']}/process", json={}).json()
    assert run["status"] == "completed" and run["stored_in_s3"] is False and "507" in run["storage_error"]


def test_migrate_local_documents(tmp_path, s3):
    local = FileStore(tmp_path)
    doc = local.ingest("old.txt", b"written before S3")
    FileStore(tmp_path / "tenants" / "acme").ingest("t.txt", b"tenant file")
    broken = local.ingest("broken.txt", b"will be damaged")
    local.raw_path(broken).write_bytes(b"damaged")

    settings = Settings(data_dir=tmp_path, _env_file=None)
    assert migrate_blobs(settings, s3.store(), delete_local=True) == {"migrated": 2, "skipped": 0, "failed": 1}
    assert migrate_blobs(settings, s3.store())["skipped"] == 2
    assert any(key.startswith("t/acme/blobs/") for key in s3.objects)
    store = FileStore(tmp_path, s3.blobs())
    assert store.raw_path(store.document(doc.id, doc.version)).read_bytes() == b"written before S3"


def test_cache_eviction_keeps_recent_files_and_rejects_damaged_objects(tmp_path, s3):
    store = FileStore(tmp_path, s3.blobs(cache_max_bytes=10))
    docs = [store.ingest(f"{i}.txt", f"content {i}".encode()) for i in range(3)]
    old = store.raw_path(docs[0])
    recent = store.raw_path(docs[1])
    os.utime(old, (1, 1))
    newest = store.raw_path(docs[2])
    assert not old.exists() and recent.exists() and newest.exists()

    s3.objects[docs[0].storage_key] = b"tampered"
    with pytest.raises(RuntimeError, match="does not match"):
        store.raw_path(docs[0])


def test_multipart_and_paged_listing(s3):
    store = s3.store(part_size=4)
    store.put("t/big file", b"0123456789")
    assert s3.objects["t/big file"] == b"0123456789" and not s3.uploads
    for i in range(5):
        store.put(f"p/{i}", b"x")
    assert store.list("p/") == [f"p/{i}" for i in range(5)]
    assert store.head("missing") is None
    with pytest.raises(FileNotFoundError):
        store.get("missing")


def test_backend_selection():
    s3_env = dict(s3_endpoint_url="http://g:3900", s3_bucket="b", s3_access_key="k", s3_secret_key="s", _env_file=None)
    assert build_blob_store(Settings(_env_file=None)) is None
    assert build_blob_store(Settings(**s3_env)) is not None
    assert build_blob_store(Settings(blob_backend="local", **s3_env)) is None
    with pytest.raises(RuntimeError, match="S3_BUCKET"):
        build_blob_store(Settings(blob_backend="s3", _env_file=None))


def test_metadata_written_before_s3_support_still_loads(tmp_path):
    store = FileStore(tmp_path)
    sha = digest(b"old")
    store.write(f"documents/{sha}/{sha}/raw.txt", b"old")
    store.put(f"documents/{sha}/{sha}/metadata.json",
              {"id": sha, "version": sha, "filename": "old.txt", "content_hash": sha})
    doc = store.document(sha, sha)
    assert store.raw_path(doc).read_bytes() == b"old" and store.raw_info(doc)[0] == 3
