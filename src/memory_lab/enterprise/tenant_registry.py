from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import partial
import threading
from typing import Any
from memory_lab.core.config import Settings
from memory_lab.core.contracts import BlobStore
from memory_lab.documents.enrichment.graph_extractor import GraphExtractors
from memory_lab.documents.ingestion.service import IngestionService
from memory_lab.documents.pipeline.service import DocumentPipeline
from memory_lab.drive.service import DriveService
from memory_lab.memory.classifier import build_memory_classifier
from memory_lab.retrieval.rerank import build_rerank_pipeline
from memory_lab.experiments.service import ExperimentService
from memory_lab.knowledge.atlas import EmbeddingAtlasService
from memory_lab.knowledge.service import KnowledgeService
from memory_lab.mcp.server import MCPServer
from memory_lab.memory.service import MemoryService
from memory_lab.storage.blob import DocumentBlobs
from memory_lab.storage.filesystem.store import FileStore
from memory_lab.storage.graph.store import build_graph_store
from memory_lab.storage.qdrant.index import QdrantIndex


def tenant_blobs(settings: Settings, blob_store: BlobStore | None, tenant_id: str) -> DocumentBlobs | None:
    if blob_store is None:
        return None
    return DocumentBlobs(
        blob_store, tenant_id, prefix=settings.s3_prefix, cache_max_bytes=settings.blob_cache_max_bytes
    )


@dataclass
class TenantServices:
    tenant_id: str
    store: FileStore
    ingestion: IngestionService
    pipeline: DocumentPipeline
    memory: MemoryService
    experiments: ExperimentService
    knowledge: KnowledgeService
    atlas: EmbeddingAtlasService
    mcp: MCPServer
    features_stamp: int = 0  # mtime of the feature settings applied; 0 = environment defaults
    drive: DriveService = field(init=False)

    def __post_init__(self) -> None:
        self.drive = DriveService(self.store, self.pipeline, self.knowledge, self.memory)


class TenantContextRegistry:
    """Manages physically and logically isolated per-tenant service graphs with bounded LRU caching."""

    def __init__(
        self,
        settings: Settings,
        default_services: TenantServices,
        *,
        max_cached_tenants: int = 128,
        get_tenant: Callable[[str], dict[str, Any] | None] = lambda _tenant_id: None,
    ):
        self.settings = settings
        self.default_services = default_services
        self._get_tenant = get_tenant  # row with the quotas
        default_services.store.limits = partial(get_tenant, settings.default_tenant_id)
        default_services.pipeline.trash_days = settings.document_trash_days
        default_services.pipeline.max_index_bytes = settings.max_index_bytes
        self.max_cached_tenants = max_cached_tenants
        self._lock = threading.RLock()
        self._cache: OrderedDict[str, TenantServices] = OrderedDict()
        self._on_indexed: Callable[[DocumentPipeline, str, str], None] | None = None

    def watch_indexing(self, callback: Callable[[DocumentPipeline, str, str], None]) -> None:
        """Set ``on_indexed`` of the pipeline of every tenant, those built later included."""
        with self._lock:
            self._on_indexed = callback
            for services in (self.default_services, *self._cache.values()):
                services.pipeline.on_indexed = callback

    def get(self, tenant_id: str) -> TenantServices:
        safe_id = tenant_id.strip().lower() or self.settings.default_tenant_id
        if safe_id == self.settings.default_tenant_id:
            return self.default_services

        with self._lock:
            existing = self._cache.get(safe_id)
            if existing is not None:
                self._cache.move_to_end(safe_id)
                return existing

            tenant_root = self.default_services.store.root / "tenants" / safe_id
            base_blobs = self.default_services.store.blobs
            store = FileStore(
                tenant_root, tenant_blobs(self.settings, base_blobs.store, safe_id) if base_blobs else None
            )
            store.limits = partial(self._get_tenant, safe_id)
            ingestion = IngestionService(store)

            base_index: Any = self.default_services.pipeline.index
            if isinstance(base_index, QdrantIndex):
                tenant_index: Any = QdrantIndex(base_index.client, f"{base_index.collection}_t_{safe_id}")
            else:
                tenant_index = base_index

            emb = self.default_services.pipeline.embedding
            emb_id = f"{safe_id}:{self.default_services.pipeline.embedding_identity}"
            rerank = build_rerank_pipeline(self.settings)
            graph = build_graph_store(self.settings, store, safe_id)
            extractors = GraphExtractors(self.settings)
            pipeline = DocumentPipeline(
                store, emb, tenant_index, emb_id, rerank=rerank, tenant_id=safe_id, graph=graph,
                graph_extractors=extractors, swift_ml=self.default_services.pipeline.swift_ml,
            )
            pipeline.trash_days = self.settings.document_trash_days
            pipeline.max_index_bytes = self.settings.max_index_bytes
            pipeline.on_indexed = self._on_indexed
            memory = MemoryService(
                store,
                emb,
                tenant_index,
                emb_id,
                graph=graph,
                extractor=extractors.get(self.settings.graph_extraction),
                default_strategy=self.settings.default_memory_strategy,  # type: ignore[arg-type]
                rerank=rerank,
                classifier=build_memory_classifier(self.settings),
                classifier_mode=self.settings.memory_classifier,
            )
            from memory_lab.enterprise.embedding_settings import EmbeddingSettingsService

            EmbeddingSettingsService().apply_persisted_if_exists(
                store, safe_id, self.settings.default_tenant_id, pipeline, memory
            )
            experiments = ExperimentService(store, pipeline, memory)
            knowledge = KnowledgeService(store, pipeline, memory)
            atlas = EmbeddingAtlasService(store, memory)
            mcp = MCPServer(memory, pipeline, knowledge)

            services = TenantServices(
                tenant_id=safe_id,
                store=store,
                ingestion=ingestion,
                pipeline=pipeline,
                memory=memory,
                experiments=experiments,
                knowledge=knowledge,
                atlas=atlas,
                mcp=mcp,
            )
            self._cache[safe_id] = services
            while len(self._cache) > self.max_cached_tenants:
                self._cache.popitem(last=False)
            return services
