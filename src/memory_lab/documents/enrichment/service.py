from memory_lab.core.contracts import EnrichmentExtractor
from memory_lab.core.models import Chunk, EnrichmentArtifact
from memory_lab.documents.enrichment.graph_extractor import GraphExtractor
from memory_lab.storage.filesystem.store import FileStore


class EnrichmentService:
    """Non-generative enrichment stage that caches entity, relation, and temporal metadata per run."""

    def __init__(self, store: FileStore, extractor: EnrichmentExtractor | None = None):
        self.store = store
        self.extractor = extractor or GraphExtractor()

    def enrich(
        self,
        chunks: list[Chunk],
        *,
        prefix: str,
        pipeline_run_id: str,
        document_id: str,
        version: str,
        extractor: EnrichmentExtractor | None = None,
    ) -> EnrichmentArtifact:
        key = f"{prefix}/enriched.json"
        # Present when the model could not be used, so that processing again asks it again.
        fallback = self.store.path(f"{prefix}/enrich_fallback.json")
        if not self.store.path(key).exists() or fallback.exists():
            extractor = extractor or self.extractor
            errors: list[str] = []
            extra = {"errors": errors} if isinstance(extractor, GraphExtractor) else {}
            artifact = extractor.extract_chunks(
                chunks, pipeline_run_id=pipeline_run_id, document_id=document_id, version=version, **extra
            )
            self.store.put(key, artifact.model_dump())
            if errors:
                self.store.put(f"{prefix}/enrich_fallback.json", {"chunks": len(errors), "reason": errors[0]})
            else:
                fallback.unlink(missing_ok=True)
        return EnrichmentArtifact.model_validate(self.store.get(key))
