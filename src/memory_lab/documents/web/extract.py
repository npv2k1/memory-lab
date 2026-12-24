"""Turn a fetched page into a file the pipeline can process, plus the links on it."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import PurePosixPath
from urllib.parse import unquote, urljoin, urlsplit

from memory_lab.documents.web.fetcher import FetchResult
from memory_lab.documents.web.sources import normalize_url

try:
    import trafilatura
except ImportError:  # optional extra "web"
    trafilatura = None

MAX_LINKS = 300
SUFFIXES = {"application/pdf": ".pdf", "text/markdown": ".md", "text/plain": ".txt", "text/html": ".html"}
# Never one of the accepted content types, so not worth a request.
SKIPPED_SUFFIXES = {
    ".7z", ".avi", ".bmp", ".css", ".dmg", ".doc", ".docx", ".exe", ".gif", ".gz", ".ico", ".jpeg", ".jpg", ".js",
    ".json", ".mov", ".mp3", ".mp4", ".png", ".ppt", ".pptx", ".rar", ".rss", ".svg", ".tar", ".tgz", ".wav",
    ".webm", ".webp", ".woff", ".woff2", ".xls", ".xlsx", ".xml", ".zip",
}


@dataclass
class ExtractedPage:
    filename: str
    content: bytes
    title: str = ""
    links: list[str] = field(default_factory=list)


class _PageParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.base = ""
        self.hrefs: list[str] = []
        self.title = ""
        self._in_title = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        href = dict(attrs).get("href")
        if tag == "a" and href:
            self.hrefs.append(href)
        elif tag == "base" and href and not self.base:
            self.base = href
        elif tag == "title" and not self.title:
            self._in_title = True

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self._in_title = False

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title += data


def _links(parser: _PageParser, page_url: str) -> list[str]:
    """Pages of the same host this page links to."""
    host = urlsplit(page_url).netloc
    base = urljoin(page_url, parser.base)
    links: dict[str, None] = {}
    for href in parser.hrefs:
        try:
            url = normalize_url(urljoin(base, href))
        except ValueError:  # mailto:, javascript:, malformed
            continue
        parts = urlsplit(url)
        if parts.netloc == host and PurePosixPath(parts.path).suffix.lower() not in SKIPPED_SUFFIXES:
            links[url] = None
    return list(links)[:MAX_LINKS]


def _filename(url: str, suffix: str) -> str:
    parts = urlsplit(url)
    name = unquote(parts.path).rstrip("/").rsplit("/", 1)[-1]
    if PurePosixPath(name).suffix.lower() in {*SUFFIXES.values(), ".htm", ".php", ".aspx"}:
        name = PurePosixPath(name).stem
    name = re.sub(r"[^\w.\- ]+", "_", name).strip("._ ")[:80]
    return f"{name or parts.hostname}{suffix}"


def _decode(page: FetchResult) -> str:
    try:
        return page.content.decode(page.charset or "utf-8", "replace")
    except LookupError:  # unknown charset name
        return page.content.decode("utf-8", "replace")


def extract(page: FetchResult) -> ExtractedPage:
    suffix = SUFFIXES[page.content_type]
    if page.content_type == "application/pdf":
        return ExtractedPage(_filename(page.url, suffix), page.content)
    text = _decode(page)
    if page.content_type != "text/html":
        return ExtractedPage(_filename(page.url, suffix), text.encode())

    parser = _PageParser()
    parser.feed(text)
    title = " ".join(parser.title.split())[:200]
    links = _links(parser, page.url)
    markdown = trafilatura.extract(
        text, url=page.url, output_format="markdown", include_tables=True, include_formatting=True, include_comments=False
    ) if trafilatura else None
    if not markdown:  # no trafilatura, or it found no main content: Docling reads the whole page
        return ExtractedPage(_filename(page.url, ".html"), text.encode(), title, links)
    if title and not re.search(r"^# ", markdown, re.MULTILINE):
        markdown = f"# {title}\n\n{markdown}"
    return ExtractedPage(_filename(page.url, ".md"), markdown.encode(), title, links)
