"""prepare_image: what the Apple server can read goes through, the rest is converted. Images are made here."""

import io
import os
import warnings

import pytest
from PIL import Image

from memory_lab.documents import images
from memory_lab.documents.images import prepare_image

LIMIT = 20 * 1024 * 1024
HEIC = b"\x00\x00\x00\x18ftypheic" + b"\x00" * 64


def encode(image, fmt, **options):
    buffer = io.BytesIO()
    image.save(buffer, fmt, **options)
    return buffer.getvalue()


def decode(content):
    image = Image.open(io.BytesIO(content))
    image.load()
    return image


@pytest.mark.parametrize("fmt,mime", [("JPEG", "image/jpeg"), ("PNG", "image/png"), ("TIFF", "image/tiff")])
def test_readable_formats_pass_unchanged(fmt, mime):
    content = encode(Image.new("RGB", (40, 30), "red"), fmt)
    assert prepare_image(content, mime) == (content, mime)


def test_the_content_decides_the_type_when_the_declared_one_is_wrong():
    content = encode(Image.new("RGB", (8, 8), "red"), "PNG")
    assert prepare_image(content, "image/jpeg; charset=binary") == (content, "image/png")


def test_heic_passes_unchanged():
    assert prepare_image(HEIC, "image/heic") == (HEIC, "image/heic")
    assert prepare_image(HEIC, "IMAGE/HEIF") == (HEIC, "image/heic")


@pytest.mark.parametrize("fmt", ["WEBP", "GIF", "BMP", "AVIF"])
def test_other_formats_become_png(fmt):
    content, mime = prepare_image(encode(Image.new("RGB", (40, 30), "blue"), fmt), f"image/{fmt.lower()}")
    result = decode(content)
    assert mime == "image/png"
    assert (result.format, result.size) == ("PNG", (40, 30))


def test_only_the_first_frame_is_kept():
    frames = [Image.new("RGB", (16, 16), color) for color in ("red", "blue")]
    content = encode(frames[0], "GIF", save_all=True, append_images=frames[1:])
    result = decode(prepare_image(content, "image/gif")[0])
    assert getattr(result, "n_frames", 1) == 1
    assert result.convert("RGB").getpixel((0, 0)) == (255, 0, 0)


def test_exif_orientation_is_applied():
    exif = Image.Exif()
    exif[0x0112] = 6  # rotate 90 degrees clockwise to display
    content = encode(Image.new("RGB", (40, 20), "green"), "WEBP", exif=exif.tobytes())
    assert decode(prepare_image(content, "image/webp")[0]).size == (20, 40)


def test_alpha_is_flattened_on_white():
    content = encode(Image.new("RGBA", (8, 8), (0, 0, 0, 0)), "WEBP", lossless=True)
    result = decode(prepare_image(content, "image/webp")[0])
    assert result.mode == "RGB"
    assert result.getpixel((0, 0)) == (255, 255, 255)


def noise(width, height):
    return Image.frombytes("RGB", (width, height), os.urandom(width * height * 3))


def test_above_20_mb_becomes_a_jpeg_with_a_bounded_long_edge():
    content = encode(noise(7000, 1100), "PNG", compress_level=0)
    assert len(content) > LIMIT
    result_bytes, mime = prepare_image(content, "image/png")
    result = decode(result_bytes)
    assert mime == "image/jpeg"
    assert result.format == "JPEG"
    assert result.size == (6000, 943)
    assert len(result_bytes) <= LIMIT


def test_it_keeps_shrinking_until_it_fits(monkeypatch):
    monkeypatch.setattr(images, "MAX_BYTES", 20_000)
    result_bytes, mime = prepare_image(encode(noise(400, 300), "PNG"), "image/png")
    assert mime == "image/jpeg"
    assert len(result_bytes) <= 20_000
    assert decode(result_bytes).width < 400


def test_a_converted_png_that_grows_too_large_becomes_a_jpeg(monkeypatch):
    content = encode(noise(200, 200), "WEBP", quality=50)
    monkeypatch.setattr(images, "MAX_BYTES", len(content) + 1000)
    result_bytes, mime = prepare_image(content, "image/webp")
    assert mime == "image/jpeg"
    assert len(result_bytes) <= len(content) + 1000


def test_16_bit_grayscale_keeps_its_brightness(monkeypatch):
    content = encode(Image.new("I;16", (200, 200), 0x4000), "TIFF")
    monkeypatch.setattr(images, "MAX_BYTES", 10_000)
    result = decode(prepare_image(content, "image/tiff")[0])
    assert result.getpixel((0, 0)) == 0x40


def test_large_heic_is_a_clear_error(monkeypatch):
    monkeypatch.setattr(images, "MAX_BYTES", len(HEIC) - 1)
    with pytest.raises(ValueError, match="HEIC"):
        prepare_image(HEIC, "image/heic")


@pytest.mark.parametrize("content,mime", [
    (b"", "image/png"),
    (b"not an image", "image/jpeg"),
    (b"not an image", "image/heic"),
    (encode(Image.new("RGB", (64, 64), "red"), "PNG")[:50], "image/png"),
    (encode(noise(64, 64), "JPEG")[:700], "image/jpeg"),
    (encode(Image.new("RGB", (8, 8)), "PPM"), "image/x-portable-pixmap"),
])
def test_damaged_or_unreadable_input_is_rejected(content, mime):
    with pytest.raises(ValueError, match="ảnh"):
        prepare_image(content, mime)


@pytest.mark.parametrize("side", [11, 20])  # 11x11 only warns in Pillow, 20x20 raises
def test_too_many_pixels_is_rejected(monkeypatch, side):
    content = encode(Image.new("RGB", (side, side)), "PNG")
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 100)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", Image.DecompressionBombWarning)
        with pytest.raises(ValueError, match="điểm ảnh"):
            prepare_image(content, "image/png")


def test_unreadable_exif_is_ignored():
    content = encode(Image.new("RGB", (40, 20), "green"), "WEBP", exif=b"Exif\x00\x00garbage-not-tiff")
    result_bytes, mime = prepare_image(content, "image/webp")
    assert mime == "image/png"
    assert decode(result_bytes).size == (40, 20)


@pytest.mark.parametrize("step", ["_flatten", "_encode", "_shrink_to_jpeg"])
def test_a_failing_conversion_step_reports_a_damaged_image(monkeypatch, step):
    def broken(*args, **options):
        raise SyntaxError("broken")

    content = encode(noise(64, 64), "WEBP")
    monkeypatch.setattr(images, step, broken)
    if step == "_shrink_to_jpeg":
        monkeypatch.setattr(images, "MAX_BYTES", 100)
    with pytest.raises(ValueError, match="Không đọc được ảnh"):
        prepare_image(content, "image/webp")


def test_a_re_encoded_image_carries_no_notes_of_its_source():
    source = encode(Image.new("RGB", (40, 30), "red"), "JPEG", comment=b"taken-at-home", icc_profile=b"colour-profile")
    content, mime = images.scaled(source, "image/jpeg", 2048)
    assert mime == "image/jpeg" and b"taken-at-home" not in content
    assert "comment" not in decode(content).info


def test_a_converted_image_keeps_its_colour_profile_only():
    source = encode(Image.new("RGB", (40, 30), "red"), "WEBP", icc_profile=b"colour-profile")
    content, mime = prepare_image(source, "image/webp")
    assert mime == "image/png" and decode(content).info == {"icc_profile": b"colour-profile"}
