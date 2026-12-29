"""File type from content first, then extension. The client's Content-Type is not trusted."""

import re
import unicodedata
from pathlib import Path
from typing import Literal

from memory_lab.core.models import Document

Kind = Literal["document", "code", "image", "video", "audio", "sheet", "archive", "design", "other"]

CODE_LANGUAGES = {
    ".py": "python", ".js": "javascript", ".jsx": "javascript", ".ts": "typescript", ".tsx": "typescript",
    ".go": "go", ".rs": "rust", ".java": "java",
}
# Plain-text types that are not listed here are served as text/plain, which a browser never runs.
TEXT_MIME = {
    ".md": "text/markdown", ".txt": "text/plain", ".html": "text/html", ".htm": "text/html",
    ".csv": "text/csv", ".tsv": "text/tab-separated-values",
}
# What the pipeline can read; every other file is only stored.
INDEXABLE_SUFFIXES = {".pdf", ".docx", ".md", ".txt", ".html", *CODE_LANGUAGES}
# Images the Apple parser reads, when swift-ml is configured.
READABLE_IMAGES = {
    "image/png", "image/jpeg", "image/heic", "image/tiff", "image/webp", "image/gif", "image/bmp", "image/avif",
}
DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
OCTET_STREAM = "application/octet-stream"
MAX_FILENAME = 255

# Formats that are zip files inside.
ZIP_MIME = {
    ".docx": DOCX_MIME,
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".odt": "application/vnd.oasis.opendocument.text",
    ".ods": "application/vnd.oasis.opendocument.spreadsheet",
    ".odp": "application/vnd.oasis.opendocument.presentation",
    ".epub": "application/epub+zip",
}
MAGIC = (
    (b"%PDF-", "application/pdf"),
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
    (b"II*\x00", "image/tiff"),
    (b"MM\x00*", "image/tiff"),
    (b"\x00\x00\x01\x00", "image/x-icon"),
    (b"8BPS", "image/vnd.adobe.photoshop"),
    (b"fLaC", "audio/flac"),
    (b"\x1f\x8b", "application/gzip"),
    (b"\xfd7zXZ\x00", "application/x-xz"),
    (b"7z\xbc\xaf\x27\x1c", "application/x-7z-compressed"),
    (b"Rar!\x1a\x07", "application/vnd.rar"),
)
# Binary formats without a reliable signature.
BINARY_MIME = {
    ".mp3": "audio/mpeg", ".aac": "audio/aac", ".mov": "video/quicktime", ".mpg": "video/mpeg",
    ".mpeg": "video/mpeg",
}
INLINE_IMAGES = {
    "image/png", "image/jpeg", "image/gif", "image/webp", "image/bmp", "image/avif", "image/x-icon",
}

KIND_SUFFIXES: dict[Kind, set[str]] = {
    "design": {".fig", ".sketch", ".psd", ".ai", ".xd"},
    "sheet": {".csv", ".tsv", ".xlsx", ".xls", ".xlsm", ".ods"},
    "archive": {".zip", ".tar", ".gz", ".tgz", ".bz2", ".xz", ".7z", ".rar"},
    "code": {
        *CODE_LANGUAGES, ".json", ".yaml", ".yml", ".toml", ".ini", ".sh", ".bash", ".sql", ".css", ".scss",
        ".xml", ".c", ".h", ".cpp", ".hpp", ".cs", ".rb", ".php", ".swift", ".kt", ".scala", ".lua", ".r",
        ".vue", ".svelte",
    },
    "document": {
        ".pdf", ".docx", ".doc", ".md", ".txt", ".html", ".htm", ".rtf", ".odt", ".pptx", ".ppt", ".odp", ".epub",
    },
    "image": {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".tif", ".tiff", ".heic", ".avif", ".svg", ".ico"},
    "video": {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v", ".mpg", ".mpeg"},
    "audio": {".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg", ".opus"},
}
_EXTENSION = re.compile(r"\.[0-9]*[A-Za-z][A-Za-z0-9]{0,15}")  # ".7z" yes; ".2" of "Bản 1.2" no
_BIDI = set("\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069")  # make "exe.pdf" read as "fdp.exe"


def extension_of(filename: str) -> str:
    """The suffix with its dot, or "" when the name has none that looks like a file type."""
    suffix = Path(filename).suffix
    return suffix if _EXTENSION.fullmatch(suffix) else ""


def clean_filename(filename: str) -> str:
    """The last path part without control characters, at most 255 long; "" when nothing is left."""
    name = filename.replace("\\", "/").rsplit("/", 1)[-1]
    name = "".join(c for c in name if c not in _BIDI and unicodedata.category(c) not in ("Cc", "Cs")).strip()
    if name in (".", ".."):
        return ""
    if len(name) <= MAX_FILENAME:
        return name
    extension = extension_of(name)
    return name[: MAX_FILENAME - len(extension)] + extension


def _container_mime(suffix: str, content: bytes) -> str | None:
    """Formats whose signature is shared by several types."""
    if content.startswith((b"PK\x03\x04", b"PK\x05\x06")):
        return ZIP_MIME.get(suffix, "application/zip")
    if content.startswith(b"RIFF"):
        return {b"WEBP": "image/webp", b"WAVE": "audio/wav", b"AVI ": "video/x-msvideo"}.get(content[8:12])
    if content[:1] == b"\x00" and content[4:8] == b"ftyp":  # the first byte of the box size
        brand = content[8:12]
        if brand in (b"heic", b"heix", b"mif1"):
            return "image/heic"
        if brand == b"avif":
            return "image/avif"
        if brand == b"qt  ":
            return "video/quicktime"
        return "audio/mp4" if brand == b"M4A " or suffix == ".m4a" else "video/mp4"
    if content.startswith(b"\x1a\x45\xdf\xa3"):  # Matroska and WebM
        return "video/webm" if suffix == ".webm" else "video/x-matroska"
    if content.startswith(b"OggS\x00"):
        return "video/ogg" if suffix == ".ogv" else "audio/ogg"
    id3_tag = content.startswith((b"ID3\x02\x00", b"ID3\x03\x00", b"ID3\x04\x00"))
    if id3_tag or (suffix == ".mp3" and content.startswith((b"\xff\xfb", b"\xff\xf3", b"\xff\xf2"))):
        return "audio/mpeg"
    if content.startswith(b"BZh") and suffix in (".bz2", ".tbz2"):
        return "application/x-bzip2"
    if content.startswith(b"BM") and suffix == ".bmp":
        return "image/bmp"
    if content[257:262] == b"ustar" and b"\x00" in content[:512]:
        return "application/x-tar"
    return None


def _is_binary(content: bytes) -> bool:
    sample = content[:8192]
    if b"\x00" in sample:
        return True
    controls = sum(byte < 32 and byte not in (9, 10, 12, 13, 27) for byte in sample)
    return controls > len(sample) // 20


def sniff_mime(filename: str, content: bytes) -> str:
    suffix = extension_of(filename).lower()
    signature = next((mime for magic, mime in MAGIC if content.startswith(magic)), None)
    if found := signature or _container_mime(suffix, content):
        return found
    if _is_binary(content):
        return BINARY_MIME.get(suffix, OCTET_STREAM)
    if suffix in (".pdf", ".docx"):  # named like one, but is not
        return OCTET_STREAM
    if suffix == ".svg":
        return "image/svg+xml"
    return f"text/x-{CODE_LANGUAGES[suffix]}" if suffix in CODE_LANGUAGES else TEXT_MIME.get(suffix, "text/plain")


def file_kind(filename: str, mime_type: str) -> Kind:
    suffix = extension_of(filename).lower()
    if suffix in KIND_SUFFIXES["design"]:  # a .psd has an image type, an .ai a PDF one
        return "design"
    media = mime_type.split("/", 1)[0]
    if media in ("image", "video", "audio"):
        return media  # type: ignore[return-value]
    if found := next((kind for kind, suffixes in KIND_SUFFIXES.items() if suffix in suffixes), None):
        return found
    return "document" if media == "text" or mime_type == "application/pdf" else "other"


def is_indexable(document: Document, max_index_bytes: int, *, images: bool = False) -> bool:
    """Whether the pipeline can read this file; the others are only stored.

    ``images`` says that swift-ml is configured, so images can be read too.
    """
    suffix = extension_of(document.filename).lower()
    if (document.size_bytes or 0) > max_index_bytes:
        return False
    if images and document.mime_type in READABLE_IMAGES:
        return True
    if suffix not in INDEXABLE_SUFFIXES:
        return False
    # PDF and DOCX are judged by their parser; the others must be text.
    return suffix in (".pdf", ".docx") or document.mime_type != OCTET_STREAM


def is_inline(mime_type: str) -> bool:
    """Whether a browser may open the file on this origin. HTML and SVG can run scripts, so never those."""
    if mime_type == "application/pdf" or mime_type in INLINE_IMAGES:
        return True
    if mime_type.startswith(("video/", "audio/")):
        return True
    return mime_type.startswith("text/") and mime_type != "text/html"
