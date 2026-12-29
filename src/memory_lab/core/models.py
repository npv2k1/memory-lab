from datetime import datetime, timezone
from typing import Any, Literal
from pydantic import BaseModel, Field, PrivateAttr, computed_field, model_validator


def utc_iso(moment: datetime) -> str:
    return moment.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def utc_now_iso() -> str:
    return utc_iso(datetime.now(timezone.utc))


DocumentSource = Literal["upload", "mcp", "connector", "generated", "web"]
DocumentStatus = Literal["active", "trashed"]


class AccessPolicy(BaseModel):
    """Who may see and change a file, folder or space (docs/drive.md); None on the item = inherited."""

    everyone: Literal["edit", "view", "none"] = "edit"
    people: dict[str, Literal["edit", "view"]] = Field(default_factory=dict)  # keyed by AuthContext.actor


class Folder(BaseModel):
    id: str
    bank_id: str
    name: str
    parent_id: str | None = None  # None = root of the space
    created_by: str | None = None
    created_at: str = Field(default_factory=utc_now_iso)
    access: AccessPolicy | None = None
    index_enabled: bool | None = None  # None = inherited from the parent folder or the space


class SpaceSettings(BaseModel):
    """What Drive stores about one memory bank."""

    bank_id: str
    index_enabled: bool = True
    access: AccessPolicy | None = None


class Block(BaseModel):
    id: str
    text: str
    type: str = "text"
    heading_hierarchy: list[str] = Field(default_factory=list)
    page: int | None = None
    bbox: dict[str, Any] | None = None
    language: str | None = None


class ParsedDocument(BaseModel):
    blocks: list[Block]
    artifact: dict[str, Any] = Field(default_factory=dict)


class NormalizedDocument(BaseModel):
    document_id: str
    version: str
    blocks: list[Block]


class Document(BaseModel):
    id: str
    version: str
    filename: str
    content_hash: str
    # Fields below are absent from metadata written before #34, so all have defaults.
    bank_id: str = "default"
    mime_type: str = ""
    size_bytes: int | None = None
    storage_key: str | None = None  # object key of the original; None = stored in DATA_DIR
    source: DocumentSource = "upload"
    tags: list[str] = Field(default_factory=list)
    created_by: str | None = None
    created_at: str | None = None
    status: DocumentStatus = "active"
    purge_after: str | None = None  # when a trashed document is deleted for good
    trashed_at: str | None = None
    # Drive: the same on every version of a document.
    folder_id: str | None = None  # None = root of the space
    access: AccessPolicy | None = None
    # Pages fetched from the web
    source_uri: str | None = None
    source_id: str | None = None
    fetched_at: str | None = None  # last time the page had this content
    etag: str | None = None
    last_modified: str | None = None

    @property
    def current_since(self) -> str:
        """Orders versions: a web page can go back to content it had before."""
        return self.fetched_at or self.created_at or ""


class Chunk(BaseModel):
    id: str
    document_id: str
    version: str
    text: str
    block_ids: list[str]
    pipeline_run_id: str
    # Metadata (#34), also the Qdrant/BM25 payload. Chunks indexed earlier only have the fields above.
    tenant_id: str = "default"
    bank_id: str = "default"
    chunk_index: int | None = None
    chunk_count: int | None = None
    text_sha256: str | None = None
    token_count: int | None = None  # characters / 4 without tiktoken
    char_start: int | None = None  # offsets into the normalized text (blocks joined by a blank line)
    char_end: int | None = None
    page_start: int | None = None
    page_end: int | None = None
    heading_path: list[str] = Field(default_factory=list)
    element_type: Literal["text", "table", "code", "list", "caption"] = "text"
    language: str | None = None  # programming language of code chunks
    symbol: str | None = None
    line_start: int | None = None
    line_end: int | None = None
    filename: str = ""
    title: str = ""
    mime_type: str = ""
    tags: list[str] = Field(default_factory=list)
    source: DocumentSource = "upload"
    source_uri: str | None = None
    created_at: str | None = None
    parser: str = ""
    parser_version: str = ""
    chunker: str = ""
    embedding_model: str = ""
    # Kept up to date in the indexes only; run artifacts keep the value from when they were made.
    doc_status: DocumentStatus = "active"

    @property
    def source_url(self) -> str:
        url = f"/documents/{self.document_id}/versions/{self.version}/source"
        return f"{url}#page={self.page_start}" if self.page_start else url


ParserName = Literal["auto", "docling", "text", "apple"]
ChunkerName = Literal["auto", "fixed", "hybrid", "heading", "code"]


SizeUnit = Literal["chars", "tokens"]
SIZE_FIELDS = ("size_unit", "chunk_size", "overlap")
DEFAULT_SIZES: dict[str, dict[str, Any]] = {
    "tokens": {"size_unit": "tokens", "chunk_size": 512, "overlap": 64},
    "chars": {"size_unit": "chars", "chunk_size": 1200, "overlap": 150},
}


def resolve_sizes(given: dict[str, Any], base: dict[str, Any] = DEFAULT_SIZES["tokens"]) -> dict[str, Any]:
    """The three size fields: those in ``given`` over ``base``.

    A size without a unit is in characters, the only unit there was before ``size_unit``. Sizes of
    ``base`` in another unit are not used.
    """
    sizes = {name: given[name] for name in SIZE_FIELDS if name in given}
    if not sizes:
        return {name: base[name] for name in SIZE_FIELDS}
    unit = sizes.setdefault("size_unit", "chars")
    defaults = base if base["size_unit"] == unit else DEFAULT_SIZES.get(unit, base)
    return {**{name: defaults[name] for name in SIZE_FIELDS}, **sizes}


class PipelineConfig(BaseModel):
    """``auto`` is resolved from the file type before the run id is computed."""

    parser: ParserName = "docling"
    chunker: ChunkerName = "fixed"
    size_unit: SizeUnit = "tokens"
    chunk_size: int = Field(default=512, ge=100, le=10000)
    overlap: int = Field(default=64, ge=0)
    enrich: bool = True
    contextual_header: bool = False
    graph_extraction: "GraphExtraction" = "rule"
    _parser_from_defaults: bool = PrivateAttr(default=False)

    @property
    def parser_from_defaults(self) -> bool:
        """``parser`` was not asked for: it is the saved or environment default, so a file it cannot read
        gets ``auto``. Not a field: it is no part of a run or of the API. A queued job stores it apart."""
        return self._parser_from_defaults

    @parser_from_defaults.setter
    def parser_from_defaults(self, value: bool) -> None:
        self._parser_from_defaults = value

    @model_validator(mode="after")
    def _fill_sizes(self) -> "PipelineConfig":
        # Not marked as set, so ``exclude_unset`` still returns what the caller sent.
        self.__dict__.update(resolve_sizes(self.model_dump(include=self.model_fields_set)))
        return self


class Evidence(BaseModel):
    chunk: Chunk
    score: float
    source_url: str
    score_breakdown: dict[str, float] = Field(default_factory=dict)
    low_confidence: bool = False

    @computed_field
    @property
    def origin_url(self) -> str | None:
        """Address of the page a web document was read from."""
        return self.chunk.source_uri


# --- Phase 3: Non-generative Enrichment & Temporal Models ---

EntityType = Literal[
    "person", "organization", "technology", "location", "date", "concept", "other",
    "system", "document", "material", "attribute",
]
GraphExtraction = Literal["rule", "decisions", "llm"]


class Entity(BaseModel):
    name: str
    normalized_name: str
    type: EntityType = "concept"
    aliases: list[str] = Field(default_factory=list)  # other spellings seen in the text ("Postgres")


class Relation(BaseModel):
    subject: str
    predicate: str
    object: str
    evidence_id: str = ""
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    evidence: str = ""  # the sentence that states the relation
    source: GraphExtraction = "rule"
    valid_at: str | None = None  # ISO 8601; None = unknown
    invalid_at: str | None = None  # set when a newer fact replaces this one; None = still holds


class TemporalAnchor(BaseModel):
    raw: str
    normalized: str
    granularity: Literal["year", "month", "day", "relative"] = "day"


class EnrichedChunk(BaseModel):
    chunk_id: str
    document_id: str
    version: str
    block_ids: list[str] = Field(default_factory=list)
    entities: list[Entity] = Field(default_factory=list)
    relations: list[Relation] = Field(default_factory=list)
    temporal: list[TemporalAnchor] = Field(default_factory=list)
    keywords: list[str] = Field(default_factory=list)


class EnrichmentArtifact(BaseModel):
    pipeline_run_id: str
    document_id: str
    version: str
    chunks: list[EnrichedChunk] = Field(default_factory=list)
    entities: list[Entity] = Field(default_factory=list)
    relations: list[Relation] = Field(default_factory=list)
    temporal: list[TemporalAnchor] = Field(default_factory=list)


# --- Phase 2 & 3: Memory Models ---

MemoryStrategyName = Literal["vector", "graph", "zero_token", "hybrid"]
PipelineStageName = Literal["parse", "normalize", "chunk", "enrich", "index"]
SearchMode = Literal["dense", "sparse", "hybrid", "graph"]
VersionScope = Literal["latest", "all"]  # document versions a search returns


class InteractionTrace(BaseModel):
    id: str
    session_id: str = "default"
    role: Literal["user", "assistant", "system", "tool"] = "user"
    content: str
    timestamp: str = Field(default_factory=utc_now_iso)
    source_refs: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)


MemoryType = Literal["episodic", "semantic", "preference", "procedural", "decision", "chitchat"]
MEMORY_TYPES: tuple[str, ...] = ("episodic", "semantic", "preference", "procedural", "decision", "chitchat")


class MemoryDecision(BaseModel):
    """How a memory was classified (#23). Probabilities are in [0, 1]."""

    memory_type: MemoryType
    type_scores: dict[str, float] = Field(default_factory=dict)
    admission: dict[str, float] = Field(default_factory=dict)
    admission_score: float | None = None
    admitted: bool = True
    importance: float | None = None  # expected level on the 1-5 scale
    is_sensitive: float | None = None
    backend: Literal["decisions", "rule", "manual"] = "rule"
    model: str | None = None
    questions_version: str = ""
    fallback_reason: str | None = None


class MemoryRecord(BaseModel):
    id: str
    strategy: MemoryStrategyName
    namespace: str = "default"
    content: str
    summary: str = ""
    trace_ids: list[str] = Field(default_factory=list)
    session_id: str = "default"
    role: Literal["user", "assistant", "system", "tool"] = "user"
    timestamp: str = Field(default_factory=utc_now_iso)
    entities: list[Entity] = Field(default_factory=list)
    relations: list[Relation] = Field(default_factory=list)
    temporal: list[TemporalAnchor] = Field(default_factory=list)
    keywords: list[str] = Field(default_factory=list)
    hierarchy_level: Literal["raw", "session", "day", "month", "year"] = "raw"
    bank_id: str = "default"
    tags: list[str] = Field(default_factory=list)
    source_refs: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)
    deleted: bool = False
    memory_type: MemoryType = "episodic"
    decision: MemoryDecision | None = None
    classification_status: Literal["unclassified", "done", "fallback", "manual"] = "unclassified"


class MemorySearchHit(BaseModel):
    record: MemoryRecord
    score: float
    strategy: str
    bank_id: str = "default"
    score_breakdown: dict[str, float] = Field(default_factory=dict)
    evidence_trace_ids: list[str] = Field(default_factory=list)
    # True when even the best hit has weak absolute evidence for the query (see retrieval/rerank.py).
    low_confidence: bool = False


BANK_ID_PATTERN = r"^[a-z0-9][a-z0-9_-]{0,63}$"


class MemoryStoreRequest(BaseModel):
    content: str = Field(min_length=1, max_length=50000)
    bank_id: str | None = Field(default=None, pattern=BANK_ID_PATTERN)
    session_id: str = Field(default="default", min_length=1, max_length=128)
    role: Literal["user", "assistant", "system", "tool"] = "user"
    strategy: MemoryStrategyName | None = None
    timestamp: str | None = None
    tags: list[str] = Field(default_factory=list)
    source_refs: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)
    memory_type: MemoryType | None = None  # set to skip the classifier


RerankMode = Literal["none", "feature", "cross_encoder"]


class RerankCandidate(BaseModel):
    """One item handed to a reranker after RRF fusion."""

    id: str
    text: str
    features: dict[str, float] = Field(default_factory=dict)
    timestamp: str | None = None
    entities: list[str] = Field(default_factory=list)
    memory_type: str | None = None


class RerankResult(BaseModel):
    id: str
    score: float
    breakdown: dict[str, float] = Field(default_factory=dict)


class MemorySearchRequest(BaseModel):
    query: str = Field(min_length=1, max_length=10000)
    strategy: MemoryStrategyName | None = None
    limit: int = Field(default=5, ge=1, le=50)
    session_id: str | None = None
    temporal_bucket: str | None = None
    rerank: RerankMode | None = None  # None = server default (DEFAULT_RERANKER)
    rerank_top_n: int | None = Field(default=None, ge=1, le=200)
    mmr_lambda: float | None = Field(default=None, ge=0.0, le=1.0)
    memory_types: list[MemoryType] | None = None
    bank_id: str | None = Field(default=None, pattern=BANK_ID_PATTERN)
    bank_ids: list[str] | None = Field(default=None, max_length=20)


class MemoryBank(BaseModel):
    id: str = Field(pattern=BANK_ID_PATTERN)
    name: str = ""
    description: str = ""
    default_strategy: MemoryStrategyName | None = None
    created_at: str = Field(default_factory=utc_now_iso)


class MemoryBankCreate(BaseModel):
    id: str = Field(pattern=BANK_ID_PATTERN)
    name: str = Field(default="", max_length=200)
    description: str = Field(default="", max_length=2000)
    default_strategy: MemoryStrategyName | None = None


class TemporalSummaryNode(BaseModel):
    bucket: str
    granularity: Literal["year", "month", "day", "session"]
    record_ids: list[str] = Field(default_factory=list)
    entities: list[str] = Field(default_factory=list)
    keywords: list[str] = Field(default_factory=list)
    record_count: int = 0
    children: list[str] = Field(default_factory=list)


# --- Phase 4: Experimentation & Stage Invalidation Models ---

class StageInvalidationRequest(BaseModel):
    stages: list[PipelineStageName] = Field(min_length=1)


class BenchmarkCase(BaseModel):
    query: str = Field(min_length=1, max_length=10000)
    relevant_document_ids: list[str] = Field(default_factory=list)
    relevant_chunk_ids: list[str] = Field(default_factory=list)
    relevant_block_ids: list[str] = Field(default_factory=list)
    relevant_memory_ids: list[str] = Field(default_factory=list)
    relevant_substrings: list[str] = Field(default_factory=list)


class BenchmarkDatasetCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    description: str = ""
    cases: list[BenchmarkCase] = Field(min_length=1)


class BenchmarkDataset(BaseModel):
    id: str
    name: str
    description: str = ""
    dataset_hash: str
    cases: list[BenchmarkCase]
    created_at: str = Field(default_factory=utc_now_iso)


class ExperimentRunRequest(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    dataset_id: str = Field(min_length=1)
    target: Literal["documents", "memory"] = "documents"
    k: int = Field(default=5, ge=1, le=50)
    search_mode: SearchMode = "dense"
    memory_strategy: MemoryStrategyName | None = None
    document_id: str | None = None
    version: str | None = None
    pipeline_run_id: str | None = None
    session_id: str | None = None
    temporal_bucket: str | None = None
    rerank: RerankMode | None = None
    rerank_top_n: int | None = Field(default=None, ge=1, le=200)
    mmr_lambda: float | None = Field(default=None, ge=0.0, le=1.0)
    bank_id: str | None = Field(default=None, pattern=BANK_ID_PATTERN)
    notes: str = ""


class ExperimentCaseResult(BaseModel):
    query: str
    retrieved_ids: list[str] = Field(default_factory=list)
    matched_ranks: list[int] = Field(default_factory=list)
    recall_at_k: float
    mrr: float
    ndcg_at_k: float
    latency_ms: float


class ExperimentReport(BaseModel):
    id: str
    name: str
    dataset_id: str
    dataset_hash: str
    target: Literal["documents", "memory"]
    config_snapshot: dict[str, Any] = Field(default_factory=dict)
    created_at: str = Field(default_factory=utc_now_iso)
    k: int
    metrics: dict[str, float] = Field(default_factory=dict)
    case_results: list[ExperimentCaseResult] = Field(default_factory=list)
