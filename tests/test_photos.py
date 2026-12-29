"""Photo library: fingerprints and similar images, quality hints and derived views (UC11-UC14)."""

import base64
import io
import json
import os
import random
import struct
import threading
import time
from datetime import timedelta

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw, ImageEnhance
from qdrant_client import QdrantClient

from apps.api.main import create_app
from memory_lab.drive import stale
from memory_lab.cli import rebuild_photos
from memory_lab.enterprise.jobs import JobQueue
from memory_lab.core.config import Settings
from memory_lab.core.models import PipelineConfig
from memory_lab.documents.pipeline.service import DocumentPipeline
from memory_lab.drive import insights, photos
from memory_lab.observability import action_log
from memory_lab.providers.swift_ml import SwiftMLClient
from memory_lab.storage.filesystem.store import FileStore
from memory_lab.storage.qdrant.index import QdrantIndex

ADMIN = {"X-Admin-Secret": "s3cret"}
NOBODY = {"everyone": "none", "people": {}}
CONFIG = {"parser": "auto", "chunker": "auto", "size_unit": "chars", "chunk_size": 1200, "overlap": 100}


# --- Synthetic images ---


def picture(seed, size=(640, 480)):
    """A block pattern: the same seed looks the same at any size, different seeds do not."""
    cells = Image.new("RGB", (8, 6))
    cells.putdata([tuple((seed * 7919 + i * i * 131 + c * 977 * (i + seed)) % 251 for c in range(3)) for i in range(48)])
    return cells.resize(size, Image.NEAREST)


def encoded(image, fmt="PNG", **options):
    buffer = io.BytesIO()
    image.save(buffer, fmt, **options)
    return buffer.getvalue()


def png(seed, size=(640, 480)):
    return encoded(picture(seed, size))


def _ok(data):
    return httpx.Response(200, json={"success": True, "data": data})


def _no(status, code):
    return httpx.Response(status, json={"success": False, "error": {"code": code}})


class FakePhotos:
    """swift-ml as the photo features see it. The fingerprint is the picture itself, shrunk to 16x16."""

    def __init__(self):
        self.calls: list[str] = []
        self.metrics = {
            "aesthetics": lambda image: {"overallScore": image.getpixel((0, 0))[0] / 255},
            "lens-smudge": lambda image: {"confidence": 0.01},
            "horizon": lambda image: {},
        }
        self.broken: dict[str, httpx.Response] = {}
        self.salient: list = [{"x": 0.6, "y": 0.2, "width": 0.2, "height": 0.2}]
        self.delay = 0.0
        self.texts: dict[bytes, list[str]] = {}  # recognised lines of an uploaded image
        self.on: dict[str, object] = {}  # run while a request is being answered

    def __call__(self, request):
        name = request.url.path.rsplit("/", 1)[-1]
        self.calls.append(name)
        time.sleep(self.delay)
        if name in self.on:
            self.on[name]()
        if name in self.broken:
            return self.broken[name]
        if name == "documents" and (lines := self.texts.get(request.content)):
            annotations = [{"id": str(i), "kind": "text", "label": "paragraph", "text": t} for i, t in enumerate(lines)]
            return _ok({"task": name, "image": {"width": 1, "height": 1}, "annotations": annotations})
        if name in ("documents", "barcodes", "classify"):
            annotations = [{"id": "c", "kind": "label", "label": "pattern", "confidence": 0.9}] if name == "classify" else []
            return _ok({"task": name, "image": {"width": 1, "height": 1}, "annotations": annotations})
        if request.url.path.startswith("/v1/llm/"):
            return _no(503, "unavailable")
        heic = request.content[4:12] == b"ftypheic"
        image = Image.new("RGB", (8, 8)) if heic else Image.open(io.BytesIO(request.content)).convert("RGB")
        if name == "featureprint":
            values = list(image.resize((16, 16), Image.BOX).tobytes())
            mean = sum(values) / len(values)
            raw = struct.pack(f"<{len(values)}f", *(v - mean for v in values))
            return _ok({"vector": base64.b64encode(raw).decode(), "annotations": [], "metrics": {}})
        if name in self.metrics:
            return _ok({"annotations": [], "metrics": self.metrics[name](image)})
        if name == "saliency":
            boxes = [{"id": str(i), "kind": "box", "box": box} for i, box in enumerate(self.salient)]
            return _ok({"annotations": boxes, "metrics": {}})
        if name == "document-scan":
            return httpx.Response(200, content=encoded(image, "JPEG"), headers={"content-type": "image/jpeg"})
        if name == "foreground":
            return httpx.Response(200, content=encoded(image.convert("RGBA")), headers={"content-type": "image/png"})
        raise AssertionError(name)

    def client(self):
        return SwiftMLClient("http://swift.test", transport=httpx.MockTransport(self))

    def count(self, name):
        return self.calls.count(name)


class Embeddings:
    def embed(self, texts):
        return [[1.0, float(len(t) % 7), 0.5] for t in texts]


def build(tmp_path, fake, qdrant=None, **settings):
    qdrant = qdrant or QdrantClient(":memory:")
    pipeline = DocumentPipeline(
        FileStore(tmp_path), Embeddings(), QdrantIndex(qdrant, "docs"), "fake",
        swift_ml=fake.client() if fake else None,
    )
    config = Settings(
        _env_file=None, data_dir=tmp_path, auth_mode="enterprise", admin_bootstrap_key="s3cret",
        jwt_secret="test-jwt-secret-of-thirty-two-bytes!", rate_limit_rpm=0, embedded_worker="off",
        swift_ml_insights=False, **settings,
    )
    client = TestClient(create_app(config, pipeline))
    client.pipeline, client.fake = pipeline, fake
    for name, role in (("owner", "editor"), ("other", "editor"), ("viewer", "viewer")):
        key = client.post("/admin/api-keys", json={"name": name, "role": role}, headers=ADMIN).json()
        setattr(client, name, {"X-API-Key": key["api_key"]})
    action_log.clear()
    return client


@pytest.fixture
def app(tmp_path):
    return build(tmp_path, FakePhotos())


def ok(response, status=200):
    assert response.status_code == status, f"{response.status_code} {response.text}"
    return response.json()


def add(app, name, content, who=None, *, process=True, **params):
    who = who or app.owner
    doc = ok(app.post("/documents", files={"file": (name, content)}, params=params, headers=who), 201)
    if process:
        url = f"/documents/{doc['id']}/versions/{doc['version']}/process"
        ok(app.post(url, json=CONFIG, headers=who))
    return doc


def work(app):
    done = []
    while job := app.app.state.job_queue.pop_and_execute(app.app.state.registry):
        done.append(job)
    return done


def state(app, doc, who=None):
    return ok(app.get(f"/drive/files/{doc['id']}/photo", headers=who or app.owner))


def similar(app, doc, who=None):
    return ok(app.get(f"/drive/files/{doc['id']}/similar", headers=who or app.owner))


def names(result):
    return [item["filename"] for item in result["items"]]


def derived(app, doc, op, who=None, **params):
    return app.get(f"/drive/files/{doc['id']}/derived/{op}", headers=who or app.owner, params=params)


def share(app, doc, access):
    ok(app.put(f"/drive/files/{doc['id']}/access", json={"access": access}, headers=app.owner))


def file_state(app, doc):
    return ok(app.get(f"/drive/files/{doc['id']}", headers=app.owner))["search"]["state"]


def points(app):
    client = app.pipeline.index.client
    name = app.pipeline.index.name(photos.NAMESPACE)
    return client.scroll(name, limit=1000)[0] if client.collection_exists(name) else []


# --- Switched off ---


def test_without_swift_ml_there_is_no_photo_feature(tmp_path):
    app = build(tmp_path, None)
    doc = add(app, "a.png", png(1), process=False)
    assert work(app) == []
    assert state(app, doc) == {
        "available": False, "applicable": True, "comparable": True, "analyzed": False, "hints": [], "job": None,
    }
    assert similar(app, doc) == {"ready": False, "items": [], "best": False}
    for response in (
        app.post(f"/drive/files/{doc['id']}/photo", headers=app.owner),
        derived(app, doc, "cutout"),
    ):
        assert response.status_code == 409 and "SWIFT_ML_BASE_URL" in response.json()["detail"]
    assert not (tmp_path / "drive" / "photos").exists()


# --- Jobs ---


def test_a_new_image_is_fingerprinted_after_indexing(app):
    doc = add(app, "a.png", png(1))
    assert [(j["job_type"], j["status"]) for j in work(app)] == [("photo", "completed")]
    assert state(app, doc) | {"job": None} == {
        "available": True, "applicable": True, "comparable": True, "analyzed": True, "hints": [], "job": None,
    }
    [point] = points(app)
    assert point.payload == {"tenant_id": "default", "document_id": doc["id"], "version": doc["version"]}
    assert app.pipeline.index.client.get_collection("docs_photos").config.params.vectors.size == 768


def test_text_files_get_no_photo_job(app):
    doc = add(app, "a.md", b"# Ghi chu\n\nMot doan van ban.\n")
    assert work(app) == []
    assert not state(app, doc)["applicable"]
    assert app.post(f"/drive/files/{doc['id']}/photo", headers=app.owner).status_code == 422


def test_an_older_image_is_processed_only_on_request(tmp_path):
    fake = FakePhotos()
    app = build(tmp_path, fake)
    doc = add(app, "old.png", png(1), process=False)  # nothing ran for it
    assert work(app) == [] and fake.calls == []
    assert similar(app, doc) == {"ready": False, "items": [], "best": False}
    assert app.post(f"/drive/files/{doc['id']}/photo", headers=app.viewer).status_code == 403
    job = ok(app.post(f"/drive/files/{doc['id']}/photo", headers=app.owner), 202)
    assert ok(app.post(f"/drive/files/{doc['id']}/photo", headers=app.owner), 202)["id"] == job["id"]
    assert [j["status"] for j in work(app)] == ["completed"]
    assert state(app, doc)["analyzed"]


def test_a_failed_photo_job_leaves_search_alone_and_can_be_retried(app):
    app.fake.broken["featureprint"] = _no(503, "unavailable")
    doc = add(app, "a.png", png(1))
    assert [j["status"] for j in work(app)] == ["failed"]
    assert file_state(app, doc) == "searchable"
    shown = state(app, doc)
    assert not shown["analyzed"] and shown["job"]["status"] == "failed"
    del app.fake.broken["featureprint"]
    ok(app.post(f"/drive/files/{doc['id']}/photo", headers=app.owner), 202)
    assert [j["status"] for j in work(app)] == ["completed"]
    assert state(app, doc)["analyzed"]


def test_a_vector_of_the_wrong_size_fails_the_job(app):
    app.fake.broken["featureprint"] = _ok({"vector": base64.b64encode(struct.pack("<4f", 1, 2, 3, 4)).decode()})
    add(app, "a.png", png(1))
    assert [j["status"] for j in work(app)] == ["failed"]
    assert points(app) == []


# --- Quality hints ---


@pytest.mark.parametrize(("smudge", "horizon", "hints"), [
    ({"confidence": 0.95}, {}, ["blurry"]),
    ({"confidence": 0.5}, {"angleDegrees": -7.9}, ["tilted"]),
    ({}, {"angleDegrees": 1.9}, []),
    ({"confidence": 1.0}, {"angleDegrees": 4}, ["blurry", "tilted"]),
    ({}, {"angleDegrees": 88}, []),  # a quarter turn is not a crooked horizon
])
def test_quality_hints(app, smudge, horizon, hints):
    app.fake.metrics["lens-smudge"] = lambda _image: smudge
    app.fake.metrics["horizon"] = lambda _image: horizon
    doc = add(app, "a.png", png(1))
    work(app)
    assert state(app, doc)["hints"] == hints


def test_a_hint_the_server_cannot_give_is_left_out(app):
    app.fake.broken["lens-smudge"] = _no(422, "unsupported")
    app.fake.metrics["horizon"] = lambda _image: {"angleDegrees": 10}
    doc = add(app, "a.png", png(1))
    assert [j["status"] for j in work(app)] == ["completed"]
    assert state(app, doc)["hints"] == ["tilted"]


def test_a_hint_that_fails_fails_the_job_but_keeps_the_fingerprint(app):
    app.fake.broken["horizon"] = _no(500, "internal")
    doc = add(app, "a.png", png(1))
    assert [j["status"] for j in work(app)] == ["failed"]
    assert similar(app, doc)["ready"] and not state(app, doc)["analyzed"]
    del app.fake.broken["horizon"]
    ok(app.post(f"/drive/files/{doc['id']}/photo", headers=app.owner), 202)
    assert [j["status"] for j in work(app)] == ["completed"]


# --- Similar images ---


def test_copies_come_first_and_are_only_suggested_as_duplicates(app):
    original = add(app, "goc.png", png(1))
    add(app, "nho.png", png(1, (320, 240)))
    add(app, "nen.jpg", encoded(picture(1), "JPEG", quality=40))
    add(app, "toi.png", encoded(ImageEnhance.Contrast(picture(1)).enhance(0.5)))
    add(app, "khac.png", png(2))
    work(app)
    found = similar(app, original)
    assert set(names(found)) == {"nho.png", "nen.jpg", "toi.png"}
    flags = {item["filename"]: item["duplicate"] for item in found["items"]}
    assert flags["nho.png"] and flags["nen.jpg"]
    assert [item["score"] for item in found["items"]] == sorted((i["score"] for i in found["items"]), reverse=True)
    assert len(ok(app.get("/drive?recursive=true", headers=app.owner))["files"]) == 5  # nothing deleted


def test_the_best_image_of_a_duplicate_group_is_marked(app):
    values = iter([0.1, 0.9, 0.5])
    app.fake.metrics["aesthetics"] = lambda _image: {"overallScore": next(values)}
    docs = []
    for name, size in (("a.png", (640, 480)), ("b.png", (320, 240)), ("c.png", (480, 360))):
        docs.append(add(app, name, png(1, size)))
        work(app)
    found = similar(app, docs[0])
    assert {item["filename"]: item["best"] for item in found["items"]} == {"b.png": True, "c.png": False}
    assert not found["best"] and similar(app, docs[1])["best"]


def test_hidden_trashed_and_reshared_images_follow_access_at_once(app):
    mine = add(app, "mine.png", png(1))
    theirs = add(app, "theirs.png", png(1, (320, 240)))
    work(app)
    assert names(similar(app, mine, app.other)) == ["theirs.png"]
    share(app, theirs, NOBODY)
    assert similar(app, mine, app.other)["items"] == []
    assert names(similar(app, mine)) == ["theirs.png"]
    share(app, theirs, {"everyone": "view", "people": {}})
    assert names(similar(app, mine, app.viewer)) == ["theirs.png"]
    share(app, mine, NOBODY)
    assert app.get(f"/drive/files/{mine['id']}/similar", headers=app.other).status_code == 404
    assert app.get(f"/drive/files/{mine['id']}/photo", headers=app.other).status_code == 404
    ok(app.delete(f"/documents/{theirs['id']}", headers=app.owner))
    assert similar(app, mine)["items"] == []
    ok(app.post(f"/documents/{theirs['id']}/restore", headers=app.owner))
    assert names(similar(app, mine)) == ["theirs.png"]


def test_folders_that_are_not_searched_are_not_suggested(app):
    mine = add(app, "mine.png", png(1))
    folder = ok(app.post("/drive/folders", json={"name": "rieng", "bank_id": "default"}, headers=app.owner), 201)
    add(app, "kin.png", png(1, (320, 240)), folder_id=folder["id"])
    work(app)
    ok(app.patch(f"/drive/folders/{folder['id']}", json={"index_enabled": False}, headers=app.owner))
    assert similar(app, mine)["items"] == []


def test_at_most_twenty_even_when_the_closest_are_hidden(app):
    original = add(app, "goc.png", png(1))
    for number in range(130):  # closer than the visible ones, and hidden
        doc = add(app, f"an-{number}.png", png(1, (648 + number, 480 + number)), process=False)
        share(app, doc, NOBODY)
        ok(app.post(f"/drive/files/{doc['id']}/photo", headers=app.owner), 202)
    for number in range(25):
        image = ImageEnhance.Brightness(picture(1, (200 + number, 150 + number))).enhance(0.8)
        doc = add(app, f"thay-{number}.png", encoded(image), process=False)
        ok(app.post(f"/drive/files/{doc['id']}/photo", headers=app.owner), 202)
    work(app)
    found = similar(app, original, app.other)
    assert len(found["items"]) == 20 and all(name.startswith("thay-") for name in names(found))
    assert set(found) == {"ready", "items", "best"}


def test_only_the_current_version_of_a_file_is_suggested(app):
    mine = add(app, "mine.png", png(1))
    folder = ok(app.post("/drive/folders", json={"name": "a", "bank_id": "default"}, headers=app.owner), 201)
    theirs = add(app, "theirs.png", png(1, (320, 240)), folder_id=folder["id"])
    work(app)
    url = f"/drive/files/{theirs['id']}/versions"
    newer = ok(app.post(url, files={"file": ("theirs.png", png(2))}, headers=app.owner), 201)
    assert newer["version"] != theirs["version"]
    assert similar(app, mine)["items"] == []


def test_points_of_another_tenant_are_not_returned(app):
    mine = add(app, "mine.png", png(1))
    theirs = add(app, "theirs.png", png(1, (320, 240)))
    work(app)
    app.pipeline.index.set_payload({"tenant_id": "acme"}, {"document_id": theirs["id"]}, photos.NAMESPACE)
    assert similar(app, mine)["items"] == []


def test_a_rebuilt_index_gets_the_fingerprints_back_without_calls(app):
    mine = add(app, "mine.png", png(1))
    add(app, "theirs.png", png(1, (320, 240)))
    work(app)
    app.pipeline.index.client.delete_collection("docs_photos")
    app.fake.calls.clear()
    assert names(similar(app, mine)) == ["theirs.png"]
    assert app.fake.calls == []
    app.pipeline.index.client.delete_collection("docs_photos")
    assert photos.restore(app.pipeline.store, app.pipeline.index, "default") == 2


def test_the_command_rebuilds_the_collection(tmp_path):
    app = build(tmp_path / "data", FakePhotos())
    add(app, "mine.png", png(1))
    work(app)
    settings = Settings(_env_file=None, data_dir=tmp_path / "data", qdrant_url=f"path:{tmp_path}/qdrant")
    assert rebuild_photos(settings) == {"photos": 1}


def test_purge_removes_the_fingerprint_and_derived_files(app, tmp_path):
    mine = add(app, "mine.png", png(1))
    theirs = add(app, "theirs.png", png(2))
    work(app)
    assert derived(app, theirs, "cutout").status_code == 200
    assert list((tmp_path / "drive" / "derived").iterdir())
    ok(app.delete(f"/documents/{theirs['id']}?purge=true", headers=app.owner))
    assert [p.payload["document_id"] for p in points(app)] == [mine["id"]]
    assert [p.name.startswith(mine["id"]) for p in (tmp_path / "drive" / "photos").iterdir()] == [True]
    assert list((tmp_path / "drive" / "derived").iterdir()) == []


# --- Derived views ---


def test_derived_views_are_made_once_and_never_change_the_original(app):
    content = png(1)
    doc = add(app, "giấy tờ.png", content)
    work(app)
    for op, mime in (("scan", "image/jpeg"), ("cutout", "image/png"), ("thumbnail", "image/jpeg")):
        first = derived(app, doc, op)
        assert first.status_code == 200 and first.headers["content-type"] == mime
        assert first.headers["x-content-type-options"] == "nosniff"
        assert first.headers["content-disposition"].startswith("inline")
        assert derived(app, doc, op, app.viewer).content == first.content
        assert derived(app, doc, op, download=True).headers["content-disposition"].startswith("attachment")
    assert app.fake.count("document-scan") == app.fake.count("foreground") == app.fake.count("saliency") == 1
    thumbnail = Image.open(io.BytesIO(derived(app, doc, "thumbnail").content))
    assert thumbnail.width == thumbnail.height <= photos.THUMBNAIL_EDGE
    source = app.get(f"/documents/{doc['id']}/versions/{doc['version']}/source", headers=app.owner)
    assert source.content == content
    assert derived(app, doc, "nope").status_code == 404


@pytest.mark.parametrize("salient", [[], [{"x": 0.9, "y": 0.9, "width": 0.5, "height": 0.5}]])
def test_the_thumbnail_stays_inside_the_picture(app, salient):
    app.fake.salient = salient
    doc = add(app, "a.png", png(1))
    image = Image.open(io.BytesIO(derived(app, doc, "thumbnail").content))
    assert image.width == image.height


def test_a_heic_picture_gets_no_thumbnail(app):
    content = b"\0\0\0\x18ftypheic" + bytes(32)
    doc = add(app, "a.heic", content, process=False)
    response = derived(app, doc, "thumbnail")
    assert response.status_code == 422 and "HEIC" in response.json()["detail"]
    assert app.fake.calls == []


def test_derived_views_follow_the_access_of_the_original(app):
    doc = add(app, "a.png", png(1))
    assert derived(app, doc, "cutout").status_code == 200
    share(app, doc, NOBODY)
    assert derived(app, doc, "cutout", app.other).status_code == 404
    ok(app.delete(f"/documents/{doc['id']}", headers=app.owner))
    assert derived(app, doc, "cutout").status_code == 404


@pytest.mark.parametrize(("op", "endpoint", "code", "message"), [
    ("cutout", "foreground", "no_foreground", "Ảnh không có chủ thể rõ ràng"),
    ("scan", "document-scan", "no_document", "Không tìm thấy trang giấy trong ảnh"),
])
def test_a_refusal_is_said_in_words_and_asked_once(app, op, endpoint, code, message):
    app.fake.broken[endpoint] = _no(422, code)
    doc = add(app, "a.png", png(1))
    for _ in range(2):
        response = derived(app, doc, op)
        assert response.status_code == 422 and response.json()["detail"] == message
    assert app.fake.count(endpoint) == 1


def test_an_unreachable_server_is_asked_again(app):
    app.fake.broken["foreground"] = _no(503, "unavailable")
    doc = add(app, "a.png", png(1))
    assert derived(app, doc, "cutout").status_code == 502
    del app.fake.broken["foreground"]
    assert derived(app, doc, "cutout").status_code == 200


def test_concurrent_requests_for_one_view_make_one_call(app):
    doc = add(app, "a.png", png(1))
    stored = app.pipeline.store.document(doc["id"], doc["version"])
    app.fake.delay = 0.2
    results = []

    def make():
        results.append(photos.derived(app.pipeline.store, app.fake.client(), stored, "cutout", 10**9))

    threads = [threading.Thread(target=make) for _ in range(5)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(results) == 5 and len(set(results)) == 1
    assert app.fake.count("foreground") == 1


def test_the_derived_cache_has_a_size_limit(tmp_path):
    app = build(tmp_path, FakePhotos(), photo_cache_max_bytes=1)
    one, two = add(app, "a.png", png(1)), add(app, "b.png", png(2))
    assert derived(app, one, "cutout").status_code == 200
    assert derived(app, two, "cutout").status_code == 200
    assert len(list((tmp_path / "drive" / "derived").iterdir())) <= 1


def test_the_action_log_holds_no_names_text_or_vectors(app, tmp_path):
    content = png(1)
    app.fake.texts[content] = ["Hop dong tuyet mat so 4471"]
    doc = add(app, "ten-rieng-cua-toi.png", content)
    add(app, "ten-khac-cua-toi.png", png(1, (320, 240)))
    action_log.clear()  # what follows is the photo features only
    work(app)
    assert state(app, doc)["analyzed"]
    assert similar(app, doc)["items"]
    for op in photos.OPERATIONS:
        assert derived(app, doc, op).status_code == 200
    logged = (tmp_path / "logs" / "actions.jsonl").read_text()
    assert "swift_ml_featureprint" in logged  # there is something to look at
    vector = photos.read_record(app.pipeline.store, doc["id"], doc["version"])["vector"]
    encoded_vector = base64.b64encode(struct.pack(f"<{len(vector)}f", *vector)).decode()
    for secret in ("cua-toi", "tuyet mat", "4471", encoded_vector[:24], str(vector[0]), '"vector"'):
        assert secret not in logged, secret


# --- Duplicates need the same words ---

INVOICE = [
    "HOA DON BAN HANG", "Cong ty TNHH Sao Mai, ma so thue 0312345678", "Nguoi mua: Tran Thi Mau, 12 Le Loi",
    "But bi Thien Long 10 250.000", "Giay in A4 5 400.000", "Tong cong: 1.250.000 d",
]


def invoice(app, name, size, lines, **options):
    content = png(1, size)
    if lines is not None:
        app.fake.texts[content] = lines
    return add(app, name, content, **options)


def fingerprint_only(app, doc):
    ok(app.post(f"/drive/files/{doc['id']}/photo", headers=app.owner), 202)


def duplicates(app, doc, who=None):
    return {item["filename"]: item["duplicate"] for item in similar(app, doc, who)["items"]}


def replaced(old, new):
    return [line.replace(old, new) for line in INVOICE]


def test_an_invoice_of_the_same_template_is_not_a_duplicate(app):
    original = invoice(app, "goc.png", (640, 480), INVOICE)
    invoice(app, "nho.png", (320, 240), INVOICE)
    invoice(app, "tong-khac.png", (641, 480), replaced("1.250.000", "1.350.000"))
    invoice(app, "nguoi-khac.png", (642, 480), replaced("Tran Thi Mau", "Nguyen Van Hung"))
    # What OCR does to a copy: a mark or two, other separators.
    noisy = [line.replace("BAN HANG", "BAN HANC").replace("1.250.000", "1,250,000") for line in INVOICE]
    invoice(app, "ban-sao.png", (643, 480), noisy)
    work(app)
    assert duplicates(app, original) == {
        "nho.png": True, "ban-sao.png": True, "tong-khac.png": False, "nguoi-khac.png": False,
    }


def test_a_text_that_is_not_available_is_not_called_the_same(app):
    written = invoice(app, "co-chu.png", (640, 480), INVOICE)
    blank = invoice(app, "khong-chu.png", (641, 480), None)
    unread = invoice(app, "chua-doc.png", (320, 240), INVOICE, process=False)
    unread_too = invoice(app, "chua-doc-2.png", (321, 240), INVOICE, process=False)
    fingerprint_only(app, unread)
    fingerprint_only(app, unread_too)
    work(app)
    assert duplicates(app, written) == {"khong-chu.png": False, "chua-doc.png": False, "chua-doc-2.png": False}
    # Until both are read it is only "Tương tự", also next to a photo known to have no text.
    assert duplicates(app, unread) == {"co-chu.png": False, "khong-chu.png": False, "chua-doc-2.png": False}
    assert duplicates(app, blank) == {"co-chu.png": False, "chua-doc.png": False, "chua-doc-2.png": False}


def test_a_file_being_processed_is_not_called_the_same(app):
    original = invoice(app, "goc.png", (640, 480), INVOICE)
    other = invoice(app, "nho.png", (320, 240), INVOICE)
    work(app)
    assert duplicates(app, original) == {"nho.png": True}
    app.pipeline.prepare_run(other["id"], other["version"], PipelineConfig(**{**CONFIG, "chunk_size": 900}))
    assert duplicates(app, original) == {"nho.png": False}


def test_text_with_something_hidden_cannot_be_compared(app):
    lines = ["Ma qr: otpauth://[đã che]"]
    original = invoice(app, "goc.png", (640, 480), lines)
    invoice(app, "nho.png", (320, 240), lines)
    work(app)
    assert duplicates(app, original) == {"nho.png": False}


def test_a_hidden_duplicate_adds_neither_best_nor_hints(app):
    scores = iter([0.2, 0.9, 0.1])
    smudge = iter([0.0, 0.99, 0.0])
    app.fake.metrics["aesthetics"] = lambda _image: {"overallScore": next(scores)}
    app.fake.metrics["lens-smudge"] = lambda _image: {"confidence": next(smudge)}
    docs = []
    for name, width in (("goc.png", 640), ("an.png", 320), ("thay.png", 480)):
        docs.append(add(app, name, png(1, (width, width * 3 // 4))))
        work(app)
    share(app, docs[1], NOBODY)
    found = similar(app, docs[0], app.other)
    assert names(found) == ["thay.png"] and found["best"]
    assert [(item["best"], item["hints"]) for item in found["items"]] == [(False, [])]


def long_text(seed=0, chars=19_500):
    """Lines of made-up words, close to the longest text that is compared."""
    draw = random.Random(seed)
    letters = "abcdeghiklmnopqrstuvxy"
    words = ["".join(draw.choices(letters, k=draw.randint(2, 7))) for _ in range(600)]
    lines, size = [], 0
    while size < chars:
        lines.append(" ".join(draw.choices(words, k=12)))
        size += len(lines[-1]) + 1
    return lines


def misread(lines, every):
    """The text as OCR might read a copy: one letter wrong in every ``every``-th line."""
    return [("z" + line[1:]) if i % every == 0 else line for i, line in enumerate(lines)]


def test_long_texts_are_compared_in_time(app):
    lines = long_text()
    original = invoice(app, "goc.png", (640, 480), lines)
    for i, width in enumerate((320, 400, 480)):
        invoice(app, f"sao-{i}.png", (width, width * 3 // 4), misread(lines, i + 3))
    invoice(app, "khac.png", (560, 420), long_text(1))
    work(app)
    started = time.monotonic()
    found = duplicates(app, original)
    assert time.monotonic() - started < 15  # generous; it was more than 10 s for one pair
    assert found == {"sao-0.png": True, "sao-1.png": True, "sao-2.png": True, "khac.png": False}


def test_texts_of_a_few_repeated_words_do_not_hold_up_a_request():
    one = " ".join("ab" for _ in range(6_600))
    other = " ".join("ab" if i % 90 else "cd" for i in range(6_600))
    started = time.monotonic()
    assert not photos._same_words(one, other, time.monotonic() + 60)
    assert time.monotonic() - started < 5


def test_what_the_time_of_a_request_does_not_cover_is_only_similar(app, monkeypatch):
    original = invoice(app, "goc.png", (640, 480), INVOICE)
    invoice(app, "nho.png", (320, 240), INVOICE)
    invoice(app, "sai-chinh-ta.png", (480, 360), replaced("BAN HANG", "BAN HANC"))
    work(app)
    assert duplicates(app, original) == {"nho.png": True, "sai-chinh-ta.png": True}
    monkeypatch.setattr(photos, "TEXT_BUDGET_S", -1.0)
    assert duplicates(app, original) == {"nho.png": True, "sai-chinh-ta.png": False}  # equal text costs nothing


# --- HEIC is not compared ---

HEIC = b"\0\0\0\x18ftypheic" + bytes(32)


def test_heic_gets_hints_but_no_fingerprint(app):
    app.fake.metrics["horizon"] = lambda _image: {"angleDegrees": 10}
    doc = add(app, "a.heic", HEIC)
    add(app, "b.png", png(1))
    assert [j["status"] for j in work(app)] == ["completed", "completed"]
    assert app.fake.count("featureprint") == 1
    shown = state(app, doc)
    assert (shown["analyzed"], shown["comparable"], shown["hints"]) == (True, False, ["tilted"])
    assert similar(app, doc) == {"ready": False, "items": [], "best": False}
    assert [p.payload["document_id"] for p in points(app)] != [doc["id"]] and len(points(app)) == 1


# --- Failures, purges and stale jobs ---


def test_a_rebuild_that_stopped_halfway_is_finished(app, monkeypatch):
    mine = add(app, "mine.png", png(1))
    add(app, "a.png", png(1, (320, 240)))
    add(app, "b.png", png(1, (480, 360)))
    work(app)
    app.pipeline.index.client.delete_collection("docs_photos")
    upsert, calls = app.pipeline.index.upsert_points, []

    def fails_on_the_second(*args):
        calls.append(1)
        if len(calls) == 2:
            raise OSError("qdrant went away")
        upsert(*args)

    monkeypatch.setattr(app.pipeline.index, "upsert_points", fails_on_the_second)
    with pytest.raises(OSError):
        similar(app, mine)
    monkeypatch.setattr(app.pipeline.index, "upsert_points", upsert)
    assert len(points(app)) == 1
    assert sorted(names(similar(app, mine))) == ["a.png", "b.png"]
    assert len(points(app)) == 3


def test_a_purge_that_cannot_delete_the_vector_can_be_retried(app, monkeypatch):
    doc = add(app, "a.png", png(1))
    work(app)
    delete = app.pipeline.index.delete_points

    def down(*_args):
        raise OSError("qdrant is down")

    monkeypatch.setattr(app.pipeline.index, "delete_points", down)
    with pytest.raises(OSError):
        app.pipeline.delete_document(doc["id"])
    assert app.pipeline.store.document(doc["id"], doc["version"]) and len(points(app)) == 1
    monkeypatch.setattr(app.pipeline.index, "delete_points", delete)
    app.pipeline.delete_document(doc["id"])
    assert points(app) == []


@pytest.mark.parametrize("how", ["one file", "empty the trash"])
def test_a_purge_that_cannot_delete_the_vector_changes_nothing(app, tmp_path, monkeypatch, how):
    doc = add(app, "a.png", png(1))
    work(app)
    if how == "empty the trash":
        assert app.pipeline.trash_files([doc["id"]]) == [doc["id"]]

    def files():
        # A purge also locks the file's possible translation, which leaves an empty lock file.
        ignored = {"logs", "locks"}
        return {str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*") if p.is_file() and not ignored & {*p.parts}}

    def index_points():
        client = app.pipeline.index.client
        return {c.name: client.count(c.name).count for c in client.get_collections().collections}

    def down(*_args):
        raise OSError("qdrant is down")

    before = files(), index_points()
    monkeypatch.setattr(app.pipeline.index, "delete_points", down)
    with pytest.raises(OSError):
        app.pipeline.delete_document(doc["id"]) if how == "one file" else app.pipeline.purge_trashed([doc["id"]])
    assert (files(), index_points()) == before


def test_a_purge_without_a_fingerprint_does_not_need_qdrant(app, monkeypatch):
    doc = add(app, "a.png", png(1), process=False)
    monkeypatch.setattr(app.pipeline.index, "delete_points", lambda *_args: pytest.fail("asked Qdrant"))
    app.pipeline.delete_document(doc["id"])


@pytest.mark.parametrize("during", ["featureprint", "horizon"])
def test_a_purge_while_the_photo_job_runs_leaves_nothing(app, tmp_path, during):
    doc = add(app, "a.png", png(1))
    app.fake.on[during] = lambda: app.pipeline.delete_document(doc["id"])
    assert [j["status"] for j in work(app)] == ["failed"]
    assert points(app) == []
    assert list((tmp_path / "drive" / "photos").glob("*")) == []


def test_a_purge_while_a_view_is_made_leaves_nothing(app, tmp_path):
    doc = add(app, "a.png", png(1))
    app.fake.on["foreground"] = lambda: app.pipeline.delete_document(doc["id"])
    assert derived(app, doc, "cutout").status_code == 404
    assert list((tmp_path / "drive" / "derived").glob("*")) == []


def test_a_job_whose_worker_died_shows_failed_and_can_be_run_again(app, monkeypatch):
    doc = add(app, "a.png", png(1))
    first = app.app.state.job_queue.store.claim_next_queued_job("gone")
    monkeypatch.setattr(stale, "limit", lambda: timedelta(0))
    shown = state(app, doc)["job"]
    assert (shown["status"], shown["error"]) == ("failed", insights.STALE_ERROR)
    again = ok(app.post(f"/drive/files/{doc['id']}/photo", headers=app.owner), 202)
    assert again["id"] != first["id"]
    assert [j["status"] for j in work(app)] == ["completed"]


def test_a_server_that_does_not_answer_is_asked_once(app):
    def asleep():
        raise httpx.ConnectTimeout("no answer")

    app.fake.on["aesthetics"] = asleep
    add(app, "a.png", png(1))
    assert [j["status"] for j in work(app)] == ["failed"]
    assert app.fake.count("lens-smudge") == app.fake.count("horizon") == 0


def test_the_image_is_prepared_once_for_the_hints(app, monkeypatch):
    prepared = []
    original = photos.prepare_image
    monkeypatch.setattr(photos, "prepare_image", lambda *args: prepared.append(1) or original(*args))
    add(app, "a.webp", encoded(picture(1), "WEBP"))
    work(app)
    assert len(prepared) == 1


def test_orphaned_temporary_files_are_removed(app, tmp_path):
    doc = add(app, "a.png", png(1))
    directory = tmp_path / "drive" / "derived"
    directory.mkdir(parents=True)
    old, fresh = directory / ".tmp.old", directory / ".tmp.fresh"
    old.write_bytes(b"x")
    fresh.write_bytes(b"x")
    os.utime(old, (time.time() - 3600,) * 2)
    assert derived(app, doc, "cutout").status_code == 200
    assert not old.exists() and fresh.exists()


def test_derived_views_are_not_stored_by_the_browser(app):
    doc = add(app, "a.png", png(1))
    assert derived(app, doc, "cutout").headers["cache-control"] == "private, no-store"


# --- The queue ---


class FakeRedis:
    def __init__(self):
        self.lists: dict[str, list[str]] = {}

    def lpush(self, key, value):
        self.lists.setdefault(key, []).insert(0, value)

    def brpop(self, keys, timeout):
        for key in [keys] if isinstance(keys, str) else keys:
            if self.lists.get(key):
                return key, self.lists[key].pop()
        return None


@pytest.mark.parametrize("redis", [None, FakeRedis()], ids=["database", "redis"])
def test_photo_jobs_wait_for_indexing_and_analysis(app, redis):
    queue: JobQueue = app.app.state.job_queue
    queue._redis = redis
    queued = [queue.enqueue("default", kind, {}) for kind in ("photo", "photo", "document_process", "analyze")]
    ran = [queue.pop_and_execute(app.app.state.registry)["id"] for _ in queued]
    assert ran == [queued[i]["id"] for i in (2, 3, 0, 1)]
