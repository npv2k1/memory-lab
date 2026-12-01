import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
import pytest
from fastapi.testclient import TestClient
from apps.api.main import create_app
from memory_lab.core.config import Settings
from memory_lab.observability import ActionLog, set_context


def test_span_records_ok_and_error_with_context(tmp_path):
    log = ActionLog(tmp_path / "actions.jsonl")
    set_context(request_id="req-1", tenant_id="t1", actor="alice")
    with log.span("embedding", "embed", model="m", api_key="sk-secret", text="x" * 1000) as span:
        span["dimension"] = 3
    with pytest.raises(RuntimeError):
        with log.span("qdrant", "upsert"):
            raise RuntimeError("boom")

    err, ok = log.query()
    assert ok["status"] == "ok" and ok["attrs"]["dimension"] == 3 and ok["duration_ms"] is not None
    assert ok["request_id"] == "req-1" and ok["tenant_id"] == "t1" and ok["actor"] == "alice"
    assert ok["attrs"]["api_key"] == "***"
    assert len(ok["attrs"]["text"]) < 400
    assert err["status"] == "error" and err["error"] == "RuntimeError: boom"
    assert [e["kind"] for e in log.query(status="error")] == ["qdrant"]


def test_persisted_tail_reload_and_tenant_scoped_clear(tmp_path):
    path = tmp_path / "actions.jsonl"
    log = ActionLog(path)
    log.record("http", "GET /a", tenant_id="t1")
    log.record("http", "GET /b", tenant_id="t2")

    reloaded = ActionLog(path)
    assert [e["action"] for e in reloaded.query()] == ["GET /b", "GET /a"]
    assert [e["action"] for e in reloaded.query(tenant_id="t1")] == ["GET /a"]
    assert [e["action"] for e in reloaded.query(q="/b")] == ["GET /b"]

    assert reloaded.clear(tenant_id="t1") == 1
    assert [e["action"] for e in ActionLog(path).query()] == ["GET /b"]


def test_rotation_keeps_previous_file(tmp_path):
    path = tmp_path / "actions.jsonl"
    log = ActionLog(path, max_file_bytes=200)
    for i in range(10):
        log.record("http", f"GET /{i}")
    assert path.with_suffix(".jsonl.1").exists()
    assert len(ActionLog(path).query()) >= 2


class _EmbeddingHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        data = [{"index": i, "embedding": [1.0, 0.5, float(len(t) % 3)]} for i, t in enumerate(body["input"])]
        payload = json.dumps({"data": data}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *_args):
        pass


@pytest.fixture()
def embedding_server():
    server = HTTPServer(("127.0.0.1", 0), _EmbeddingHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}/v1"
    server.shutdown()


def test_api_request_is_correlated_with_embedding_and_qdrant_calls(tmp_path, embedding_server):
    settings = Settings(data_dir=tmp_path, qdrant_url=":memory:", embedding_base_url=embedding_server, embedding_model="fake")
    with TestClient(create_app(settings)) as api:
        res = api.post("/memory/store", json={"content": "Alice dùng Qdrant", "strategy": "vector"}, headers={"X-Request-ID": "trace-42"})
        assert res.status_code == 201

        entries = api.get("/logs/actions", params={"request_id": "trace-42"}).json()
        kinds = {e["kind"] for e in entries}
        assert {"http", "memory", "embedding", "qdrant"} <= kinds
        http = next(e for e in entries if e["kind"] == "http")
        assert http["action"] == "POST /memory/store" and http["attrs"]["status_code"] == 201
        assert http["tenant_id"] == "default"
        emb = next(e for e in entries if e["kind"] == "embedding")
        assert emb["attrs"]["model"] == "fake" and emb["attrs"]["dimension"] == 3 and emb["attrs"]["http_status"] == 200

        # Polling the log endpoint itself must not create entries.
        api.get("/logs/actions")
        assert not api.get("/logs/actions", params={"q": "GET /logs/actions"}).json()
        assert api.get("/logs/actions", params={"kind": "embedding"}).json()

        assert api.delete("/logs/actions").json()["cleared"] >= 4
        assert api.get("/logs/actions").json() == []


def test_unreachable_embedding_is_logged_as_error(tmp_path):
    settings = Settings(data_dir=tmp_path, qdrant_url=":memory:", embedding_base_url="http://127.0.0.1:9/v1", embedding_model="fake")
    with TestClient(create_app(settings), raise_server_exceptions=False) as api:
        assert api.post("/memory/store", json={"content": "x", "strategy": "vector"}).status_code == 500
        errors = api.get("/logs/actions", params={"status": "error"}).json()
        by_kind = {e["kind"]: e for e in errors}
        assert "ConnectError" in by_kind["embedding"]["error"]
        assert by_kind["http"]["attrs"]["status_code"] == 500
        assert by_kind["embedding"]["request_id"] == by_kind["http"]["request_id"]
