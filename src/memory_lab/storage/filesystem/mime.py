"""File type from content first, then extension. The client's Content-Type is not trusted."""

from pathlib import Path

CODE_LANGUAGES = {
    ".py": "python", ".js": "javascript", ".jsx": "javascript", ".ts": "typescript", ".tsx": "typescript",
    ".go": "go", ".rs": "rust", ".java": "java",
}
TEXT_MIME = {".md": "text/markdown", ".txt": "text/plain", ".html": "text/html"}
SUPPORTED_SUFFIXES = {".pdf", ".docx", *TEXT_MIME, *CODE_LANGUAGES}
DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


def sniff_mime(filename: str, content: bytes) -> str:
    suffix = Path(filename).suffix.lower()
    if content.startswith(b"%PDF-"):
        return "application/pdf"
    if content.startswith(b"PK\x03\x04"):
        return DOCX_MIME if suffix == ".docx" else "application/zip"
    if b"\x00" in content[:8192] or suffix in {".pdf", ".docx"}:
        return "application/octet-stream"
    return f"text/x-{CODE_LANGUAGES[suffix]}" if suffix in CODE_LANGUAGES else TEXT_MIME.get(suffix, "text/plain")
