from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
import threading
from typing import Any
from memory_lab.core.models import Block, ParsedDocument
from memory_lab.documents.parsers.text import HeadingStack, code_blocks, element_type, markdown_blocks, plain_blocks
from memory_lab.storage.filesystem.mime import CODE_LANGUAGES

_CONVERTER_LOCK = threading.Lock()
_CACHED_CONVERTER: Any = None


def _get_docling_converter() -> Any:
    global _CACHED_CONVERTER
    with _CONVERTER_LOCK:
        if _CACHED_CONVERTER is None:
            try:
                from docling.document_converter import DocumentConverter
            except ModuleNotFoundError as exc:
                raise RuntimeError(
                    "Máy chủ chưa cài Docling nên không đọc được loại tệp này (uv sync --extra docling)"
                ) from exc
            _CACHED_CONVERTER = DocumentConverter()
        return _CACHED_CONVERTER


def _resolve_docling_ref(parsed: Any, cref: str) -> Any | None:
    if hasattr(parsed, "resolve"):
        try:
            return parsed.resolve(cref)
        except Exception:
            pass
    # Fallback manual resolution for #/texts/N, #/groups/N, #/tables/N
    if isinstance(cref, str) and cref.startswith("#/"):
        parts = cref[2:].split("/")
        if len(parts) == 2 and parts[1].isdigit():
            collection = getattr(parsed, parts[0], None)
            idx = int(parts[1])
            if isinstance(collection, list) and 0 <= idx < len(collection):
                return collection[idx]
    return None


def _collect_children_text(parsed: Any, item: Any, visited: set[str]) -> tuple[str, set[str]]:
    parts: list[str] = []
    consumed: set[str] = set()
    for child_ref in getattr(item, "children", None) or []:
        cref = getattr(child_ref, "cref", None)
        if not cref or cref in visited:
            continue
        visited.add(cref)
        child = _resolve_docling_ref(parsed, cref)
        if child is None:
            continue
        child_kind = str(getattr(child, "label", "text")).lower()
        # Only fold inline/text/code child nodes into parent container; keep nested tables/headings separate
        if "table" in child_kind or element_type(child_kind) == "heading":
            continue
        child_text = (getattr(child, "text", "") or "").strip()
        if child_text:
            parts.append(child_text)
            consumed.add(cref)
        nested_text, nested_consumed = _collect_children_text(parsed, child, visited)
        if nested_text:
            parts.append(nested_text)
            consumed.add(cref)
            consumed.update(nested_consumed)
    return " ".join(parts).strip(), consumed


class TextParser:
    version = "2"

    def parse(self, path: Path) -> ParsedDocument:
        suffix = path.suffix.lower()
        if suffix not in {".txt", ".md", *CODE_LANGUAGES}:
            raise ValueError("Text parser only supports UTF-8 TXT, Markdown and source code")
        text = path.read_text(encoding="utf-8")
        if suffix == ".md":
            return ParsedDocument(blocks=markdown_blocks(text))
        if suffix in CODE_LANGUAGES:
            return ParsedDocument(blocks=code_blocks(text, CODE_LANGUAGES[suffix]))
        return ParsedDocument(blocks=plain_blocks(text))


class DoclingParser:
    @property
    def version(self) -> str:
        try:
            return version("docling")
        except PackageNotFoundError:
            return "not-installed"  # parse() then fails as a run, so the document shows why

    def parse(self, path: Path) -> ParsedDocument:
        parsed = _get_docling_converter().convert(path).document
        blocks: list[Block] = []
        headings = HeadingStack()
        consumed_inline_refs: set[str] = set()

        for item, level in parsed.iterate_items():
            ref = getattr(item, "self_ref", "")
            if ref and ref in consumed_inline_refs:
                continue

            kind = str(getattr(item, "label", "text"))
            text = (getattr(item, "text", "") or "").strip()
            if "table" in kind.lower():
                text = item.export_to_markdown(doc=parsed)
            elif not (text and element_type(kind) == "heading"):  # Docling's HTML backend nests a section under its heading
                # Merge inline children (e.g., inline code inside Markdown list_item/paragraph)
                # so parent blocks are never dropped and inline tokens are not fragmented into separate blocks.
                child_text, child_refs = _collect_children_text(parsed, item, {ref} if ref else set())
                if child_text:
                    text = f"{text} {child_text}".strip() if text else child_text
                    consumed_inline_refs.update(child_refs)

            if not text:
                continue
            if element_type(kind) == "heading":
                # Section headers carry their own level; `level` is only the depth in the item tree.
                headings.push(0 if "title" in kind.lower() else getattr(item, "level", level), text)
            provenance = item.prov[0] if getattr(item, "prov", []) else None
            blocks.append(
                Block(
                    id=ref,
                    text=text,
                    type=kind,
                    heading_hierarchy=headings.path,
                    page=provenance.page_no if provenance else None,
                    bbox=provenance.bbox.model_dump(mode="json") if provenance else None,
                )
            )
        return ParsedDocument(blocks=blocks, artifact=parsed.export_to_dict())
