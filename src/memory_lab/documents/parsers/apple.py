"""Images and scanned PDFs read by Apple Vision through swift-ml.

Block boxes use the fields of Docling's BoundingBox (``l``, ``t``, ``r``, ``b``, ``coord_origin``), from the
top left corner of the page as displayed: points for PDF pages, pixels of the upright image otherwise. The
artifact records the size of each page in the same unit. QR secrets are redacted before anything is kept.
"""

import contextvars
import io
import re
import threading
from collections import deque
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from functools import partial
from pathlib import Path
from typing import Any

import pypdfium2 as pdfium
import pypdfium2.raw as pdfium_c

from memory_lab.core.models import Block, ParsedDocument
from memory_lab.documents.images import MAX_LONG_EDGE, open_tiff, prepare_image, read_frame
from memory_lab.providers.swift_ml import SwiftMLClient, SwiftMLError
from memory_lab.storage.filesystem.mime import READABLE_IMAGES, sniff_mime

# pdfium is not thread safe, and Docling calls it too: share its lock when it is installed.
try:
    from docling.utils.locks import pypdfium2_lock as PDFIUM_LOCK
except ImportError:
    PDFIUM_LOCK = threading.Lock()

MIN_TEXT_CHARS = 20  # a page with less text than this and an image is a scan
# So is a page with a little more text (a signature stamp, a scanner's footer) over an image of most of it.
SCAN_TEXT_CHARS = 200
SCAN_IMAGE_SHARE = 0.7
RENDER_DPI = 200
REDACTED = "[đã che]"
# What stands in for an image in which nothing was read: it is not text of the image.
LABELS_PREFIX = "Nhãn ảnh: "
NOTHING_FOUND = "Ảnh không nhận diện được nội dung"

_OTP = re.compile(r"otpauth(-migration)?://", re.IGNORECASE)
# A field of a WIFI: code, or a separator. Only a quoted password or key may hold a bare ";": allowing it in
# other fields would let a quote in the network name swallow the password.
_WIFI_TOKEN = re.compile(
    r'\s*[PK]\s*:"(?:\\.|[^\\"])*"(?=;|$)|(?:\\.|[^\\;])+|;|\\', re.DOTALL | re.IGNORECASE
)
_WIFI_SECRET = re.compile(r"(\s*[PK]\s*:)(.*)", re.DOTALL | re.IGNORECASE)
_WIFI_FIELD = re.compile(r"\s*(?:T|S|H|R|E|A|I|PH2)\s*:", re.IGNORECASE)
_LIST_MARKER = re.compile(r"^\s*(?:[-*+•]|\d+[.)])\s")

Page = tuple[list[Block], dict[str, Any]]  # blocks and the artifact entry
Loaded = Iterator[tuple[int, Page | Callable[[], Page]]]  # page number -> the page, or the request that reads it


def redact_payload(payload: str) -> str:
    """Hide one-time-password secrets and Wi-Fi passwords of a QR or barcode payload.

    It fails closed: after a password, whatever is not a known field is hidden too.
    """
    text = payload.strip().lstrip("\ufeff").strip()
    if otp := _OTP.match(text):
        return otp[0] + REDACTED
    if text[:5].upper() != "WIFI:":
        return payload
    fields = []
    hidden = False
    for token in _WIFI_TOKEN.findall(text[5:]):
        if token != ";":
            if secret := _WIFI_SECRET.fullmatch(token):
                hidden = True
                token = secret[1] + (REDACTED if secret[2] else "")
            elif hidden and not _WIFI_FIELD.match(token):
                token = REDACTED
        fields.append(token)
    return text[:5] + "".join(fields)


def is_scanned_pdf(path: Path) -> bool:
    """Whether any page needs OCR. Encrypted and damaged files answer False and stay with Docling."""
    with PDFIUM_LOCK:
        try:
            document = pdfium.PdfDocument(path)
        except pdfium.PdfiumError:
            return False
        try:
            for index in range(len(document)):
                page = document[index]
                try:
                    if _needs_ocr(page, _page_text(page)):
                        return True
                finally:
                    page.close()
            return False
        except pdfium.PdfiumError:
            return False
        finally:
            document.close()


def _page_text(page: pdfium.PdfPage) -> str:
    textpage = page.get_textpage()
    try:
        return textpage.get_text_bounded().replace("\r\n", "\n").strip()
    finally:
        textpage.close()


def _needs_ocr(page: pdfium.PdfPage, text: str) -> bool:
    if len(text) >= SCAN_TEXT_CHARS:
        return False
    images = page.get_objects(filter=[pdfium_c.FPDF_PAGEOBJ_IMAGE])
    if len(text) < MIN_TEXT_CHARS:
        return next(images, None) is not None
    return any(_page_share(page, image) >= SCAN_IMAGE_SHARE for image in images)


def _page_share(page: pdfium.PdfPage, image: pdfium.PdfObject) -> float:
    """The share of the page area the image covers."""
    left, bottom, right, top = image.get_bounds()
    form = image.container
    while form is not None:  # bounds inside a form XObject are in the space of the form
        left, bottom, right, top = form.get_matrix().on_rect(left, bottom, right, top)
        form = form.container
    page_left, page_bottom, page_right, page_top = page.get_bbox()
    covered = max(0.0, min(right, page_right) - max(left, page_left)) * max(
        0.0, min(top, page_top) - max(bottom, page_bottom)
    )
    area = (page_right - page_left) * (page_top - page_bottom)
    return covered / area if area > 0 else 0.0


class AppleParser:
    def __init__(self, client: SwiftMLClient):
        self.client = client

    @property
    def version(self) -> str:
        return f"1:{self.client.languages}"

    def parse(self, path: Path) -> ParsedDocument:
        with path.open("rb") as handle:
            mime_type = sniff_mime(path.name, handle.read(8192))
        # pdfium decides what a .pdf is, as in is_scanned_pdf: it accepts bytes before the header.
        if mime_type == "application/pdf" or (path.suffix.lower() == ".pdf" and mime_type not in READABLE_IMAGES):
            pages = self._read_pdf(path)
        elif mime_type == "image/tiff":
            pages = self._read_tiff(path)
        elif mime_type in READABLE_IMAGES:
            pages = [self._read_image(path.read_bytes(), mime_type, 1)]
        else:
            raise ValueError("Trình đọc apple chỉ đọc ảnh và PDF: hãy chọn trình đọc “auto”")
        return ParsedDocument(
            blocks=[block for blocks, _ in pages for block in blocks],
            artifact={"parser": "apple", "pages": [record for _, record in pages]},
        )

    def read_image(self, content: bytes, mime_type: str) -> Page:
        """One picture on its own, such as a frame of a video."""
        return self._read_image(content, mime_type, 1)

    # --- PDF ---

    def _read_pdf(self, path: Path) -> list[Page]:
        try:
            with PDFIUM_LOCK:
                document = pdfium.PdfDocument(path)
                count = len(document)
        except pdfium.PdfiumError as exc:
            raise ValueError("Không mở được PDF: tệp mã hoá hoặc hỏng") from exc
        try:
            return self._in_order(self._pdf_pages(document, count))
        finally:
            with PDFIUM_LOCK:
                document.close()

    def _pdf_pages(self, document: pdfium.PdfDocument, count: int) -> Loaded:
        for number in range(1, count + 1):
            text, image, size = self._load_page(document, number)
            if image is None:
                yield number, _text_page(text, number, size)
            else:
                yield number, partial(self._read_scan, image, number, size)

    # --- Multi-page TIFF ---

    def _read_tiff(self, path: Path) -> list[Page]:
        """Every page of a TIFF; the server would read only the first one of the file."""
        with open_tiff(path) as (image, pages, directories):
            if directories == 1:
                return [self._read_image(path.read_bytes(), "image/tiff", 1)]
            return self._in_order(self._tiff_pages(image, pages))

    def _tiff_pages(self, image: Any, pages: list[int]) -> Loaded:
        for number, index in enumerate(pages, start=1):
            try:
                frame = read_frame(image, index)
            except ValueError as exc:
                raise ValueError(f"Trang {number}: {exc}") from exc
            yield number, partial(self._read_scan, frame, number)

    # --- Pages ---

    def _in_order(self, loaded: Loaded) -> list[Page]:
        """Pages in order. Requests run ``max_parallel`` at a time, so only that many images stay in memory."""
        pages: dict[int, Page] = {}
        pending: deque[tuple[int, Future[Page]]] = deque()

        def collect() -> None:
            number, future = pending.popleft()
            try:
                pages[number] = future.result()
            except SwiftMLError as exc:
                if str(exc).startswith(f"Trang {number}:"):
                    raise
                raise SwiftMLError(f"Trang {number}: {exc}") from exc
            except ValueError as exc:
                raise ValueError(f"Trang {number}: {exc}") from exc

        with ThreadPoolExecutor(max_workers=self.client.max_parallel) as pool:
            try:
                for number, page in loaded:
                    if not callable(page):
                        pages[number] = page
                        continue
                    if len(pending) >= self.client.max_parallel:
                        collect()
                    context = contextvars.copy_context()  # keeps the request id in the action log
                    pending.append((number, pool.submit(context.run, page)))
                while pending:
                    collect()
            finally:
                for _, future in pending:
                    future.cancel()
        return [pages[number] for number in sorted(pages)]

    @staticmethod
    def _load_page(document: pdfium.PdfDocument, number: int) -> tuple[str, Any, tuple[int, int]]:
        """Text layer, the rendered image when the page needs OCR, and the page size in points."""
        try:
            with PDFIUM_LOCK:
                page = document[number - 1]
                try:
                    text = _page_text(page)
                    width, height = page.get_size()  # both follow the page rotation, as render() does
                    image = None
                    if _needs_ocr(page, text):
                        # The half pixel keeps pdfium's rounding up within the limit.
                        scale = min(RENDER_DPI / 72, (MAX_LONG_EDGE - 0.5) / max(width, height))
                        bitmap = page.render(scale=scale)
                        try:
                            image = bitmap.to_pil().copy()
                        finally:
                            bitmap.close()
                    return text, image, (round(width), round(height))
                finally:
                    page.close()
        except pdfium.PdfiumError as exc:
            raise ValueError(f"Trang {number}: không đọc được trang PDF") from exc

    def _read_scan(self, image: Any, number: int, size: tuple[int, int] | None = None) -> Page:
        buffer = io.BytesIO()
        image.save(buffer, "PNG")
        return self._read_image(buffer.getvalue(), "image/png", number, size)

    # --- Images ---

    def _read_image(
        self, content: bytes, mime_type: str, number: int, size: tuple[int, int] | None = None
    ) -> Page:
        content, mime_type = prepare_image(content, mime_type)  # once for both requests
        result = self.client.documents(content, mime_type)
        barcodes = self.client.barcodes(content, mime_type)
        try:
            return self._build_page(result, barcodes, content, mime_type, number, size)
        except (ArithmeticError, AttributeError, KeyError, TypeError, ValueError) as exc:
            # Not chained: the original message can quote the document, and tracebacks are logged.
            raise SwiftMLError(
                f"Trang {number}: swift-ml trả về annotations không đúng định dạng ({type(exc).__name__})"
            ) from None

    def _build_page(
        self, result: dict, barcodes: dict, content: bytes, mime_type: str, number: int,
        size: tuple[int, int] | None,
    ) -> Page:
        annotations = _annotations(result)
        image = result.get("image") or {}
        width, height = size or (image.get("width"), image.get("height"))

        def block(text: str, kind: str, box: dict | None = None) -> Block:
            bbox = None
            if _sized(box) and width and height:
                bbox = {
                    "l": round(box["x"] * width, 2),
                    "t": round(box["y"] * height, 2),
                    "r": round((box["x"] + box["width"]) * width, 2),
                    "b": round((box["y"] + box["height"]) * height, 2),
                    "coord_origin": "TOPLEFT",
                }
            return Block(id="", text=text, type=kind, page=number, bbox=bbox)

        blocks, title = _layout(annotations, block)
        codes = []
        for code in _annotations(barcodes):
            if payload := redact_payload(code.get("text") or ""):
                symbology = code.get("label") or "mã vạch"
                codes.append({"symbology": symbology, "payload": payload})
                blocks.append(block(f"Mã {symbology}: {payload}", "barcode", code.get("box")))
        labels: list[str] = []
        if not blocks:
            found = _annotations(self.client.classify(content, mime_type))
            labels = [item["label"] for item in found if item.get("label")]
            text = f"{LABELS_PREFIX}{', '.join(labels)}" if labels else NOTHING_FOUND
            blocks.append(block(text, "text"))
        for index, item in enumerate(blocks):
            item.id = f"p{number}:{index}"
            item.heading_hierarchy = [title] if title else []
        data = [
            {"type": item["label"][5:], "text": redact_payload(item["text"])}
            for item in annotations
            if str(item.get("label", "")).startswith("data:") and item.get("text")
        ]
        record = {
            "number": number, "ocr": True, "width": width, "height": height,
            "data": data, "codes": codes, "labels": labels,
        }
        return blocks, record


def _text_page(text: str, number: int, size: tuple[int, int]) -> Page:
    """A PDF page with its own text layer, split on blank lines; positions are not kept."""
    paragraphs = [part.strip() for part in re.split(r"\n\s*\n", text) if part.strip()]
    blocks = [Block(id=f"p{number}:{index}", text=part, page=number) for index, part in enumerate(paragraphs)]
    record = {
        "number": number, "ocr": False, "width": size[0], "height": size[1],
        "data": [], "codes": [], "labels": [],
    }
    return blocks, record


def _annotations(result: dict) -> list[dict]:
    annotations = result.get("annotations")
    if not isinstance(annotations, list) or not all(isinstance(item, dict) for item in annotations):
        raise TypeError("annotations")
    return annotations


def _sized(box: dict | None) -> bool:
    """The server gives a zero-size box to what it cannot place."""
    return bool(box) and box["width"] > 0 and box["height"] > 0


def _inside(box: dict | None, outer: dict) -> bool:
    """Whether the centre of ``box`` lies in ``outer``."""
    if not _sized(box):
        return False
    x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
    return (
        outer["x"] <= x <= outer["x"] + outer["width"] and outer["y"] <= y <= outer["y"] + outer["height"]
    )


def _extent(container: dict, children: list[dict]) -> dict | None:
    """Around the children that have a place. The server's own box of a table with an empty cell reaches
    the top left corner of the page, so it counts only when no child has one."""
    boxes = [box for child in children if _sized(box := child.get("box"))]
    if not boxes:
        return container.get("box") if _sized(container.get("box")) else None
    left, top = min(box["x"] for box in boxes), min(box["y"] for box in boxes)
    return {
        "x": left,
        "y": top,
        "width": max(box["x"] + box["width"] for box in boxes) - left,
        "height": max(box["y"] + box["height"] for box in boxes) - top,
    }


def _normalised(item: dict) -> str:
    return " ".join((item.get("text") or "").split())


def _take(text: str, held: list[str]) -> bool:
    """Whether a cell or item still holds ``text`` as whole words; that occurrence is then used up.
    A ``.`` or ``,`` between digits is part of the word, so 500 is not held by 1.500."""
    pattern = re.compile(rf"(?<!\w)(?<!\d[.,](?=\d)){re.escape(text)}(?!\w)(?!(?<=\d)[.,]\d)")
    for index, value in enumerate(held):
        if found := pattern.search(value):
            held[index] = f"{value[:found.start()]}\0{value[found.end():]}"
            return True
    return False


def _holds_all(cells: list[str], items: list[str]) -> bool:
    """Whether the cells hold every item, each occurrence counted once. ``cells`` is not used up."""
    left = list(cells)
    return all(_take(item, left) for item in items if item)


def _markdown_table(cells: list[dict]) -> str:
    """Cells placed by row and column; the positions a span covers stay empty. Cells that share a
    position, or have none, are all kept."""
    grid: dict[tuple[int, int], list[str]] = {}
    rows = columns = 0
    for cell in cells:
        attributes = cell.get("attributes") or {}
        row, column = (max(0, int(attributes.get(name, 0))) for name in ("row", "column"))
        rows = max(rows, row + max(1, int(attributes.get("rowSpan", 1))))
        columns = max(columns, column + max(1, int(attributes.get("columnSpan", 1))))
        text = (cell.get("text") or "").strip().replace("\\", "\\\\").replace("|", "\\|")
        grid.setdefault((row, column), []).extend(text.splitlines())
    if not any(grid.values()):
        return ""
    lines = [
        "| " + " | ".join("<br>".join(grid.get((row, column), [])) for column in range(columns)) + " |"
        for row in range(rows)
    ]
    lines.insert(1, "|" + " --- |" * columns)
    return "\n".join(lines)


def _list_text(items: list[dict]) -> str:
    texts = [text for item in items if (text := (item.get("text") or "").strip())]
    return "\n".join(text if _LIST_MARKER.match(text) else f"- {text}" for text in texts)


def _layout(annotations: list[dict], block: Callable[..., Block]) -> tuple[list[Block], str]:
    """Blocks in reading order, and the title. A paragraph is left out only when a table or list under it,
    or the title, already holds its text: a repeat is acceptable, a loss is not."""
    children: dict[str, list[dict]] = {}
    for item in annotations:
        if item.get("parentId"):
            children.setdefault(item["parentId"], []).append(item)
    containers: list[tuple[dict | None, list[str], Block]] = []  # extent, texts it holds, block
    tables: list[tuple[dict, list[str]]] = []  # extent, cell texts
    for kind, render in (("table", _markdown_table), ("list", _list_text)):
        for item in annotations:
            if item.get("kind") != "box" or item.get("label") != kind:
                continue
            inner = children.get(item.get("id"), [])
            if not (text := render(inner)):
                continue
            extent = _extent(item, inner)
            held = [_normalised(child) for child in inner]
            if kind == "list" and any(
                _inside(extent, outer) and _holds_all(cells, held) for outer, cells in tables
            ):
                continue  # already in the cells of a table
            if kind == "table" and extent:
                tables.append((extent, held))
            containers.append((extent, held, block(text, kind, extent)))

    texts = [item for item in annotations if item.get("kind") == "text" and not item.get("parentId")]
    title_item = next((item for item in texts if item.get("label") == "title" and _normalised(item)), None)
    title = (title_item.get("text") or "").strip() if title_item else ""
    heading = block(title, "title", title_item.get("box")) if title_item else None
    paragraphs: list[tuple[float | None, Block]] = []  # top, block
    repeated = False
    for item in texts:
        text = (item.get("text") or "").strip()
        label = item.get("label")
        if item is title_item or label not in ("title", "paragraph") or not text:
            continue
        box = item.get("box")
        if heading and label == "paragraph" and not repeated and _normalised(item) == _normalised(title_item):
            repeated = True  # the title again, and often the only one of the two with a place
            heading.bbox = heading.bbox or block(text, "title", box).bbox
        elif label == "title" or not any(
            extent and _inside(box, extent) and _take(_normalised(item), held)
            for extent, held, _ in containers
        ):
            paragraphs.append((box["y"] if _sized(box) else None, block(text, "text", box)))
    # Tables and lists go before the first paragraph that starts below them; without a place, last.
    for extent, _, container in sorted(containers, key=lambda c: c[0]["y"] if c[0] else float("inf")):
        top = extent["y"] if extent else None
        position = len(paragraphs) if top is None else next(
            (i for i, (other, _) in enumerate(paragraphs) if other is not None and other > top), len(paragraphs)
        )
        paragraphs.insert(position, (top, container))
    return ([heading] if heading else []) + [item for _, item in paragraphs], title
