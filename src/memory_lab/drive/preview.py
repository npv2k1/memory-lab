"""The type-specific part of a file preview. Every input is untrusted: reads are capped."""

import bz2
import codecs
import csv
import gzip
import logging
import lzma
import posixpath
import re
import tarfile
import unicodedata
import xml.etree.ElementTree as ET
import zipfile
from collections.abc import Iterator
from datetime import datetime, timedelta
from pathlib import Path
from typing import IO, Any

from memory_lab.drive.archive import ENCRYPTED_FLAG, zip_entry_name

logger = logging.getLogger(__name__)

MAX_TEXT_BYTES = 512 * 1024
MAX_ROWS, MAX_COLUMNS, MAX_SHEETS = 200, 50, 20
MAX_CELL_CHARS = 1000
MAX_CSV_CHARS = 50 * 1024 * 1024
MAX_SHEET_XML_BYTES = 50 * 1024 * 1024  # all worksheets together; same again for shared strings
MAX_META_XML_BYTES = 10 * 1024 * 1024
MAX_ENTRIES = 1000
MAX_TAR_ENTRIES = 100_000
MAX_TAR_BYTES = 512 * 1024 * 1024
CHUNK_BYTES = 64 * 1024

LANGUAGES = {
    "py": "python", "js": "javascript", "mjs": "javascript", "cjs": "javascript", "jsx": "javascript",
    "ts": "typescript", "tsx": "typescript", "go": "go", "rs": "rust", "java": "java", "kt": "kotlin",
    "swift": "swift", "c": "c", "h": "c", "cc": "cpp", "cpp": "cpp", "cxx": "cpp", "hpp": "cpp", "cs": "csharp",
    "rb": "ruby", "php": "php", "scala": "scala", "lua": "lua", "r": "r", "pl": "perl", "dart": "dart",
    "json": "json", "yaml": "yaml", "yml": "yaml", "toml": "toml", "ini": "ini", "cfg": "ini", "conf": "ini",
    "css": "css", "scss": "scss", "less": "less", "html": "html", "htm": "html", "xml": "xml", "svg": "xml",
    "vue": "vue", "astro": "astro", "sql": "sql", "sh": "sh", "bash": "sh", "zsh": "sh", "ps1": "powershell",
    "dockerfile": "dockerfile", "makefile": "makefile", "proto": "protobuf", "tf": "hcl",
}
BITMAP_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".avif", ".ico"}
TAR_OPENERS = {
    ".tar": open, ".tar.gz": gzip.open, ".tgz": gzip.open, ".tar.bz2": bz2.open, ".tbz2": bz2.open,
    ".tar.xz": lzma.open, ".txz": lzma.open,
}
BUILTIN_DATE_FORMATS = {*range(14, 23), *range(27, 37), 45, 46, 47, *range(50, 59)}
OLE_MAGIC = b"\xd0\xcf\x11\xe0"  # legacy Office, and every password-protected OOXML file

NO_PREVIEW = "Không có bản xem trước cho loại tệp này"
DESIGN_REASON = (
    "Tệp thiết kế được lưu nguyên vẹn, có phiên bản và chia sẻ. "
    "Drive chưa vẽ được bản xem trước và không đọc nội dung vào kho tri thức."
)
LOCKED_REASON = "Tệp được đặt mật khẩu nên không xem trước được"


class _TooLarge(Exception):
    """A decompression limit was reached."""


class _Budget:
    def __init__(self, limit: int):
        self.left = limit


class _CappedReader:
    """Count the bytes really produced by a decompressor, whatever the archive header claims."""

    def __init__(self, raw: IO[bytes], budget: _Budget):
        self.raw, self.budget = raw, budget

    def read(self, size: int = -1) -> bytes:
        allowed = self.budget.left + 1
        data = self.raw.read(allowed if size < 0 else min(size, allowed))
        self.budget.left -= len(data)
        if self.budget.left < 0:
            raise _TooLarge
        return data


class _XmlPart(_CappedReader):
    """Office XML never has a DTD; one can only be there to expand entities."""

    tail = b""

    def read(self, size: int = -1) -> bytes:
        data = super().read(size)
        window = self.tail + data
        # NUL means UTF-16, which would hide the declaration from this byte search.
        if b"<!DOCTYPE" in window or b"\x00" in data:
            raise ValueError("Unsupported XML")
        self.tail = window[-8:]
        return data


def _none(reason: str) -> dict[str, Any]:
    return {"type": "none", "reason": reason}


# --- text ---


def _is_binary(head: bytes) -> bool:
    if head.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return False
    sample = head[:8192]
    controls = sum(byte < 32 and byte not in (9, 10, 12, 13, 27) for byte in sample)
    return b"\x00" in sample or controls > len(sample) * 0.05


def _detect_encoding(data: bytes, *, final: bool) -> str:
    if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return "utf-16"
    for encoding in ("utf-8-sig", "cp1258"):
        try:
            codecs.getincrementaldecoder(encoding)().decode(data, final)
            return encoding
        except UnicodeDecodeError:
            continue
    return "latin-1"


def _compose(text: str, encoding: str) -> str:
    """cp1258 stores Vietnamese tones as separate combining marks."""
    return unicodedata.normalize("NFC", text) if encoding == "cp1258" else text


def read_text(path: Path, max_bytes: int = MAX_TEXT_BYTES) -> tuple[str, str, bool] | None:
    """(text, encoding, truncated) of the first ``max_bytes``; None for binary files."""
    with path.open("rb") as handle:
        data = handle.read(max_bytes)
        truncated = bool(handle.read(1))
    if _is_binary(data):
        return None
    encoding = _detect_encoding(data, final=not truncated)
    # final=False drops a character cut in half by the limit instead of decoding it as garbage.
    text = codecs.getincrementaldecoder(encoding)("replace").decode(data, not truncated)
    return _compose(text, encoding), encoding, truncated


def _count_lines(path: Path, encoding: str) -> int:
    decoder = codecs.getincrementaldecoder(encoding)("replace")
    count, last = 0, "\n"
    with path.open("rb") as handle:
        while data := handle.read(CHUNK_BYTES):
            if text := decoder.decode(data):
                count += text.count("\n")
                last = text[-1]
    return count + (last != "\n")


def _text_preview(path: Path, filename: str) -> dict[str, Any] | None:
    read = read_text(path)
    if read is None:
        return None
    text, encoding, truncated = read
    name = Path(filename).name.lower()
    suffix = Path(name).suffix.lstrip(".")
    return {
        "type": "text",
        "language": LANGUAGES.get(suffix or name),
        "markdown": suffix in {"md", "markdown"},
        "text": text,
        "line_count": _count_lines(path, encoding),
        "truncated": truncated,
    }


# --- sheets ---


def _sheet(name: str, cells: dict[tuple[int, int], str], row_count: int, column_count: int) -> dict[str, Any]:
    width = min(column_count, MAX_COLUMNS)
    rows = [[cells.get((r, c), "") for c in range(width)] for r in range(min(row_count, MAX_ROWS))]
    return {"name": name, "rows": rows, "row_count": row_count, "column_count": column_count}


def _sheets_preview(sheets: list[dict[str, Any]], truncated: bool) -> dict[str, Any]:
    over = any(s["row_count"] > MAX_ROWS or s["column_count"] > MAX_COLUMNS for s in sheets)
    return {"type": "sheet", "sheets": sheets, "truncated": truncated or over}


def _sniff_delimiter(sample: str) -> str:
    lines = sample.splitlines(keepends=True)
    try:
        return csv.Sniffer().sniff("".join(lines[:-1] or lines), delimiters=",;\t|").delimiter
    except csv.Error:
        return ","


def _bounded_lines(handle: IO[str], budget: _Budget) -> Iterator[str]:
    while line := handle.readline(budget.left):
        budget.left -= len(line)
        yield line


def _delimited_preview(path: Path, filename: str) -> dict[str, Any]:
    with path.open("rb") as handle:
        head = handle.read(CHUNK_BYTES)
    if _is_binary(head):
        return _none("Tệp không phải dạng văn bản nên không đọc được thành bảng")
    encoding = _detect_encoding(head, final=len(head) < CHUNK_BYTES)
    tabbed = Path(filename).suffix.lower() == ".tsv"
    sample = head[:8192].decode(encoding, "replace")
    cells: dict[tuple[int, int], str] = {}
    row_count, column_count, cut = 0, 0, False
    budget = _Budget(MAX_CSV_CHARS)
    with path.open(encoding=encoding, errors="replace", newline="") as handle:
        for row in csv.reader(_bounded_lines(handle, budget), delimiter="\t" if tabbed else _sniff_delimiter(sample)):
            if row_count < MAX_ROWS:
                for column, value in enumerate(row[:MAX_COLUMNS]):
                    cells[row_count, column] = _compose(value[:MAX_CELL_CHARS], encoding)
                    cut = cut or len(value) > MAX_CELL_CHARS
            row_count += 1
            column_count = max(column_count, len(row))
        cut = cut or (budget.left <= 0 and bool(handle.read(1)))
    return _sheets_preview([_sheet(Path(filename).name, cells, row_count, column_count)], cut)


def _local(tag: str) -> str:
    """Tag or attribute name without its namespace (transitional and strict OOXML differ)."""
    return tag.rsplit("}", 1)[-1]


def _read_xml(archive: zipfile.ZipFile, name: str, budget: _Budget) -> ET.Element:
    with archive.open(name) as raw:
        return ET.parse(_XmlPart(raw, budget)).getroot()


def _iter_xml(archive: zipfile.ZipFile, name: str, budget: _Budget, item: str) -> Iterator[ET.Element]:
    """Yield each <item>, then drop it from its parent so memory stays flat."""
    with archive.open(name) as raw:
        parents: list[ET.Element] = []
        for event, element in ET.iterparse(_XmlPart(raw, budget), events=("start", "end")):
            if event == "start":
                parents.append(element)
                continue
            parents.pop()
            if _local(element.tag) == item:
                yield element
                if parents:
                    parents[-1].clear()


def _workbook(archive: zipfile.ZipFile, budget: _Budget) -> tuple[list[tuple[str, str]], bool]:
    """([(sheet name, part name)] in workbook order, uses the 1904 date system)."""
    rels = {
        r.get("Id"): r.get("Target", "")
        for r in _read_xml(archive, "xl/_rels/workbook.xml.rels", budget)
        if r.get("Type", "").endswith("/worksheet")
    }
    sheets, date1904 = [], False
    for element in _read_xml(archive, "xl/workbook.xml", budget).iter():
        if _local(element.tag) == "workbookPr":
            date1904 = element.get("date1904") in ("1", "true")
        if _local(element.tag) != "sheet":
            continue
        target = next((rels.get(v) for k, v in element.attrib.items() if _local(k) == "id"), None)
        if target:
            part = target.lstrip("/") if target.startswith("/") else posixpath.normpath(f"xl/{target}")
            sheets.append((element.get("name", ""), part))
    return sheets, date1904


def _is_date_format(code: str) -> bool:
    literal_free = re.sub(r'"[^"]*"|\[[^\]]*\]|\\.|_.|\*.', "", code)
    return bool(re.search(r"[ymdhs]", literal_free, re.IGNORECASE))


def _date_styles(archive: zipfile.ZipFile, budget: _Budget) -> set[int]:
    """Indexes of the cell styles whose number format shows a date or time."""
    if "xl/styles.xml" not in archive.namelist():
        return set()
    root = _read_xml(archive, "xl/styles.xml", budget)
    custom = {e.get("numFmtId"): e.get("formatCode", "") for e in root.iter() if _local(e.tag) == "numFmt"}
    styles = next((e for e in root if _local(e.tag) == "cellXfs"), [])
    return {
        index for index, style in enumerate(styles)
        if int(style.get("numFmtId", "0")) in BUILTIN_DATE_FORMATS or _is_date_format(custom.get(style.get("numFmtId"), ""))
    }


def _format_date(serial: float, date1904: bool) -> str:
    seconds = round(serial * 86400)
    if 0 <= serial < 1:
        return (datetime.min + timedelta(seconds=seconds)).strftime("%H:%M:%S")
    epoch = datetime(1904, 1, 1) if date1904 else datetime(1899, 12, 30)
    if not date1904 and serial < 60:  # Excel counts a 29 February 1900 that never existed
        seconds += 86400
    moment = epoch + timedelta(seconds=seconds)
    return moment.strftime("%Y-%m-%d" if moment.time() == datetime.min.time() else "%Y-%m-%d %H:%M")


def _format_number(raw: str, is_date: bool, date1904: bool) -> str:
    try:
        number = float(raw)
        if is_date and 0 <= number < 2_958_466:  # up to 9999-12-31
            return _format_date(number, date1904)
    except (ValueError, OverflowError):
        return raw
    return raw if re.fullmatch(r"-?\d+", raw) else format(number, ".15g")


def _rich_text(element: ET.Element) -> str:
    """Text of <si> or <is>, without the phonetic guide runs."""
    parts = []
    for child in element:
        if _local(child.tag) == "t":
            parts.append(child.text or "")
        elif _local(child.tag) == "r":
            parts.extend(t.text or "" for t in child if _local(t.tag) == "t")
    return "".join(parts)


def _cell_value(cell: ET.Element, date_styles: set[int], date1904: bool) -> str | int | None:
    """Displayed text, a shared string index, or None for an empty cell."""
    kind = cell.get("t", "n")
    children = {_local(c.tag): c for c in cell}
    if kind == "inlineStr":
        return _rich_text(children["is"]) if "is" in children else None
    raw = children["v"].text if "v" in children else None
    if raw is None:
        return None
    if kind == "s":
        return int(raw)
    if kind == "b":
        return "TRUE" if raw == "1" else "FALSE"
    if kind == "n":
        return _format_number(raw, int(cell.get("s", "0")) in date_styles, date1904)
    return raw


def _column_index(reference: str) -> int | None:
    """'C7' -> 2."""
    match = re.match(r"[A-Z]{1,3}", reference)
    if not match:
        return None
    index = 0
    for letter in match[0]:
        index = index * 26 + ord(letter) - ord("A") + 1
    return index - 1


class _Grid:
    """The visible cells of one worksheet, and its full extent."""

    def __init__(self, name: str):
        self.name = name
        self.cells: dict[tuple[int, int], str | int] = {}
        self.row_count = self.column_count = 0

    def add_row(self, row: ET.Element, number: int, date_styles: set[int], date1904: bool) -> None:
        column = -1
        for cell in row:
            if _local(cell.tag) != "c":
                continue
            found = _column_index(cell.get("r", ""))
            column = column + 1 if found is None else found
            value = _cell_value(cell, date_styles, date1904)
            if value is None:
                continue
            self.row_count = max(self.row_count, number)
            self.column_count = max(self.column_count, column + 1)
            if number <= MAX_ROWS and column < MAX_COLUMNS:
                self.cells[number - 1, column] = value


def _shared_strings(archive: zipfile.ZipFile, wanted: set[int]) -> tuple[dict[int, str], bool]:
    """Only the strings the preview shows; (strings, hit the size limit)."""
    found: dict[int, str] = {}
    if not wanted:
        return found, False
    last = max(wanted)
    budget = _Budget(MAX_SHEET_XML_BYTES)
    try:
        for index, item in enumerate(_iter_xml(archive, "xl/sharedStrings.xml", budget, "si")):
            if index in wanted:
                found[index] = _rich_text(item)
            if index >= last:
                break
    except _TooLarge:
        return found, True
    return found, False


def _xlsx_preview(path: Path) -> dict[str, Any]:
    with path.open("rb") as handle:
        if handle.read(4) == OLE_MAGIC:
            return _none(LOCKED_REASON)
    with zipfile.ZipFile(path) as archive:
        if any(info.flag_bits & ENCRYPTED_FLAG for info in archive.infolist()):
            return _none(LOCKED_REASON)
        meta = _Budget(MAX_META_XML_BYTES)
        sheets, date1904 = _workbook(archive, meta)
        date_styles = _date_styles(archive, meta)
        budget = _Budget(MAX_SHEET_XML_BYTES)
        grids: list[_Grid] = []
        truncated = len(sheets) > MAX_SHEETS
        for name, part in sheets[:MAX_SHEETS]:
            grid = _Grid(name)
            grids.append(grid)
            number = 0
            try:
                for row in _iter_xml(archive, part, budget, "row"):
                    number = int(row.get("r") or number + 1)
                    grid.add_row(row, number, date_styles, date1904)
            except _TooLarge:
                truncated = True
                break
        wanted = {v for grid in grids for v in grid.cells.values() if isinstance(v, int)}
        strings, strings_cut = _shared_strings(archive, wanted)
    result = []
    for grid in grids:
        cells = {key: strings.get(v, "") if isinstance(v, int) else v for key, v in grid.cells.items()}
        truncated = truncated or any(len(v) > MAX_CELL_CHARS for v in cells.values())
        cells = {key: v[:MAX_CELL_CHARS] for key, v in cells.items()}
        result.append(_sheet(grid.name, cells, grid.row_count, grid.column_count))
    return _sheets_preview(result, truncated or strings_cut)


# --- archives ---


class _Listing:
    def __init__(self):
        self.entries: list[dict[str, Any]] = []
        self.file_count = self.total_size = 0
        self.truncated = False

    def add(self, name: str, is_dir: bool, size: int) -> None:
        if not is_dir:
            self.file_count += 1
            self.total_size += size
        if len(self.entries) >= MAX_ENTRIES:
            self.truncated = True
            return
        self.entries.append({"path": name.rstrip("/"), "dir": is_dir, "size": 0 if is_dir else size})

    def preview(self, *, extractable: bool) -> dict[str, Any]:
        return {
            "type": "archive", "entries": self.entries, "file_count": self.file_count,
            "total_size": self.total_size, "truncated": self.truncated, "extractable": extractable,
        }


def _zip_preview(path: Path) -> dict[str, Any]:
    listing, readable = _Listing(), False
    with zipfile.ZipFile(path) as archive:
        for info in archive.infolist():
            listing.add(zip_entry_name(info), info.is_dir(), info.file_size)
            readable = readable or not (info.is_dir() or info.flag_bits & ENCRYPTED_FLAG)
    return listing.preview(extractable=readable)


def _tar_preview(path: Path, suffix: str) -> dict[str, Any]:
    listing = _Listing()
    try:
        with TAR_OPENERS[suffix](path, "rb") as raw, tarfile.open(
            fileobj=_CappedReader(raw, _Budget(MAX_TAR_BYTES)), mode="r|"
        ) as archive:
            for _ in range(MAX_TAR_ENTRIES):
                member = archive.next()
                if member is None:
                    break
                listing.add(member.name, member.isdir(), member.size)
                archive.members = []  # tarfile would otherwise keep every header
            else:
                listing.truncated = True
    except _TooLarge:
        listing.truncated = True
    return listing.preview(extractable=False)


def _archive_preview(path: Path, name: str, kind: str) -> dict[str, Any] | None:
    """None when the file is not an archive format handled here."""
    tar_suffix = next((s for s in TAR_OPENERS if name.endswith(s)), None)
    if tar_suffix:
        return _tar_preview(path, tar_suffix)
    if name.endswith(".zip") or (kind == "archive" and zipfile.is_zipfile(path)):
        return _zip_preview(path)
    return _none("Chưa đọc được định dạng nén này") if kind == "archive" else None


# --- entry point ---


def _blocks_preview(blocks: list[dict[str, Any]] | None) -> dict[str, Any]:
    if not blocks:
        return _none("Tệp chưa được đọc")
    shown: list[dict[str, str]] = []
    left = MAX_TEXT_BYTES
    for block in blocks:
        text = block.get("text") or ""
        if len(text) > left:
            shown.append({"type": "text", "text": "… (bản xem trước đã được cắt bớt)"})
            break
        left -= len(text)
        shown.append({"type": block.get("type") or "text", "text": text})
    return {"type": "blocks", "blocks": shown}


def _parsed_preview(path: Path, name: str, kind: str) -> dict[str, Any]:
    """Formats that have to be opened here; raises on damaged input."""
    suffix = Path(name).suffix.lower()
    if suffix in {".xlsx", ".xlsm"}:
        return _xlsx_preview(path)
    if suffix in {".csv", ".tsv"}:
        return _delimited_preview(path, name)
    if kind == "sheet":
        return _none("Chưa đọc được định dạng bảng tính này")
    archive = _archive_preview(path, name.lower(), kind)
    if archive is not None:
        return archive
    return _text_preview(path, name) or _none(NO_PREVIEW)


def preview_without_content(
    *, filename: str, mime_type: str, kind: str, blocks: list[dict[str, Any]] | None = None
) -> dict[str, Any] | None:
    """The preview when the file itself need not be opened (or downloaded from S3); None otherwise."""
    suffix = Path(filename).suffix.lower()
    # Metadata written before types were sniffed has no mime_type.
    if mime_type == "application/pdf" or (not mime_type and suffix == ".pdf"):
        return {"type": "pdf"}
    if suffix == ".pdf":
        return _none("Tệp PDF bị hỏng hoặc không đúng định dạng")
    if suffix != ".svg":  # SVG can run script, so it is only ever shown as source text
        if suffix in BITMAP_SUFFIXES:
            return {"type": "image"}
        if kind == "image":
            return _none("Trình duyệt không hiển thị được định dạng ảnh này")
        if kind in ("video", "audio"):
            return {"type": kind}
        if kind == "design":
            return _none(DESIGN_REASON)
    return _blocks_preview(blocks) if suffix == ".docx" else None


def build_preview(
    path: Path, *, filename: str, mime_type: str, kind: str, blocks: list[dict[str, Any]] | None = None
) -> dict[str, Any]:
    """The "type" field of a Preview and the fields that go with it."""
    known = preview_without_content(filename=filename, mime_type=mime_type, kind=kind, blocks=blocks)
    if known:
        return known
    name = Path(filename).name
    try:
        return _parsed_preview(path, name, kind)
    except (FileNotFoundError, PermissionError):
        raise  # a storage problem, not a bad file
    except Exception:
        # Damaged input makes the zip, tar, XML and CSV readers raise many unrelated types.
        logger.warning("preview_failed", extra={"file_name": name}, exc_info=True)
        return _none("Không đọc được nội dung: tệp bị hỏng hoặc được đặt mật khẩu")
