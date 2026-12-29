"""Horizontally scalable background worker for async document processing & indexing jobs."""
import argparse
import logging
import os
import signal
import socket
import threading
from memory_lab.core.config import Settings, resolve_embedding_api_key
from memory_lab.documents.enrichment.graph_extractor import GraphExtractors
from memory_lab.documents.ingestion.service import IngestionService
from memory_lab.documents.pipeline.service import DocumentPipeline
from memory_lab.enterprise import maintenance
from memory_lab.enterprise.jobs import JobQueue
from memory_lab.enterprise.store import EnterpriseStore
from memory_lab.enterprise.tenant_registry import TenantContextRegistry, TenantServices, tenant_blobs
from memory_lab.enterprise.web_sources import WebSourceService
from memory_lab.experiments.service import ExperimentService
from memory_lab.knowledge.atlas import EmbeddingAtlasService
from memory_lab.knowledge.service import KnowledgeService
from memory_lab.mcp.server import MCPServer
from memory_lab.memory.service import MemoryService
from memory_lab.retrieval.embedding import OpenAIEmbeddings
from memory_lab.memory.classifier import build_memory_classifier
from memory_lab.retrieval.rerank import build_rerank_pipeline
from memory_lab.providers.swift_ml import SwiftMLClient
from memory_lab.storage.blob import build_blob_store
from memory_lab.storage.filesystem.store import FileStore
from memory_lab.storage.graph.store import build_graph_store
from memory_lab.storage.qdrant.index import QdrantIndex, create_qdrant_client

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format='{"ts":"%(asctime)s","level":"%(levelname)s","logger":"%(name)s","msg":"%(message)s"}',
)
logger = logging.getLogger("memory_lab.worker")


def build_worker_runtime(settings: Settings | None = None) -> tuple[JobQueue, TenantContextRegistry]:
    settings = settings or Settings()
    store = FileStore(
        settings.data_dir, tenant_blobs(settings, build_blob_store(settings), settings.default_tenant_id)
    )
    embedding = OpenAIEmbeddings(settings.embedding_base_url, resolve_embedding_api_key(settings), settings.embedding_model)
    index = QdrantIndex(create_qdrant_client(settings.qdrant_url), settings.qdrant_collection)
    emb_id = f"{settings.embedding_base_url}:{settings.embedding_model}"
    rerank = build_rerank_pipeline(settings)
    graph = build_graph_store(settings, store, settings.default_tenant_id)
    extractors = GraphExtractors(settings)
    pipeline = DocumentPipeline(
        store, embedding, index, emb_id, rerank=rerank, tenant_id=settings.default_tenant_id, graph=graph,
        graph_extractors=extractors, swift_ml=SwiftMLClient.from_settings(settings),
    )
    memory = MemoryService(
        store, embedding, index, emb_id, graph=graph, default_strategy=settings.default_memory_strategy,  # type: ignore[arg-type]
        rerank=rerank,
        extractor=extractors.get(settings.graph_extraction),
        classifier=build_memory_classifier(settings),
        classifier_mode=settings.memory_classifier,
    )
    knowledge = KnowledgeService(store, pipeline, memory)
    default_services = TenantServices(
        tenant_id=settings.default_tenant_id,
        store=store,
        ingestion=IngestionService(store),
        pipeline=pipeline,
        memory=memory,
        experiments=ExperimentService(store, pipeline, memory),
        knowledge=knowledge,
        atlas=EmbeddingAtlasService(store, memory),
        mcp=MCPServer(memory, pipeline, knowledge),
    )
    ent_store = EnterpriseStore(settings.data_dir, settings.database_url)
    registry = TenantContextRegistry(settings, default_services, get_tenant=ent_store.get_tenant)
    queue = JobQueue(ent_store, redis_url=settings.redis_url)
    WebSourceService(queue)  # registers the refresh schedule
    queue.watch(registry)
    maintenance.register(queue)
    return queue, registry


def main() -> None:
    parser = argparse.ArgumentParser(description="Memory Lab Enterprise Async Worker")
    parser.add_argument("--once", action="store_true", help="Process at most one queued job and exit")
    parser.add_argument("--poll-interval", type=float, default=1.0, help="Idle poll interval in seconds")
    args = parser.parse_args()

    worker_id = f"{socket.gethostname()}-{os.getpid()}"
    queue, registry = build_worker_runtime()
    if args.once:
        queue.pop_and_execute(registry, worker_id=worker_id)
        return

    stop = threading.Event()

    def _stop(_signum, _frame):
        logger.info("worker_shutting_down")
        stop.set()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    logger.info("worker_started worker_id=%s backend=%s", worker_id, queue.store.backend_name)
    queue.work(registry, stop, worker_id=worker_id, poll_interval=args.poll_interval)


if __name__ == "__main__":
    main()
