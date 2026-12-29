from functools import partial
import json
import sys
from memory_lab.core.config import Settings, resolve_embedding_api_key
from memory_lab.documents.enrichment.graph_extractor import GraphExtractors
from memory_lab.documents.pipeline.service import DocumentPipeline
from memory_lab.enterprise.embedding_settings import EmbeddingSettingsService
from memory_lab.enterprise.feature_settings import FeatureSettingsService
from memory_lab.enterprise.jobs import JobQueue
from memory_lab.enterprise.store import EnterpriseStore
from memory_lab.enterprise.tenant_registry import tenant_blobs
from memory_lab.enterprise.web_sources import WebSourceService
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


def build_default_mcp_server(settings: Settings | None = None) -> MCPServer:
    settings = settings or Settings()
    tenant = settings.default_tenant_id
    store = FileStore(settings.data_dir, tenant_blobs(settings, build_blob_store(settings), tenant))
    embedding = OpenAIEmbeddings(settings.embedding_base_url, resolve_embedding_api_key(settings), settings.embedding_model)
    index = QdrantIndex(create_qdrant_client(settings.qdrant_url), settings.qdrant_collection)
    embedding_identity = f"{settings.embedding_base_url}:{settings.embedding_model}"
    rerank = build_rerank_pipeline(settings)
    graph = build_graph_store(settings, store, tenant)
    extractors = GraphExtractors(settings)
    pipeline = DocumentPipeline(
        store, embedding, index, embedding_identity, rerank=rerank, tenant_id=tenant, graph=graph,
        graph_extractors=extractors, swift_ml=SwiftMLClient.from_settings(settings),
    )
    memory = MemoryService(
        store,
        embedding,
        index,
        embedding_identity,
        graph=graph,
        extractor=extractors.get(settings.graph_extraction),
        default_strategy=settings.default_memory_strategy,  # type: ignore[arg-type]
        rerank=rerank,
        classifier=build_memory_classifier(settings),
        classifier_mode=settings.memory_classifier,
    )
    # Settings saved from the UI; a later change needs a restart of this stdio server.
    EmbeddingSettingsService().apply_persisted_if_exists(store, tenant, tenant, pipeline, memory)
    features = FeatureSettingsService(settings)
    features.apply(features.current(store), memory, pipeline)
    # The crawl is queued here and runs in the API process or a worker that shares DATA_DIR.
    queue = JobQueue(EnterpriseStore(settings.data_dir, settings.database_url), redis_url=settings.redis_url)
    ingest_url = partial(WebSourceService(queue).create, pipeline, settings, created_by="mcp")
    return MCPServer(memory, pipeline, ingest_url=ingest_url)


def run_stdio(server: MCPServer | None = None) -> None:
    mcp = server or build_default_mcp_server()
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError as exc:
            response = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": str(exc)}}
        else:
            response = mcp.handle_message(message)
        if response is not None:
            sys.stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    run_stdio()
