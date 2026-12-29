import io

import httpx
import pytest
from apple_fixtures import SCAN, TYPED, FakeSwiftML, note, pdf, png
from fastapi.testclient import TestClient
from PIL import Image
from qdrant_client import QdrantClient

from apps.api.main import create_app
from apps.worker.main import build_worker_runtime
from memory_lab.core.config import Settings
from memory_lab.core.models import Document, PipelineConfig
from memory_lab.documents.chunkers.service import resolve_auto
from memory_lab.documents.ingestion.service import IngestionService
from memory_lab.documents.parsers.service import ParsingService
from memory_lab.documents.pipeline import service as pipeline_service
from memory_lab.documents.pipeline.service import DocumentPipeline
from memory_lab.enterprise.feature_settings import FeatureSettings
from memory_lab.mcp.__main__ import build_default_mcp_server
from memory_lab.providers.swift_ml import SwiftMLClient
from memory_lab.storage.filesystem.mime import is_indexable, sniff_mime
from memory_lab.storage.filesystem.store import FileStore
from memory_lab.storage.qdrant.index import QdrantIndex

AUTO = PipelineConfig(parser="auto", chunker="auto", size_unit="chars", chunk_size=1200, overlap=150)


class Embeddings:
    def embed(self, texts):
        return [[1.0, float(len(t) % 7), 0.5] for t in texts]


class Stub:
    version = "v"


def make_pipeline(tmp_path, fake=None, **options):
    return DocumentPipeline(
        FileStore(tmp_path), Embeddings(), QdrantIndex(QdrantClient(":memory:"), "docs"), "test-model",
        swift_ml=fake.client(**options) if fake else None,
    )


def add(pipeline, name, content):
    return IngestionService(pipeline.store).ingest(name, content)


def spec(pipeline, doc, config=AUTO):
    return pipeline._validate_and_spec(doc.id, doc.version, config)[2]


def ocr(text):
    return FakeSwiftML(documents=[note("p", "paragraph", text, at=(0.1, 0.1, 0.5, 0.1))])


@pytest.mark.parametrize("client", [None, SwiftMLClient("")])
def test_run_ids_with_the_feature_off_are_unchanged(tmp_path, client):
    store = FileStore(tmp_path)
    parsing = ParsingService(store, {"text": Stub(), "docling": Stub()})
    pipeline = DocumentPipeline(store, object(), object(), "test-model", parsing=parsing, swift_ml=client)
    ids = [
        pipeline._validate_and_spec(doc.id, doc.version, AUTO)[3]
        for doc in (add(pipeline, "a.pdf", b"%PDF-1.4 pinned"), add(pipeline, "a.txt", b"pinned text"))
    ]
    assert ids == [
        "4e7a5368788b95295173f7fcd34043b2a5b8a870d96eabeb45ca958dd35a2237",
        "cae1ce0832ef8e91c737bee5ecdb866fdb704d4221f6e062fe3086e700adb9e3",
    ]


IMAGES = {
    "a.png": b"\x89PNG\r\n\x1a\n\x00", "a.jpg": b"\xff\xd8\xff\x00", "a.gif": b"GIF89a\x00",
    "a.tif": b"II*\x00", "a.bmp": b"BM\x00\x00", "a.webp": b"RIFF\x00\x00\x00\x00WEBP",
    "a.heic": b"\x00\x00\x00\x18ftypheic", "a.avif": b"\x00\x00\x00\x18ftypavif",
}
STORED_ONLY = {
    "a.svg": b"<svg/>", "a.ico": b"\x00\x00\x01\x00", "a.psd": b"8BPS\x00", "a.mp4": b"\x00\x00\x00\x18ftypisom",
}


@pytest.mark.parametrize(("name", "content"), [*IMAGES.items(), *STORED_ONLY.items()])
def test_only_images_the_server_reads_become_indexable(name, content):
    doc = Document(
        id="d", version="v", filename=name, content_hash="h", mime_type=sniff_mime(name, content), size_bytes=10,
    )
    assert not is_indexable(doc, 100)
    assert is_indexable(doc, 100, images=True) is (name in IMAGES)
    assert not is_indexable(doc, 5, images=True)


def test_image_is_processed_and_found(tmp_path):
    pipeline = make_pipeline(tmp_path, ocr("Biên nhận tiền điện tháng ba"))
    doc = add(pipeline, "anh.png", png())
    manifest = pipeline.process(doc.id, doc.version, AUTO)
    assert manifest["status"] == "completed"
    assert (manifest["config"]["parser"], manifest["config"]["chunker"]) == ("apple", "fixed")
    hit = pipeline.search("tiền điện", 5, mode="sparse")[0]
    assert (hit.chunk.parser, hit.chunk.page_start) == ("apple", 1)
    assert "Biên nhận" in hit.chunk.text


def test_a_provider_failure_fails_the_run_and_names_the_page(tmp_path):
    fake = FakeSwiftML(documents=lambda _: httpx.Response(500))
    pipeline = make_pipeline(tmp_path, fake)
    doc = add(pipeline, "scan.pdf", pdf(SCAN))
    run_id = pipeline.prepare_run(doc.id, doc.version, AUTO)["pipeline_run_id"]
    with pytest.raises(RuntimeError, match="Trang 1"):
        pipeline.process(doc.id, doc.version, AUTO)
    manifest = pipeline.store.get(f"runs/{run_id}/manifest.json")
    assert manifest["status"] == "failed"
    assert manifest["error_message"].startswith("Trang 1: swift-ml trả về HTTP 500")


def test_auto_picks_apple_only_for_scanned_pdfs(tmp_path):
    pipeline = make_pipeline(tmp_path, FakeSwiftML())
    for name, content, parser, chunker in [
        ("mixed.pdf", pdf(TYPED, SCAN), "apple", "fixed"),
        ("typed.pdf", pdf(TYPED, {}), "docling", "hybrid"),
        ("damaged.pdf", b"%PDF-1.4 damaged", "docling", "hybrid"),
        ("a.txt", b"text", "text", "fixed"),
    ]:
        config = spec(pipeline, add(pipeline, name, content))
        assert (config["parser"], config["chunker"]) == (parser, chunker), name


def test_the_scan_check_runs_once_per_version_and_only_when_it_matters(tmp_path, monkeypatch):
    checked = []
    real = pipeline_service.is_scanned_pdf
    monkeypatch.setattr(pipeline_service, "is_scanned_pdf", lambda path: checked.append(path) or real(path))

    off = make_pipeline(tmp_path / "off")
    spec(off, add(off, "a.pdf", pdf(SCAN)))
    on = make_pipeline(tmp_path / "on", FakeSwiftML())
    doc = add(on, "a.pdf", pdf(SCAN))
    spec(on, doc, AUTO.model_copy(update={"parser": "docling"}))
    spec(on, doc, AUTO.model_copy(update={"chunker": "hybrid"}))
    text = add(on, "a.txt", b"text")
    spec(on, text)
    assert checked == []
    spec(on, doc)
    spec(on, doc)
    assert len(checked) == 1


def test_parser_and_chunker_choices(tmp_path):
    pipeline = make_pipeline(tmp_path, FakeSwiftML())
    image = add(pipeline, "a.png", png())
    hybrid = AUTO.model_copy(update={"chunker": "hybrid"})
    # Like text files: asking for hybrid chunking with an automatic parser means Docling.
    assert spec(pipeline, image, hybrid)["parser"] == "docling"
    assert spec(pipeline, image, AUTO.model_copy(update={"parser": "docling"}))["parser"] == "docling"
    with pytest.raises(ValueError, match="apple.*hybrid"):
        spec(pipeline, image, hybrid.model_copy(update={"parser": "apple"}))
    assert resolve_auto(AUTO.model_copy(update={"parser": "apple"}), "notes.md").chunker == "fixed"
    with pytest.raises(ValueError):
        FeatureSettings(parser="apple", chunker="hybrid")

    off = make_pipeline(tmp_path / "off")
    with pytest.raises(ValueError, match="SWIFT_ML_BASE_URL"):
        spec(off, add(off, "a.pdf", pdf(SCAN)), AUTO.model_copy(update={"parser": "apple"}))


def test_other_languages_give_a_new_run(tmp_path):
    first = make_pipeline(tmp_path, FakeSwiftML())
    doc = add(first, "a.png", png())
    second = make_pipeline(tmp_path, FakeSwiftML(), languages="ja-JP")
    assert first._validate_and_spec(doc.id, doc.version, AUTO)[3] != second._validate_and_spec(doc.id, doc.version, AUTO)[3]


@pytest.mark.parametrize("configured", [False, True])
def test_drive_reports_what_can_be_read(tmp_path, configured):
    pipeline = make_pipeline(tmp_path, FakeSwiftML() if configured else None)
    api = TestClient(create_app(Settings(_env_file=None, data_dir=tmp_path), pipeline))
    doc = api.post("/documents", files={"file": ("a.png", png())}).json()
    assert api.get("/drive/settings").json()["swift_ml"] is configured
    file = api.get(f"/drive/files/{doc['id']}").json()
    assert file["search"]["state"] == ("not_indexed" if configured else "storage_only")
    assert file["auto_index"] is configured

    if configured:
        broken = add(pipeline, "a.zip", b"PK\x03\x04rest")
        with pytest.raises(ValueError, match="DOCX, ảnh,"):
            pipeline.require_active(broken.id, broken.version)
    else:
        with pytest.raises(ValueError, match="chỉ đọc được PDF, DOCX, Markdown"):
            pipeline.require_active(doc["id"], doc["version"])


def test_every_builder_of_a_pipeline_gets_the_same_client(tmp_path):
    settings = Settings(
        _env_file=None, data_dir=tmp_path, qdrant_url=":memory:", embedding_model="m",
        swift_ml_base_url="http://swift-ml.test", swift_ml_languages="ja-JP", swift_ml_max_parallel=2,
        swift_ml_timeout_s=7.0,
    )
    _queue, registry = build_worker_runtime(settings)
    api = create_app(settings)
    pipelines = [
        registry.get(settings.default_tenant_id).pipeline,
        registry.get("acme").pipeline,
        build_default_mcp_server(settings).documents,
        api.state.registry.get(settings.default_tenant_id).pipeline,
        api.state.registry.get("acme").pipeline,
    ]
    for pipeline in pipelines:
        client = pipeline.swift_ml
        assert (client.base_url, client.languages, client.max_parallel, client.timeout) == (
            "http://swift-ml.test", "ja-JP", 2, 7.0,
        )
        assert pipeline.parsing.version("apple").endswith("ja-JP")


def test_chunk_detail_carries_the_boxes_of_an_apple_run(tmp_path):
    fake = FakeSwiftML(documents=[
        note("a", "paragraph", "Dòng đầu", at=(0.1, 0.1, 0.5, 0.1)),
        note("b", "paragraph", "Dòng sau", at=(0.2, 0.5, 0.25, 0.2)),
    ])
    pipeline = make_pipeline(tmp_path, fake)
    api = TestClient(create_app(Settings(_env_file=None, data_dir=tmp_path), pipeline))
    image = add(pipeline, "a.png", png(200, 100))
    scan = add(pipeline, "a.pdf", pdf(TYPED, SCAN))
    for doc in (image, scan):
        pipeline.process(doc.id, doc.version, AUTO)

    def boxes(doc):
        detail = api.get(f"/documents/{doc.id}/versions/{doc.version}/detail").json()
        return [box for chunk in detail["chunks"] for box in chunk["boxes"]]

    assert boxes(image) == [
        {"page": 1, "l": 20.0, "t": 10.0, "r": 120.0, "b": 20.0, "width": 200, "height": 100, "main": True},
        {"page": 1, "l": 40.0, "t": 50.0, "r": 90.0, "b": 70.0, "width": 200, "height": 100},
    ]
    # The page with a text layer has no positions; the scanned one is measured in points.
    assert [(box["page"], box["width"], box["height"]) for box in boxes(scan)] == [(2, 200, 300)] * 2


def test_chunk_detail_ignores_boxes_of_other_parsers(tmp_path):
    pipeline = make_pipeline(tmp_path)
    api = TestClient(create_app(Settings(_env_file=None, data_dir=tmp_path), pipeline))
    doc = add(pipeline, "a.txt", b"plain text")
    manifest = pipeline.process(doc.id, doc.version, AUTO)
    prefix = f"runs/{manifest['pipeline_run_id']}"
    normalized = pipeline.store.get(f"{prefix}/normalized.json")
    for block in normalized["blocks"]:
        block["page"] = 1
        block["bbox"] = {"l": 1, "t": 2, "r": 3, "b": 4, "coord_origin": "TOPLEFT"}
    pipeline.store.put(f"{prefix}/normalized.json", normalized)
    detail = api.get(f"/documents/{doc.id}/versions/{doc.version}/detail").json()
    assert [chunk["boxes"] for chunk in detail["chunks"]] == [[]]


SMALL = AUTO.model_copy(update={"chunk_size": 200, "overlap": 100})
LONG = "Câu dài để lấp đầy đoạn này. " * 5  # about 150 characters, so two of them make overlapping chunks


def detail_of(tmp_path, content, name, documents, config=SMALL):
    pipeline = make_pipeline(tmp_path, FakeSwiftML(documents=documents))
    api = TestClient(create_app(Settings(_env_file=None, data_dir=tmp_path), pipeline))
    doc = add(pipeline, name, content)
    run_id = pipeline.process(doc.id, doc.version, config)["pipeline_run_id"]

    def read():
        response = api.get(f"/documents/{doc.id}/versions/{doc.version}/detail")
        assert response.status_code == 200
        return response.json()["chunks"]

    return pipeline.store, f"runs/{run_id}", read


def test_the_main_block_of_a_chunk_is_past_the_overlap(tmp_path):
    def by_page(request):  # the pages differ in width
        first = Image.open(io.BytesIO(request.content)).width < 600
        return [note("a", "paragraph", ("Một. " if first else "Hai. ") + LONG, at=(0.1, 0.1, 0.5, 0.1))]

    content = pdf({"image": True, "size": (200, 300)}, {"image": True, "size": (300, 300)})
    *_, read = detail_of(tmp_path, content, "a.pdf", by_page)
    second = read()[1]
    assert second["page"] == 1  # it opens with the overlap
    assert [box["page"] for box in second["boxes"]] == [1, 2]
    assert second["main_page"] == 2
    assert [box.get("main", False) for box in second["boxes"]] == [False, True]


def test_the_main_block_may_be_on_a_page_without_boxes(tmp_path):
    typed = {"text": ["This page has a real text layer, line one.", "And a second line of the same page."] * 3}
    documents = [note("a", "paragraph", "Ngắn.", at=(0.1, 0.1, 0.5, 0.1))]
    *_, read = detail_of(tmp_path, pdf(typed, SCAN), "a.pdf", documents, AUTO)
    (chunk,) = read()
    assert chunk["main_page"] == 1
    assert [(box["page"], box.get("main", False)) for box in chunk["boxes"]] == [(2, False)]


@pytest.mark.parametrize("damage", ["parsed.json", "bbox"])
def test_unreadable_positions_give_no_boxes(tmp_path, damage):
    documents = [note("a", "paragraph", "Dòng", at=(0.1, 0.1, 0.5, 0.1))]
    store, prefix, read = detail_of(tmp_path, png(), "a.png", documents, AUTO)
    assert read()[0]["boxes"]
    if damage == "bbox":
        normalized = store.get(f"{prefix}/normalized.json")
        del normalized["blocks"][0]["bbox"]["r"]
        store.put(f"{prefix}/normalized.json", normalized)
    else:
        store.path(f"{prefix}/parsed.json").write_text("{damaged")
    assert [chunk["boxes"] for chunk in read()] == [[]]
