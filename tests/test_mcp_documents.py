"""MCP tools that let an agent search and read documents."""

import pytest
from fastapi.testclient import TestClient
from qdrant_client import QdrantClient

from apps.api.main import create_app
from memory_lab.core.config import Settings
from memory_lab.core.models import PipelineConfig
from memory_lab.documents.pipeline.service import DocumentPipeline
from memory_lab.mcp.__main__ import build_default_mcp_server
from memory_lab.mcp.server import MCPServer
from memory_lab.storage.filesystem.store import FileStore
from memory_lab.storage.qdrant.index import QdrantIndex

GUIDE = "# Guide\n\n## Install\n\nInstall garage with docker.\n\n## Price\n\nGarage costs ten.\n\n## Support\n\nWrite an email."
DOC_ID = "3f0c9a52-6f0e-4d53-9a53-0d1f0f1f7a10"


class FakeEmbedding:
    def embed(self, texts):
        return [[1.0, len(t) / 1000, 0.5] for t in texts]


@pytest.fixture
def pipeline(tmp_path):
    index = QdrantIndex(QdrantClient(":memory:"), "docs")
    return DocumentPipeline(FileStore(tmp_path), FakeEmbedding(), index, "fake")


@pytest.fixture
def client(tmp_path, pipeline):
    return TestClient(create_app(Settings(_env_file=None, data_dir=tmp_path), pipeline))


def add(pipeline, text=GUIDE, *, document_id=None, process=True, filename="guide.md", **metadata):
    doc = pipeline.store.ingest(filename, text.encode(), document_id, **metadata)
    if process:
        pipeline.process(doc.id, doc.version, PipelineConfig(parser="text", chunker="heading", enrich=False, chunk_size=100, overlap=0))
    return doc


def call(client, name, header=None, /, **arguments):
    response = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}},
        headers={"X-Memory-Bank": header} if header else {},
    )
    assert response.status_code == 200, response.text
    return response.json()["result"]


def ok(client, name, header=None, /, **arguments):
    result = call(client, name, header, **arguments)
    assert result["isError"] is False, result
    return result["structuredContent"]


def test_tools_are_listed_only_with_a_pipeline(client):
    names = {t["name"] for t in client.app.state.registry.get("default").mcp.tools}
    assert {"document_search", "document_list", "document_get", "document_chunk"} <= names
    bare = MCPServer(client.app.state.registry.get("default").memory)
    assert not any(t["name"].startswith("document_") for t in bare.tools)
    request = {"id": 1, "method": "tools/call", "params": {"name": "document_list"}}
    assert "Unknown tool" in bare.handle_message(request)["error"]["message"]


def test_search_returns_citable_passages(client, pipeline):
    doc = add(pipeline, tags=["infra"])
    hits = ok(client, "document_search", query="garage docker install", tag="infra")["results"]
    top = hits[0]
    assert set(top) == {
        "chunk_id", "document_id", "version", "filename", "title", "heading_path",
        "page_start", "page_end", "text", "source_url", "origin_url", "score",
    }
    assert (top["document_id"], top["filename"], top["title"]) == (doc.id, "guide.md", "Guide")
    assert top["heading_path"][0] == "Guide" and "docker" in top["text"]
    assert top["source_url"] == f"/documents/{doc.id}/versions/{doc.version}/source"
    assert ok(client, "document_search", query="garage", tag="other")["results"] == []
    assert len(ok(client, "document_search", query="garage", limit=1)["results"]) == 1


def test_search_versions(client, pipeline):
    v1 = add(pipeline, "garage first", document_id=DOC_ID)
    v2 = add(pipeline, "garage second", document_id=DOC_ID)

    def found(**kwargs):
        return {h["version"] for h in ok(client, "document_search", query="garage", **kwargs)["results"]}

    assert found() == {v2.version}
    assert found(versions="all") == {v1.version, v2.version}
    assert call(client, "document_search", query="garage", versions="newest")["isError"] is True


def test_bank_comes_from_the_header_and_the_argument_wins(client, pipeline):
    home = add(pipeline, "garage at home")
    work = add(pipeline, "garage at work", bank_id="work")

    def found(header=None, **kwargs):
        return {h["document_id"] for h in ok(client, "document_search", header, query="garage", **kwargs)["results"]}

    assert found() == {home.id, work.id}
    assert found("work") == {work.id}
    assert found("work", bank="default") == {home.id}
    listed = ok(client, "document_list", "work")
    assert [d["document_id"] for d in listed["documents"]] == [work.id]
    assert call(client, "document_get", "work", document_id=home.id)["isError"] is True
    chunk_id = ok(client, "document_search", "default", query="garage")["results"][0]["chunk_id"]
    assert call(client, "document_chunk", "work", chunk_id=chunk_id)["isError"] is True


def test_list_shows_each_document_once(client, pipeline):
    add(pipeline, "garage first", document_id=DOC_ID)
    v2 = add(pipeline, "garage second", document_id=DOC_ID)
    raw = add(pipeline, "plain", process=False, filename="raw.txt")
    listed = ok(client, "document_list")
    by_id = {d["document_id"]: d for d in listed["documents"]}
    assert listed["total"] == len(listed["documents"]) == 2
    assert (by_id[DOC_ID]["version"], by_id[DOC_ID]["version_count"]) == (v2.version, 2)
    assert by_id[DOC_ID]["status"] == "completed"
    assert by_id[raw.id]["status"] == "not_processed"
    assert len(ok(client, "document_list", limit=1, offset=1)["documents"]) == 1
    assert ok(client, "document_list", mime_type="text/plain")["total"] == 1


def test_get_reads_a_document_page_by_page(client, pipeline):
    doc = add(pipeline)
    full = ok(client, "document_get", document_id=doc.id)
    assert (full["version"], full["status"], full["chunk_count"]) == (doc.version, "completed", len(full["chunks"]))
    assert full["chunk_count"] >= 3 and full["toc"]
    page = ok(client, "document_get", document_id=doc.id, offset=1, limit=1)
    assert page["chunks"] == full["chunks"][1:2]
    raw = add(pipeline, "plain", process=False)
    assert ok(client, "document_get", document_id=raw.id)["status"] == "not_processed"
    missing = call(client, "document_get", document_id="nope")
    assert missing["isError"] is True and missing["content"][0]["text"] == "Document not found: nope"


def test_chunk_comes_with_its_neighbors(client, pipeline):
    doc = add(pipeline)
    chunks = ok(client, "document_get", document_id=doc.id)["chunks"]
    middle = ok(client, "document_chunk", chunk_id=chunks[1]["chunk_id"])
    assert middle["previous"]["chunk_id"] == chunks[0]["chunk_id"]
    assert middle["next"]["chunk_id"] == chunks[2]["chunk_id"]
    first = ok(client, "document_chunk", chunk_id=chunks[0]["chunk_id"])
    assert first["previous"] is None
    assert call(client, "document_chunk", chunk_id="nope")["isError"] is True


def test_stdio_server_has_document_tools(tmp_path):
    settings = Settings(_env_file=None, data_dir=tmp_path, qdrant_url=":memory:", blob_backend="local")
    server = build_default_mcp_server(settings)
    assert "document_search" in {t["name"] for t in server.tools}
