"""Make an uploaded image something the Apple server can read: JPEG, PNG, HEIC or TIFF up to 20 MB."""

from __future__ import annotations

import io
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from PIL import Image, ImageOps

MAX_BYTES = 20 * 1024 * 1024
MAX_LONG_EDGE = 6000

_PASS_THROUGH = {"JPEG": "image/jpeg", "MPO": "image/jpeg", "PNG": "image/png", "TIFF": "image/tiff"}
_OPENABLE = ("JPEG", "PNG", "TIFF", "WEBP", "GIF", "BMP", "AVIF")
_HEIC_MIMES = {"image/heic", "image/heif"}
_DAMAGED = "Không đọc được ảnh: tệp hỏng hoặc định dạng không được hỗ trợ"
_TOO_MANY_PIXELS = "Ảnh có quá nhiều điểm ảnh để xử lý"


def prepare_image(content: bytes, mime_type: str) -> tuple[bytes, str]:
    """Return ``(bytes, mime type)`` to send. Raises ValueError for input that cannot be used."""
    mime = mime_type.split(";")[0].strip().lower()
    # Pillow cannot read HEIC, so only the container signature is checked and the server decodes it.
    if mime in _HEIC_MIMES and content[4:8] == b"ftyp" and content[8:12] not in (b"avif", b"avis"):
        if len(content) > MAX_BYTES:
            raise ValueError("Ảnh HEIC lớn hơn 20 MB: hãy chuyển sang JPEG hoặc giảm kích thước")
        return content, "image/heic"

    image = _decode(content)
    fits = len(content) <= MAX_BYTES
    if fits and image.format in _PASS_THROUGH:
        return content, _PASS_THROUGH[image.format]
    try:
        image = _flatten(_upright(image))
        if fits:
            png = _encode(image, "PNG")
            if len(png) <= MAX_BYTES:
                return png, "image/png"
        return _shrink_to_jpeg(image), "image/jpeg"
    except Exception as exc:
        raise ValueError(_DAMAGED) from exc


def open_tiff(path: Path) -> tuple[Image.Image, int]:
    """A TIFF and how many pages it has. Pages are decoded one at a time by ``read_frame``."""
    with _readable():
        image = Image.open(path, formats=("TIFF",))
        return image, image.n_frames


def read_frame(image: Image.Image, index: int) -> Image.Image:
    """One page of a multi-page image as a copy of its own: upright and without transparency."""
    with _readable():
        image.seek(index)
    _load(image)
    with _readable():
        return _flatten(_upright(image.copy()))


@contextmanager
def _readable() -> Iterator[None]:
    """Turn whatever Pillow raises for an unusable image into a ValueError."""
    try:
        yield
    except (Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        raise ValueError(_TOO_MANY_PIXELS) from exc
    except Exception as exc:  # damaged files make Pillow's decoders raise many different types
        raise ValueError(_DAMAGED) from exc


def _load(image: Image.Image) -> None:
    """Fully decode the current frame, so that damaged files fail here."""
    # Pillow only warns between its limit and twice the limit.
    if Image.MAX_IMAGE_PIXELS and image.width * image.height > Image.MAX_IMAGE_PIXELS:
        raise ValueError(_TOO_MANY_PIXELS)
    with _readable():
        image.load()


def _decode(content: bytes) -> Image.Image:
    """Open and fully decode the first frame."""
    with _readable():
        image = Image.open(io.BytesIO(content), formats=_OPENABLE)
    _load(image)
    return image


def _upright(image: Image.Image) -> Image.Image:
    """Apply the EXIF orientation; unreadable EXIF is dropped and the image is not rotated."""
    try:
        return ImageOps.exif_transpose(image)
    except Exception:
        image.info.pop("exif", None)
        return image


def _flatten(image: Image.Image) -> Image.Image:
    """RGB or grayscale, with any transparency laid on white."""
    if image.mode in ("RGBA", "LA", "PA", "RGBa", "La") or "transparency" in image.info:
        rgba = image.convert("RGBA")
        return Image.alpha_composite(Image.new("RGBA", rgba.size, "white"), rgba).convert("RGB")
    if image.mode.startswith("I;16"):  # convert() would clip 16-bit values to white
        return image.convert("I").point(lambda value: value * (1 / 256)).convert("L")
    return image if image.mode in ("RGB", "L") else image.convert("RGB")


def _encode(image: Image.Image, fmt: str, **options) -> bytes:
    buffer = io.BytesIO()
    image.save(buffer, fmt, **options)
    return buffer.getvalue()


def _shrink_to_jpeg(image: Image.Image) -> bytes:
    image.thumbnail((MAX_LONG_EDGE, MAX_LONG_EDGE))
    while True:
        jpeg = _encode(image, "JPEG", quality=90)
        if len(jpeg) <= MAX_BYTES or max(image.size) == 1:
            return jpeg
        image = image.resize((max(1, image.width * 4 // 5), max(1, image.height * 4 // 5)))
