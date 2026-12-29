"""Make an uploaded image something the Apple server can read: JPEG, PNG, HEIC or TIFF up to 20 MB.

HEIC is decoded here with pillow-heif and sent as the same JPEG the browser is shown, so that boxes fit.
"""

from __future__ import annotations

import io
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from functools import cache
from pathlib import Path

from PIL import Image, ImageOps

MAX_BYTES = 20 * 1024 * 1024
MAX_LONG_EDGE = 6000
MAX_TIFF_PAGES = 500
MAX_TIFF_DIRECTORIES = 4 * MAX_TIFF_PAGES  # pages and their reduced copies
_NEW_SUBFILE_TYPE = 254  # TIFF tag; bit 0 marks a reduced-resolution copy

_TRANSPOSE = {  # EXIF orientation
    2: Image.Transpose.FLIP_LEFT_RIGHT, 3: Image.Transpose.ROTATE_180, 4: Image.Transpose.FLIP_TOP_BOTTOM,
    5: Image.Transpose.TRANSPOSE, 6: Image.Transpose.ROTATE_270, 7: Image.Transpose.TRANSVERSE,
    8: Image.Transpose.ROTATE_90,
}

_PASS_THROUGH = {"JPEG": "image/jpeg", "MPO": "image/jpeg", "PNG": "image/png", "TIFF": "image/tiff"}
_OPENABLE = ("JPEG", "PNG", "TIFF", "WEBP", "GIF", "BMP", "AVIF")
_HEIC_MIMES = {"image/heic", "image/heif"}
_DAMAGED = "Không đọc được ảnh: tệp hỏng hoặc định dạng không được hỗ trợ"
_TOO_MANY_PIXELS = "Ảnh có quá nhiều điểm ảnh để xử lý"


@cache
def can_decode_heic() -> bool:
    """Registers pillow-heif on first use. Without it HEIC goes to the server undecoded."""
    try:
        import pillow_heif

        pillow_heif.register_heif_opener(thumbnails=False, depth_images=False, aux_images=False)
    except Exception:  # not installed, or its native libraries do not load
        logging.getLogger(__name__).warning("pillow_heif_unavailable", exc_info=True)
        return False
    return True


def prepare_image(content: bytes, mime_type: str) -> tuple[bytes, str]:
    """Return ``(bytes, mime type)`` to send. Raises ValueError for input that cannot be used."""
    mime = mime_type.split(";")[0].strip().lower()
    if mime in _HEIC_MIMES and content[4:8] == b"ftyp" and content[8:12] not in (b"avif", b"avis"):
        # An AVIF under a generic brand is left to the server.
        if not _lists_avif(content) and can_decode_heic():
            return _heic_to_jpeg(content), "image/jpeg"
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


def scaled(content: bytes, mime_type: str, edge: int) -> tuple[bytes, str]:
    """``prepare_image``, then upright and at most ``edge`` pixels on the long side, as JPEG.

    HEIC that cannot be decoded here (no pillow-heif) is returned as it is.
    """
    content, mime = prepare_image(content, mime_type)
    if mime == "image/heic":
        return content, mime
    image = _flatten(_upright(_decode(content)))
    image.thumbnail((edge, edge), Image.Resampling.LANCZOS)
    return _encode(image, "JPEG", quality=92), "image/jpeg"


@contextmanager
def open_tiff(path: Path) -> Iterator[tuple[Image.Image, list[int], int]]:
    """A TIFF, the directories that are its pages, and how many directories it has in all.
    Pages are decoded one at a time by ``read_frame``."""
    # Through a handle: from a path Pillow memory-maps uncompressed pages and scrambles the turned ones.
    with path.open("rb") as handle:
        with _readable():
            image = Image.open(handle, formats=("TIFF",))
        with image:
            yield image, *_tiff_directories(image)


def _tiff_directories(image: Image.Image) -> tuple[list[int], int]:
    """Reduced-resolution copies are not pages, unless there is nothing else."""
    pages: list[int] = []
    copies: list[int] = []
    total = 0
    # One seek at a time up to the cap: ``n_frames`` walks the whole of a hostile file, very slowly.
    while len(pages) <= MAX_TIFF_PAGES and total <= MAX_TIFF_DIRECTORIES:
        with _readable():
            try:
                image.seek(total)
            except EOFError:
                break
            reduced = image.tag_v2.get(_NEW_SUBFILE_TYPE, 0) & 1
        (copies if reduced else pages).append(total)
        total += 1
    if len(pages or copies) > MAX_TIFF_PAGES or total > MAX_TIFF_DIRECTORIES:
        raise ValueError(f"Tệp TIFF có hơn {MAX_TIFF_PAGES} trang: hãy tách thành các tệp nhỏ hơn")
    return pages or copies, total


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


def _lists_avif(content: bytes) -> bool:
    """Whether the ftyp box names AVIF among the compatible brands."""
    end = min(int.from_bytes(content[:4], "big"), 4096)
    return any(content[at:at + 4] in (b"avif", b"avis") for at in range(16, end, 4))


def _turned_by_container(content: bytes) -> bool:
    """Whether the meta box rotates or mirrors the picture, which the decoder has then already done."""
    at = 0
    while at + 8 <= len(content):
        size, kind, header = int.from_bytes(content[at:at + 4], "big"), content[at + 4:at + 8], 8
        if size == 1:
            size, header = int.from_bytes(content[at + 8:at + 16], "big"), 16
        end = at + size if size >= header else len(content)
        if kind == b"meta":
            meta = content[at:end]
            return b"irot" in meta or b"imir" in meta
        at = end
    return False


def _heic_to_jpeg(content: bytes) -> bytes:
    """The primary image, upright, without EXIF or XMP (location), keeping its colour profile."""
    with _readable():
        image = Image.open(io.BytesIO(content), formats=("HEIF",))
    _load(image)
    with _readable():
        # pillow-heif resets the EXIF orientation. It counts only when the container says nothing itself.
        turn = _TRANSPOSE.get(image.info.get("original_orientation"))
        if turn is not None and not _turned_by_container(content):
            image = image.transpose(turn)
        profile = image.info.get("icc_profile")
        image = _flatten(image)
        image.info.clear()
        options = {"icc_profile": profile} if profile and image.mode == "RGB" else {}
        jpeg = _encode(image, "JPEG", quality=95, subsampling=0, **options)
        return jpeg if len(jpeg) <= MAX_BYTES else _shrink_to_jpeg(image, **options)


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


def _shrink_to_jpeg(image: Image.Image, **options) -> bytes:
    image.thumbnail((MAX_LONG_EDGE, MAX_LONG_EDGE))
    while True:
        jpeg = _encode(image, "JPEG", quality=90, **options)
        if len(jpeg) <= MAX_BYTES or max(image.size) == 1:
            return jpeg
        image = image.resize((max(1, image.width * 4 // 5), max(1, image.height * 4 // 5)))
