"""Chunkers that follow document structure: headings for Markdown/HTML, symbols for source code."""

import re

from memory_lab.core.models import Chunk, NormalizedDocument
from memory_lab.documents.chunkers.sizes import Ruler
from memory_lab.documents.chunkers.strategies import make_chunk, normalized_text, span_chunk, split_range
from memory_lab.documents.parsers.text import element_type

SECTION_DEPTH = 3  # H1-H3 start a section; deeper headings stay inside it
MAX_CODE_FACTOR = 3  # a code block up to 3x chunk_size is kept whole


def _check_sizes(size: int, overlap: int) -> None:
    if overlap >= size:
        raise ValueError("overlap must be smaller than chunk_size")


class HeadingChunker:
    """One chunk per section: small sections are merged, long ones split, tables kept on their own."""

    def __init__(self, size: int, overlap: int, unit: str = "chars"):
        _check_sizes(size, overlap)
        self.size, self.overlap, self.unit = size, overlap, unit

    def chunk(self, document: NormalizedDocument, artifact: dict, run_id: str) -> list[Chunk]:
        text, spans = normalized_text(document)
        ruler = Ruler(text, self.unit)
        pieces: list[tuple[int, int, str]] = []  # start, end, prefix
        current: list = []  # block spans of the chunk being built

        def flush() -> None:
            if not current:
                return
            start, end = current[0].start, current[-1].end
            is_code = element_type(current[-1].block.type) == "code"
            if ruler.length(start, end) <= self.size * (MAX_CODE_FACTOR if is_code else 1):
                pieces.append((start, end, ""))
            else:
                pieces.extend((s, e, "") for s, e in split_range(text, start, end, self.size, self.overlap, ruler))
            current.clear()

        for span in spans:
            kind = element_type(span.block.type)
            only_headings = all(element_type(s.block.type) == "heading" for s in current)
            if kind == "table":
                if not only_headings:
                    flush()
                pieces.extend(self._table(text, ruler, current[0].start if current else span.start, span.start, span.end))
                current.clear()
                continue
            if current and not only_headings:
                length = ruler.length(current[0].start, current[-1].end)
                same_section = (
                    current[-1].block.heading_hierarchy[:SECTION_DEPTH] == span.block.heading_hierarchy[:SECTION_DEPTH]
                )
                if ruler.length(current[0].start, span.end) > self.size or (not same_section and length >= self.size // 4):
                    flush()
            current.append(span)
        flush()
        return [
            span_chunk(document, run_id, i, text, spans, start, end, prefix=prefix)
            for i, (start, end, prefix) in enumerate(p for p in pieces if text[p[0]:p[1]].strip())
        ]

    def _table(self, text: str, ruler: Ruler, start: int, table_start: int, end: int) -> list[tuple[int, int, str]]:
        """The whole table, or groups of rows that each repeat the header."""
        if ruler.length(start, end) <= self.size:
            return [(start, end, "")]
        lines = text[table_start:end].rstrip("\n").splitlines(keepends=True)
        header = "".join(lines[:2])
        header_size = ruler.length(table_start, table_start + len(header))
        pieces: list[tuple[int, int, str]] = []
        piece_start, pos = start, table_start + len(header)
        for line in lines[2:]:
            prefix_size = header_size if pieces else 0
            if pos > table_start + len(header) and ruler.length(piece_start, pos + len(line)) + prefix_size > self.size:
                pieces.append((piece_start, pos, header if pieces else ""))
                piece_start = pos
            pos += len(line)
        pieces.append((piece_start, pos, header if pieces else ""))
        return pieces


_NAME = r"(?P<name>[A-Za-z_$][\w$]*)"
_JS = (
    r"(?:export\s+)?(?:default\s+)?(?:declare\s+)?(?:abstract\s+)?"
    rf"(?:(?:async\s+)?function\*?\s+|class\s+|interface\s+|type\s+|enum\s+|(?:const|let|var)\s+(?=[\w$]+[^=]*=\s*(?:async\s*)?(?:\(|function|[\w$]+\s*=>))){_NAME}"
)
SYMBOLS = {
    "python": re.compile(rf"(?:async\s+)?(?:def|class)\s+{_NAME}"),
    "javascript": re.compile(_JS),
    "typescript": re.compile(_JS),
    "go": re.compile(rf"(?:func\s+(?:\([^)]*\)\s*)?|type\s+){_NAME}"),
    "rust": re.compile(
        rf"(?:pub(?:\([^)]*\))?\s+)?(?:async\s+|unsafe\s+|const\s+)*(?:fn|struct|enum|trait|mod|impl(?:<[^>]*>)?)\s+{_NAME}"
    ),
    "java": re.compile(
        rf"(?:(?:public|protected|private|static|final|abstract|sealed)\s+)*(?:class|interface|enum|record)\s+{_NAME}"
    ),
}
_LEADING = re.compile(r"\s*(?:@|#|//|/\*|\*)")  # decorators, attributes and comments above a definition


class CodeChunker:
    """Top-level functions and classes found by regex; oversized ones are split on blank lines."""

    def __init__(self, size: int, overlap: int, unit: str = "chars"):
        _check_sizes(size, overlap)
        self.size, self.overlap, self.unit = size, overlap, unit

    def _segments(
        self, lines: list[str], offsets: list[int], ruler: Ruler, language: str | None
    ) -> list[tuple[int, int, list[str]]]:
        """(first line, end line, symbols) of each definition, with small neighbours merged."""
        pattern = SYMBOLS.get(language or "")
        starts: list[tuple[int, list[str]]] = [(0, [])]
        for i, line in enumerate(lines):
            match = pattern.match(line) if pattern else None
            if not match:
                continue
            first = i
            while first > starts[-1][0] and _LEADING.match(lines[first - 1]):
                first -= 1
            if first == starts[-1][0]:
                starts[-1][1].append(match["name"])
            else:
                starts.append((first, [match["name"]]))
        merged: list[tuple[int, int, list[str]]] = []
        for (first, names), end in zip(starts, [s[0] for s in starts[1:]] + [len(lines)], strict=True):
            if merged:
                previous = merged[-1]
                start = offsets[previous[0]]
                if (
                    ruler.length(start, offsets[previous[1]]) < self.size // 4
                    and ruler.length(start, offsets[end]) <= self.size
                ):
                    merged[-1] = (previous[0], end, previous[2] + names)
                    continue
            merged.append((first, end, names))
        return merged

    def _split(
        self, lines: list[str], offsets: list[int], ruler: Ruler, first: int, end: int
    ) -> list[tuple[int, int]]:
        parts: list[tuple[int, int]] = []
        while first < end:
            stop = first + 1
            while stop < end and ruler.length(offsets[first], offsets[stop + 1]) <= self.size:
                stop += 1
            if stop < end:
                middle = first + (stop - first) // 2
                stop = next((i for i in range(stop, middle, -1) if not lines[i - 1].strip()), stop)
            parts.append((first, stop))
            first = stop
        return parts

    def chunk(self, document: NormalizedDocument, artifact: dict, run_id: str) -> list[Chunk]:
        chunks: list[Chunk] = []
        offset = 0
        for block in document.blocks:
            lines = block.text.splitlines(keepends=True)
            starts = [0]
            for line in lines:
                starts.append(starts[-1] + len(line))
            ruler = Ruler(block.text, self.unit)
            for seg_first, seg_end, names in self._segments(lines, starts, ruler, block.language):
                for first, end in self._split(lines, starts, ruler, seg_first, seg_end):
                    while first < end and not lines[first].strip():
                        first += 1
                    while end > first and not lines[end - 1].strip():
                        end -= 1
                    if first == end:
                        continue
                    body = "".join(lines[first:end]).rstrip("\n")  # keep indentation
                    chunks.append(
                        make_chunk(
                            document, run_id, len(chunks), body, [block.id],
                            char_start=offset + starts[first], char_end=offset + starts[first] + len(body),
                            line_start=first + 1, line_end=end, symbol=", ".join(names) or None,
                        )
                    )
            offset += len(block.text) + 2
        return chunks
