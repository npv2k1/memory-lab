import pytest
from qdrant_client import QdrantClient

from memory_lab.core.models import Block, NormalizedDocument, PipelineConfig
from memory_lab.documents.chunkers.metadata import embedding_text
from memory_lab.documents.chunkers.service import resolve_auto
from memory_lab.documents.chunkers.structure import CodeChunker, HeadingChunker
from memory_lab.documents.parsers.text import markdown_blocks
from memory_lab.documents.pipeline.service import DocumentPipeline
from memory_lab.storage.filesystem.store import FileStore
from memory_lab.storage.qdrant.index import QdrantIndex
from tests.test_blob_storage import Embeddings

AUTO = PipelineConfig(parser="auto", chunker="auto", contextual_header=True)

MARKDOWN = """# Sổ tay

Mở đầu.

## Cài đặt

Chạy lệnh sau:

```bash
# not a heading

docker compose up
```

## Bảng giá

| Gói | Giá |
|---|---|
| A | 1 |
| B | 2 |

## Kết

Hết.
"""


def normalized(blocks):
    return NormalizedDocument(document_id="d", version="v", blocks=blocks)


@pytest.mark.parametrize(
    ("filename", "expected"),
    [("a.md", ("text", "heading")), ("a.html", ("docling", "heading")), ("a.pdf", ("docling", "hybrid")),
     ("a.docx", ("docling", "hybrid")), ("a.txt", ("text", "fixed")), ("a.PY", ("text", "code"))],
)
def test_auto_picks_parser_and_chunker_by_file_type(filename, expected):
    config = resolve_auto(AUTO, filename)
    assert (config.parser, config.chunker) == expected


def test_explicit_choice_is_kept():
    config = resolve_auto(PipelineConfig(parser="text", chunker="fixed"), "a.md")
    assert (config.parser, config.chunker) == ("text", "fixed")


def test_markdown_blocks_know_headings_fences_and_tables():
    blocks = markdown_blocks(MARKDOWN)
    code = next(b for b in blocks if b.type == "code")
    assert "# not a heading" in code.text and code.language == "bash"
    assert code.heading_hierarchy == ["Sổ tay", "Cài đặt"]
    assert next(b for b in blocks if b.type == "table").heading_hierarchy == ["Sổ tay", "Bảng giá"]


def test_heading_chunker_keeps_fences_whole_and_tables_alone():
    chunks = HeadingChunker(120, 10).chunk(normalized(markdown_blocks(MARKDOWN)), {}, "run")
    fenced = [c for c in chunks if "```" in c.text]
    assert len(fenced) == 1 and fenced[0].text.count("```") == 2
    table = next(c for c in chunks if "| A | 1 |" in c.text)
    assert table.text.startswith("## Bảng giá") and "Hết" not in table.text


def test_heading_chunker_splits_long_sections_and_repeats_table_header():
    rows = "\n".join(f"| row{i} | {i} |" for i in range(40))
    text = f"# T\n\n{'Một câu khá dài. ' * 40}\n\n| K | V |\n|---|---|\n{rows}\n"
    chunks = HeadingChunker(200, 20).chunk(normalized(markdown_blocks(text)), {}, "run")
    tables = [c for c in chunks if "| row" in c.text]
    assert len(tables) > 1 and all("| K | V |" in c.text for c in tables)
    assert all(len(c.text) <= 200 for c in chunks)
    assert sum(c.text.count("| row") for c in tables) == 40


def test_code_chunker_follows_symbols_and_line_numbers():
    body = "\n".join(f"    x{i} = {i}  # padding padding" for i in range(8))
    source = f"import os\n\n\n@cache\ndef first():\n{body}\n\n\n\nclass Second:\n    def run(self):\n    {body}\n"
    block = Block(id="text:0", text=source, type="code", language="python")
    chunks = CodeChunker(400, 0).chunk(normalized([block]), {}, "run")
    assert [c.symbol for c in chunks] == ["first", "Second"]
    lines = source.splitlines()
    for chunk in chunks:
        assert chunk.text == "\n".join(lines[chunk.line_start - 1:chunk.line_end])
        assert source[chunk.char_start:chunk.char_end] == chunk.text


def test_code_chunker_splits_oversized_symbols():
    source = "def big():\n" + "\n".join(f"    step_{i}()\n" for i in range(60))
    chunks = CodeChunker(200, 0).chunk(
        normalized([Block(id="b", text=source, type="code", language="python")]), {}, "run"
    )
    assert len(chunks) > 3 and all(len(c.text) <= 200 and c.symbol == "big" for c in chunks)
    assert "".join(c.text for c in chunks).count("step_") == 60


@pytest.fixture
def pipeline(tmp_path):
    client = QdrantClient(":memory:")
    yield DocumentPipeline(FileStore(tmp_path), Embeddings(), QdrantIndex(client, "t"), "e", tenant_id="acme")
    client.close()


def test_chunk_metadata_filters_and_contextual_header(pipeline):
    md = pipeline.store.ingest("so-tay.md", MARKDOWN.encode(), tags=["ops"], bank_id="work")
    py = pipeline.store.ingest("tool.py", b"def tool():\n    return 'garage'\n")
    for doc in (md, py):
        pipeline.process(doc.id, doc.version, AUTO)

    chunk = next(h.chunk for h in pipeline.search("docker", 10, mode="sparse"))
    assert (chunk.tenant_id, chunk.bank_id, chunk.filename, chunk.title) == ("acme", "work", "so-tay.md", "Sổ tay")
    assert (chunk.mime_type, chunk.tags, chunk.chunker, chunk.parser) == ("text/markdown", ["ops"], "heading", "text")
    assert chunk.chunk_index is not None and chunk.chunk_count and chunk.token_count and chunk.text_sha256
    assert chunk.embedding_model == "fixture"
    assert embedding_text(chunk) in pipeline.embedding.texts

    for mode in ("dense", "sparse", "hybrid"):
        def names(**filters):
            hits = pipeline.search("garage docker giá", 10, mode=mode, filters=filters)
            return {h.chunk.filename for h in hits}

        assert names(bank_id="work") == {"so-tay.md"}
        assert names(bank_id="default") == {"tool.py"}
        assert names(tags="ops") == {"so-tay.md"}
        assert names(language="python") == {"tool.py"}
        assert names(mime_type="text/x-python", bank_id="work") == set()


def test_chunks_indexed_before_banks_match_the_default_bank(pipeline):
    from qdrant_client import models

    old = {"id": "00000000-0000-0000-0000-000000000001", "document_id": "d", "version": "v", "text": "old chunk",
           "block_ids": ["b"], "pipeline_run_id": "r"}
    name = pipeline.index.name(pipeline.namespace)
    pipeline.index.client.create_collection(name, models.VectorParams(size=3, distance=models.Distance.COSINE))
    pipeline.index.client.upsert(name, [models.PointStruct(id=old["id"], vector=[1.0, 1.0, 0.5], payload=old)])
    pipeline.store.put(f"indexes/bm25/{pipeline.namespace}.json", {old["id"]: old})
    for mode in ("dense", "sparse"):
        assert len(pipeline.search("old", 5, mode=mode, filters={"bank_id": "default"})) == 1
        assert pipeline.search("old", 5, mode=mode, filters={"bank_id": "work"}) == []


def test_page_numbers_reach_the_source_url(pipeline):
    from memory_lab.documents.chunkers.metadata import annotate_chunks
    from memory_lab.documents.chunkers.strategies import make_chunk

    doc = pipeline.store.ingest("a.txt", b"x")
    blocks = [Block(id="1", text="a", page=3), Block(id="2", text="b", page=4)]
    raw = [make_chunk(normalized(blocks), "run", 0, "a b", ["1", "2"])]
    chunk = annotate_chunks(raw, doc, blocks)[0]
    assert (chunk.page_start, chunk.page_end) == (3, 4) and chunk.source_url.endswith("/source#page=3")
