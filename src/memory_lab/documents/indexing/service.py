import logging

from memory_lab.core.contracts import EmbeddingProvider, VectorIndex
from memory_lab.core.models import Chunk
from memory_lab.documents.chunkers.metadata import embedding_text
from memory_lab.storage.filesystem.store import FileStore


logger = logging.getLogger(__name__)


def _embedded_texts(chunks: list[Chunk], contextual_header: bool) -> list[str]:
    return [embedding_text(chunk) if contextual_header else chunk.text for chunk in chunks]


class EmbeddingUnavailable(RuntimeError):
    """Only embedding generation failed; no dense vectors have been written."""


class IndexingService:
    def __init__(self, store: FileStore, embedding: EmbeddingProvider):
        self.store, self.embedding = store, embedding

    def index(
        self,
        chunks: list[Chunk],
        prefix: str,
        namespace: str,
        index: VectorIndex,
        *,
        contextual_header: bool = False,
        previous_run: str | None = None,
    ) -> int:
        """Embed and upsert the chunks; returns how many vectors needed no embedding call.

        ``previous_run`` is a run embedded by the same model, whose vectors are used for equal text.
        """
        key = f"{prefix}/vectors.json"
        reused = len(chunks)
        if not self.store.path(key).exists():
            texts = _embedded_texts(chunks, contextual_header)
            known = self._vectors_by_text(previous_run) if previous_run else {}
            missing = [text for text in dict.fromkeys(texts) if text not in known]
            reused = sum(text in known for text in texts)
            if missing:
                try:
                    known.update(zip(missing, self.embedding.embed(missing), strict=True))
                except Exception as exc:
                    # Do not expose provider response bodies, credentials or URLs in a shared manifest.
                    raise EmbeddingUnavailable(
                        f"Embedding unavailable ({type(exc).__name__}); configure the provider and retry processing."
                    ) from exc
            self.store.put(key, [known[text] for text in texts])
        # Upsert even on retry: indexes can be rebuilt independently from artifacts.
        index.upsert(chunks, self.store.get(key), namespace)
        return reused

    def _vectors_by_text(self, run_id: str) -> dict[str, list[float]]:
        """Compares the embedded text, not only ``text_sha256``: a new title or heading changes the vector."""
        try:
            config = self.store.get(f"runs/{run_id}/manifest.json")["config"]
            chunks = [Chunk.model_validate(row) for row in self.store.get(f"runs/{run_id}/chunks.json")]
            vectors = self.store.get(f"runs/{run_id}/vectors.json")
            return dict(zip(_embedded_texts(chunks, config.get("contextual_header", False)), vectors, strict=True))
        except FileNotFoundError:  # invalidated or restored from S3
            return {}
        except (OSError, ValueError, KeyError):  # damaged: embed again instead of failing the new run
            logger.warning("previous_vectors_unreadable", extra={"pipeline_run_id": run_id})
            return {}
