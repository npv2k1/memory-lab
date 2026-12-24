"""Reading originals, streamed uploads and tenant quotas (#34)."""

import io
import sqlite3

import httpx
import pytest
from fastapi.testclient import TestClient
from qdrant_client import QdrantClient

from apps.api.main import create_app
from memory_lab.core.config import Settings
from memory_lab.core.models import Chunk, Evidence
from memory_lab.documents.pipeline.service import DocumentPipeline
from memory_lab.enterprise.store import DEFAULT_MAX_STORAGE_BYTES, EnterpriseStore
from memory_lab.storage.filesystem.store import CHUNK_BYTES, FileStore
from memory_lab.storage.qdrant.index import QdrantIndex
from tests.s3_fake import FakeS3

ADMIN = {"X-Admin-Secret": "root-secret"}


def make_app(tmp_path, blobs=None):
    pipeline = DocumentPipeline(FileStore(tmp_path, blobs), None, QdrantIndex(QdrantClient(":memory:"), "t"), "e")
    return TestClient(create_app(Settings(data_dir=tmp_path, admin_bootstrap_key="root-secret", _env_file=None), pipeline))


@pytest.fixture
def app(tmp_path):
    return make_app(tmp_path)


def upload(app, name, content, **params):
    return app.post("/documents", files={"file": (name, content)}, params=params)


def source_url(doc):
    return f"/documents/{doc['id']}/versions/{doc['version']}/source"


def limit(app, **limits):
    assert app.patch("/admin/tenants/default", headers=ADMIN, json=limits).status_code == 200


@pytest.mark.parametrize(
    ("name", "content", "media_type", "disposition"),
    [
        ("a.pdf", b"%PDF-1.7 x", "application/pdf", "inline"),
        ("a.md", b"# Title", "text/markdown; charset=utf-8", "inline"),
        ("a.html", b"<script>alert(1)</script>", "text/html; charset=utf-8", "attachment"),
        ("a.docx", b"PK\x03\x04", "application/vnd.openxmlformats-officedocument.wordprocessingml.document", "attachment"),
    ],
)
def test_source_opens_pdf_and_text_but_only_downloads_the_rest(app, name, content, media_type, disposition):
    doc = upload(app, name, content).json()
    response = app.get(source_url(doc))
    assert response.content == content
    assert response.headers["content-type"] == media_type
    assert response.headers["content-disposition"].startswith(disposition)
    assert response.headers["x-content-type-options"] == "nosniff"
    download = app.get(source_url(doc), params={"download": True})
    assert download.headers["content-disposition"].startswith("attachment")


def test_presigned_links_carry_the_same_disposition(tmp_path):
    app = make_app(tmp_path, FakeS3().blobs())

    def disposition(name, content, **params):
        doc = upload(app, name, content).json()
        response = app.get(source_url(doc), params={"presign": True, **params}, follow_redirects=False)
        return httpx.URL(response.headers["location"]).params["response-content-disposition"].split(";")[0]

    assert disposition("a.pdf", b"%PDF-1.7 x") == "inline"
    assert disposition("a.pdf", b"%PDF-1.7 x", download=True) == "attachment"
    assert disposition("a.html", b"<p>x</p>") == "attachment"


def test_evidence_keeps_the_address_of_the_web_page():
    chunk = Chunk(id="c", document_id="d", version="v", text="t", block_ids=[], pipeline_run_id="r",
                  source_uri="https://example.com/a")
    assert Evidence(chunk=chunk, score=1, source_url=chunk.source_url).model_dump()["origin_url"] == chunk.source_uri


class CountingStream(io.BytesIO):
    largest_read = 0

    def read(self, size=-1):
        data = super().read(size)
        self.largest_read = max(self.largest_read, len(data))
        return data


def test_large_files_are_stored_in_pieces(tmp_path):
    content = bytes(range(256)) * 4 * 1024 * 3 + b"tail"  # 3 MB and a bit
    stream = CountingStream(content)
    local = FileStore(tmp_path / "local")
    doc = local.ingest("big.txt", stream)
    assert local.raw_path(doc).read_bytes() == content
    assert doc.size_bytes == len(content) and stream.largest_read == CHUNK_BYTES
    assert doc.version == local.ingest("big.txt", content).version

    s3 = FakeS3()
    s3_store = FileStore(tmp_path / "s3", s3.blobs())
    s3_store.blobs.store.part_size = 1024 * 1024
    stream = CountingStream(content)
    doc = s3_store.ingest("big.txt", stream)
    assert s3.objects[doc.storage_key] == content and stream.largest_read == CHUNK_BYTES


def test_document_quota_counts_documents_not_versions(app):
    limit(app, max_documents=1)
    doc = upload(app, "a.txt", b"one").json()
    assert upload(app, "a.txt", b"two", document_id="7b1c3a52-7f0e-4a53-9d53-6d6f5d1c9b11").status_code == 429
    assert upload(app, "a.txt", b"one").status_code == 201  # already stored
    app.delete(f"/documents/{doc['id']}")
    assert upload(app, "b.txt", b"new").status_code == 429  # the trash still counts
    app.delete(f"/documents/{doc['id']}", params={"purge": True})

    family = {"document_id": "7b1c3a52-7f0e-4a53-9d53-6d6f5d1c9b11"}
    assert upload(app, "a.txt", b"v1", **family).status_code == 201
    assert upload(app, "a.txt", b"v2", **family).status_code == 201  # a new version of the same document
    blocked = upload(app, "b.txt", b"one")
    assert blocked.status_code == 429 and "max_documents" in blocked.json()["detail"]


def test_storage_quota_counts_bytes_and_shared_objects_once(tmp_path):
    app = make_app(tmp_path / "local")
    limit(app, max_storage_bytes=10)
    assert upload(app, "a.txt", b"12345678").status_code == 201
    assert upload(app, "b.txt", b"123").status_code == 429
    assert upload(app, "b.txt", b"12").status_code == 201

    app = make_app(tmp_path / "s3", FakeS3().blobs())
    limit(app, max_storage_bytes=10)
    assert upload(app, "a.txt", b"12345678").status_code == 201
    assert upload(app, "a.txt", b"12345678", bank_id="work").status_code == 201  # same object in S3
    assert upload(app, "b.txt", b"123").status_code == 429


def test_quota_applies_to_other_tenants_too(app):
    app.post("/admin/tenants", headers=ADMIN, json={"id": "acme", "name": "Acme", "max_storage_bytes": 4})
    store = app.app.state.registry.get("acme").store
    with pytest.raises(RuntimeError, match="max_storage_bytes"):
        store.ingest("a.txt", b"12345")
    assert app.patch("/admin/tenants/none", headers=ADMIN, json={"max_documents": 5}).status_code == 404
    assert app.patch("/admin/tenants/acme", json={"max_documents": 5}).status_code == 403
    assert app.patch("/admin/tenants/acme", headers=ADMIN, json={"max_documents": None}).status_code == 422


def test_old_database_gets_the_storage_quota_column(tmp_path):
    with sqlite3.connect(tmp_path / "enterprise.db") as db:
        db.execute(
            "CREATE TABLE tenants (id TEXT PRIMARY KEY, name TEXT NOT NULL, plan TEXT NOT NULL, max_documents INTEGER, "
            "max_memories INTEGER, rate_limit_rpm INTEGER, status TEXT, created_at TEXT)"
        )
        db.execute("INSERT INTO tenants VALUES ('old', 'Old', 'x', 1, 1, 1, 'active', '')")
    for _ in range(2):  # opening it again changes nothing
        assert EnterpriseStore(tmp_path).get_tenant("old")["max_storage_bytes"] == DEFAULT_MAX_STORAGE_BYTES
