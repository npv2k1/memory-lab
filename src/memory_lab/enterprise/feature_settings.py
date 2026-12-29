"""Per-tenant switches for retrieval, classification and document processing (GET/PUT /settings/features).

Values saved from the UI live in ``settings/features.json`` and override the environment defaults;
deleting them restores the defaults. ``sync`` compares the file's mtime, so other API replicas
pick up a change on their next request. Jobs carry their full config, so the worker needs no sync.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, Field, ValidationError, model_validator

from memory_lab.core.config import Settings
from memory_lab.core.models import (
    SIZE_FIELDS,
    ChunkerName,
    GraphExtraction,
    MemoryStrategyName,
    ParserName,
    PipelineConfig,
    RerankMode,
    SearchMode,
    SizeUnit,
    resolve_sizes,
    utc_now_iso,
)
from memory_lab.documents.pipeline.service import DocumentPipeline
from memory_lab.memory.classifier import build_memory_classifier
from memory_lab.memory.service import MemoryService
from memory_lab.storage.filesystem.store import FileStore

if TYPE_CHECKING:
    from memory_lab.enterprise.tenant_registry import TenantServices

logger = logging.getLogger("memory_lab.settings")

SETTINGS_KEY = "settings/features.json"
ClassifierMode = Settings.model_fields["memory_classifier"].annotation


class FeatureSettings(BaseModel):
    # Search
    reranker: RerankMode = "feature"
    rerank_top_n: int = Field(default=50, ge=1, le=200)
    mmr_lambda: float | None = Field(default=None, ge=0.0, le=1.0)  # None = off
    search_mode: SearchMode = "hybrid"
    # Memory
    memory_strategy: MemoryStrategyName = "hybrid"
    memory_classifier: ClassifierMode = "off"  # type: ignore[valid-type]
    # Document processing, used for fields a process request leaves out
    parser: ParserName = "auto"
    chunker: ChunkerName = "auto"
    size_unit: SizeUnit = "tokens"
    chunk_size: int = Field(default=512, ge=100, le=10000)
    overlap: int = Field(default=64, ge=0)
    contextual_header: bool = True
    enrich: bool = True
    # Knowledge graph: applies to new memories at once, to documents at their next processing
    graph_extraction: GraphExtraction = "rule"

    @model_validator(mode="after")
    def _consistent(self) -> FeatureSettings:
        if self.overlap >= self.chunk_size:
            raise ValueError("overlap must be smaller than chunk_size")
        if self.chunker == "hybrid" and self.parser in ("text", "apple"):
            raise ValueError("Hybrid chunking requires the docling or auto parser")
        return self

    @classmethod
    def from_env(cls, settings: Settings) -> FeatureSettings:
        env_names = {"size_unit": "default_size_unit", "chunk_size": "default_chunk_size", "overlap": "default_chunk_overlap"}
        return cls(
            **resolve_sizes({k: getattr(settings, v) for k, v in env_names.items() if v in settings.model_fields_set}),
            reranker=settings.default_reranker,
            rerank_top_n=settings.rerank_top_n,
            mmr_lambda=settings.mmr_lambda,
            search_mode=settings.default_search_mode,
            memory_strategy=settings.default_memory_strategy,  # type: ignore[arg-type]
            memory_classifier=settings.memory_classifier,
            parser=settings.default_parser,
            chunker=settings.default_chunker,
            contextual_header=settings.contextual_header,
            enrich=settings.enrich_documents,
            graph_extraction=settings.graph_extraction,
        )

    def pipeline_config(self, request: PipelineConfig | None = None) -> PipelineConfig:
        """Fields set in the request win; the rest come from these settings."""
        defaults = {name: getattr(self, name) for name in PipelineConfig.model_fields}
        requested = request.model_dump(exclude_unset=True) if request else {}
        config = PipelineConfig(**{**defaults, **requested, **resolve_sizes(requested, defaults)})
        config.parser_from_defaults = (
            request.parser_from_defaults if request and "parser" in requested else self.parser == "apple"
        )
        return config


def _messages(exc: ValidationError) -> str:
    return "; ".join(
        f"{'.'.join(map(str, e['loc']))}: {e['msg']}" if e["loc"] else e["msg"].removeprefix("Value error, ")
        for e in exc.errors()
    )


class FeatureSettingsService:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.defaults = FeatureSettings.from_env(settings)

    def _read(self, store: FileStore) -> dict[str, Any]:
        try:
            return store.get(SETTINGS_KEY)
        except FileNotFoundError:
            return {}

    def current(self, store: FileStore) -> FeatureSettings:
        overrides = self._read(store).get("overrides", {})
        defaults = self.defaults.model_dump()
        try:
            return FeatureSettings.model_validate({**defaults, **overrides, **resolve_sizes(overrides, defaults)})
        except ValidationError as exc:
            # New environment defaults can clash with saved values; every request reads these settings.
            logger.warning("Saved feature settings ignored, using environment defaults: %s", _messages(exc))
            return self.defaults

    def public(self, store: FileStore) -> dict[str, Any]:
        saved = self._read(store)
        og_key = self.settings.og_api_key
        return {
            "settings": self.current(store).model_dump(),
            "defaults": self.defaults.model_dump(),
            "overridden": sorted(saved.get("overrides", {})),
            "updated_at": saved.get("updated_at"),
            # Without a key these modes run on their local fallback.
            "provider_keys": {
                "cross_encoder": bool(self.settings.reranker_api_key or og_key),
                "decisions": bool(self.settings.decisions_api_key or og_key),
                "graph_llm": bool((self.settings.graph_llm_api_key or og_key) and self.settings.graph_llm_model),
            },
        }

    def update(self, store: FileStore, changes: dict[str, Any]) -> None:
        unknown = sorted(set(changes) - set(FeatureSettings.model_fields))
        if unknown:
            raise ValueError(f"Unknown settings: {', '.join(unknown)}")
        with store.lock("feature_settings"):
            overrides = {**self._read(store).get("overrides", {}), **changes}
            defaults = self.defaults.model_dump()
            if any(name in changes for name in SIZE_FIELDS):  # saved together: a size means nothing without its unit
                overrides |= resolve_sizes(changes, self.current(store).model_dump())
            try:
                valid = FeatureSettings.model_validate(
                    {**defaults, **overrides, **resolve_sizes(overrides, defaults)}
                ).model_dump()
            except ValidationError as exc:
                raise ValueError(_messages(exc)) from exc
            store.put(SETTINGS_KEY, {"overrides": {k: valid[k] for k in overrides}, "updated_at": utc_now_iso()})

    def reset(self, store: FileStore) -> None:
        store.path(SETTINGS_KEY).unlink(missing_ok=True)

    def sync(self, services: TenantServices) -> None:
        """Apply the saved settings if they changed since this process last looked."""
        try:
            stamp = services.store.path(SETTINGS_KEY).stat().st_mtime_ns
        except FileNotFoundError:
            stamp = 0
        if stamp == services.features_stamp:
            return
        self.apply(self.current(services.store), services.memory, services.pipeline)
        services.features_stamp = stamp

    def apply(
        self, features: FeatureSettings, memory: MemoryService, pipeline: DocumentPipeline | None = None
    ) -> None:
        for rerank in (memory.rerank, *([pipeline.rerank] if pipeline else [])):
            rerank.default_mode = features.reranker
            rerank.top_n = features.rerank_top_n
            rerank.mmr_lambda = features.mmr_lambda
        classifier = memory.classifier
        if features.memory_classifier != memory.classifier_mode:  # keep fallback counters when unchanged
            classifier = build_memory_classifier(
                self.settings.model_copy(update={"memory_classifier": features.memory_classifier})
            )
        memory.configure_features(features.memory_strategy, classifier, features.memory_classifier)
        if pipeline:  # one extractor per mode, so fallback counters survive a change of other settings
            memory.configure_graph_extraction(pipeline.graph_extractors.get(features.graph_extraction))
