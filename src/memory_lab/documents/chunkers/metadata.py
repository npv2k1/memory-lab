"""Metadata shared by every chunker, derived from the blocks a chunk came from (#34)."""

import hashlib
import os
from pathlib import Path
from typing import Any

from memory_lab.core.models import Block, Chunk, Document
from memory_lab.documents.chunkers.sizes import count_tokens
from memory_lab.documents.parsers.text import element_type


def document_title(filename: str, blocks: list[Block]) -> str:
    heading = next((b.text for b in blocks if element_type(b.type) == "heading"), "")
    return heading.lstrip("# ").strip()[:200] or Path(filename).stem


def annotate_chunks(
    chunks: list[Chunk], document: Document, blocks: list[Block], **run_metadata: Any
) -> list[Chunk]:
    by_id = {block.id: block for block in blocks}
    shared = {
        "chunk_count": len(chunks),
        "filename": document.filename,
        "title": document_title(document.filename, blocks),
        "bank_id": document.bank_id,
        "mime_type": document.mime_type,
        "tags": document.tags,
        "source": document.source,
        "source_uri": document.source_uri,
        "created_at": document.created_at,
        **run_metadata,
    }
    annotated = []
    for index, chunk in enumerate(chunks):
        refs = [by_id[ref] for ref in chunk.block_ids if ref in by_id]
        pages = [block.page for block in refs if block.page is not None]
        paths = [block.heading_hierarchy for block in refs if block.heading_hierarchy]
        kinds = {element_type(block.type) for block in refs} - {"heading"}
        annotated.append(
            chunk.model_copy(
                update={
                    **shared,
                    "chunk_index": index,
                    "text_sha256": hashlib.sha256(chunk.text.encode()).hexdigest(),
                    "token_count": count_tokens(chunk.text),
                    "page_start": min(pages, default=None),
                    "page_end": max(pages, default=None),
                    # A chunk that merges sections gets their common parent, else its first section.
                    "heading_path": os.path.commonprefix(paths) or (paths[0] if paths else []),
                    "element_type": kinds.pop() if len(kinds) == 1 else "text",
                    "language": next((block.language for block in refs if block.language), None),
                }
            )
        )
    return annotated


def embedding_text(chunk: Chunk) -> str:
    """Chunk text with ``title > heading path`` in front, leaving out what the text already says."""
    parts = [p for p in dict.fromkeys([chunk.title, *chunk.heading_path]) if p and p not in chunk.text]
    return f"{' > '.join(parts)}\n\n{chunk.text}" if parts else chunk.text
