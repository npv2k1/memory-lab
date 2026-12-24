import json
import sys
from memory_lab.core.config import Settings, resolve_embedding_api_key
from memory_lab.documents.pipeline.service import DocumentPipeline
from memory_lab.enterprise.embedding_settings import EmbeddingSettingsService
from memory_lab.enterprise.feature_settings import FeatureSettingsService
from memory_lab.enterprise.tenant_registry import tenant_blobs
from memory_lab.mcp.server import MCPServer
from memory_lab.memory.service import MemoryService
from memory_lab.retrieval.embedding import OpenAIEmbeddings
from memory_lab.memory.classifier import build_memory_classifier
from memory_lab.retrieval.rerank import build_rerank_pipeline
from memory_lab.storage.blob import build_blob_store
from memory_lab.storage.filesystem.store import FileStore
from memory_lab.storage.graph.store import FileGraphStore, Neo4jGraphStore
from memory_lab.storage.qdrant.index import QdrantIndex, create_qdrant_client


def build_default_mcp_server(settings: Settings | None = None) -> MCPServer:
    settings = settings or Settings()
    tenant = settings.default_tenant_id
    store = FileStore(settings.data_dir, tenant_blobs(settings, build_blob_store(settings), tenant))
    embedding = OpenAIEmbeddings(settings.embedding_base_url, resolve_embedding_api_key(settings), settings.embedding_model)
    index = QdrantIndex(create_qdrant_client(settings.qdrant_url), settings.qdrant_collection)
    embedding_identity = f"{settings.embedding_base_url}:{settings.embedding_model}"
    rerank = build_rerank_pipeline(settings)
    pipeline = DocumentPipeline(store, embedding, index, embedding_identity, rerank=rerank, tenant_id=tenant)
    file_graph = FileGraphStore(store)
    graph = (
        Neo4jGraphStore(
            settings.neo4j_url, settings.neo4j_user, settings.neo4j_password, settings.neo4j_database, mirror=file_graph
        )
        if settings.neo4j_url
        else file_graph
    )
    memory = MemoryService(
        store,
        embedding,
        index,
        embedding_identity,
        graph=graph,
        default_strategy=settings.default_memory_strategy,  # type: ignore[arg-type]
        rerank=rerank,
        classifier=build_memory_classifier(settings),
        classifier_mode=settings.memory_classifier,
    )
    # Settings saved from the UI; a later change needs a restart of this stdio server.
    EmbeddingSettingsService().apply_persisted_if_exists(store, tenant, tenant, pipeline, memory)
    features = FeatureSettingsService(settings)
    features.apply(features.current(store), memory, pipeline)
    return MCPServer(memory, pipeline)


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
