from collections.abc import Iterator
from pathlib import Path
from datetime import datetime
from typing import Any, BinaryIO, Protocol
from memory_lab.core.models import (
    Chunk,
    Document,
    EnrichmentArtifact,
    Evidence,
    InteractionTrace,
    MemoryRecord,
    MemorySearchHit,
    NormalizedDocument,
    ParsedDocument,
    RerankCandidate,
    RerankResult,
)


class DocumentParser(Protocol):
    @property
    def version(self) -> str: ...
    def parse(self, path: Path) -> ParsedDocument: ...


class ChunkingStrategy(Protocol):
    def chunk(self, document: NormalizedDocument, artifact: dict, run_id: str) -> list[Chunk]: ...


class EnrichmentExtractor(Protocol):
    def extract_chunks(
        self, chunks: list[Chunk], *, pipeline_run_id: str, document_id: str, version: str
    ) -> EnrichmentArtifact: ...


class EmbeddingProvider(Protocol):
    def embed(self, texts: list[str]) -> list[list[float]]: ...


class VectorIndex(Protocol):
    def upsert(self, chunks: list[Chunk], vectors: list[list[float]], namespace: str) -> None: ...
    def search(
        self, vector: list[float], limit: int, namespace: str, filters: dict[str, str] | None = None
    ) -> list[Evidence]: ...  # both indexes leave out chunks whose doc_status is "trashed"
    def set_payload(self, payload: dict[str, Any], filters: dict[str, str], namespace: str) -> None: ...


class SparseIndex(Protocol):
    def upsert(self, chunks: list[Chunk], namespace: str) -> None: ...
    def get(self, chunk_id: str, namespace: str) -> Chunk | None: ...
    def get_many(self, chunk_ids: list[str], namespace: str, filters: dict[str, str] | None = None) -> list[Chunk]: ...
    def search(
        self, query: str, limit: int, namespace: str, filters: dict[str, str] | None = None
    ) -> list[Evidence]: ...
    def set_payload(self, payload: dict[str, Any], filters: dict[str, str], namespace: str) -> None: ...


class GraphStore(Protocol):
    def upsert_record(self, record: MemoryRecord) -> None: ...
    def delete_record(self, record_id: str) -> None: ...
    def query_by_entities(self, entities: list[str], limit: int = 10) -> list[tuple[str, float]]: ...
    def snapshot(self, entity: str | None = None) -> dict[str, Any]: ...


class DocumentGraph(Protocol):
    """Which document chunks mention which entities."""

    def upsert_document(
        self, doc: Document, run_id: str, chunks: list[Chunk], enriched: EnrichmentArtifact
    ) -> None: ...
    def delete_chunks(self, **filters: str) -> None: ...  # run_id, document_id, version
    def search_chunks(self, entities: list[str], run_ids: list[str], limit: int) -> list[tuple[str, float]]: ...


class MemoryStrategy(Protocol):
    name: str

    def store(
        self,
        trace: InteractionTrace,
        *,
        tags: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> MemoryRecord: ...

    def search(
        self,
        query: str,
        *,
        limit: int = 5,
        session_id: str | None = None,
        temporal_bucket: str | None = None,
    ) -> list[MemorySearchHit]: ...

    def get(self, memory_id: str) -> MemoryRecord: ...
    def delete(self, memory_id: str) -> bool: ...


class Reranker(Protocol):
    """Re-scores the fused top-N after RRF (#24)."""

    name: str

    def rerank(self, query: str, candidates: list[RerankCandidate], *, top_k: int) -> list[RerankResult]: ...


class BlobStore(Protocol):
    """Subset of the S3 API that Garage, Cloudflare R2, SeaweedFS and AWS S3 all support (#34)."""

    def put(self, key: str, data: bytes, content_type: str = "application/octet-stream") -> None: ...
    def put_stream(self, key: str, stream: BinaryIO, size: int, content_type: str = ...) -> None: ...
    def get(self, key: str) -> bytes: ...
    def stream(self, key: str) -> Iterator[bytes]: ...  # the object in pieces; FileNotFoundError when missing
    def head(self, key: str) -> int | None: ...  # size in bytes, or None when the object is missing
    def delete(self, key: str) -> None: ...
    def list(self, prefix: str) -> list[str]: ...
    def list_modified(self, prefix: str) -> dict[str, datetime]: ...  # key -> last change
    def presign_get(
        self, key: str, ttl: int, filename: str | None = None, *, inline: bool = False, content_type: str = ""
    ) -> str: ...
    def check(self) -> None: ...  # raises when the bucket cannot be reached
