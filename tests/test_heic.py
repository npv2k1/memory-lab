"""HEIC: decoded here, sent to swift-ml and shown to the browser as the same JPEG. Images are drawn here."""

import io
import struct
import threading
import warnings

import pytest
from PIL import Image, ImageCms, ImageDraw

from memory_lab.documents import images
from memory_lab.documents.images import prepare_image, scaled
from memory_lab.drive import photos

pillow_heif = pytest.importorskip(
    "pillow_heif", reason="pillow-heif is not installed: HEIC cannot be made or decoded", exc_type=ImportError
)

from tests.test_heic_unavailable import avif_typed_as_heic, check_avif_answers
from tests.test_photos import CONFIG, FakePhotos, add, build, derived, ok, picture, png, share, similar, state, work

GPS = {1: "N", 2: (21.0, 1.0, 2.0), 3: "E", 4: (105.0, 51.0, 0.0)}


def heic(image, *, orientation=None, gps=False, **options):
    exif = Image.Exif()
    if orientation:
        exif[274] = orientation
    if gps:
        exif[0x8825] = GPS
        exif[271] = "Camera-marker"
    if orientation or gps:
        options["exif"] = exif.tobytes()
    pillow_heif.register_heif_opener()
    buffer = io.BytesIO()
    image.save(buffer, "HEIF", quality=95, **options)
    return buffer.getvalue()


def corner(size=(96, 64)):
    """White with a black square in the top left corner: shows how the picture was turned."""
    image = Image.new("RGB", size, "white")
    ImageDraw.Draw(image).rectangle((0, 0, 23, 23), fill="black")
    return image


def decoded(content):
    image = Image.open(io.BytesIO(content), formats=("JPEG",))
    image.load()
    return image


def dark(image, x, y):
    return image.convert("L").getpixel((x, y)) < 80


def test_heic_becomes_a_jpeg_of_the_same_picture():
    content, mime = prepare_image(heic(picture(3, (320, 240))), "image/HEIF; x=1")
    assert mime == "image/jpeg"
    result = decoded(content)
    assert result.size == (320, 240)
    want = picture(3, (320, 240)).getpixel((300, 200))
    assert all(abs(a - b) < 16 for a, b in zip(result.getpixel((300, 200)), want))


def test_the_orientation_of_a_camera_file_is_applied_once():
    content, _mime = prepare_image(heic(corner(), orientation=6), "image/heic")
    result = decoded(content)
    assert result.size == (64, 96)  # a quarter turn to the right: the square is at the top right
    assert dark(result, 52, 12) and not dark(result, 12, 12) and not dark(result, 52, 84)


def test_an_orientation_written_only_in_exif_is_applied_once():
    upright = heic(corner(), orientation=1)
    tag = b"\x01\x12\x00\x03\x00\x00\x00\x01\x00"
    assert upright.count(tag + b"\x01") == 1
    result = decoded(prepare_image(upright.replace(tag + b"\x01", tag + b"\x06"), "image/heic")[0])
    assert result.size == (64, 96) and dark(result, 52, 12) and not dark(result, 12, 12)


def test_no_location_or_other_exif_is_copied():
    source = heic(corner(), orientation=6, gps=True)
    assert b"Camera-marker" in source
    content, _mime = prepare_image(source, "image/heic")
    assert b"Camera-marker" not in content and b"Exif" not in content and b"xmpmeta" not in content
    assert not dict(decoded(content).getexif())


def test_the_colour_profile_is_kept():
    profile = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    content, _mime = prepare_image(heic(corner(), icc_profile=profile), "image/heic")
    assert decoded(content).info.get("icc_profile") == profile


def test_transparency_is_laid_on_white():
    content, _mime = prepare_image(heic(Image.new("RGBA", (64, 64), (0, 0, 0, 0))), "image/heic")
    assert decoded(content).getpixel((32, 32)) > (240, 240, 240)


def test_only_the_primary_image_of_a_file_is_read():
    content = heic(Image.new("RGB", (64, 64), "red"), save_all=True, primary_index=1,
                   append_images=[Image.new("RGB", (96, 32), "blue")])
    result = decoded(prepare_image(content, "image/heic")[0])
    assert result.size == (96, 32) and result.getpixel((5, 5))[2] > 200


@pytest.mark.parametrize("keep", [0.5, 0.95])
def test_a_truncated_file_is_a_clear_error(keep):
    content = heic(Image.effect_noise((256, 256), 80).convert("RGB"))
    with pytest.raises(ValueError, match="Không đọc được ảnh"):
        prepare_image(content[: int(len(content) * keep)], "image/heic")


def declared(content, width, height):
    """The same file claiming another size."""
    data, at = bytearray(content), 0
    while (at := data.find(b"ispe", at + 1)) > 0:
        data[at + 8:at + 16] = struct.pack(">II", width, height)
    return bytes(data)


@pytest.mark.parametrize("side", [9500, 40_000])  # Pillow only warns at the first and raises at the second
def test_a_huge_declared_size_is_rejected_before_decoding(side):
    content = declared(heic(Image.new("RGB", (64, 64))), side, side)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", Image.DecompressionBombWarning)
        with pytest.raises(ValueError, match="điểm ảnh"):
            prepare_image(content, "image/heic")


def test_the_pixel_limit_of_other_formats_holds(monkeypatch):
    content = heic(Image.new("RGB", (64, 64)))
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 3000)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", Image.DecompressionBombWarning)
        with pytest.raises(ValueError, match="điểm ảnh"):
            prepare_image(content, "image/heic")


def test_a_file_over_the_byte_limit_is_reduced_instead_of_refused(monkeypatch):
    content = heic(Image.effect_noise((700, 500), 90).convert("RGB"))
    monkeypatch.setattr(images, "MAX_BYTES", 60_000)
    monkeypatch.setattr(images, "MAX_LONG_EDGE", 600)
    assert len(content) > images.MAX_BYTES
    result, mime = prepare_image(content, "image/heic")
    assert mime == "image/jpeg" and len(result) <= images.MAX_BYTES
    assert max(decoded(result).size) <= 600


def test_scaled_works_for_heic():
    content, mime = scaled(heic(corner((640, 480))), "image/heic", 320)
    assert mime == "image/jpeg" and decoded(content).size == (320, 240)


def test_a_turn_of_another_item_does_not_count_for_the_primary_one():
    """The second image carries a rotation in the container; the primary one has its orientation in EXIF only."""
    pillow_heif.register_heif_opener()
    main, other = corner(), corner((64, 64))
    exif = Image.Exif()
    exif[274] = 1
    main.info["exif"] = exif.tobytes()
    turned = Image.Exif()
    turned[274] = 6
    other.info["exif"] = turned.tobytes()
    buffer = io.BytesIO()
    main.save(buffer, "HEIF", quality=95, save_all=True, append_images=[other], primary_index=0)
    content = buffer.getvalue()
    assert b"irot" in content
    tag = b"\x01\x12\x00\x03\x00\x00\x00\x01\x00"
    assert content.count(tag + b"\x01") >= 1
    result = decoded(prepare_image(content.replace(tag + b"\x01", tag + b"\x06", 1), "image/heic")[0])
    assert result.size == (64, 96) and dark(result, 52, 12)


def test_the_turn_of_the_primary_item_is_not_applied_twice_in_a_file_of_several():
    content = heic(corner(), orientation=6, save_all=True, append_images=[Image.new("RGB", (32, 32), "red")],
                   primary_index=0)
    result = decoded(prepare_image(content, "image/heic")[0])
    assert result.size == (64, 96) and dark(result, 52, 12)


@pytest.fixture
def conversions(monkeypatch):
    calls = []
    convert = images._convert_heic
    monkeypatch.setattr(images, "_convert_heic", lambda content: calls.append(1) or convert(content))
    images._broken.clear()
    return calls


def broken():
    content = heic(Image.effect_noise((128, 128), 80).convert("RGB"))
    return content[: len(content) // 2]


def test_one_heic_is_decoded_at_a_time_and_waiting_is_bounded(monkeypatch):
    content = heic(corner())
    monkeypatch.setattr(images, "HEIC_WAIT_S", 0.05)
    with images._heic_slot:
        with pytest.raises(images.ImageBusy, match="thử lại"):
            prepare_image(content, "image/heic")
    assert prepare_image(content, "image/heic")[1] == "image/jpeg"  # the slot was given back


def test_a_failed_conversion_gives_the_slot_back(monkeypatch):
    images._broken.clear()
    monkeypatch.setattr(images, "HEIC_WAIT_S", 0.05)
    with pytest.raises(ValueError):
        prepare_image(broken(), "image/heic")
    assert prepare_image(heic(corner()), "image/heic")[1] == "image/jpeg"


def test_a_broken_file_is_not_converted_again(conversions):
    content = broken()
    for _ in range(3):
        with pytest.raises(ValueError, match="Không đọc được ảnh"):
            prepare_image(content, "image/heic")
    assert len(conversions) == 1


@pytest.mark.parametrize("where", ["opening", "decoding"])
def test_a_passing_failure_is_forgotten_after_a_while(conversions, monkeypatch, where):
    content, now = heic(corner()), [1000.0]
    monkeypatch.setattr(images, "_clock", lambda: now[0])

    def hiccup(*_args, **_kwargs):
        with images._readable():
            raise RuntimeError("resource temporarily unavailable")

    with monkeypatch.context() as patch:
        if where == "opening":
            patch.setattr(images.Image, "open", hiccup)
        else:
            patch.setattr(images, "_load", hiccup)
        with pytest.raises(ValueError, match="Không đọc được ảnh"):
            prepare_image(content, "image/heic")
    now[0] += images.HEIC_FAILED_FOR_S - 1
    with pytest.raises(ValueError, match="Không đọc được ảnh"):
        prepare_image(content, "image/heic")
    assert len(conversions) == 1
    now[0] += 2
    assert prepare_image(content, "image/heic")[1] == "image/jpeg"
    assert len(conversions) == 2 and not images._broken


def test_only_so_many_failures_are_remembered(monkeypatch):
    images._broken.clear()
    monkeypatch.setattr(images, "_MAX_BROKEN", 2)
    for size in (40, 60, 80):
        with pytest.raises(ValueError):
            prepare_image(b"\0\0\0\x18ftypheic" + bytes(size), "image/heic")
    assert len(images._broken) == 2


def test_avif_behaves_as_before():
    buffer = io.BytesIO()
    corner().save(buffer, "AVIF")
    avif = buffer.getvalue()
    pillow_heif.register_heif_opener()
    assert prepare_image(avif, "image/avif")[1] == "image/png"
    # Sniffed as HEIC by its major brand, but an AVIF inside: goes to the server as it is.
    mif1 = b"\0\0\0\x1cftypmif1\0\0\0\0mif1avifmiaf" + bytes(32)
    assert prepare_image(mif1, "image/heic") == (mif1, "image/heic")


def test_heic_under_another_type_is_still_not_opened():
    with pytest.raises(ValueError, match="ảnh"):
        prepare_image(heic(corner()), "image/png")


# --- Drive ---


@pytest.fixture
def app(tmp_path):
    return build(tmp_path, FakePhotos())


def preview(app, doc, who=None):
    return ok(app.get(f"/drive/files/{doc['id']}/preview", headers=who or app.owner))


def test_a_heic_photo_is_compared_with_the_jpeg_copy_of_it(app):
    doc = add(app, "a.heic", heic(picture(1)))
    buffer = io.BytesIO()
    picture(1).save(buffer, "JPEG", quality=90)
    add(app, "a.jpg", buffer.getvalue())
    work(app)
    assert state(app, doc)["analyzed"] and state(app, doc)["comparable"]
    [item] = similar(app, doc)["items"]
    assert item["filename"] == "a.jpg" and item["score"] > 0.99


def test_a_heic_photo_processed_before_is_fingerprinted_on_a_click(app):
    doc = add(app, "a.heic", heic(picture(1)))
    work(app)
    store = app.pipeline.store
    key = photos.record_key(doc["id"], doc["version"])
    record = store.get(key)
    record.pop("vector")
    store.put(key, record)
    assert similar(app, doc)["ready"] is False and work(app) == []
    ok(app.post(f"/drive/files/{doc['id']}/photo", headers=app.owner), 202)
    work(app)
    assert similar(app, doc)["ready"] is True


def test_reprocessing_an_old_heic_photo_fingerprints_it(app):
    doc = add(app, "a.heic", heic(picture(1)))
    work(app)
    key = photos.record_key(doc["id"], doc["version"])
    record = app.pipeline.store.get(key)
    record.pop("vector")  # as analysed before HEIC could be decoded
    app.pipeline.store.put(key, record)
    url = f"/documents/{doc['id']}/versions/{doc['version']}/process"
    ok(app.post(url, json={**CONFIG, "chunk_size": 900}, headers=app.owner))
    work(app)
    assert similar(app, doc)["ready"] is True


@pytest.mark.parametrize("operation", ["scan", "cutout", "thumbnail"])
def test_derived_views_work_for_heic(app, operation):
    doc = add(app, "a.heic", heic(picture(1)), process=False)
    response = derived(app, doc, operation)
    assert response.status_code == 200, response.text
    assert Image.open(io.BytesIO(response.content)).width > 0


def test_the_browser_gets_a_jpeg_without_location_and_the_download_the_original(app):
    content = heic(corner(), orientation=6, gps=True)
    doc = add(app, "a.heic", content, process=False)
    shown = preview(app, doc)
    assert (shown["type"], shown["converted"]) == ("image", True)
    response = derived(app, doc, "preview")
    assert response.status_code == 200, response.text
    assert response.headers["content-type"] == "image/jpeg"
    assert response.headers["cache-control"] == "private, no-store"
    assert response.headers["x-content-type-options"] == "nosniff"
    # The very picture swift-ml reads, so that its boxes fit.
    assert response.content == prepare_image(content, "image/heic")[0]
    assert b"Camera-marker" not in response.content
    assert app.fake.calls == []
    source = app.get(f"/documents/{doc['id']}/versions/{doc['version']}/source?download=true", headers=app.owner)
    assert source.content == content


def test_a_heic_file_named_jpg_is_converted_too(app):
    doc = add(app, "a.jpg", heic(corner()), process=False)
    assert preview(app, doc)["converted"]


def test_the_preview_follows_the_access_and_leaves_with_a_purge(app, tmp_path):
    doc = add(app, "a.heic", heic(corner()), process=False)
    assert derived(app, doc, "preview").status_code == 200
    assert list((tmp_path / "drive" / "derived").glob("*-preview.jpg"))
    share(app, doc, {"everyone": "none", "people": {}})
    assert derived(app, doc, "preview", app.other).status_code == 404
    app.pipeline.delete_document(doc["id"])
    assert derived(app, doc, "preview").status_code == 404
    assert not list((tmp_path / "drive" / "derived").glob("*-preview.jpg"))


def test_only_heic_has_a_converted_preview(app):
    doc = add(app, "a.png", png(1), process=False)
    assert "converted" not in preview(app, doc)
    assert derived(app, doc, "preview").status_code == 404


def test_a_broken_heic_preview_is_a_clear_error(app):
    content = heic(Image.effect_noise((128, 128), 80).convert("RGB"))
    doc = add(app, "a.heic", content[: len(content) // 2], process=False)
    response = derived(app, doc, "preview")
    assert response.status_code == 422 and "Không đọc được ảnh" in response.json()["detail"]


def test_without_swift_ml_heic_has_no_preview_as_before(tmp_path):
    app = build(tmp_path, None)
    doc = add(app, "a.heic", heic(corner()), process=False)
    assert preview(app, doc)["type"] == "none"
    assert derived(app, doc, "preview").status_code == 409


def test_a_busy_server_says_so_and_caches_nothing(app, monkeypatch):
    doc = add(app, "a.heic", heic(corner()), process=False)
    monkeypatch.setattr(images, "HEIC_WAIT_S", 0.05)
    with images._heic_slot:
        response = derived(app, doc, "preview")
    assert response.status_code == 503 and "thử lại" in response.json()["detail"]
    assert response.headers["retry-after"]
    assert derived(app, doc, "preview").status_code == 200


def test_views_of_a_broken_file_convert_it_once(app, conversions):
    doc = add(app, "a.heic", broken(), process=False)
    for operation in ("preview", "preview", "thumbnail", "cutout"):
        assert derived(app, doc, operation).status_code == 422
    assert len(conversions) == 1


def test_a_background_job_waits_longer_than_a_request(app, monkeypatch):
    doc = add(app, "a.heic", heic(corner()), process=False)
    ok(app.post(f"/drive/files/{doc['id']}/photo", headers=app.owner), 202)
    assert images.HEIC_WAIT_S <= 5 < images.HEIC_JOB_WAIT_S
    monkeypatch.setattr(images, "HEIC_WAIT_S", 0.05)
    images._heic_slot.acquire()
    release = threading.Timer(1.0, images._heic_slot.release)
    release.start()
    try:
        assert derived(app, doc, "preview").status_code == 503
        assert [job["status"] for job in work(app)] == ["completed"]
    finally:
        release.join()


@pytest.mark.parametrize("name", ["a.avif", "a.heic"])
def test_an_avif_typed_as_heic_is_not_called_unreadable(app, name):
    doc = add(app, name, avif_typed_as_heic())
    work(app)
    shown = state(app, doc)
    assert (shown["comparable"], shown["heic_unreadable"]) == (False, False)
    check_avif_answers(app, doc, name)
