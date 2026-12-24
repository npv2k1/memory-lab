from memory_lab.core.contracts import EmbeddingProvider, VectorIndex
from memory_lab.core.models import Chunk
from memory_lab.documents.chunkers.metadata import embedding_text
from memory_lab.storage.filesystem.store import FileStore


class IndexingService:
    def __init__(self, store: FileStore, embedding: EmbeddingProvider):
        self.store, self.embedding = store, embedding

    def index(self, chunks: list[Chunk], prefix: str, namespace: str, index: VectorIndex, *, contextual_header: bool = False) -> None:
        key = f"{prefix}/vectors.json"
        if not self.store.path(key).exists():
            texts = [embedding_text(chunk) if contextual_header else chunk.text for chunk in chunks]
            self.store.put(key, self.embedding.embed(texts))
        # Upsert even on retry: indexes can be rebuilt independently from artifacts.
        index.upsert(chunks, self.store.get(key), namespace)
