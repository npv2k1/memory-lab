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
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pypdfium2 as pdfium
import pypdfium2.raw as pdfium_c

from memory_lab.core.models import Block, ParsedDocument
from memory_lab.documents.images import MAX_LONG_EDGE, prepare_image
from memory_lab.providers.swift_ml import SwiftMLClient, SwiftMLError
from memory_lab.storage.filesystem.mime import READABLE_IMAGES, sniff_mime

# pdfium is not thread safe, and Docling calls it too: share its lock when it is installed.
try:
    from docling.utils.locks import pypdfium2_lock as PDFIUM_LOCK
except ImportError:
    PDFIUM_LOCK = threading.Lock()

MIN_TEXT_CHARS = 20  # a page with less text than this and an image is a scan
RENDER_DPI = 200
REDACTED = "[đã che]"

_OTP = re.compile(r"otpauth(-migration)?://", re.IGNORECASE)
# A field of a WIFI: code, or a separator. Only a value that starts with a quote may hold a bare ";".
_WIFI_TOKEN = re.compile(r'[A-Za-z]:"(?:\\.|[^\\"])*"(?=;|$)|(?:\\.|[^\\;])+|;|\\', re.DOTALL)
_LIST_MARKER = re.compile(r"^\s*(?:[-*+•]|\d+[.)])\s")

Page = tuple[list[Block], dict[str, Any]]  # blocks and the artifact entry


def redact_payload(payload: str) -> str:
    """Hide one-time-password secrets and Wi-Fi passwords of a QR or barcode payload."""
    text = payload.strip()
    if otp := _OTP.match(text):
        return otp[0] + REDACTED
    if text[:5].upper() != "WIFI:":
        return payload
    fields = (
        token[:2] + REDACTED if token[:2].upper() == "P:" and len(token) > 2 else token
        for token in _WIFI_TOKEN.findall(text[5:])
    )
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
    images = page.get_objects(filter=[pdfium_c.FPDF_PAGEOBJ_IMAGE])
    return len(text) < MIN_TEXT_CHARS and next(images, None) is not None


class AppleParser:
    def __init__(self, client: SwiftMLClient):
        self.client = client

    @property
    def version(self) -> str:
        return f"1:{self.client.languages}"

    def parse(self, path: Path) -> ParsedDocument:
        with path.open("rb") as handle:
            mime_type = sniff_mime(path.name, handle.read(8192))
        if mime_type == "application/pdf":
            pages = self._read_pdf(path)
        elif mime_type in READABLE_IMAGES:
            pages = [self._read_image(path.read_bytes(), mime_type, 1)]
        else:
            raise ValueError("Trình đọc apple chỉ đọc ảnh và PDF")
        return ParsedDocument(
            blocks=[block for blocks, _ in pages for block in blocks],
            artifact={"parser": "apple", "pages": [record for _, record in pages]},
        )

    # --- PDF ---

    def _read_pdf(self, path: Path) -> list[Page]:
        """Pages in order. Scans are sent ``max_parallel`` at a time, so only that many stay rendered."""
        try:
            with PDFIUM_LOCK:
                document = pdfium.PdfDocument(path)
                count = len(document)
        except pdfium.PdfiumError as exc:
            raise ValueError("Không mở được PDF: tệp mã hoá hoặc hỏng") from exc
        pages: dict[int, Page] = {}
        pending: deque[tuple[int, Future[Page]]] = deque()

        def collect() -> None:
            number, future = pending.popleft()
            try:
                pages[number] = future.result()
            except SwiftMLError as exc:
                raise SwiftMLError(f"Trang {number}: {exc}") from exc
            except ValueError as exc:
                raise ValueError(f"Trang {number}: {exc}") from exc

        try:
            with ThreadPoolExecutor(max_workers=self.client.max_parallel) as pool:
                try:
                    for number in range(1, count + 1):
                        text, image, size = self._load_page(document, number)
                        if image is None:
                            pages[number] = _text_page(text, number, size)
                            continue
                        if len(pending) >= self.client.max_parallel:
                            collect()
                        context = contextvars.copy_context()  # keeps the request id in the action log
                        pending.append((number, pool.submit(context.run, self._read_scan, image, number, size)))
                    while pending:
                        collect()
                finally:
                    for _, future in pending:
                        future.cancel()
        finally:
            with PDFIUM_LOCK:
                document.close()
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

    def _read_scan(self, image: Any, number: int, size: tuple[int, int]) -> Page:
        buffer = io.BytesIO()
        image.save(buffer, "PNG")
        return self._read_image(buffer.getvalue(), "image/png", number, size)

    # --- Images ---

    def _read_image(
        self, content: bytes, mime_type: str, number: int, size: tuple[int, int] | None = None
    ) -> Page:
        content, mime_type = prepare_image(content, mime_type)  # once for both requests
        result = self.client.documents(content, mime_type)
        annotations = _annotations(result)
        barcodes = _annotations(self.client.barcodes(content, mime_type))
        image = result.get("image") or {}
        width, height = size or (image.get("width"), image.get("height"))

        def block(text: str, kind: str, box: dict | None = None) -> Block:
            bbox = None
            if box and width and height:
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
        for code in barcodes:
            if payload := redact_payload(code.get("text") or ""):
                symbology = code.get("label") or "mã vạch"
                codes.append({"symbology": symbology, "payload": payload})
                blocks.append(block(f"Mã {symbology}: {payload}", "barcode", code.get("box")))
        labels: list[str] = []
        if not blocks:
            found = _annotations(self.client.classify(content, mime_type))
            labels = [item["label"] for item in found if item.get("label")]
            text = f"Nhãn ảnh: {', '.join(labels)}" if labels else "Ảnh không nhận diện được nội dung"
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
        raise SwiftMLError("swift-ml trả về phản hồi thiếu annotations")
    return annotations


def _inside(box: dict | None, outer: dict) -> bool:
    """Whether the centre of ``box`` lies in ``outer``."""
    if not box:
        return False
    x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
    return (
        outer["x"] <= x <= outer["x"] + outer["width"] and outer["y"] <= y <= outer["y"] + outer["height"]
    )


def _markdown_table(cells: list[dict]) -> str:
    """Cells placed by row and column; the positions a span covers stay empty."""
    grid: dict[tuple[int, int], str] = {}
    rows = columns = 0
    for cell in cells:
        attributes = cell.get("attributes") or {}
        row, column = int(attributes.get("row", 0)), int(attributes.get("column", 0))
        rows = max(rows, row + int(attributes.get("rowSpan", 1)))
        columns = max(columns, column + int(attributes.get("columnSpan", 1)))
        text = (cell.get("text") or "").strip().replace("\\", "\\\\").replace("|", "\\|")
        grid[row, column] = "<br>".join(text.splitlines())
    if not any(grid.values()):
        return ""
    lines = [
        "| " + " | ".join(grid.get((row, column), "") for column in range(columns)) + " |" for row in range(rows)
    ]
    lines.insert(1, "|" + " --- |" * columns)
    return "\n".join(lines)


def _list_text(items: list[dict]) -> str:
    texts = [text for item in items if (text := (item.get("text") or "").strip())]
    return "\n".join(text if _LIST_MARKER.match(text) else f"- {text}" for text in texts)


def _layout(annotations: list[dict], block: Callable[..., Block]) -> tuple[list[Block], str]:
    """Blocks in reading order, and the title. Text returned twice (in a table or list, or the title
    repeated as a paragraph) is kept once."""
    children: dict[str, list[dict]] = {}
    for item in annotations:
        if item.get("parentId"):
            children.setdefault(item["parentId"], []).append(item)
    containers: list[tuple[dict, Block]] = []  # box, block
    for kind, render in (("table", _markdown_table), ("list", _list_text)):
        for item in annotations:
            if item.get("kind") != "box" or item.get("label") != kind or not item.get("box"):
                continue
            if any(_inside(item["box"], outer) for outer, _ in containers):
                continue  # a list inside a table cell is already in the table
            if text := render(children.get(item.get("id"), [])):
                containers.append((item["box"], block(text, kind, item["box"])))

    title = ""
    blocks: list[Block] = []
    paragraphs: list[tuple[float, Block]] = []  # top, block
    repeated = False
    for item in annotations:
        text = (item.get("text") or "").strip()
        if item.get("kind") != "text" or item.get("parentId") or not text:
            continue
        if item.get("label") == "title" and not title:
            title = text
            blocks.append(block(text, "title", item.get("box")))
        elif item.get("label") == "paragraph":
            if text == title and not repeated:
                repeated = True
            elif not any(_inside(item.get("box"), outer) for outer, _ in containers):
                paragraphs.append(((item.get("box") or {}).get("y", 0.0), block(text, "text", item.get("box"))))
    # Tables and lists go before the first paragraph that starts below them.
    for box, container in sorted(containers, key=lambda pair: pair[0]["y"]):
        position = next((i for i, (top, _) in enumerate(paragraphs) if top > box["y"]), len(paragraphs))
        paragraphs.insert(position, (box["y"], container))
    return blocks + [item for _, item in paragraphs], title
