import pytest
from fastapi.testclient import TestClient
from qdrant_client import QdrantClient
from apps.api.main import create_app
from memory_lab.core.config import Settings
from memory_lab.documents.enrichment.extractor import NonGenerativeExtractor
from memory_lab.documents.parsers.adapters import TextParser
from memory_lab.documents.parsers.service import ParsingService
from memory_lab.documents.pipeline.service import DocumentPipeline
from memory_lab.retrieval.fusion import reciprocal_rank_fusion
from memory_lab.storage.filesystem.store import FileStore
from memory_lab.storage.qdrant.index import QdrantIndex


class DeterministicEmbeddings:
    def __init__(self):
        self.calls = 0

    def embed(self, texts: list[str]) -> list[list[float]]:
        self.calls += 1
        vectors = []
        for text in texts:
            lower = text.lower()
            vectors.append(
                [
                    1.0 if "qdrant" in lower or "vector" in lower else 0.1,
                    1.0 if "neo4j" in lower or "graph" in lower else 0.1,
                    1.0 if "bm25" in lower or "sparse" in lower else 0.1,
                ]
            )
        return vectors


def test_non_generative_extractor_en_and_vi():
    extractor = NonGenerativeExtractor()
    text = (
        "Memory Lab uses Qdrant and Neo4j for hybrid retrieval on 2026-11-25. "
        "Hệ thống lưu trữ dữ liệu từ tháng 11 năm 2026 và hỗ trợ BM25."
    )
    entities, relations, temporal, keywords = extractor.extract_text(text, evidence_id="chunk-1")
    entity_names = {e.normalized_name for e in entities}
    assert {"memory lab", "qdrant", "neo4j", "bm25"}.issubset(entity_names)
    assert any(r.subject == "memory lab" and r.predicate == "uses" and r.object == "qdrant" for r in relations)
    temporal_norms = {t.normalized for t in temporal}
    assert "2026-11-25" in temporal_norms
    assert "2026-11" in temporal_norms
    assert len(keywords) > 0


def _types(text: str) -> dict[str, str]:
    return {e.normalized_name: e.type for e in NonGenerativeExtractor().extract_entities(text)}


@pytest.mark.parametrize(
    "text",
    [
        "Thao tác trên màn hình.",
        "- Trưởng ca duyệt phiếu",
        "| Khai báo danh mục | Chuyển trạng thái lệnh |",
        "1) Khoanh vùng sản phẩm lỗi",
        "Hao hụt cho phép: Khoảng 8 KG",
        "Thảo luận với đội kho",
        "Thao Tác",
        "Click vào Tab Version",
        "Trộn mẻ theo Mã Lệnh",
    ],
)
def test_capitalized_vietnamese_phrase_heads_are_not_entities(text):
    assert _types(text) == {}


@pytest.mark.parametrize(
    ("text", "name"),
    [
        ("Nguyên quản lý dự án.", "nguyên"),
        ("Nguyên thích Rust.", "nguyên"),
        ("Thảo làm việc tại FPT.", "thảo"),
        ("Thảo đang làm việc ở nhà máy.", "thảo"),
        ("Alice reports to Bob.", "alice"),
        ("Tom can fix it.", "tom"),
        ("Gửi báo cáo cho Nguyên hôm qua.", "nguyên"),
        ("Nam đi Hà Nội.", "nam"),
    ],
)
def test_person_names_survive(text, name):
    assert name in _types(text)


def test_same_syllable_as_name_and_compound_head():
    assert "nguyên" not in _types("Nguyên vật liệu được nhập kho.")
    assert "nguyên" not in _types("Nguyên Vật Liệu")
    both = _types("Nguyên vật liệu được nhập kho. Nguyên thích Rust.")
    assert both["nvl"] == "material"
    assert "nguyên" in both


def test_manufacturing_glossary_and_unknown_acronyms():
    types = _types("MES gửi LSX và BOM xuống Scada, HMI; NVL, BTP, TP có SL, KL, STT. Mã ABC nặng 5 KG.")
    assert types == {
        "mes": "system", "scada": "system", "hmi": "system", "lsx": "document", "bom": "document",
        "nvl": "material", "btp": "material", "tp": "material", "sl": "attribute", "kl": "attribute",
        "stt": "attribute", "abc": "concept",
    }
    entities = NonGenerativeExtractor().extract_entities("SCADA và Scada")
    assert [(e.name, e.normalized_name) for e in entities] == [("SCADA", "scada")]
    assert "tp" not in _types("Kho đặt tại TP. HCM.")


def test_query_entities_from_lowercase_text():
    assert set(_types("tồn kho nvl trên scada và postgres")) == {"nvl", "scada", "postgresql"}
    assert set(_types("bán thành phẩm của lệnh sản xuất")) == {"btp", "lsx"}


def test_co_occurrence_uses_full_names():
    extractor = NonGenerativeExtractor()
    text = "MES theo dõi nguyên vật liệu."
    relations = extractor.extract_relations(text, extractor.extract_entities(text))
    assert [(r.subject, r.predicate, r.object) for r in relations] == [("mes", "co_occurs_with", "nvl")]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("MES sends data to WMS.", [("mes", "wms")]),
        ("WMS sends data to the MES.", [("wms", "mes")]),
        ("MES gửi lệnh sản xuất xuống SCADA.", [("mes", "scada")]),
        ("Scada sẽ gửi số liệu sang ERP.", [("scada", "erp")]),
        ("Nam gửi báo cáo cho Alice.", []),
        ("MES gửi cảnh báo cho Alice.", []),
        ("MES không gửi dữ liệu cho WMS.", []),
    ],
)
def test_sends_to_direction_and_scope(text, expected):
    extractor = NonGenerativeExtractor()
    relations = extractor.extract_relations(text, extractor.extract_entities(text))
    assert [(r.subject, r.object) for r in relations if r.predicate == "sends_to"] == expected


@pytest.mark.parametrize(
    "text",
    [
        "Text | Number | Validation | Textarea | Alternative",
        "Single select, Multi Select, Date time, Single Select",
        "Độ dài Min 1, Max 50. Link đến trang. VD: mã 01.",
        "Tính theo Chu kỳ của Bao bì và Chu Kỳ tháng.",
        "Bấm Chuyển kỳ, Chuyển giao hoặc Chuyển kho. Duyệt",
        "Chọn Chu kỳ rồi Nhập Bao bì.",
    ],
)
def test_form_words_and_mid_sentence_compounds_are_not_entities(text):
    assert _types(text) == {}


def test_names_containing_form_words_survive():
    assert {"azure text analytics", "max planck"} <= set(_types("Tích hợp Azure Text Analytics theo Max Planck."))
    assert set(_types("Bấm Xuất Excel để tải.")) == {"excel"}


def test_reciprocal_rank_fusion_orders_consensus_first():
    fused = reciprocal_rank_fusion(
        {
            "dense": [("doc-a", 0.9), ("doc-b", 0.8)],
            "sparse": [("doc-b", 4.5), ("doc-c", 2.1)],
        }
    )
    assert fused[0][0] == "doc-b"
    assert set(fused[0][2].keys()) == {"dense", "sparse", "rrf"}


def test_enrichment_filters_hybrid_search_and_stage_invalidation(tmp_path):
    store = FileStore(tmp_path)
    embeddings = DeterministicEmbeddings()
    client = QdrantClient(":memory:")
    index = QdrantIndex(client, "test")

    class CountingParser(TextParser):
        calls = 0

        def parse(self, path):
            self.calls += 1
            return super().parse(path)

    parser = CountingParser()
    pipeline = DocumentPipeline(store, embeddings, index, "det-embed", parsing=ParsingService(store, {"text": parser}))

    with TestClient(create_app(Settings(data_dir=tmp_path), pipeline)) as api:
        doc1 = api.post(
            "/documents",
            files={"file": ("alpha.txt", b"Memory Lab uses Qdrant for dense vector retrieval on 2026-11-25.")},
        ).json()
        doc2 = api.post(
            "/documents",
            files={"file": ("beta.txt", b"BM25 sparse retrieval handles exact keyword matching in Neo4j.")},
        ).json()

        run1 = api.post(f"/documents/{doc1['id']}/versions/{doc1['version']}/process", json={"parser": "text"}).json()
        run2 = api.post(f"/documents/{doc2['id']}/versions/{doc2['version']}/process", json={"parser": "text"}).json()

        assert run1["status"] == "completed"
        assert run1["enrichment_summary"]["entity_count"] >= 2

        enriched = api.get(f"/runs/{run1['pipeline_run_id']}/enriched")
        assert enriched.status_code == 200
        enriched_json = enriched.json()
        assert any(e["normalized_name"] == "qdrant" for e in enriched_json["entities"])
        assert any(t["normalized"] == "2026-11-25" for t in enriched_json["temporal"])

        # Filtered dense search restricts to doc1
        dense_filtered = api.get("/search", params={"q": "retrieval", "mode": "dense", "document_id": doc1["id"]}).json()
        assert len(dense_filtered) == 1
        assert dense_filtered[0]["chunk"]["document_id"] == doc1["id"]

        # Sparse BM25 search finds exact keyword match without calling embeddings
        calls_before_sparse = embeddings.calls
        sparse_hits = api.get("/search", params={"q": "BM25 keyword matching", "mode": "sparse"}).json()
        assert embeddings.calls == calls_before_sparse
        assert sparse_hits[0]["chunk"]["document_id"] == doc2["id"]
        assert "sparse_bm25" in sparse_hits[0]["score_breakdown"]

        # Hybrid RRF search fuses dense + sparse and respects pipeline_run_id filter
        hybrid_hits = api.get(
            "/search",
            params={"q": "Qdrant vector", "mode": "hybrid", "pipeline_run_id": run1["pipeline_run_id"]},
        ).json()
        assert len(hybrid_hits) == 1
        assert hybrid_hits[0]["chunk"]["pipeline_run_id"] == run1["pipeline_run_id"]
        assert "rrf" in hybrid_hits[0]["score_breakdown"]

        # Stage cache invalidation: invalidate parse forces parser to re-run
        assert parser.calls == 2
        inv = api.post(f"/runs/{run1['pipeline_run_id']}/invalidate", json={"stages": ["parse"]})
        assert inv.status_code == 200
        inv_json = inv.json()
        assert inv_json["status"] == "invalidated"
        assert "parsed_blocks.json" in inv_json["removed_artifacts"]
        assert "enriched.json" in inv_json["removed_artifacts"]

        reprocessed = api.post(
            f"/documents/{doc1['id']}/versions/{doc1['version']}/process", json={"parser": "text"}
        ).json()
        assert reprocessed["status"] == "completed"
        assert parser.calls == 3
    client.close()


def _stated_relations(text):
    _, relations, _, _ = NonGenerativeExtractor().extract_text(text)
    return {(r.subject, r.predicate, r.object) for r in relations if r.predicate != "co_occurs_with"}


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Alice works at Google. Today she left.", ("alice", "works_at", "google")),
        ("Alice works at Google\nToday she left.", ("alice", "works_at", "google")),
        ("Alice works at Google\tHanoi", ("alice", "works_at", "google")),
        ("| Alice works at Google | Bob |", ("alice", "works_at", "google")),
        ("Alice works at Team B. Today she left.", ("alice", "works_at", "team b")),
        ("Alice làm việc tại Google. Hôm nay cô ấy nghỉ.", ("alice", "works_at", "google")),
        ("Alice làm việc tại Google\nHôm nay cô ấy nghỉ.", ("alice", "works_at", "google")),
        ("Alice uses Node.js. Bob left.", ("alice", "uses", "node.js")),
        ("Alice uses Python V2.1. Bob left.", ("alice", "uses", "python v2.1")),
        ("Alice uses Og.vdaily.app. Bob left.", ("alice", "uses", "og.vdaily.app")),
        ("Alice làm việc tại TP. HCM. Hôm nay nghỉ.", ("alice", "works_at", "tp. hcm")),
        ("Alice reports to John F. Kennedy. Bob left.", ("alice", "reports_to", "john f. kennedy")),
    ],
)
def test_relations_end_with_the_sentence_line_or_cell(text, expected):
    assert _stated_relations(text) == {expected}


@pytest.mark.parametrize(
    "text",
    [
        "Hôm qua gặp Alice\nlàm việc tại Google",
        "We met Alice. Works at Google is what the badge said.",
        "Alice\nworks at Google",
        "Alice works at\nGoogle",
    ],
)
def test_no_relation_across_a_line_or_sentence(text):
    assert _stated_relations(text) == set()
