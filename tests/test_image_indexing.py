import io
import json
import socket
from functools import partial
from types import SimpleNamespace

import httpx
import pytest
from apple_fixtures import SCAN, TYPED, FakeSwiftML, note, pdf, png
from fastapi.testclient import TestClient
from PIL import Image
from qdrant_client import QdrantClient

from apps.api.main import create_app
from apps.worker.main import build_worker_runtime
from memory_lab.cli import reindex_catalog
from memory_lab.core.config import Settings
from memory_lab.core.models import Document, PipelineConfig
from memory_lab.documents.chunkers.service import resolve_auto
from memory_lab.documents.ingestion.service import IngestionService
from memory_lab.documents.parsers.service import ParsingService
from memory_lab.documents.pipeline import service as pipeline_service
from memory_lab.documents.pipeline.service import DocumentPipeline
from memory_lab.enterprise.feature_settings import FeatureSettings
from memory_lab.mcp.__main__ import build_default_mcp_server
from memory_lab.observability import action_log
from memory_lab.providers.swift_ml import SwiftMLClient, SwiftMLError
from memory_lab.retrieval.embedding import OpenAIEmbeddings
from memory_lab.storage.filesystem.mime import is_indexable, sniff_mime
from memory_lab.storage.filesystem.store import FileStore
from memory_lab.storage.qdrant.index import QdrantIndex
from tests.s3_fake import FakeS3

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


@pytest.mark.parametrize("damage", ["parsed_blocks.json", "bbox"])
def test_unreadable_positions_give_no_boxes(tmp_path, damage):
    documents = [note("a", "paragraph", "Dòng", at=(0.1, 0.1, 0.5, 0.1))]
    store, prefix, read = detail_of(tmp_path, png(), "a.png", documents, AUTO)
    assert read()[0]["boxes"]
    if damage == "bbox":
        normalized = store.get(f"{prefix}/normalized.json")
        del normalized["blocks"][0]["bbox"]["r"]
        store.put(f"{prefix}/normalized.json", normalized)
    else:
        store.path(f"{prefix}/parsed_blocks.json").write_text("{damaged")
    assert [chunk["boxes"] for chunk in read()] == [[]]


# --- ``apple`` as the saved or environment default -------------------------------------------------

DEFAULT_APPLE = FeatureSettings(parser="apple")


@pytest.mark.parametrize(
    ("name", "content", "parser"),
    [
        ("a.md", b"# Title", "text"),
        ("a.txt", b"text", "text"),
        ("a.docx", b"PK\x03\x04rest", "docling"),
        ("a.png", png(), "apple"),
        ("typed.pdf", pdf(TYPED), "apple"),
    ],
)
def test_a_default_of_apple_is_used_only_for_files_it_can_read(tmp_path, name, content, parser):
    pipeline = make_pipeline(tmp_path, FakeSwiftML())
    doc = add(pipeline, name, content)
    _, config, spec_, run_id = pipeline._validate_and_spec(doc.id, doc.version, DEFAULT_APPLE.pipeline_config())
    assert config.parser == parser
    assert "parser_from_defaults" not in spec_
    # The same run as asking for that outright.
    request = PipelineConfig(parser=parser if parser == "apple" else "auto")
    asked = FeatureSettings().pipeline_config(request)
    assert pipeline._validate_and_spec(doc.id, doc.version, asked)[3] == run_id


def test_a_default_of_apple_means_auto_when_swift_ml_is_off(tmp_path):
    pipeline = make_pipeline(tmp_path)
    for name, content, parser in [("a.pdf", pdf(SCAN), "docling"), ("a.md", b"# Title", "text")]:
        assert spec(pipeline, add(pipeline, name, content), DEFAULT_APPLE.pipeline_config())["parser"] == parser


def test_a_default_of_apple_does_not_refuse_hybrid_chunking(tmp_path):
    pipeline = make_pipeline(tmp_path, FakeSwiftML())
    config = DEFAULT_APPLE.pipeline_config(PipelineConfig(chunker="hybrid"))
    assert spec(pipeline, add(pipeline, "a.png", png()), config)["parser"] == "docling"


def test_an_explicit_apple_still_fails_where_it_cannot_read(tmp_path):
    asked = DEFAULT_APPLE.pipeline_config(PipelineConfig(parser="apple"))
    on = make_pipeline(tmp_path / "on", FakeSwiftML())
    doc = add(on, "a.txt", b"text")
    with pytest.raises(ValueError, match="chỉ đọc ảnh và PDF"):
        on.process(doc.id, doc.version, asked)
    off = make_pipeline(tmp_path / "off")
    doc = add(off, "a.txt", b"text")
    with pytest.raises(ValueError, match="SWIFT_ML_BASE_URL"):
        spec(off, doc, asked)


def api_with(tmp_path, pipeline, **settings):
    settings = Settings(_env_file=None, data_dir=tmp_path, embedded_worker="off", **settings)
    api = TestClient(create_app(settings, pipeline))
    api.run_job = lambda: api.app.state.job_queue.pop_and_execute(api.app.state.registry)
    return api


def process_url(doc):
    return f"/documents/{doc.id}/versions/{doc.version}/process"


def test_a_job_queued_with_the_default_still_runs_after_swift_ml_is_removed(tmp_path):
    pipeline = make_pipeline(tmp_path, FakeSwiftML())
    api = api_with(tmp_path, pipeline, default_parser="apple")
    doc = add(pipeline, "a.md", b"# Title")
    assert api.post(process_url(doc), params={"async_mode": True}).status_code == 202
    pipeline.swift_ml = None
    job = api.run_job()
    assert job["status"] == "completed", job["error"]
    assert job["result"]["config"]["parser"] == "text"


# --- Jobs, outages, the feature turned off ----------------------------------------------------------


def test_an_image_job_runs_through_the_worker_queue(tmp_path):
    pipeline = make_pipeline(tmp_path, ocr("Phiếu gửi xe"))
    api = api_with(tmp_path, pipeline)
    doc = add(pipeline, "a.png", png())
    assert api.post(process_url(doc), params={"async_mode": True}).status_code == 202
    job = api.run_job()
    assert job["status"] == "completed", job["error"]
    assert (job["result"]["config"]["parser"], job["result"]["chunk_count"]) == ("apple", 1)
    assert api.get("/search", params={"q": "gửi xe", "mode": "sparse"}).json()[0]["chunk"]["document_id"] == doc.id


def test_synchronous_processing_with_the_server_down_answers_502_and_can_be_retried(tmp_path):
    up = [False]
    fake = FakeSwiftML(
        documents=lambda _: [note("p", "paragraph", "đã đọc")] if up[0] else httpx.Response(503)
    )
    pipeline = make_pipeline(tmp_path, fake)
    api = api_with(tmp_path, pipeline)
    doc = add(pipeline, "a.png", png())
    failed = api.post(process_url(doc))
    assert failed.status_code == 502
    assert failed.json() == {"detail": "swift-ml trả về HTTP 503"}
    assert api.get(f"/drive/files/{doc.id}").json()["search"]["state"] == "failed"

    up[0] = True
    assert api.post(process_url(doc)).json()["status"] == "completed"
    assert api.get(f"/drive/files/{doc.id}").json()["search"]["state"] == "searchable"


def test_indexed_images_stay_usable_after_the_feature_is_turned_off(tmp_path):
    fake = ocr("Biên lai học phí")
    pipeline = make_pipeline(tmp_path, fake)
    api = api_with(tmp_path, pipeline)
    doc = add(pipeline, "a.png", png())
    pipeline.process(doc.id, doc.version, AUTO)
    calls = len(fake.requests)

    pipeline.swift_ml = None
    assert api.get("/drive/settings").json()["swift_ml"] is False
    assert api.get("/search", params={"q": "học phí", "mode": "sparse"}).json()[0]["chunk"]["document_id"] == doc.id
    assert api.get(f"/drive/files/{doc.id}").json()["search"]["state"] == "searchable"
    assert api.get(f"/drive/files/{doc.id}/preview").json()["type"] == "image"
    base = f"/documents/{doc.id}/versions/{doc.version}"
    assert api.get(f"{base}/source").content == png()
    assert api.get(f"{base}/detail").json()["chunks"][0]["boxes"]
    assert len(fake.requests) == calls


def test_a_failed_run_leaves_no_document_text_in_the_logs(tmp_path, caplog):
    secret = "SO-TAI-KHOAN-9999"

    def documents(request):
        if Image.open(io.BytesIO(request.content)).width > 500:
            return httpx.Response(500, json={"success": False, "message": secret, "error": {"code": "boom"}})
        return [note("p", "paragraph", secret)]

    pipeline = make_pipeline(tmp_path, FakeSwiftML(documents=documents))
    doc = add(pipeline, "a.pdf", pdf({"image": True, "size": (100, 100)}, {"image": True, "size": (200, 200)}))
    action_log.clear()
    with pytest.raises(SwiftMLError):
        pipeline.process(doc.id, doc.version, AUTO)
    logged = json.dumps(action_log.query(limit=1000), ensure_ascii=False, default=str)
    assert "swift_ml_documents" in logged
    for text in (logged, caplog.text):
        assert secret not in text


@pytest.mark.parametrize(
    ("answers", "query"),
    [
        ({"barcodes": [note("b", "qr", "https://example.test/don-hang/QRX77", kind="box")]}, "QRX77"),
        ({"classify": [note("c", "bicycle", kind="label")]}, "bicycle"),
    ],
)
def test_an_image_is_found_by_its_qr_content_and_by_its_label(tmp_path, answers, query):
    pipeline = make_pipeline(tmp_path, FakeSwiftML(**answers))
    other = add(pipeline, "b.txt", b"nothing of the sort")
    pipeline.process(other.id, other.version, AUTO)
    doc = add(pipeline, "a.png", png())
    pipeline.process(doc.id, doc.version, AUTO)
    assert [hit.chunk.document_id for hit in pipeline.search(query, 5, mode="sparse")] == [doc.id]


def test_no_request_goes_to_an_address_inside_a_code(tmp_path, monkeypatch):
    reached = []

    def refuse(*args, **_kwargs):
        reached.append(args)
        raise AssertionError("no real connection is made")

    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", refuse)
    fake = FakeSwiftML(barcodes=[note("b", "qr", "https://evil.example.test/track?id=1", kind="box")])
    pipeline = make_pipeline(tmp_path, fake)
    api = api_with(tmp_path, pipeline)
    doc = add(pipeline, "a.png", png())
    assert api.post(process_url(doc)).status_code == 200
    api.get("/search", params={"q": "evil", "mode": "sparse"})
    api.get(f"/documents/{doc.id}/versions/{doc.version}/detail")
    api.get(f"/drive/files/{doc.id}/preview")
    assert not reached
    assert {request.url.host for request in fake.requests} == {"swift-ml.test"}


def test_boxes_survive_reindex_catalog(tmp_path):
    s3 = FakeS3()
    fake = ocr("Sổ bảo hành")

    def pipeline_in(path):
        return DocumentPipeline(
            FileStore(path, s3.blobs()), Embeddings(), QdrantIndex(QdrantClient(":memory:"), "docs"), "test-model",
            swift_ml=fake.client(),
        )

    first = pipeline_in(tmp_path / "first")
    doc = add(first, "a.png", png())
    run = first.process(doc.id, doc.version, AUTO)
    assert run["stored_in_s3"] is True

    reindex_catalog(Settings(_env_file=None, data_dir=tmp_path / "restored"), s3.store())
    restored = pipeline_in(tmp_path / "restored")
    restored.process(doc.id, doc.version, AUTO)
    api = api_with(tmp_path / "restored", restored)
    detail = api.get(f"/documents/{doc.id}/versions/{doc.version}/detail").json()
    assert [box["page"] for box in detail["chunks"][0]["boxes"]] == [1]
    assert len(fake.calls("documents")) == 1  # restored, not read again


# --- Access -------------------------------------------------------------------------------------------


def test_without_view_access_no_text_code_or_box_is_returned(tmp_path):
    secret, code = "MATKHAU-KHO-HANG", "https://example.test/QRPRIVATE"
    fake = FakeSwiftML(
        documents=[note("p", "paragraph", secret, at=(0.1, 0.1, 0.5, 0.1))],
        barcodes=[note("b", "qr", code, kind="box", at=(0.5, 0.5, 0.2, 0.2))],
    )
    pipeline = make_pipeline(tmp_path, fake)
    api = api_with(
        tmp_path, pipeline, auth_mode="enterprise", admin_bootstrap_key="s3cret",
        jwt_secret="test-jwt-secret-of-thirty-two-bytes!", rate_limit_rpm=0,
    )
    admin = {"X-Admin-Secret": "s3cret"}
    owner, other = (
        {"X-API-Key": api.post("/admin/api-keys", json={"name": name, "role": "editor"}, headers=admin).json()["api_key"]}
        for name in ("owner", "other")
    )
    doc = api.post("/documents", files={"file": ("a.png", png())}, headers=owner).json()
    base = f"/documents/{doc['id']}/versions/{doc['version']}"
    run = api.post(f"{base}/process", headers=owner).json()

    def seen(who):
        def mcp(tool, **arguments):
            body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": arguments}}
            return api.post("/mcp", json=body, headers=who)

        responses = [
            api.get("/search", params={"q": secret, "mode": "sparse"}, headers=who),
            api.get("/search", params={"q": "QRPRIVATE", "mode": "sparse"}, headers=who),
            api.get(f"{base}/detail", headers=who),
            api.get(f"{base}/source", headers=who),
            api.get(f"/drive/files/{doc['id']}/preview", headers=who),
            api.get(f"/runs/{run['pipeline_run_id']}/chunks", headers=who),
            api.get(f"/runs/{run['pipeline_run_id']}/normalized", headers=who),
            api.get("/jobs", headers=who),
            mcp("document_search", query=secret),
            mcp("document_get", document_id=doc["id"]),
            mcp("document_list"),
        ]
        # A search echoes its own query back over MCP, so look for what only the file knows.
        return " ".join(r.text for r in responses)

    visible = seen(owner)
    assert secret in visible and code in visible and '"boxes":[{' in visible
    shared = api.put(
        f"/drive/files/{doc['id']}/access", json={"access": {"everyone": "none", "people": {}}}, headers=owner
    )
    assert shared.status_code == 200, shared.text
    hidden = seen(other)
    for text in (code, '"boxes":[{', f'"text":"{secret}', f"\\n{secret}"):
        assert text not in hidden
    assert secret not in hidden.replace(f'"query":"{secret}"', "")


# --- The action log ---------------------------------------------------------------------------------


@pytest.mark.parametrize("failure", [None, "refused", "unusable", "vector store", "crash"])
def test_the_action_log_never_holds_document_text_or_codes(tmp_path, monkeypatch, failure):
    secrets = ("BIMAT-ANH 0912345678", "https://example.test/QR-BIMAT", "BIMAT-VAN-BAN")
    echoed = " | ".join(secrets)

    def embed(request):
        texts = json.loads(request.content)["input"]
        if failure == "refused":  # a validation error quoting what it was given
            error = {"message": echoed, "type": "invalid_request_error", "input": texts}
            return httpx.Response(422, json={"error": error, "detail": texts})
        if failure == "unusable":
            return httpx.Response(200, json={"data": [{"index": echoed}, {"index": 0}]})
        return httpx.Response(200, json={"data": [{"index": i, "embedding": [1.0, 0.0]} for i in range(len(texts))]})

    transport = httpx.MockTransport(embed)
    monkeypatch.setattr(
        "memory_lab.retrieval.embedding.httpx", SimpleNamespace(Client=partial(httpx.Client, transport=transport))
    )
    fake = FakeSwiftML(
        documents=[note("p", "paragraph", secrets[0])], barcodes=[note("b", "qr", secrets[1], kind="box")]
    )
    pipeline = DocumentPipeline(
        FileStore(tmp_path), OpenAIEmbeddings("http://embed.test", "", "m"),
        QdrantIndex(QdrantClient(":memory:"), "docs"), "test-model", swift_ml=fake.client(),
    )

    def broken(*_args, **kwargs):
        raise (RuntimeError if failure == "crash" else ValueError)(f"{echoed} {kwargs}")

    if failure in ("vector store", "crash"):
        monkeypatch.setattr(pipeline.index.client, "upsert", broken)
    action_log.clear()
    api = api_with(tmp_path, pipeline)
    for name, content in [("a.png", png()), ("b.txt", secrets[2].encode())]:
        doc = add(pipeline, name, content)
        if failure in ("refused", "unusable", "crash"):  # not handled: the server answers 500
            with pytest.raises((httpx.HTTPStatusError, TypeError, RuntimeError)):
                api.post(process_url(doc))
        else:
            status = api.post(process_url(doc)).status_code
            assert (status == 200) == (failure is None), status

    answer = api.get("/logs/actions", params={"limit": 1000})
    written = (tmp_path / "logs" / "actions.jsonl").read_text(encoding="utf-8")
    spans = [entry for entry in answer.json() if entry["kind"] == "embedding"]
    assert spans and all("sample" not in span["attrs"] and "response_body" not in span["attrs"] for span in spans)
    assert all(span["attrs"]["chars"] > 0 for span in spans)
    if failure == "refused":
        assert spans[0]["attrs"]["error_code"] == "invalid_request_error"
        assert spans[0]["attrs"]["http_status"] == 422
    for text in (written, answer.text):
        for secret in (*secrets, "BIMAT", "0912345678"):
            assert secret not in text
