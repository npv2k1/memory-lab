from pathlib import Path
from typing import Literal
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")
    data_dir: Path = Path("data")
    embedding_base_url: str = "http://localhost:1234/v1"
    embedding_api_key: str = ""
    embedding_model: str = ""
    # Provider embeddings: EMBEDDING_BASE_URL=https://og.vdaily.app/embedding/v1, EMBEDDING_MODEL=gemini-embedding-2.
    # When EMBEDDING_API_KEY is empty and the base URL is on OG_BASE_URL, OG_API_KEY is used.
    qdrant_url: str = "http://localhost:6333"
    qdrant_collection: str = "documents"
    neo4j_url: str = ""
    neo4j_user: str = "neo4j"
    neo4j_password: str = "memory-lab-local"
    neo4j_database: str = "neo4j"
    default_memory_strategy: str = "hybrid"

    # Defaults for GET/PUT /settings/features; values saved there override these per tenant.
    default_search_mode: Literal["dense", "sparse", "hybrid", "graph"] = "hybrid"  # documents in /knowledge/search
    default_parser: Literal["auto", "docling", "text", "apple"] = "auto"
    default_chunker: Literal["auto", "fixed", "hybrid", "heading", "code"] = "auto"
    default_size_unit: Literal["chars", "tokens"] = "tokens"  # "chars" when only the two sizes below are set
    default_chunk_size: int = 512
    default_chunk_overlap: int = 64
    contextual_header: bool = True  # embed "title > heading path" with each chunk
    enrich_documents: bool = True

    # --- Rerank after RRF (#24) ---
    default_reranker: Literal["none", "feature", "cross_encoder"] = "feature"
    rerank_top_n: int = 50
    mmr_lambda: float | None = None  # e.g. 0.7 to drop near-duplicates; None = off
    recency_half_life_days: float = 30.0
    rerank_low_confidence_threshold: float = 0.2

    # --- OpenAI-like provider (og.vdaily.app): rerank / decisions / embeddings ---
    # The key is read from the OG_API_KEY environment variable only; never commit it.
    og_base_url: str = "https://og.vdaily.app"
    og_api_key: str = ""
    reranker_base_url: str = ""  # empty = {og_base_url}/rerank/v1
    reranker_model: str = "decision-rerank"
    reranker_api_key: str = ""  # empty = OG_API_KEY
    reranker_timeout_s: float = 10.0

    # --- Memory classification (#23): off | rule | decisions ---
    memory_classifier: Literal["off", "rule", "decisions"] = "off"
    decisions_base_url: str = ""  # empty = {og_base_url}/decision/v1 (POST .../decisions)
    decisions_model: str = "auto-classifier"
    decisions_api_key: str = ""  # empty = OG_API_KEY
    decisions_timeout_s: float = 5.0
    decisions_min_confidence: float = 0.6
    admission_threshold: float = 0.6

    # --- Knowledge graph extraction: rule | decisions | llm ---
    # "decisions" uses the DECISIONS_* endpoint above; both model modes send content to the provider.
    graph_extraction: Literal["rule", "decisions", "llm"] = "rule"
    graph_llm_base_url: str = ""  # empty = {og_base_url}/v1 (POST .../chat/completions)
    graph_llm_model: str = ""  # required for "llm"
    graph_llm_api_key: str = ""  # empty = OG_API_KEY
    graph_llm_timeout_s: float = 60.0
    cors_origins: list[str] = ["http://localhost:4321"]
    max_upload_bytes: int = 512 * 1024 * 1024  # largest file that can be stored
    max_index_bytes: int = 50 * 1024 * 1024  # larger files are stored but never processed
    # OpenAI-like speech to text (POST {base}/audio/transcriptions); off without a URL and a model.
    transcribe_base_url: str = ""
    transcribe_model: str = ""
    transcribe_api_key: str = ""
    # Apple Vision, on-device LLM, translation and speech over HTTP (swift-ml); off without a URL.
    swift_ml_base_url: str = ""
    swift_ml_timeout_s: float = 60.0
    swift_ml_languages: str = "vi-VT,en-US"  # recognition languages for document reading
    swift_ml_max_parallel: int = Field(default=4, ge=1, le=16)  # requests at once per process; 2 or more
    swift_ml_insights: bool = True  # analyse files after indexing, when swift-ml is configured
    swift_ml_media_timeout_s: float = 600.0  # transcription, video analysis and face grouping
    swift_ml_speech_locale: str = ""  # transcribe in this language through swift-ml unless another is picked
    swift_ml_video: bool = True  # read the key frame of uploaded videos
    speech_cache_max_bytes: int = 200 * 1024 * 1024  # generated speech, least recently used first out
    # ezBookkeeping, where an invoice draft is written once the user confirms it; off without URL and token.
    ezbookkeeping_base_url: str = ""
    ezbookkeeping_token: str = ""  # an API token; never logged or returned
    ezbookkeeping_account_id: str = ""  # preselected in the draft
    ezbookkeeping_category_id: str = ""  # preselected in the draft, an expense sub-category
    photo_cache_max_bytes: int = Field(default=512 * 1024**2, ge=0)  # derived views of images, per tenant

    # --- Enterprise SaaS Multi-Tenancy, Auth, Queue, Object Storage & Observability ---
    auth_mode: Literal["disabled", "enterprise"] = "disabled"
    jwt_secret: str = "change-me-enterprise-jwt-secret"
    jwt_ttl_seconds: int = 3600
    admin_bootstrap_key: str = ""
    vdaily_room_service_token: str = Field(default="", repr=False)
    default_tenant_id: str = "default"
    database_url: str = ""
    redis_url: str = ""
    rate_limit_rpm: int = 0  # 0 = disabled by default; set e.g. 600 in enterprise prod
    # Original files: "s3" makes the bucket the source of truth, "local" keeps them in DATA_DIR,
    # "auto" picks s3 when S3_ENDPOINT_URL, S3_BUCKET and both keys are set.
    blob_backend: Literal["auto", "local", "s3"] = "auto"
    s3_endpoint_url: str = ""
    s3_public_endpoint_url: str = ""  # host browsers can reach, for presigned links; empty = s3_endpoint_url
    s3_bucket: str = ""
    s3_access_key: str = ""
    s3_secret_key: str = ""
    s3_region: str = "us-east-1"  # Garage: "garage"; Cloudflare R2: "auto"
    s3_force_path_style: bool = True
    s3_prefix: str = ""
    s3_timeout_s: float = 60.0
    s3_presign_ttl_s: int = Field(default=300, ge=1, le=604800)
    blob_cache_max_bytes: int = Field(default=2 * 1024**3, ge=0)  # local read cache for S3 originals
    document_trash_days: int = Field(default=30, ge=0)  # deleted documents can be restored for this long
    metrics_enabled: bool = True

    # --- Web sources ---
    web_allow_private: bool = False  # true lets users fetch hosts on the private network
    web_user_agent: str = "memory-lab-crawler/1.0"
    # Run queued jobs and scheduled refreshes inside the API process.
    # "auto" = only without Redis, where no separate worker is expected.
    embedded_worker: Literal["auto", "on", "off"] = "auto"

    # --- Action log (request + outbound call trace for debugging) ---
    action_log_enabled: bool = True
    action_log_max_entries: int = 5000  # in-memory ring buffer size
    action_log_file_max_mb: int = 20  # JSONL at DATA_DIR/logs/actions.jsonl, rotated to .1


def resolve_embedding_api_key(settings: Settings) -> str:
    """EMBEDDING_API_KEY, or OG_API_KEY when the embedding endpoint is the og provider."""
    if settings.embedding_api_key:
        return settings.embedding_api_key
    og_base = settings.og_base_url.rstrip("/")
    if og_base and settings.embedding_base_url.rstrip("/").startswith(og_base):
        return settings.og_api_key
    return ""
