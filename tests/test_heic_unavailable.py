"""HEIC on a server that cannot decode it (no pillow-heif). Runs with the library installed too, by
pretending it is missing; nothing here needs a real HEIC picture."""

import io
import subprocess
import sys

import pytest
from PIL import Image

from memory_lab.documents import images
from memory_lab.documents.images import prepare_image, scaled
from memory_lab.drive import photos

from tests.test_photos import CONFIG, FakePhotos, add, build, derived, ok, png, similar, state, work

HEIC = b"\0\0\0\x18ftypheic" + bytes(32)


def avif_typed_as_heic():
    """A real AVIF under the generic brand ``mif1``, which the sniffer takes for HEIC."""
    buffer = io.BytesIO()
    Image.new("RGB", (64, 48), "teal").save(buffer, "AVIF")
    content = bytearray(buffer.getvalue())
    content[8:12] = b"mif1"
    return bytes(content)


def check_avif_answers(app, doc, name):
    """What the server says about such a file, with or without pillow-heif."""
    shown = ok(app.get(f"/drive/files/{doc['id']}/preview", headers=app.owner))
    if name.endswith(".avif"):  # the browser shows it, and boxes can be drawn on it
        assert (shown["type"], shown["mime_type"]) == ("image", "image/avif") and "converted" not in shown
    else:
        assert shown["type"] == "none" and "HEIC" not in shown["reason"]
    for operation in ("thumbnail", "preview"):
        response = derived(app, doc, operation)
        assert response.status_code == 422 and "không đọc được ảnh HEIC" not in response.json()["detail"]


@pytest.fixture(autouse=True)
def no_library(monkeypatch):
    monkeypatch.setattr(images, "can_decode_heic", lambda: False)


@pytest.fixture
def app(tmp_path):
    return build(tmp_path, FakePhotos())


def preview(app, doc):
    return ok(app.get(f"/drive/files/{doc['id']}/preview", headers=app.owner))


def queued(app):
    return [job["job_type"] for job in work(app)]


def test_heic_goes_to_the_server_as_it_is():
    assert prepare_image(HEIC, "image/heic") == (HEIC, "image/heic")
    assert scaled(HEIC, "image/heic", 10) == (HEIC, "image/heic")


def test_a_large_heic_says_this_server_cannot_read_it(monkeypatch):
    monkeypatch.setattr(images, "MAX_BYTES", len(HEIC) - 1)
    with pytest.raises(ValueError, match="Máy chủ này không đọc được ảnh HEIC"):
        prepare_image(HEIC, "image/heic")


def test_a_heic_photo_needs_no_fingerprint(app):
    doc = add(app, "a.heic", HEIC)
    assert queued(app) == ["photo"]
    shown = state(app, doc)
    assert (shown["analyzed"], shown["comparable"], shown["heic_unreadable"]) == (True, False, True)
    assert app.fake.count("featureprint") == 0
    assert similar(app, doc) == {"ready": False, "items": [], "best": False}


def test_a_heic_photo_is_not_analysed_again_and_again(app):
    doc = add(app, "a.heic", HEIC)
    work(app)
    first = state(app, doc)["job"]["id"]
    for size in (900, 800):  # processed again
        url = f"/documents/{doc['id']}/versions/{doc['version']}/process"
        ok(app.post(url, json={**CONFIG, "chunk_size": size}, headers=app.owner))
    for _ in range(2):  # and asked for again
        assert ok(app.post(f"/drive/files/{doc['id']}/photo", headers=app.owner), 202)["id"] == first
    assert queued(app) == []


def test_other_photos_stay_comparable(app):
    doc = add(app, "a.png", png(1))
    work(app)
    assert state(app, doc)["comparable"] is True and similar(app, doc)["ready"] is True


def test_the_preview_says_why_there_is_none(app):
    doc = add(app, "a.heic", HEIC, process=False)
    shown = preview(app, doc)
    assert shown["type"] == "none" and "Máy chủ này không đọc được ảnh HEIC" in shown["reason"]


@pytest.mark.parametrize("operation", ["thumbnail", "preview"])
def test_what_needs_decoding_is_refused_with_the_reason(app, operation):
    doc = add(app, "a.heic", HEIC, process=False)
    response = derived(app, doc, operation)
    assert response.status_code == 422
    assert "Máy chủ này không đọc được ảnh HEIC" in response.json()["detail"]


@pytest.mark.parametrize("operation", ["scan", "cutout"])
def test_a_large_heic_cannot_be_scanned_and_says_why(app, operation, monkeypatch):
    doc = add(app, "a.heic", HEIC, process=False)
    monkeypatch.setattr(images, "MAX_BYTES", len(HEIC) - 1)
    response = derived(app, doc, operation)
    assert response.status_code == 422
    assert "Máy chủ này không đọc được ảnh HEIC" in response.json()["detail"]


def test_a_library_that_cannot_load_is_reported_as_missing():
    code = (
        "import sys; sys.modules['pillow_heif'] = None\n"
        "from memory_lab.documents import images\n"
        "assert images.can_decode_heic() is False\n"
    )
    subprocess.run([sys.executable, "-c", code], check=True)


def test_the_library_is_loaded_only_when_a_heic_picture_arrives():
    code = "import sys; import memory_lab.documents.images; assert 'pillow_heif' not in sys.modules"
    subprocess.run([sys.executable, "-c", code], check=True)


@pytest.mark.parametrize("name", ["a.avif", "a.heic"])
def test_an_avif_typed_as_heic_is_not_called_unreadable(app, name, monkeypatch):
    doc = add(app, name, avif_typed_as_heic())
    assert app.pipeline.store.document(doc["id"], doc["version"]).mime_type == "image/heic"
    assert [job["status"] for job in work(app)] == ["completed"]
    shown = state(app, doc)
    assert (shown["comparable"], shown["heic_unreadable"]) == (False, False)
    check_avif_answers(app, doc, name)
    monkeypatch.setattr(images, "MAX_BYTES", 10)
    with pytest.raises(ValueError) as failed:
        prepare_image(avif_typed_as_heic(), "image/heic")
    assert "không đọc được ảnh HEIC" not in str(failed.value)

