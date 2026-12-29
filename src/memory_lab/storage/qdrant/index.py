from typing import Any
from qdrant_client import QdrantClient, models
from qdrant_client.qdrant_remote import QdrantRemote
from memory_lab.core.models import Chunk, Evidence
from memory_lab.observability import action_log


def create_qdrant_client(qdrant_url: str) -> QdrantClient:
    """Create a QdrantClient from an HTTP URL, ':memory:', or 'path:<dir>' for embedded local storage."""
    if qdrant_url == ":memory:":
        return QdrantClient(location=":memory:")
    if qdrant_url.startswith("path:"):
        return QdrantClient(path=qdrant_url.removeprefix("path:"))
    return QdrantClient(url=qdrant_url)


CHUNK_PAYLOAD_INDEXES = (
    "tenant_id", "bank_id", "document_id", "version", "pipeline_run_id",
    "mime_type", "tags", "element_type", "language", "doc_status",
)
TRASHED = models.FieldCondition(key="doc_status", match=models.MatchValue(value="trashed"))


class QdrantIndex:
    def __init__(self, client: QdrantClient, collection: str):
        self.client, self.collection = client, collection
        self._payload_indexed: set[str] = set()

    def _ensure_payload_indexes(self, name: str) -> None:
        """Idempotent, so collections created before #34 get their indexes on the next upsert."""
        if name in self._payload_indexed:
            return
        if isinstance(getattr(self.client, "_client", None), QdrantRemote):  # embedded Qdrant has none
            for field in CHUNK_PAYLOAD_INDEXES:
                self.client.create_payload_index(name, field, models.PayloadSchemaType.KEYWORD, wait=True)
        self._payload_indexed.add(name)

    def name(self, namespace: str) -> str:
        return f"{self.collection}_{namespace}"

    def _build_filter(self, filters: dict[str, str | list[str]] | None) -> models.Filter | None:
        """A list matches any of its values; callers never pass an empty one, which would widen the filter."""
        if not filters:
            return None
        conditions: list[models.Condition] = []
        for field, value in filters.items():
            if not value:
                continue
            wanted = models.MatchAny(any=value) if isinstance(value, list) else models.MatchValue(value=value)
            match = models.FieldCondition(key=field, match=wanted)
            if field == "bank_id" and value == "default":  # chunks indexed before #34 have no bank_id
                empty = models.IsEmptyCondition(is_empty=models.PayloadField(key=field))
                conditions.append(models.Filter(should=[match, empty]))
            else:
                conditions.append(match)
        return models.Filter(must=conditions) if conditions else None

    def upsert(self, chunks: list[Chunk], vectors: list[list[float]], namespace: str) -> None:
        if len(chunks) != len(vectors) or not vectors:
            raise ValueError("Expected one embedding per chunk")
        name = self.name(namespace)
        if not self.client.collection_exists(name):
            self.client.create_collection(
                name,
                vectors_config=models.VectorParams(size=len(vectors[0]), distance=models.Distance.COSINE),
            )
        self._ensure_payload_indexes(name)
        for offset in range(0, len(chunks), 64):
            points = [
                models.PointStruct(id=chunk.id, vector=vector, payload=chunk.model_dump())
                for chunk, vector in zip(chunks[offset:offset + 64], vectors[offset:offset + 64], strict=True)
            ]
            with action_log.span("qdrant", "upsert", quiet=True, collection=name, points=len(points), batch_offset=offset):
                self.client.upsert(name, points=points, wait=True)

    def search(
        self, vector: list[float], limit: int, namespace: str, filters: dict[str, str] | None = None
    ) -> list[Evidence]:
        name = self.name(namespace)
        if not self.client.collection_exists(name):
            return []
        query_filter = self._build_filter(filters) or models.Filter()
        query_filter.must_not = [TRASHED]
        with action_log.span("qdrant", "query_points", quiet=True, collection=name, limit=limit, filters=filters) as span:
            hits = self.client.query_points(
                name, query=vector, limit=limit, query_filter=query_filter, with_payload=True
            ).points
            span["hits"] = len(hits)
        result = []
        for hit in hits:
            chunk = Chunk.model_validate(hit.payload)
            result.append(
                Evidence(
                    chunk=chunk,
                    score=hit.score,
                    source_url=chunk.source_url,
                    score_breakdown={"dense": round(float(hit.score), 6)},
                )
            )
        return result

    def set_payload(self, payload: dict[str, Any], filters: dict[str, str], namespace: str) -> None:
        """Change payload fields of every chunk that matches ``filters``."""
        name = self.name(namespace)
        query_filter = self._build_filter(filters)
        if query_filter is None or not self.client.collection_exists(name):
            return
        with action_log.span("qdrant", "set_payload", quiet=True, collection=name, filters=filters):
            self.client.set_payload(name, payload=payload, points=query_filter, wait=True)

    def upsert_points(
        self, point_ids: list[str], vectors: list[list[float]], payloads: list[dict[str, Any]], namespace: str
    ) -> None:
        if not (len(point_ids) == len(vectors) == len(payloads)) or not vectors:
            raise ValueError("Expected matching IDs, vectors, and payloads")
        name = self.name(namespace)
        if not self.client.collection_exists(name):
            self.client.create_collection(
                name,
                vectors_config=models.VectorParams(size=len(vectors[0]), distance=models.Distance.COSINE),
            )
        points = [
            models.PointStruct(id=pid, vector=vec, payload=payload)
            for pid, vec, payload in zip(point_ids, vectors, payloads, strict=True)
        ]
        with action_log.span("qdrant", "upsert", quiet=True, collection=name, points=len(points)):
            self.client.upsert(name, points=points, wait=True)

    def search_points(
        self, vector: list[float], limit: int, namespace: str, filters: dict[str, str] | None = None
    ) -> list[tuple[str, float, dict[str, Any]]]:
        name = self.name(namespace)
        if not self.client.collection_exists(name):
            return []
        query_filter = self._build_filter(filters)
        with action_log.span("qdrant", "query_points", quiet=True, collection=name, limit=limit, filters=filters) as span:
            hits = self.client.query_points(
                name, query=vector, limit=limit, query_filter=query_filter, with_payload=True
            ).points
            span["hits"] = len(hits)
        return [(str(hit.id), float(hit.score), dict(hit.payload or {})) for hit in hits]

    def delete_points(self, point_ids: list[str], namespace: str) -> None:
        if not point_ids:
            return
        name = self.name(namespace)
        if not self.client.collection_exists(name):
            return
        self.client.delete(
            collection_name=name,
            points_selector=models.PointIdsList(points=point_ids),
            wait=True,
        )

    def delete_by_filter(self, filters: dict[str, str], namespace: str) -> None:
        query_filter = self._build_filter(filters)
        if query_filter is None:
            return
        name = self.name(namespace)
        if not self.client.collection_exists(name):
            return
        self.client.delete(
            collection_name=name,
            points_selector=models.FilterSelector(filter=query_filter),
            wait=True,
        )
