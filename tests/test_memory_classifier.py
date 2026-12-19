import json

import httpx
import pytest
from fastapi.testclient import TestClient
from qdrant_client import QdrantClient

from apps.api.main import create_app
from memory_lab.core.config import Settings, resolve_embedding_api_key
from memory_lab.documents.pipeline.service import DocumentPipeline
from memory_lab.mcp.server import MCPServer
from memory_lab.memory.classifier import (
    MEMORY_QUESTIONS,
    CascadeClassifier,
    DecisionsBackend,
    RuleBasedClassifier,
    build_memory_classifier,
    parse_decisions,
)
from memory_lab.memory.service import MemoryService
from memory_lab.observability import action_log
from memory_lab.providers.og import OGClient, OGProviderError
from memory_lab.storage.filesystem.store import FileStore
from memory_lab.storage.qdrant.index import QdrantIndex

FAKE_KEY = "test-key-not-real"


def _answers(**overrides):
    base = {k: {"probability": 0.1} for k, q in MEMORY_QUESTIONS.items() if q.type == "noul"}
    base["importance"] = {"probabilities": {"trivial": 0.05, "minor": 0.05, "moderate": 0.1, "important": 0.7, "critical": 0.1}}
    base.update({k: ({"probability": v} if isinstance(v, float) else v) for k, v in overrides.items()})
    return base


def _backend(handler) -> DecisionsBackend:
    client = OGClient("https://og.example/decision/v1", FAKE_KEY, transport=httpx.MockTransport(handler))
    return DecisionsBackend(client, "auto-classifier")


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Tôi quyết định dùng Qdrant thay cho Milvus", "decision"),
        ("We decided to go with Postgres for billing", "decision"),
        ("Anh Nam thích cà phê đen", "preference"),
        ("I prefer aisle seats on long flights", "preference"),
        ("Cách triển khai: bước 1 chạy lệnh docker compose up", "procedural"),
        ("Hôm qua mình đã gặp chị Lan ở Đà Nẵng", "episodic"),
        ("Linh làm việc tại VNG", "semantic"),
        ("cảm ơn", "chitchat"),
        ("ok", "chitchat"),
    ],
)
def test_rule_classifier_vi_en(text, expected):
    assert RuleBasedClassifier().classify(text).memory_type == expected


def test_decisions_request_shape_parsing_and_cache():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(json.loads(request.content))
        assert request.url.path == "/decision/v1/decisions"
        assert request.headers["authorization"] == f"Bearer {FAKE_KEY}"
        return httpx.Response(
            200,
            json={"answers": _answers(type_decision=0.92, should_store=0.95, future_utility=0.9, novelty=0.85, redundancy=0.05)},
        )

    classifier = CascadeClassifier(_backend(handler))
    recent = [{"content": "We compared Qdrant and Milvus", "timestamp": "2026-12-11T09:00:00Z"}]
    decision = classifier.classify("We chose Qdrant.", timestamp="2026-12-12T09:00:00Z", recent=recent)
    body = calls[0]
    assert set(body) == {"model", "input", "questions"} and body["model"] == "auto-classifier"
    state = json.loads(body["input"])
    assert state["observation"]["content"] == "We chose Qdrant." and state["recent_memories"][0]["content"].startswith("We compared")
    assert body["questions"]["importance"] == {
        "type": "score",
        "instructions": MEMORY_QUESTIONS["importance"].instructions,
        "criteria": ["trivial", "minor", "moderate", "important", "critical"],
    }
    assert body["questions"]["type_decision"]["type"] == "noul"

    assert decision.backend == "decisions" and decision.memory_type == "decision"
    assert decision.fallback_reason is None
    assert decision.importance == pytest.approx(3.75)  # expected level 2.75 on 0..4 -> 1..5
    assert decision.admitted is True and decision.admission_score > 0.6

    classifier.classify("We chose Qdrant.", timestamp="2026-12-12T09:00:00Z", recent=recent)
    assert len(calls) == 1  # cached


def test_parse_decisions_shapes_and_validation():
    qs = {"a": MEMORY_QUESTIONS["should_store"], "imp": MEMORY_QUESTIONS["importance"]}
    as_list = {"results": [{"key": "a", "p_yes": 0.7}, {"key": "imp", "expected": 3, "confidence": 0.6}]}
    parsed = parse_decisions(as_list, qs)
    assert parsed["a"].p_yes == 0.7 and parsed["imp"].expected == 3
    assert parse_decisions({"a": 0.2, "imp": {"probabilities": [0, 0, 1, 0, 0]}}, qs)["imp"].expected == 2
    for bad in (
        {"a": 0.2},  # missing answer
        {"a": 1.4, "imp": {"expected": 1}},
        {"a": 0.2, "imp": {"probabilities": {"trivial": 0.2, "minor": 0.2}}},  # does not sum to 1
        {"a": "yes", "imp": {"expected": 1}},
        {"a": 0.2, "imp": {"expected": 9}},
    ):
        with pytest.raises((OGProviderError, ValueError)):
            parse_decisions(bad, qs)


# Exact noul answer the provider returned for a "no" question (noul = P(yes), confidence = max(p, 1 - p)).
PROVIDER_NOUL_NO = {"confidence": 0.87, "noul": 0.13, "type": "noul"}


def _provider_response(**noul):
    """Gemini Decisions response shape: ``answers`` keyed by question, score levels keyed by index."""
    answers = {k: dict(PROVIDER_NOUL_NO) for k, q in MEMORY_QUESTIONS.items() if q.type == "noul"}
    answers.update({k: {"confidence": max(p, 1 - p), "noul": p, "type": "noul"} for k, p in noul.items()})
    answers["importance"] = {
        "type": "score",
        "score": 2.75,
        "confidence": 0.7,
        "probabilities": {"0": 0.05, "1": 0.05, "2": 0.1, "3": 0.7, "4": 0.1},
        "legend": {"0": "trivial", "1": "minor", "2": "moderate", "3": "important", "4": "critical"},
    }
    return {"answers": answers, "usage": {"total_tokens": 120}}


def test_parse_provider_noul_answer():
    q = {"should_store": MEMORY_QUESTIONS["should_store"]}
    answer = parse_decisions({"answers": {"should_store": PROVIDER_NOUL_NO}}, q)["should_store"]
    assert answer.p_yes == pytest.approx(0.13) and answer.confidence == pytest.approx(0.87)
    with pytest.raises(OGProviderError, match="noul answer without probability"):
        parse_decisions({"answers": {"should_store": {"type": "noul", "verdict": "no"}}}, q)


def test_parse_provider_score_answer_keyed_by_level_index():
    q = {"imp": MEMORY_QUESTIONS["importance"]}
    imp = parse_decisions({"answers": {"imp": _provider_response()["answers"]["importance"]}}, q)["imp"]
    assert imp.expected == pytest.approx(2.75) and imp.probabilities["important"] == pytest.approx(0.7)
    with pytest.raises(OGProviderError, match="level index out of range"):
        parse_decisions({"answers": {"imp": {"type": "score", "probabilities": {"0": 0.5, "7": 0.5}}}}, q)


def test_provider_response_classifies_without_fallback():
    def handler(request):
        assert request.url.path == "/decision/v1/decisions"
        return httpx.Response(200, json=_provider_response(
            type_decision=0.92, should_store=0.95, future_utility=0.9, novelty=0.85, redundancy=0.05,
        ))

    d = CascadeClassifier(_backend(handler)).classify("We chose Qdrant.")
    assert d.backend == "decisions" and d.fallback_reason is None
    assert d.memory_type == "decision" and d.type_scores["episodic"] == pytest.approx(0.13)
    assert d.importance == pytest.approx(3.75)


@pytest.mark.parametrize(
    ("base_url", "expected"),
    [
        ("", "https://og.example/decision/v1"),
        ("https://gw.example/decision/v1/", "https://gw.example/decision/v1"),
        ("https://gw.example/decision/v1/decisions", "https://gw.example/decision/v1"),
    ],
)
def test_default_decisions_url(tmp_path, base_url, expected):
    settings = Settings(_env_file=None, data_dir=tmp_path, memory_classifier="decisions",
                        og_base_url="https://og.example/", decisions_base_url=base_url, og_api_key=FAKE_KEY)
    assert build_memory_classifier(settings).backend.client.base_url == expected


def test_fallback_to_rules_on_error_low_confidence_and_missing_key(tmp_path):
    action_log.clear()

    def boom(request):
        return httpx.Response(503, text="down")

    d = CascadeClassifier(_backend(boom)).classify("Tôi thích trà đá")
    assert d.backend == "rule" and d.memory_type == "preference" and "HTTP 503" in d.fallback_reason
    assert FAKE_KEY not in json.dumps(action_log.query(limit=50))

    def unsure(request):
        return httpx.Response(200, json={k: 0.5 for k in MEMORY_QUESTIONS if k != "importance"}
                              | {"importance": {"probabilities": [0.2] * 5}})

    d = CascadeClassifier(_backend(unsure)).classify("We decided to ship on Friday")
    assert d.backend == "rule" and d.fallback_reason.startswith("low confidence")

    no_key = build_memory_classifier(Settings(_env_file=None, data_dir=tmp_path, memory_classifier="decisions", og_api_key=""))
    d = no_key.classify("I prefer tea")
    assert d.backend == "rule" and "OG_API_KEY" in d.fallback_reason
    assert build_memory_classifier(Settings(_env_file=None, data_dir=tmp_path)) is None


def test_resolve_embedding_api_key(tmp_path):
    s = Settings(_env_file=None, data_dir=tmp_path, embedding_base_url="https://og.vdaily.app/embedding/v1", og_api_key=FAKE_KEY)
    assert resolve_embedding_api_key(s) == FAKE_KEY
    s = Settings(_env_file=None, data_dir=tmp_path, embedding_base_url="http://localhost:1234/v1", og_api_key=FAKE_KEY)
    assert resolve_embedding_api_key(s) == ""


class _Emb:
    def embed(self, texts):
        return [[1.0, float(len(t) % 7)] for t in texts]


def test_memory_service_classifies_filters_and_reports(tmp_path):
    store = FileStore(tmp_path)
    memory = MemoryService(store, _Emb(), QdrantIndex(QdrantClient(":memory:"), "cls"), "cls",
                           classifier=CascadeClassifier(None))
    pref = memory.store_memory(content="The team prefers Qdrant over Milvus", strategy="zero_token")
    dec = memory.store_memory(content="The team decided to deploy Qdrant on staging", strategy="zero_token")
    manual = memory.store_memory(content="The team Qdrant runbook lives in the wiki", strategy="zero_token",
                                 memory_type="procedural")
    assert memory.get_memory(pref.id).memory_type == "preference"
    assert memory.get_memory(dec.id).classification_status == "done"
    assert memory.get_memory(manual.id).classification_status == "manual"

    only = memory.search_memory("team Qdrant", strategy="zero_token", limit=5, memory_types=["decision"])
    assert [h.record.id for h in only] == [dec.id]
    stats = memory.memory_type_stats()
    assert stats["types"] == {"preference": 1, "decision": 1, "procedural": 1} and stats["total"] == 3
    with pytest.raises(ValueError):
        memory.search_memory("x", memory_types=["nope"])  # type: ignore[list-item]

    server = MCPServer(memory)
    resp = server.handle_message({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "memory_store", "arguments": {"content": "chào bạn", "memory_type": "chitchat"}},
    })
    assert json.loads(resp["result"]["content"][0]["text"])["memory_type"] == "chitchat"


def test_api_memory_type_and_stats(tmp_path):
    pipeline = DocumentPipeline(FileStore(tmp_path), _Emb(), QdrantIndex(QdrantClient(":memory:"), "api"), "api")
    with TestClient(create_app(Settings(_env_file=None, data_dir=tmp_path), pipeline)) as api:
        r = api.post("/memory/store", json={"content": "Deploy steps live in the wiki", "strategy": "zero_token",
                                            "memory_type": "procedural"})
        assert r.status_code == 201 and r.json()["memory_type"] == "procedural"
        api.post("/memory/store", json={"content": "Deploy happened yesterday", "strategy": "zero_token"})
        stats = api.get("/memory/types/stats").json()
        assert stats["types"]["procedural"] == 1 and stats["classification_status"]["unclassified"] == 1
        hits = api.get("/memory/search", params={"q": "deploy wiki", "strategy": "zero_token",
                                                 "memory_types": "procedural"}).json()
        assert len(hits) == 1 and hits[0]["record"]["memory_type"] == "procedural"


def test_memory_types_work_inside_banks(tmp_path):
    from memory_lab.storage.filesystem.store import FileStore
    from memory_lab.memory.service import MemoryService

    memory = MemoryService(FileStore(tmp_path), None, None, "cls-banks")
    memory.store_memory(content="team prefers dark mode in Qdrant UI", strategy="zero_token", bank_id="agent-a",
                        memory_type="preference")
    memory.store_memory(content="team deployed Qdrant yesterday", strategy="zero_token", bank_id="agent-a",
                        memory_type="episodic")
    hits = memory.search_memory("team Qdrant", strategy="zero_token", bank_id="agent-a", memory_types=["preference"])
    assert [h.record.memory_type for h in hits] == ["preference"]
    assert hits[0].bank_id == "agent-a"
    assert memory.memory_type_stats(bank_id="agent-a")["types"] == {"preference": 1, "episodic": 1}
    assert memory.memory_type_stats()["total"] == 0


# --- fallback visibility (item 3) ---------------------------------------------------------------


def test_fallback_warns_once_and_status_reports_reason(caplog):
    from memory_lab.providers.fallback import reset_fallback_warnings

    reset_fallback_warnings()

    def rejected(request):
        return httpx.Response(401, text="bad key")

    classifier = CascadeClassifier(_backend(rejected))
    with caplog.at_level("WARNING", logger="memory_lab.providers"):
        for text in ("Tôi thích trà đá", "We decided to ship on Friday", "I prefer tea"):
            assert classifier.classify(text).backend == "rule"
    warnings = [r for r in caplog.records if "memory classifier" in r.getMessage()]
    assert len(warnings) == 1 and "HTTP 401" in warnings[0].getMessage()
    assert FAKE_KEY not in caplog.text
    st = classifier.status()
    assert st["backend"] == "decisions" and st["key_configured"] is True
    assert st["fallback_count"] == 3 and st["degraded"] is True and "HTTP 401" in st["last_fallback_reason"]


def test_low_confidence_fallback_is_counted_but_not_degraded(caplog):
    from memory_lab.providers.fallback import reset_fallback_warnings

    reset_fallback_warnings()

    def unsure(request):
        return httpx.Response(200, json=_provider_response(**{k: 0.5 for k, q in MEMORY_QUESTIONS.items() if q.type == "noul"}))

    classifier = CascadeClassifier(_backend(unsure))
    with caplog.at_level("WARNING", logger="memory_lab.providers"):
        assert classifier.classify("We decided to ship on Friday").fallback_reason.startswith("low confidence")
    assert not caplog.records
    st = classifier.status()
    assert st["fallback_count"] == 1 and st["degraded"] is False


def test_missing_key_warns_at_startup_and_shows_in_api(tmp_path, caplog):
    from memory_lab.providers.fallback import reset_fallback_warnings

    reset_fallback_warnings()
    settings = Settings(_env_file=None, data_dir=tmp_path, memory_classifier="decisions", og_api_key="")
    pipeline = DocumentPipeline(FileStore(tmp_path), _Emb(), QdrantIndex(QdrantClient(":memory:"), "api"), "api")
    with caplog.at_level("WARNING", logger="memory_lab.providers"), TestClient(create_app(settings, pipeline)) as api:
        assert any("OG_API_KEY are empty" in r.getMessage() for r in caplog.records)
        assert api.get("/ready").json()["provider_degraded"] == ["classifier"]  # no key: known at startup
        api.post("/memory/store", json={"content": "I prefer tea", "strategy": "zero_token"})
        providers = api.get("/settings/providers").json()
        assert providers["memory_classifier_mode"] == "decisions"
        cls = providers["classifier"]
        assert cls["backend"] == "decisions" and cls["key_configured"] is False and cls["degraded"] is True
        assert "OG_API_KEY" in cls["last_fallback_reason"]
        assert api.get("/ready").json()["provider_degraded"] == ["classifier"]
