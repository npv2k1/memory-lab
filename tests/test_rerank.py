import json

import httpx
import pytest
from qdrant_client import QdrantClient

from memory_lab.core.config import Settings
from memory_lab.core.models import RerankCandidate
from memory_lab.mcp.server import MCPServer
from memory_lab.memory.service import MemoryService
from memory_lab.observability import action_log
from memory_lab.providers.og import OGClient, OGProviderError
from memory_lab.retrieval.rerank import (
    CrossEncoderReranker,
    FeatureReranker,
    NoopReranker,
    RerankPipeline,
    build_rerank_pipeline,
    mmr,
    parse_rerank_scores,
)
from memory_lab.storage.filesystem.store import FileStore
from memory_lab.storage.qdrant.index import QdrantIndex

FAKE_KEY = "test-key-not-real"


def _cands() -> list[RerankCandidate]:
    # RRF order: a (only strong in temporal), b (matches the query text), c, d
    return [
        RerankCandidate(id="a", text="Weekly sync notes about lunch plans", features={"rrf": 0.05, "temporal": 0.9}),
        RerankCandidate(
            id="b",
            text="Nguyen deployed Qdrant on the staging server",
            features={"rrf": 0.04, "sparse_bm25": 3.2},
            entities=["qdrant"],
        ),
        RerankCandidate(id="c", text="Grocery list for the weekend", features={"rrf": 0.03, "temporal": 0.5}),
        RerankCandidate(id="d", text="Random note about the weather", features={"rrf": 0.02}),
    ]


def test_feature_reranker_promotes_text_match_over_rrf_rank():
    results = FeatureReranker().rerank("Where is Qdrant deployed?", _cands(), top_k=4)
    assert results[0].id == "b"
    top = results[0].breakdown
    assert top["f_term_coverage"] > 0.5 and top["f_entity_coverage"] == 1.0
    assert "rerank" in top and len(results) == 4


def test_noop_keeps_rrf_order_and_small_sets_are_not_reranked():
    pipe = RerankPipeline()
    assert [r.id for r in NoopReranker().rerank("q", _cands(), top_k=4)] == ["a", "b", "c", "d"]
    assert [r.id for r in pipe.run("Qdrant deployed", _cands(), top_k=4, mode="none").results] == ["a", "b", "c", "d"]
    small = pipe.run("Qdrant deployed", _cands()[:2], top_k=2, mode="feature")
    assert small.mode == "feature:skipped"
    assert [r.id for r in small.results] == ["a", "b"]


def test_mmr_drops_near_duplicates():
    cands = [
        RerankCandidate(id="x1", text="Qdrant runs on the staging server in Hanoi"),
        RerankCandidate(id="x2", text="Qdrant runs on the staging server in Hanoi today"),
        RerankCandidate(id="y", text="Neo4j stores the entity graph for Qdrant"),
    ]
    ranked = NoopReranker().rerank("q", cands, top_k=3)
    picked = mmr(ranked, {c.id: c.text for c in cands}, lambda_=0.5, top_k=2)
    assert [r.id for r in picked] == ["x1", "y"]
    assert "mmr" in picked[0].breakdown


def test_low_confidence_flag():
    pipe = RerankPipeline()
    unrelated = pipe.run("kubernetes autoscaling policy", _cands(), top_k=3)
    related = pipe.run("Where is Qdrant deployed?", _cands(), top_k=3)
    assert unrelated.low_confidence is True
    assert related.low_confidence is False


def _mock_client(handler) -> OGClient:
    return OGClient("https://og.example/rerank/v1", FAKE_KEY, transport=httpx.MockTransport(handler))


def test_cross_encoder_request_shape_and_ordering():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["auth"] = request.headers["authorization"]
        seen["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={"results": [{"index": 2, "relevance_score": 0.91}, {"index": 0, "relevance_score": 0.10},
                              {"index": 1, "relevance_score": 0.40}, {"index": 3, "relevance_score": 0.05}]},
        )

    reranker = CrossEncoderReranker(_mock_client(handler), "decision-rerank")
    results = reranker.rerank("grocery", _cands(), top_k=2)
    assert seen["path"] == "/rerank/v1/rerank"
    assert seen["auth"] == f"Bearer {FAKE_KEY}"
    assert set(seen["body"]) == {"model", "query", "documents"}
    assert seen["body"]["model"] == "decision-rerank" and len(seen["body"]["documents"]) == 4
    assert [r.id for r in results] == ["c", "b"]
    assert results[0].breakdown["cross_encoder"] == 0.91


def test_parse_rerank_scores_variants_and_errors():
    assert parse_rerank_scores({"data": [{"index": 1, "score": 2.0}, {"index": 0, "score": 1.0}]}, 2) == [1.0, 2.0]
    assert parse_rerank_scores({"scores": [0.3, 0.7]}, 2) == [0.3, 0.7]
    assert parse_rerank_scores([{"index": 0, "relevance_score": 0.5}], 2)[1] == float("-inf")
    for bad in ({"results": [{"index": 5, "relevance_score": 1}]}, {"foo": 1}, {"scores": [1.0]}, {"results": []}):
        with pytest.raises(OGProviderError):
            parse_rerank_scores(bad, 2)


def test_cross_encoder_errors_fall_back_to_feature_and_never_log_the_key():
    action_log.clear()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="boom")

    pipe = RerankPipeline(cross_encoder=CrossEncoderReranker(_mock_client(handler), "decision-rerank"))
    outcome = pipe.run("Where is Qdrant deployed?", _cands(), top_k=3, mode="cross_encoder")
    assert outcome.mode == "feature"
    assert "HTTP 500" in (outcome.fallback_reason or "")
    assert outcome.results[0].id == "b"
    dumped = json.dumps(action_log.query(limit=50))
    assert "rerank" in dumped and FAKE_KEY not in dumped

    unconfigured = RerankPipeline().run("Qdrant", _cands(), top_k=3, mode="cross_encoder")
    assert unconfigured.mode == "feature" and "not configured" in (unconfigured.fallback_reason or "")


def test_build_rerank_pipeline_from_settings(tmp_path):
    no_key = build_rerank_pipeline(Settings(_env_file=None, data_dir=tmp_path, og_api_key=""))
    assert no_key.cross_encoder is None and no_key.default_mode == "feature" and no_key.top_n == 50
    assert no_key.status()["degraded"] is False
    wants_cross = build_rerank_pipeline(Settings(_env_file=None, data_dir=tmp_path, og_api_key="", default_reranker="cross_encoder"))
    assert wants_cross.cross_encoder is None and wants_cross.status()["degraded"] is True
    with_key = build_rerank_pipeline(
        Settings(_env_file=None, data_dir=tmp_path, og_api_key=FAKE_KEY, default_reranker="cross_encoder")
    )
    assert with_key.cross_encoder is not None
    assert with_key.cross_encoder.client.base_url == "https://og.vdaily.app/rerank/v1"
    assert with_key.default_mode == "cross_encoder"


class _Emb:
    def embed(self, texts):
        return [[1.0 if "qdrant" in t.lower() else 0.1, 0.5] for t in texts]


def _memory(tmp_path) -> MemoryService:
    store = FileStore(tmp_path)
    index = QdrantIndex(QdrantClient(":memory:"), "rr")
    return MemoryService(store, _Emb(), index, "rr-embed")


def test_memory_service_rerank_modes_and_mcp(tmp_path):
    memory = _memory(tmp_path)
    contents = [
        "The team planned lunch for Friday and the team booked a table",
        "The team deployed Qdrant on the staging server last week",
        "The team said the weather was rainy in Hanoi",
        "The team grocery list: rice, eggs, fish sauce",
    ]
    for i, text in enumerate(contents):
        memory.store_memory(content=text, session_id="s", strategy="zero_token", timestamp=f"2026-12-0{i + 1}T09:00:00Z")

    plain = memory.search_memory("where did the team deploy Qdrant", strategy="zero_token", limit=2, rerank="none")
    assert all("rerank" not in h.score_breakdown for h in plain)

    ranked = memory.search_memory("where did the team deploy Qdrant", strategy="zero_token", limit=2, rerank="feature")
    assert "Qdrant" in ranked[0].record.content
    assert "rerank" in ranked[0].score_breakdown and "rrf" in ranked[0].score_breakdown
    assert ranked[0].low_confidence is False
    assert len(ranked) == 2

    with pytest.raises(ValueError):
        memory.search_memory("x", rerank="bogus")  # type: ignore[arg-type]

    server = MCPServer(memory)
    tools = server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]
    search_tool = next(t for t in tools if t["name"] == "memory_search")
    assert search_tool["inputSchema"]["properties"]["rerank"]["enum"] == ["none", "feature", "cross_encoder"]
    resp = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "memory_search", "arguments": {"query": "the team Qdrant staging", "rerank": "feature", "limit": 1}},
        }
    )
    payload = json.loads(resp["result"]["content"][0]["text"])
    assert "Qdrant" in payload[0]["record"]["content"] and "rerank" in payload[0]["score_breakdown"]


def test_document_evidence_rerank(tmp_path):
    from memory_lab.core.models import Chunk, Evidence
    from memory_lab.documents.pipeline.service import DocumentPipeline

    pipeline = DocumentPipeline(FileStore(tmp_path), _Emb(), QdrantIndex(QdrantClient(":memory:"), "docs"), "rr")
    texts = ["Office lunch menu", "Qdrant collection sizing guide for staging", "Holiday calendar", "Parking rules"]
    hits = [
        Evidence(
            chunk=Chunk(id=f"c{i}", document_id="d", version="v1", text=t, block_ids=[], pipeline_run_id="r"),
            score=0.05 - i * 0.01,
            source_url="file://d",
            score_breakdown={"rrf": 0.05 - i * 0.01, "sparse": float(i == 1) * 2.0},
        )
        for i, t in enumerate(texts)
    ]
    out = pipeline._rerank_evidence("Qdrant staging sizing", hits, 2, "feature", None, None)
    assert out[0].chunk.id == "c1" and "rerank" in out[0].score_breakdown and out[0].low_confidence is False
    kept = pipeline._rerank_evidence("Qdrant staging sizing", hits, 2, "none", None, None)
    assert [h.chunk.id for h in kept] == ["c0", "c1"] and "rerank" not in kept[0].score_breakdown


def test_rerank_applies_inside_a_bank_and_across_banks(tmp_path):
    memory = _memory(tmp_path)
    for text in ("team deploys Qdrant", "team reviews Qdrant backups", "team lunch on Friday"):
        memory.store_memory(content=text, strategy="zero_token", bank_id="agent-a")
    hits = memory.search_memory("team Qdrant backups", strategy="zero_token", bank_id="agent-a", rerank="feature", limit=3)
    assert hits and all(hit.bank_id == "agent-a" for hit in hits)
    assert hits[0].record.content == "team reviews Qdrant backups"
    assert "rerank" in hits[0].score_breakdown

    merged = memory.search_memory(
        "Qdrant backups", strategy="zero_token", bank_ids=["default", "agent-a"], rerank="feature", limit=3
    )
    assert merged and "bank_rrf" in merged[0].score_breakdown


# --- provider failure during a real search (#24 follow-up) -------------------------------------


def _failing_pipeline(handler) -> RerankPipeline:
    return RerankPipeline(
        default_mode="cross_encoder",
        cross_encoder=CrossEncoderReranker(_mock_client(handler), "decision-rerank"),
    )


def _http_500(request: httpx.Request) -> httpx.Response:
    return httpx.Response(500, text="boom")


def _slow(request: httpx.Request) -> httpx.Response:
    raise httpx.ReadTimeout("provider too slow", request=request)


def _seed(memory: MemoryService) -> None:
    contents = [
        "The team planned lunch for Friday and the team booked a table",
        "The team deployed Qdrant on the staging server last week",
        "The team said the weather was rainy in Hanoi",
        "The team grocery list: rice, eggs, fish sauce",
    ]
    for i, text in enumerate(contents):
        memory.store_memory(content=text, session_id="s", strategy="zero_token", timestamp=f"2026-12-0{i + 1}T09:00:00Z")


@pytest.mark.parametrize("handler", [_http_500, _slow], ids=["http_500", "timeout"])
def test_memory_search_returns_via_feature_when_provider_fails(tmp_path, handler, caplog):
    from memory_lab.providers.fallback import reset_fallback_warnings

    reset_fallback_warnings()
    action_log.clear()
    rerank = _failing_pipeline(handler)
    memory = MemoryService(FileStore(tmp_path), _Emb(), QdrantIndex(QdrantClient(":memory:"), "rr"), "rr-embed", rerank=rerank)
    _seed(memory)

    with caplog.at_level("WARNING", logger="memory_lab.providers"):
        hits = memory.search_memory("where did the team deploy Qdrant", strategy="zero_token", limit=2)
        memory.search_memory("where did the team deploy Qdrant", strategy="zero_token", limit=2)

    assert len(hits) == 2 and "Qdrant" in hits[0].record.content
    assert "rerank" in hits[0].score_breakdown and "cross_encoder" not in hits[0].score_breakdown
    status = rerank.status()
    assert status["fallback_count"] == 2 and status["degraded"] is True
    assert status["last_fallback_reason"].startswith("OGProviderError")
    warnings = [r for r in caplog.records if "cross_encoder reranker" in r.getMessage()]
    assert len(warnings) == 1  # once per process, not once per search
    assert FAKE_KEY not in caplog.text and FAKE_KEY not in json.dumps(action_log.query(limit=50))


def test_document_search_rerank_falls_back_to_feature_when_provider_fails(tmp_path):
    from memory_lab.core.models import Chunk, Evidence
    from memory_lab.documents.pipeline.service import DocumentPipeline

    pipeline = DocumentPipeline(
        FileStore(tmp_path), _Emb(), QdrantIndex(QdrantClient(":memory:"), "docs"), "rr", rerank=_failing_pipeline(_slow)
    )
    texts = ["Office lunch menu", "Qdrant collection sizing guide for staging", "Holiday calendar", "Parking rules"]
    hits = [
        Evidence(
            chunk=Chunk(id=f"c{i}", document_id="d", version="v1", text=t, block_ids=[], pipeline_run_id="r"),
            score=0.05 - i * 0.01,
            source_url="file://d",
            score_breakdown={"rrf": 0.05 - i * 0.01, "sparse": float(i == 1) * 2.0},
        )
        for i, t in enumerate(texts)
    ]
    span: dict = {}
    out = pipeline._rerank_evidence("Qdrant staging sizing", hits, 2, "cross_encoder", None, span)
    assert out[0].chunk.id == "c1" and "cross_encoder" not in out[0].score_breakdown
    assert span["rerank_used"] == "feature" and "ReadTimeout" in span["rerank_fallback"]


def test_rerank_status_clears_degraded_after_success():
    calls = {"n": 0}

    def flaky(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(401, text="no")
        return httpx.Response(200, json={"scores": [0.1, 0.9, 0.2, 0.3]})

    pipe = _failing_pipeline(flaky)
    pipe.run("Qdrant", _cands(), top_k=2)
    assert pipe.status()["degraded"] is True and "HTTP 401" in pipe.status()["last_fallback_reason"]
    assert pipe.run("Qdrant", _cands(), top_k=2).mode == "cross_encoder"
    st = pipe.status()
    assert st["degraded"] is False and st["fallback_count"] == 1
