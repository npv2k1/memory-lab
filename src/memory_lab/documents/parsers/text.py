"""Block splitting for plain text formats: TXT by paragraph, Markdown by structure, code as one block."""

import re

from memory_lab.core.models import Block

_HEADING = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.+?)[ \t]*#*[ \t]*$")
_FENCE = re.compile(r"^\s*(`{3,}|~{3,})\s*([\w+#.-]*)")
_LIST_ITEM = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s")


def element_type(block_type: str) -> str:
    """Map parser labels (e.g. Docling's ``DocItemLabel.LIST_ITEM``) to a chunk element type."""
    kind = block_type.lower()
    if "heading" in kind or "title" in kind or "section_header" in kind:
        return "heading"
    return next((name for name in ("table", "code", "list", "caption") if name in kind), "text")


class HeadingStack:
    """Current heading path; a heading replaces every heading of the same or a deeper level."""

    def __init__(self) -> None:
        self._items: list[tuple[int, str]] = []

    def push(self, level: int, title: str) -> None:
        self._items = [item for item in self._items if item[0] < level] + [(level, title)]

    @property
    def path(self) -> list[str]:
        return [title for _level, title in self._items]


def _paragraph_type(lines: list[str]) -> str:
    if len(lines) > 1 and all("|" in line for line in lines) and re.fullmatch(r"[\s|:-]+", lines[1]):
        return "table"
    return "list" if _LIST_ITEM.match(lines[0]) else "text"


def markdown_blocks(text: str) -> list[Block]:
    blocks: list[Block] = []
    headings = HeadingStack()
    pending: list[str] = []

    def add(lines: list[str], kind: str, language: str | None = None) -> None:
        if any(line.strip() for line in lines):
            blocks.append(
                Block(
                    id=f"text:{len(blocks)}", text="\n".join(lines), type=kind,
                    heading_hierarchy=headings.path, language=language,
                )
            )

    def flush() -> None:
        if pending:
            add(pending, _paragraph_type(pending))
            pending.clear()

    fence: re.Match | None = None
    fenced: list[str] = []
    for line in text.splitlines():
        marker = _FENCE.match(line)
        if fence:
            fenced.append(line)
            if marker and not marker[2] and marker[1].startswith(fence[1]):
                add(fenced, "code", fence[2].lower() or None)
                fence, fenced = None, []
        elif marker:
            flush()
            fence, fenced = marker, [line]
        elif heading := _HEADING.match(line):
            flush()
            headings.push(len(heading[1]), heading[2])
            add([line], "heading")
        elif line.strip():
            pending.append(line)
        else:
            flush()
    flush()
    if fence:  # unclosed fence runs to the end of the file
        add(fenced, "code", fence[2].lower() or None)
    return blocks


def plain_blocks(text: str) -> list[Block]:
    return [Block(id=f"text:{i}", text=part) for i, part in enumerate(text.split("\n\n")) if part.strip()]


def code_blocks(text: str, language: str) -> list[Block]:
    return [Block(id="text:0", text=text, type="code", language=language)] if text.strip() else []
