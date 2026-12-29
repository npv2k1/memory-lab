"""Make an uploaded image something the Apple server can read: JPEG, PNG, HEIC or TIFF up to 20 MB.

HEIC is decoded here with pillow-heif and sent as the same JPEG the browser is shown, so that boxes fit.
"""

from __future__ import annotations

import hashlib
import io
import logging
import threading
import time
from collections import OrderedDict
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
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
NO_HEIC = "Máy chủ này không đọc được ảnh HEIC (chưa có pillow-heif)"
_BUSY = "Máy chủ đang giải mã ảnh HEIC khác: hãy thử lại sau ít phút"

# A tiny HEIC can take over a gigabyte while it is decoded, so one at a time in the whole process.
HEIC_WAIT_S = 3.0  # a request waits briefly, so that waiting ones do not hold the API's threads
HEIC_JOB_WAIT_S = 60.0
_heic_slot = threading.BoundedSemaphore(1)
_background: ContextVar[bool] = ContextVar("heic_background", default=False)
# Hashes of files that did not decode, with when they may be tried again: a failure can be passing (memory),
# and libheif does not say so reliably.
HEIC_FAILED_FOR_S = 300.0
_broken: OrderedDict[bytes, float] = OrderedDict()
_MAX_BROKEN = 256
_clock = time.monotonic


class ImageBusy(RuntimeError):
    """Too many HEIC pictures at once; the same file works later. Not a ValueError: the file is fine."""


@contextmanager
def background_decoding() -> Iterator[None]:
    """For work nobody waits at: it may queue longer for the HEIC decoder."""
    token = _background.set(True)
    try:
        yield
    finally:
        _background.reset(token)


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
            hint = "hãy chuyển sang JPEG hoặc giảm kích thước"
            if can_decode_heic() or _lists_avif(content):
                raise ValueError(f"Ảnh HEIC lớn hơn 20 MB: {hint}")
            raise ValueError(f"{NO_HEIC} nên không thu nhỏ được ảnh lớn hơn 20 MB: {hint}")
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


def holds_avif(content: bytes) -> bool:
    """Whether the start of a file says AVIF, whatever type the file was given."""
    return content[4:8] == b"ftyp" and (content[8:12] in (b"avif", b"avis") or _lists_avif(content))


def _boxes(content: bytes, at: int, end: int) -> Iterator[tuple[bytes, int, int]]:
    """(type, start of the body, end) of each ISO media box between ``at`` and ``end``."""
    while at + 8 <= end:
        size, kind, body = int.from_bytes(content[at:at + 4], "big"), content[at + 4:at + 8], at + 8
        if size == 1:
            size, body = int.from_bytes(content[at + 8:at + 16], "big"), at + 16
        elif size == 0:
            size = end - at
        if size < body - at or at + size > end:
            return
        yield kind, body, at + size
        at += size


def _turned_by_container(content: bytes) -> bool:
    """Whether the primary item is rotated or mirrored by the container, which the decoder has then done.
    True when that cannot be read, so that nothing is turned twice."""
    primary, properties, associations = None, [], {}
    for kind, body, end in _boxes(content, 0, len(content)):
        if kind != b"meta":
            continue
        for child, start, stop in _boxes(content, body + 4, end):
            if child == b"pitm":
                primary = int.from_bytes(content[start + 4:start + (6 if content[start] == 0 else 8)], "big")
            elif child == b"iprp":
                for name, first, last in _boxes(content, start, stop):
                    if name == b"ipco":
                        properties = [prop for prop, _start, _end in _boxes(content, first, last)]
                    elif name == b"ipma":
                        _read_associations(content[first:last], associations)
        break
    if primary is None or not properties:
        return True
    return any(
        0 < index <= len(properties) and properties[index - 1] in (b"irot", b"imir")
        for index in associations.get(primary, ())
    )


def _read_associations(data: bytes, found: dict[int, list[int]]) -> None:
    """An ``ipma`` box: for each item, the 1-based numbers of its properties."""
    if len(data) < 8:
        return
    id_size, index_size, at = 2 if data[0] == 0 else 4, 2 if data[3] & 1 else 1, 8
    for _ in range(int.from_bytes(data[4:8], "big")):
        if at + id_size >= len(data):
            return
        item, count = int.from_bytes(data[at:at + id_size], "big"), data[at + id_size]
        at += id_size + 1
        essential = 1 << (8 * index_size - 1)
        found.setdefault(item, []).extend(
            int.from_bytes(data[at + i * index_size:at + (i + 1) * index_size], "big") & (essential - 1)
            for i in range(count)
        )
        at += count * index_size


def _heic_to_jpeg(content: bytes) -> bytes:
    """``_convert_heic``, one at a time, and not again for a while for a file that did not decode."""
    digest = hashlib.sha256(content).digest()
    _refuse_if_broken(digest)
    if not _heic_slot.acquire(timeout=HEIC_JOB_WAIT_S if _background.get() else HEIC_WAIT_S):
        raise ImageBusy(_BUSY)
    try:
        _refuse_if_broken(digest)  # it may have failed while this one was waiting
        return _convert_heic(content)
    except ValueError as exc:
        if str(exc) == _DAMAGED:
            _broken[digest] = _clock() + HEIC_FAILED_FOR_S
            while len(_broken) > _MAX_BROKEN:
                _broken.popitem(last=False)
        raise
    finally:
        _heic_slot.release()


def _refuse_if_broken(digest: bytes) -> None:
    until = _broken.get(digest)
    if until is None:
        return
    if _clock() < until:
        raise ValueError(_DAMAGED)
    _broken.pop(digest, None)


def _convert_heic(content: bytes) -> bytes:
    """The primary image, upright, without EXIF or XMP (location), keeping its colour profile."""
    with _readable():
        image = Image.open(io.BytesIO(content), formats=("HEIF",))
    with image:  # the pixels are freed before the next one may start
        _load(image)
        with _readable():
            # pillow-heif resets the EXIF orientation. It counts only when the container says nothing itself.
            turn = _TRANSPOSE.get(image.info.get("original_orientation"))
            upright = image if turn is None or _turned_by_container(content) else image.transpose(turn)
            profile = image.info.get("icc_profile")
            upright = _flatten(upright)
            upright.info.clear()
            options = {"icc_profile": profile} if profile and upright.mode == "RGB" else {}
            jpeg = _encode(upright, "JPEG", quality=95, subsampling=0, **options)
            return jpeg if len(jpeg) <= MAX_BYTES else _shrink_to_jpeg(upright, **options)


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
