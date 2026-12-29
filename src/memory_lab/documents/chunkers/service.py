from collections.abc import Callable
from pathlib import Path
from memory_lab.core.contracts import ChunkingStrategy
from memory_lab.core.models import Chunk, NormalizedDocument, PipelineConfig
from memory_lab.documents.chunkers.strategies import FixedChunker, HybridChunkerAdapter
from memory_lab.documents.chunkers.structure import CodeChunker, HeadingChunker
from memory_lab.storage.filesystem.mime import CODE_LANGUAGES
from memory_lab.storage.filesystem.store import FileStore

TEXT_PARSER_SUFFIXES = {".txt", ".md", *CODE_LANGUAGES}


def resolve_auto(config: PipelineConfig, filename: str, *, apple: bool = False) -> PipelineConfig:
    """Replace ``auto`` with the parser and chunker for this file type.

    ``apple`` says that the file is an image or a scanned PDF and swift-ml can read it.
    """
    suffix = Path(filename).suffix.lower()
    parser = config.parser
    if parser == "auto" and apple:
        parser = "apple"
    elif parser == "auto":
        parser = "text" if suffix in TEXT_PARSER_SUFFIXES and config.chunker != "hybrid" else "docling"
    chunker = config.chunker
    if chunker == "auto":
        if parser == "apple":
            chunker = "fixed"
        elif suffix in CODE_LANGUAGES:
            chunker = "code"
        elif suffix in {".md", ".html"}:
            chunker = "heading"
        elif suffix in {".pdf", ".docx"} and parser == "docling":
            chunker = "hybrid"
        else:
            chunker = "fixed"
    return config.model_copy(update={"parser": parser, "chunker": chunker})


class ChunkingService:
    def __init__(self, store: FileStore, strategies: dict[str, Callable[[PipelineConfig], ChunkingStrategy]] | None = None):
        self.store = store
        self.strategies = strategies if strategies is not None else {
            "fixed": lambda config: FixedChunker(config.chunk_size, config.overlap, config.size_unit),
            "hybrid": lambda config: HybridChunkerAdapter(config.chunk_size, config.overlap, config.size_unit),
            "heading": lambda config: HeadingChunker(config.chunk_size, config.overlap, config.size_unit),
            "code": lambda config: CodeChunker(config.chunk_size, config.overlap, config.size_unit),
        }

    def chunk(
        self,
        document: NormalizedDocument,
        artifact: dict,
        config: PipelineConfig,
        prefix: str,
        run_id: str,
        annotate: Callable[[list[Chunk]], list[Chunk]] = lambda chunks: chunks,
    ) -> list[Chunk]:
        key = f"{prefix}/chunks.json"
        if not self.store.path(key).exists():
            chunks = self.strategies[config.chunker](config).chunk(document, artifact, run_id)
            if not chunks:
                raise ValueError("Document contains no extractable text")
            self.store.put(key, [chunk.model_dump() for chunk in annotate(chunks)])
        return [Chunk.model_validate(chunk) for chunk in self.store.get(key)]
