"""Photo library: fingerprints and similar images, quality hints and derived views (UC11-UC14)."""

import base64
import io
import json
import struct
import threading
import time

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw, ImageEnhance
from qdrant_client import QdrantClient

from apps.api.main import create_app
from memory_lab.cli import rebuild_photos
from memory_lab.core.config import Settings
from memory_lab.documents.pipeline.service import DocumentPipeline
from memory_lab.drive import photos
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

    def __call__(self, request):
        name = request.url.path.rsplit("/", 1)[-1]
        self.calls.append(name)
        time.sleep(self.delay)
        if name in self.broken:
            return self.broken[name]
        if name in ("documents", "barcodes", "classify"):
            annotations = [{"id": "c", "kind": "label", "label": "pattern", "confidence": 0.9}] if name == "classify" else []
            return _ok({"task": name, "image": {"width": 1, "height": 1}, "annotations": annotations})
        if request.url.path.startswith("/v1/llm/"):
            return _no(503, "unavailable")
        image = Image.open(io.BytesIO(request.content)).convert("RGB")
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
    assert state(app, doc) == {"available": False, "applicable": True, "analyzed": False, "hints": [], "job": None}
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
        "available": True, "applicable": True, "analyzed": True, "hints": [], "job": None,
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


def test_no_vectors_in_the_action_log(app):
    add(app, "a.png", png(1))
    work(app)
    logged = json.dumps(ok(app.get("/logs/actions", headers=ADMIN)), ensure_ascii=False)
    assert "vector" not in logged
