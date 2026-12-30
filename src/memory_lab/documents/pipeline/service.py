import json
import logging
import re
import shutil
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import NamedTuple
from memory_lab.observability import action_log
from memory_lab.core.contracts import DocumentGraph, EmbeddingProvider, SparseIndex, VectorIndex
from memory_lab.core.models import (
    Chunk,
    Document,
    DocumentStatus,
    EnrichmentArtifact,
    Evidence,
    PipelineConfig,
    PipelineStageName,
    RerankCandidate,
    RerankMode,
    SearchMode,
    VersionScope,
    utc_iso,
    utc_now_iso,
)
from memory_lab.documents.chunkers.metadata import annotate_chunks
from memory_lab.documents.chunkers.service import ChunkingService, resolve_auto
from memory_lab.documents.chunkers.sizes import tokenizer_name
from memory_lab.documents.enrichment.extractor import normalize_name
from memory_lab.documents.enrichment.resolution import canonical_name
from memory_lab.documents.enrichment.graph_extractor import GraphExtractors
from memory_lab.documents.enrichment.service import EnrichmentService
from memory_lab.documents.indexing.service import EmbeddingUnavailable, IndexingService
from memory_lab.documents.normalization.service import NormalizationService
from memory_lab.documents.parsers.apple import is_scanned_pdf
from memory_lab.documents.parsers.service import ParsingService
from memory_lab.drive import access, activity, speech, video
from memory_lab.drive.expense import record_key as expense_key
from memory_lab.drive.faces import forget as forget_faces
from memory_lab.drive.insights import record_key
from memory_lab.drive.models import Conflict
from memory_lab.drive.translate import (
    note_trashed_with_source,
    output_id,
    source_of_translation,
    translations,
    trashed_with_source,
)
from memory_lab.drive.translate import record_key as translation_key
from memory_lab.drive.photos import drop_vectors as drop_photo_vectors
from memory_lab.drive.photos import forget as forget_photos
from memory_lab.providers.swift_ml import SwiftMLClient
from memory_lab.retrieval.fusion import fuse_evidence
from memory_lab.retrieval.rerank import RerankPipeline
from memory_lab.retrieval.sparse import BM25Index
from memory_lab.storage.filesystem.mime import READABLE_IMAGES, extension_of, is_indexable
from memory_lab.storage.filesystem.store import FileStore, digest
from memory_lab.storage.graph.store import FileGraphStore

logger = logging.getLogger(__name__)

STAGE_ARTIFACTS: dict[PipelineStageName, list[str]] = {
    "parse": ["parsed.json", "parsed_blocks.json", "normalized.json", "chunks.json", "enriched.json", "vectors.json"],
    "normalize": ["normalized.json", "chunks.json", "enriched.json", "vectors.json"],
    "chunk": ["chunks.json", "enriched.json", "vectors.json"],
    "enrich": ["enriched.json"],
    "index": ["vectors.json"],
}


MAX_ENTITY_WORDS = 5
RUN_ID = re.compile(r"[0-9a-f]{64}")
REPARSE = "reparse.json"  # marks a run whose parse stage was invalidated
BULK_BATCH = 100  # documents locked at once in a bulk change; each lock is an open file

Runs = dict[str, list[tuple[str, dict]]]  # document_id -> (run id, manifest)


def _batches(identities: list[str]) -> list[list[str]]:
    ordered = sorted(set(identities))
    return [ordered[start:start + BULK_BATCH] for start in range(0, len(ordered), BULK_BATCH)]


def _expired(doc: dict) -> bool:
    return doc.get("status") == "trashed" and (doc.get("purge_after") or "") <= utc_now_iso()


class LatestRuns(NamedTuple):
    runs: dict[tuple[str, str], str]  # (document_id, version) -> newest completed run
    versions: dict[str, str]  # document_id -> newest version with a completed run
    pending_dense: frozenset[tuple[str, str]]  # latest run has only sparse/graph search


class DocumentPipeline:
    revision = "4"

    def __init__(
        self,
        store: FileStore,
        embedding: EmbeddingProvider,
        index: VectorIndex,
        embedding_identity: str,
        *,
        parsing: ParsingService | None = None,
        normalization: NormalizationService | None = None,
        chunking: ChunkingService | None = None,
        enrichment: EnrichmentService | None = None,
        indexing: IndexingService | None = None,
        sparse_index: SparseIndex | None = None,
        rerank: RerankPipeline | None = None,
        tenant_id: str = "default",
        graph: DocumentGraph | None = None,
        graph_extractors: GraphExtractors | None = None,
        swift_ml: SwiftMLClient | None = None,
    ):
        self.tenant_id = tenant_id
        self.store, self.embedding, self.index = store, embedding, index
        self.rerank = rerank or RerankPipeline()
        self.embedding_identity = embedding_identity
        self.namespace = digest(embedding_identity.encode())[:16]
        self.swift_ml = swift_ml
        self.parsing = parsing or ParsingService(store, swift_ml=swift_ml)
        self._scans: dict[str, bool] = {}  # content hash -> whether the PDF has scanned pages
        self.normalization = normalization or NormalizationService(store)
        self.chunking = chunking or ChunkingService(store)
        self.enrichment = enrichment or EnrichmentService(store)
        self.graph_extractors = graph_extractors or GraphExtractors()
        self.indexing = indexing or IndexingService(store, embedding)
        self.sparse_index = sparse_index or BM25Index(store)
        self.graph: DocumentGraph = graph or FileGraphStore(store)
        self.trash_days = 30
        self.max_index_bytes = 50 * 1024 * 1024
        # Called with (pipeline, document_id, version) after a version was indexed, e.g. to queue more work.
        self.on_indexed: Callable[[DocumentPipeline, str, str], None] | None = None

    def configure_embedding(self, embedding: EmbeddingProvider, embedding_identity: str) -> None:
        """Hot-swap the active embedding provider and namespace without restarting."""
        self.embedding = embedding
        self.embedding_identity = embedding_identity
        self.namespace = digest(embedding_identity.encode())[:16]
        self.indexing.embedding = embedding

    def _validate_and_spec(self, identity: str, document_version: str, config: PipelineConfig):
        if config.overlap >= config.chunk_size:
            raise ValueError("overlap must be smaller than chunk_size")
        doc = self.store.document(identity, document_version)
        self._require_indexable(doc)
        if config.parser_from_defaults:
            config = self._fit_default_parser(doc, config)
        if video.parsed(self.store, doc):
            config = config.model_copy(update={"parser": "apple", "chunker": "fixed"})
        config = resolve_auto(config, doc.filename, apple=self._needs_apple(doc, config))
        if config.parser == "apple" and not self.reads_images:
            raise ValueError("Chưa cấu hình xử lý Apple: đặt SWIFT_ML_BASE_URL")
        if config.chunker == "hybrid" and config.parser == "apple":
            raise ValueError("Trình đọc apple không dùng được với cách chia đoạn hybrid: chọn fixed hoặc tự chọn")
        if config.chunker == "hybrid" and config.parser != "docling":
            raise ValueError("Hybrid chunking requires Docling")
        parser_version = self.parsing.version(config.parser)
        spec = {
            **config.model_dump(),
            "embedding_namespace": self.namespace,
            "pipeline_revision": self.revision,
            "parser_version": parser_version,
        }
        if config.size_unit == "tokens":
            spec["tokenizer"] = tokenizer_name()  # another tokenizer cuts elsewhere
        hashed = dict(spec)
        if not config.enrich or config.graph_extraction == "rule":
            del hashed["graph_extraction"]  # runs made before this setting keep their id
        run_id = digest(json.dumps([identity, doc.version, hashed], sort_keys=True).encode())
        return doc, config, spec, run_id

    @property
    def reads_images(self) -> bool:
        """Whether swift-ml is configured, so images and scanned PDFs can be read."""
        return self.swift_ml is not None and self.swift_ml.configured

    def _fit_default_parser(self, doc: Document, config: PipelineConfig) -> PipelineConfig:
        """A default of ``apple`` means ``auto`` where that parser cannot do the work."""
        readable = doc.mime_type in READABLE_IMAGES or extension_of(doc.filename).lower() == ".pdf"
        keep = config.parser != "apple" or (self.reads_images and readable and config.chunker != "hybrid")
        return config if keep else config.model_copy(update={"parser": "auto"})

    def _needs_apple(self, doc: Document, config: PipelineConfig) -> bool:
        """Whether ``auto`` means the Apple parser. Asking for hybrid chunking means Docling."""
        if not self.reads_images or config.parser != "auto" or config.chunker == "hybrid":
            return False
        if doc.mime_type in READABLE_IMAGES:
            return True
        if extension_of(doc.filename).lower() != ".pdf":
            return False
        if doc.content_hash not in self._scans:  # the content of a version never changes
            self._scans[doc.content_hash] = is_scanned_pdf(self.store.raw_path(doc))
        return self._scans[doc.content_hash]

    def require_active(self, identity: str, version: str) -> Document:
        """What processing needs: an indexable document outside the trash that the caller may change."""
        access.current(self.store).require_file(identity, edit=True)
        doc = self.store.document(identity, version)
        if doc.status == "trashed":
            raise ValueError("Document is in the trash: restore it first")
        self._require_indexable(doc)
        return doc

    def _require_indexable(self, doc: Document) -> None:
        if video.parsed(self.store, doc):  # its key frame was read: that is what gets indexed
            return
        if not is_indexable(doc, self.max_index_bytes, images=self.reads_images):
            images = "ảnh, " if self.reads_images else ""
            raise ValueError(
                f"“{doc.filename}” chỉ lưu trữ: chỉ đọc được PDF, DOCX, {images}Markdown, text, HTML và mã nguồn "
                f"không quá {self.max_index_bytes // (1024 * 1024)} MB (MAX_INDEX_BYTES)."
            )

    def prepare_run(self, identity: str, document_version: str, config: PipelineConfig) -> dict:
        """Validate config and write initial manifest for background processing."""
        self.require_active(identity, document_version)
        doc, config, spec, run_id = self._validate_and_spec(identity, document_version, config)
        prefix = f"runs/{run_id}"
        now = utc_now_iso()
        manifest = {
            "pipeline_run_id": run_id,
            "document_id": identity,
            "version": doc.version,
            "config": spec,
            "status": "processing",
            "current_stage": "queued",
            "progress": 5,
            "stages": {
                "parse": "pending",
                "normalize": "pending",
                "chunk": "pending",
                "enrich": "pending" if config.enrich else "skipped",
                "index": "pending",
            },
            "stage_details": {},
            "started_at": now,
            "updated_at": now,
        }
        with self.store.lock(run_id):
            self.store.put(f"{prefix}/manifest.json", manifest)
        return manifest

    def _persist_progress(
        self,
        prefix: str,
        manifest: dict,
        *,
        stage: str,
        progress: int,
        stage_status: str | None = None,
        detail: dict | None = None,
    ) -> None:
        manifest["current_stage"] = stage
        manifest["progress"] = progress
        if stage_status and stage in manifest["stages"]:
            manifest["stages"][stage] = stage_status
        if detail:
            manifest.setdefault("stage_details", {})[stage] = detail
        manifest["updated_at"] = utc_now_iso()
        self.store.put(f"{prefix}/manifest.json", manifest)

    def process(self, identity: str, document_version: str, config: PipelineConfig) -> dict:
        with action_log.span(
            "pipeline", "process", quiet=True, document_id=identity, version=document_version,
            parser=config.parser, chunker=config.chunker, enrich=config.enrich,
        ) as span:
            try:
                manifest = self._process(identity, document_version, config)
            finally:
                self._catch_up(identity, document_version)
            span.update(pipeline_run_id=manifest.get("pipeline_run_id"), chunk_count=manifest.get("chunk_count"))
        if self.on_indexed:
            try:
                self.on_indexed(self, identity, document_version)
            except Exception:  # the file is indexed: follow-up work must not turn that into a failure
                logger.exception("on_indexed_failed", extra={"document_id": identity})
        return manifest

    def _process(self, identity: str, document_version: str, config: PipelineConfig) -> dict:
        doc, config, spec, run_id = self._validate_and_spec(identity, document_version, config)
        prefix = f"runs/{run_id}"
        now = utc_now_iso()
        with self.store.lock(run_id):
            try:
                self.require_active(identity, document_version)
            except ValueError as exc:
                self._fail_queued(f"{prefix}/manifest.json", exc)
                raise
            manifest = {
                "pipeline_run_id": run_id,
                "document_id": identity,
                "version": doc.version,
                "config": spec,
                "status": "processing",
                "current_stage": "parse",
                "progress": 10,
                "stages": {
                    "parse": "running",
                    "normalize": "pending",
                    "chunk": "pending",
                    "enrich": "pending" if config.enrich else "skipped",
                    "index": "pending",
                },
                "stage_details": {},
                "started_at": now,
                "updated_at": now,
            }
            self.store.put(f"{prefix}/manifest.json", manifest)
            try:
                chunks, enrichment_summary = self._artifacts(doc, config, prefix, run_id, manifest)
                # Stored chunks can predate a rename or new tags.
                chunks = self._with_metadata(self.store.document(identity, document_version), chunks, prefix)
                self._persist_progress(prefix, manifest, stage="index", progress=88, stage_status="running")
                latest = self.latest_runs()
                try:
                    manifest["reused_vectors"] = self.indexing.index(
                        chunks, prefix, self.namespace, self.index, contextual_header=config.contextual_header,
                        previous_run=latest.runs.get((doc.id, latest.versions.get(doc.id, ""))),
                    )
                    manifest["dense_status"] = "completed"
                except EmbeddingUnavailable as exc:
                    # BM25 and graph search do not need embeddings. A retry of this run can
                    # build the missing vectors from the existing parsing/chunking artifacts.
                    manifest.update(dense_status="unavailable", dense_error=str(exc))
                    logger.warning("pipeline_dense_unavailable", extra={"pipeline_run_id": run_id})
                self.sparse_index.upsert(chunks, self.namespace)
                manifest["sparse_status"] = "completed"
                if config.enrich:
                    self._update_graph(doc, run_id, chunks, prefix, manifest)
                completed_at = utc_now_iso()
                manifest.update(
                    status="completed",
                    current_stage="completed",
                    progress=100,
                    chunk_count=len(chunks),
                    stages={
                        "parse": "completed",
                        "normalize": "completed",
                        "chunk": "completed",
                        "enrich": "completed" if config.enrich else "skipped",
                        "index": "completed",
                    },
                    enrichment_summary=enrichment_summary,
                    updated_at=completed_at,
                    completed_at=completed_at,
                )
            except Exception as exc:
                failed_stage = manifest.get("current_stage", "unknown")
                if failed_stage in manifest.get("stages", {}):
                    manifest["stages"][failed_stage] = "failed"
                manifest.update(
                    status="failed",
                    error_type=type(exc).__name__,
                    error_message=str(exc),
                    updated_at=utc_now_iso(),
                )
                self.store.put(f"{prefix}/manifest.json", manifest)
                logger.exception("pipeline_failed", extra={"pipeline_run_id": run_id})
                raise
            self._store_run(doc, prefix, manifest)
            self.store.put(f"{prefix}/manifest.json", manifest)
            return manifest

    def _fail_queued(self, key: str, exc: Exception) -> None:
        """End a run that prepare_run announced; a finished run keeps its manifest."""
        if self.store.path(key).exists() and (queued := self.store.get(key)).get("status") == "processing":
            self.store.put(
                key, {**queued, "status": "failed", "error_type": type(exc).__name__, "error_message": str(exc),
                      "updated_at": utc_now_iso()}
            )

    def _update_graph(self, doc: Document, run_id: str, chunks: list[Chunk], prefix: str, manifest: dict) -> None:
        """The run is searchable without the graph, so an error is recorded; processing again retries."""
        try:
            enriched = EnrichmentArtifact.model_validate(self.store.get(f"{prefix}/enriched.json"))
            self.graph.upsert_document(doc, run_id, chunks, enriched)
        except Exception as exc:
            manifest["graph_error"] = f"{type(exc).__name__}: {exc}"
            logger.warning("document_graph_update_failed", extra={"pipeline_run_id": run_id})

    def _delete_from_graph(self, **filters: str) -> None:
        try:
            self.graph.delete_chunks(**filters)
        except Exception:
            logger.warning("document_graph_delete_failed", extra=filters)

    def _store_run(self, doc: Document, prefix: str, manifest: dict) -> None:
        """Copy a finished run next to the original in S3, so indexes can be rebuilt without re-parsing.

        The run already works locally, so an S3 error is recorded in the manifest instead of failing
        it; processing the document again retries the copy.
        """
        if self.store.blobs is None or doc.storage_key is None:
            return
        run_id = manifest["pipeline_run_id"]
        try:
            self.store.blobs.put_run(
                doc, run_id, manifest, self.store.get(f"{prefix}/parsed_blocks.json"), self.store.get(f"{prefix}/chunks.json")
            )
            manifest["stored_in_s3"] = True
        except Exception as exc:
            manifest.update(stored_in_s3=False, storage_error=f"{type(exc).__name__}: {exc}")
            logger.warning("run_copy_to_s3_failed", extra={"pipeline_run_id": run_id})

    def _delete_stored_run(self, manifest: dict, run_id: str) -> None:
        if self.store.blobs is None:
            return
        try:
            doc = self.store.document(manifest["document_id"], manifest["version"])
        except (FileNotFoundError, KeyError):
            return
        if doc.storage_key:
            self.store.blobs.delete_run(doc, run_id)

    def _artifacts(self, doc, config: PipelineConfig, prefix: str, run_id: str, manifest: dict | None = None):
        self._reuse_parse(doc, config, prefix)
        parsed = self.parsing.parse(doc, config.parser, prefix)
        self.store.path(f"{prefix}/{REPARSE}").unlink(missing_ok=True)
        if manifest is not None:
            self._persist_progress(
                prefix, manifest, stage="parse", progress=25, stage_status="completed",
                detail={"block_count": len(parsed.blocks)},
            )
            self._persist_progress(prefix, manifest, stage="normalize", progress=35, stage_status="running")

        normalized = self.normalization.normalize(doc, parsed, prefix)
        if manifest is not None:
            self._persist_progress(
                prefix, manifest, stage="normalize", progress=45, stage_status="completed",
                detail={"block_count": len(normalized.blocks)},
            )
            self._persist_progress(prefix, manifest, stage="chunk", progress=55, stage_status="running")

        chunks = self.chunking.chunk(
            normalized, parsed.artifact, config, prefix, run_id,
            annotate=lambda raw: annotate_chunks(
                raw, doc, normalized.blocks,
                tenant_id=self.tenant_id,
                parser=config.parser,
                parser_version=self.parsing.version(config.parser),
                chunker=config.chunker,
                embedding_model=str(getattr(self.embedding, "model", "") or ""),
            ),
        )
        if manifest is not None:
            self._persist_progress(
                prefix, manifest, stage="chunk", progress=68, stage_status="completed",
                detail={"chunk_count": len(chunks)},
            )

        enrichment_summary = None
        if config.enrich:
            if manifest is not None:
                self._persist_progress(prefix, manifest, stage="enrich", progress=75, stage_status="running")
            enriched = self.enrichment.enrich(
                chunks, prefix=prefix, pipeline_run_id=run_id, document_id=doc.id, version=doc.version,
                # "rule" keeps the extractor of the enrichment service.
                extractor=None if config.graph_extraction == "rule"
                else self.graph_extractors.get(config.graph_extraction),
            )
            enrichment_summary = {
                "entity_count": len(enriched.entities),
                "relation_count": len(enriched.relations),
                "temporal_count": len(enriched.temporal),
            }
            if manifest is not None:
                self._persist_progress(
                    prefix, manifest, stage="enrich", progress=84, stage_status="completed",
                    detail=enrichment_summary,
                )
        return chunks, enrichment_summary

    def _reuse_parse(self, doc: Document, config: PipelineConfig, prefix: str) -> None:
        """Copy the parsed blocks of another run of this file: parsing a PDF again is slow.

        Only the parser and its version decide the result, e.g. ``graph_extraction`` does not.
        """
        if self.store.path(f"{prefix}/parsed_blocks.json").exists() or self.store.path(f"{prefix}/{REPARSE}").exists():
            return
        wanted = (config.parser, self.parsing.version(config.parser))
        for run_id, _namespace, _status in self._runs_of(doc):
            try:
                other = self.store.get(f"runs/{run_id}/manifest.json").get("config") or {}
                if (other.get("parser"), other.get("parser_version")) != wanted:
                    continue
                artifact = self.store.get(f"runs/{run_id}/parsed.json")
                blocks = self.store.get(f"runs/{run_id}/parsed_blocks.json")
            except (FileNotFoundError, ValueError):  # not parsed, being deleted, or damaged
                continue
            self.store.put(f"{prefix}/parsed.json", artifact)
            self.store.put(f"{prefix}/parsed_blocks.json", blocks)
            return

    def invalidate(self, run_id: str, stages: list[PipelineStageName]) -> dict:
        prefix = f"runs/{run_id}"
        manifest_key = f"{prefix}/manifest.json"
        with self.store.lock(run_id):
            manifest = self.store.get(manifest_key)
            removed: list[str] = []
            files_to_remove: set[str] = set()
            for stage in stages:
                if stage not in STAGE_ARTIFACTS:
                    raise ValueError(f"Unknown pipeline stage: {stage}")
                files_to_remove.update(STAGE_ARTIFACTS[stage])
            for filename in sorted(files_to_remove):
                artifact_path = self.store.path(f"{prefix}/{filename}")
                if artifact_path.exists():
                    artifact_path.unlink()
                    removed.append(filename)
            if "parse" in stages:  # asked to parse again: do not take another run's result
                self.store.put(f"{prefix}/{REPARSE}", {})
            stage_status = dict(manifest.get("stages") or {})
            for stage, affected in STAGE_ARTIFACTS.items():
                if any(f in files_to_remove for f in affected[:1]) or stage in stages:
                    stage_status[stage] = "invalidated"
            manifest["status"] = "invalidated"
            manifest["stages"] = stage_status
            manifest["invalidated_stages"] = sorted(set(stages))
            manifest["removed_artifacts"] = removed
            manifest["updated_at"] = utc_now_iso()
            self.store.put(manifest_key, manifest)
            return manifest

    def delete_run(self, run_id: str) -> dict:
        """Delete a pipeline run's artifacts and remove its indexed chunks from Qdrant and BM25."""
        run_dir = self.store.path(f"runs/{run_id}")
        if not run_dir.exists():
            raise FileNotFoundError(f"Pipeline run not found: {run_id}")
        namespaces = {self.namespace}
        manifest: dict = {}
        manifest_path = run_dir / "manifest.json"
        if manifest_path.exists():
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                ns = (manifest.get("config") or {}).get("embedding_namespace")
                if ns:
                    namespaces.add(ns)
            except Exception:
                pass
        self._delete_stored_run(manifest, run_id)
        with self.store.lock(run_id):
            for ns in namespaces:
                if hasattr(self.index, "delete_by_filter"):
                    try:
                        self.index.delete_by_filter({"pipeline_run_id": run_id}, ns)
                    except Exception:
                        logger.warning("qdrant_delete_run_failed", extra={"pipeline_run_id": run_id})
                if hasattr(self.sparse_index, "delete_by_filter"):
                    try:
                        self.sparse_index.delete_by_filter({"pipeline_run_id": run_id}, ns)
                    except Exception:
                        logger.warning("bm25_delete_run_failed", extra={"pipeline_run_id": run_id})
            self._delete_from_graph(run_id=run_id)
            shutil.rmtree(run_dir, ignore_errors=True)
        return {"deleted": True, "pipeline_run_id": run_id}

    def delete_failed_runs(self, identity: str, version: str) -> None:
        for run_id, _namespace, status in self._runs_of(self.store.document(identity, version)):
            if status == "failed":
                self.delete_run(run_id)

    def _versions(self, identity: str, version: str | None) -> list[Document]:
        docs = [
            Document.model_validate_json(path.read_text())
            for path in self.store.path(f"documents/{identity}").glob("*/metadata.json")
        ]
        docs = [doc for doc in docs if version in (None, doc.version)]
        if not docs:
            raise FileNotFoundError(f"Document not found: {identity}")
        return docs

    def _runs_of(self, doc: Document) -> list[tuple[str, str, str]]:
        """(run id, index namespace, status) of every run of this version."""
        runs = []
        for path in self.store.path("runs").glob("*/manifest.json"):
            try:
                manifest = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):  # being deleted, or damaged
                continue
            if (manifest.get("document_id"), manifest.get("version")) == (doc.id, doc.version):
                namespace = (manifest.get("config") or {}).get("embedding_namespace") or self.namespace
                runs.append((path.parent.name, namespace, manifest.get("status") or ""))
        return runs

    def _set_payload(self, payload: dict, filters: dict[str, str], namespaces: set[str]) -> None:
        for namespace in namespaces:
            self.index.set_payload(payload, filters, namespace)
            self.sparse_index.set_payload(payload, filters, namespace)

    def _set_index_status(self, doc: Document, status: DocumentStatus) -> None:
        namespaces = {self.namespace, *(namespace for _run, namespace, _status in self._runs_of(doc))}
        self._set_payload({"doc_status": status}, {"document_id": doc.id, "version": doc.version}, namespaces)

    def sync_metadata(self, doc: Document) -> None:
        """Copy the name and tags of ``doc`` onto its indexed chunks and the chunks stored by its runs.

        The caller holds the lock of the document.
        """
        runs = self._runs_of(doc)
        namespaces = {self.namespace, *(namespace for _run, namespace, _status in runs)}
        filters = {"document_id": doc.id, "version": doc.version}
        # Also reaches runs whose stored chunks were invalidated but are still indexed.
        self._set_payload({"filename": doc.filename, "tags": doc.tags}, filters, namespaces)
        self._sync_runs(doc, runs)

    def _sync_runs(self, doc: Document, runs: list[tuple[str, str, str]]) -> None:
        for run_id, namespace, status in runs:
            # A working run holds its lock until it ends, and then catches up by itself (_catch_up).
            if status != "processing":
                with self.store.lock(run_id):
                    self._sync_run(doc, run_id, namespace)

    def _sync_run(self, doc: Document, run_id: str, namespace: str) -> None:
        key = f"runs/{run_id}/chunks.json"
        if not self.store.path(key).exists():
            return
        rows = self.store.get(key)
        changes = self._metadata_changes(doc, rows[0]) if rows else {}
        if not changes:
            return
        filters = {"document_id": doc.id, "version": doc.version, "pipeline_run_id": run_id}
        self._set_payload(changes, filters, {namespace})
        self.store.put(key, [{**row, **changes} for row in rows])  # last: after an error this repeats

    @staticmethod
    def _metadata_changes(doc: Document, chunk: dict) -> dict:
        changes: dict = {}
        if chunk.get("filename") != doc.filename:
            changes["filename"] = doc.filename
            if chunk.get("title") == Path(chunk.get("filename") or "").stem:  # no heading: the name is the title
                changes["title"] = Path(doc.filename).stem
        if chunk.get("tags") != doc.tags:
            changes["tags"] = doc.tags
        return changes

    def _with_metadata(self, doc: Document, chunks: list[Chunk], prefix: str) -> list[Chunk]:
        changes = self._metadata_changes(doc, chunks[0].model_dump())
        if not changes:
            return chunks
        chunks = [chunk.model_copy(update=changes) for chunk in chunks]
        self.store.put(f"{prefix}/chunks.json", [chunk.model_dump() for chunk in chunks])
        return chunks

    def _catch_up(self, identity: str, version: str) -> None:
        """A run indexes chunks as active; the document may have been trashed or renamed while it worked.

        Runs outside the run's own lock: deleting a document takes its lock first, then those of its runs.
        """
        with self.store.lock(identity):
            try:
                doc = self.store.document(identity, version)
            except FileNotFoundError:
                return
            if doc.status == "trashed":
                self._set_index_status(doc, "trashed")
            self._sync_runs(doc, self._runs_of(doc))

    def _set_status(self, identity: str, version: str | None, status: DocumentStatus, purge_after: str | None) -> list[str]:
        """Indexes first, metadata last: after an error the same call can be repeated."""
        trashed_at = utc_now_iso() if status == "trashed" else None
        changed = []
        access.current(self.store).require_file(identity, edit=True)
        with self.store.lock_all(self._with_translations([identity])):
            if status == "active":
                self._require_source_there(identity)
            for doc in self._versions(identity, version):
                if doc.status != status:
                    self._apply_status(doc, status, purge_after, trashed_at)
                    changed.append(doc.version)
                elif status == "active":  # repairs an index that a crash left behind
                    self._set_index_status(doc, status)
            self._follow_source(identity)
        if changed:
            activity.record("trashed" if status == "trashed" else "restored", identity)
        return sorted(changed)

    def _apply_status(
        self, doc: Document, status: DocumentStatus, purge_after: str | None, trashed_at: str | None
    ) -> None:
        """Indexes first, metadata last. The caller holds the lock of the document."""
        self._set_index_status(doc, status)
        try:
            changes = {"status": status, "purge_after": purge_after, "trashed_at": trashed_at}
            self.store.save_document(doc.model_copy(update=changes), keep_order=True)
        except Exception:
            self._set_index_status(doc, doc.status)
            raise

    # --- A translation is in the trash when its source is --------------------------------------

    def _with_translations(self, identities: list[str]) -> list[str]:
        """The locks to hold to change these files: theirs and those of their translations."""
        return list(dict.fromkeys([*identities, *(output_id(identity) for identity in identities)]))

    def _require_source_there(self, identity: str) -> None:
        source = source_of_translation(self.store, identity)
        versions = self.store.versions(source) if source else []
        if versions and all(doc.status == "trashed" for doc in versions):
            raise Conflict("Tệp gốc đang ở thùng rác: khôi phục tệp gốc để lấy lại bản dịch")

    def _follow_source(self, identity: str) -> bool:
        """Trash the translation of a file that is all in the trash, or bring back what went that way once
        the file is there again. True when it was trashed now. The caller holds the locks of both."""
        versions = self.store.versions(identity)
        output = output_id(identity)
        copies = self.store.versions(output)
        if not versions or not copies:
            return False
        marked = trashed_with_source(self.store, identity)
        if all(doc.status == "trashed" for doc in versions):
            doomed = [doc for doc in copies if doc.status != "trashed"]
            if not doomed:
                return False
            # Noted first: after an error it is still known what to bring back.
            note_trashed_with_source(self.store, identity, [*{*marked, *(doc.version for doc in doomed)}])
            last = max(versions, key=lambda doc: doc.trashed_at or "")
            for doc in doomed:
                self._apply_status(doc, "trashed", last.purge_after, last.trashed_at)
            activity.record("trashed", output)
            return True
        if marked:
            back = [doc for doc in copies if doc.version in marked and doc.status == "trashed"]
            for doc in back:
                self._apply_status(doc, "active", None, None)
            note_trashed_with_source(self.store, identity, [])
            if back:
                activity.record("restored", output)
        return False

    def follow_source(self, identity: str) -> None:
        """For a file that got a new version while it was in the trash: its translation comes back too."""
        with self.store.lock_all(self._with_translations([identity])):
            self._follow_source(identity)

    def trash_document(self, identity: str, version: str | None = None) -> dict:
        """Hide a document (or one version) from search and lists until it is restored or purged."""
        purge_after = utc_iso(datetime.now(UTC) + timedelta(days=self.trash_days))
        versions = self._set_status(identity, version, "trashed", purge_after)
        return {"trashed": True, "document_id": identity, "versions": versions, "purge_after": purge_after}

    def restore_document(self, identity: str, version: str | None = None) -> dict:
        return {
            "restored": True, "document_id": identity, "versions": self._set_status(identity, version, "active", None)
        }

    def purge_expired(self) -> int:
        """Delete for good what has been in the trash long enough."""
        purged = 0
        for doc in self.store.documents("trashed"):
            if not _expired(doc):
                continue
            try:
                self.delete_document(doc["id"], doc["version"], only_expired=True)
                purged += 1
            except FileNotFoundError:  # restored or deleted meanwhile
                continue
            except Exception:  # e.g. S3 is down: tomorrow's run tries again
                logger.exception("purge_failed", extra={"document_id": doc["id"]})
        return purged

    # --- Bulk changes: one scan of the runs, one change per index ----------------------------

    def _runs_by_document(self) -> Runs:
        runs: Runs = {}
        for path in self.store.path("runs").glob("*/manifest.json"):
            try:
                manifest = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):  # being deleted, or damaged
                continue
            runs.setdefault(manifest.get("document_id"), []).append((path.parent.name, manifest))
        return runs

    def _namespaces(self, identities: list[str], runs: Runs) -> set[str]:
        found = (
            (manifest.get("config") or {}).get("embedding_namespace")
            for identity in identities for _run_id, manifest in runs.get(identity, [])
        )
        return {self.namespace, *(namespace for namespace in found if namespace)}

    def trash_files(
        self,
        identities: list[str],
        also: Callable[[list[Document]], dict] | None = None,
        *,
        patience: float | None = None,
        into: list[str] | None = None,
    ) -> list[str]:
        """Trash every version of several files; returns those that had something left to trash.

        ``also`` returns other metadata of one file (from its versions) that is written together with
        the trashed status, so a file that could not be trashed keeps what it had. The caller has
        checked that these files may be changed. After an error the same call can be repeated; with
        ``patience``, ``Busy`` is raised when a file stays in use that long. ``into`` collects the files
        trashed, also those before an error.
        """
        runs = self._runs_by_document()
        trashed_at = utc_now_iso()
        purge_after = utc_iso(datetime.now(UTC) + timedelta(days=self.trash_days))
        status = {"status": "trashed", "purge_after": purge_after, "trashed_at": trashed_at}
        trashed: list[str] = [] if into is None else into
        # A translation whose source is here too goes with it, and so comes back with it.
        sources, wanted = translations(self.store), set(identities)
        identities = [identity for identity in identities if sources.get(identity) not in wanted]
        for batch in _batches(identities):
            with self.store.lock_all(self._with_translations(batch), patience=patience):
                files = {identity: docs for identity in batch if (docs := self.store.versions(identity))}
                live = [identity for identity, docs in files.items() if any(d.status != "trashed" for d in docs)]
                if live:  # indexes first, metadata last
                    namespaces = self._namespaces(live, runs)
                    self._set_payload({"doc_status": "trashed"}, {"document_id": live}, namespaces)
                try:
                    for identity, docs in files.items():
                        changes = also(docs) if also else {}
                        for doc in docs:
                            own = changes if doc.status == "trashed" else {**status, **changes}
                            if own:
                                self.store.save_document(doc.model_copy(update=own), keep_order=True)
                        if identity in live:
                            trashed.append(identity)
                            activity.record("trashed", identity)
                        for doc in self.store.versions(output_id(identity)):  # it stays with its source
                            if changes:
                                self.store.save_document(doc.model_copy(update=changes), keep_order=True)
                        if self._follow_source(identity):
                            trashed.append(output_id(identity))
                except Exception:
                    self._index_as_stored([identity for identity in live if identity not in trashed])
                    raise
        return trashed

    def _index_as_stored(self, identities: list[str]) -> None:
        """Set the index status of every version back to what its metadata says."""
        for identity in identities:
            for doc in self.store.versions(identity):
                self._set_index_status(doc, doc.status)

    def purge_trashed(self, identities: list[str]) -> list[str]:
        """Delete for good the trashed versions of several files; returns the files that had some.

        The caller has checked that these files may be changed. After an error the same call can be repeated.
        """
        runs = self._runs_by_document()
        purged: list[str] = []
        for batch in _batches(identities):
            with self.store.lock_all(self._with_translations(batch)):  # no restore in between
                doomed = {}
                for identity in batch:
                    versions = [doc.version for doc in self.store.versions(identity) if doc.status == "trashed"]
                    if versions:
                        doomed[identity] = versions
                self._erase(doomed, runs)
                purged.extend(doomed)
        return purged

    def delete_document(
        self, identity: str, version: str | None = None, *, only_expired: bool = False, only_trashed: bool = False
    ) -> dict:
        """Delete a document (or specific version) for good, its runs, and all indexed Qdrant/BM25 entries.

        ``only_expired`` refuses a version that is no longer in the trash or not due yet, ``only_trashed``
        one that was restored.
        """
        doc_root = self.store.path(f"documents/{identity}")
        if not doc_root.exists():
            raise FileNotFoundError(f"Document not found: {identity}")
        access.current(self.store).require_file(identity, edit=True)
        with self.store.lock_all(self._with_translations([identity])):  # no upload, trash or restore in between
            if only_trashed and any(v.status != "trashed" for v in self._versions(identity, version)):
                raise FileNotFoundError(f"Document is not in the trash: {identity}")
            return self._delete_document(identity, version, doc_root, only_expired)

    def _delete_document(self, identity: str, version: str | None, doc_root: Path, only_expired: bool) -> dict:
        # Names come from the disk, never from the request: they end up in rmtree.
        stored = sorted(p.name for p in doc_root.iterdir() if p.is_dir()) if doc_root.exists() else []
        versions_to_delete = [name for name in stored if version in (None, name)]
        if not versions_to_delete:
            raise FileNotFoundError(f"Document version not found: {identity}/{version}")
        if only_expired and not all(_expired(self.store.document(identity, v).model_dump()) for v in versions_to_delete):
            raise FileNotFoundError(f"Document is not due to be purged: {identity}")

        deleted_runs = self._erase({identity: versions_to_delete}, self._runs_by_document())
        return {
            "deleted": True,
            "document_id": identity,
            "deleted_versions": versions_to_delete,
            "deleted_runs": deleted_runs,
        }

    def _erase(self, doomed: dict[str, list[str]], runs: Runs) -> list[str]:
        """Remove these versions, their runs and index entries. The caller holds the document locks, those
        of the translations included: a file that goes whole takes its translation with it.

        Metadata goes last: after an error the same versions are still there to be deleted again.
        """
        doomed = dict(doomed)
        for identity, versions in list(doomed.items()):
            root = self.store.path(f"documents/{identity}")
            copy = self.store.path(f"documents/{output_id(identity)}")
            if copy.exists() and all(p.name in versions for p in root.iterdir() if p.is_dir()):
                names = {*doomed.get(copy.name, []), *(p.name for p in copy.iterdir() if p.is_dir())}
                doomed[copy.name] = sorted(names)
        documents: list[Document] = []
        for identity, versions in doomed.items():
            for version in versions:
                try:
                    documents.append(self.store.document(identity, version))
                except FileNotFoundError:  # directory without metadata
                    continue
        forget_faces(self.store, documents)  # first of all: face data goes even when the rest fails
        drop_photo_vectors(self.store, self.index, self.tenant_id, documents)  # if it fails, the files stay
        namespaces = self._namespaces(list(doomed), runs)
        whole: list[str] = []
        partial: dict[str, list[str]] = {}
        deleted_runs: list[str] = []
        for identity, versions in doomed.items():
            root = self.store.path(f"documents/{identity}")
            everything = all(p.name in versions for p in root.iterdir() if p.is_dir())
            if everything:
                whole.append(identity)
            else:
                partial[identity] = versions
            for version in set(versions) - {doc.version for doc in documents if doc.id == identity}:
                shutil.rmtree(root / version, ignore_errors=True)  # directory without metadata
            for run_id, manifest in runs.get(identity, []):
                run_dir = self.store.path(f"runs/{run_id}")
                if not run_dir.exists() or not (everything or manifest.get("version") in versions):
                    continue
                self._delete_stored_run(manifest, run_id)
                with self.store.lock(run_id):
                    self._delete_from_graph(run_id=run_id)
                    shutil.rmtree(run_dir, ignore_errors=True)
                deleted_runs.append(run_id)

        # By document, so that orphaned index entries go too.
        for namespace in namespaces:
            if whole:
                self._drop_from_index({"document_id": whole}, namespace)
            for identity, versions in partial.items():
                self._drop_from_index({"document_id": identity, "version": versions}, namespace)
        for identity in whole:
            self._delete_from_graph(document_id=identity)
        for identity, versions in partial.items():
            for version in versions:
                self._delete_from_graph(document_id=identity, version=version)

        for doc in documents:  # before the metadata, so a repeated purge still finds them
            self.store.path(record_key(doc.id, doc.version)).unlink(missing_ok=True)
        # Translations first: stopped half way, the source is still there to be purged again.
        copies = {output_id(identity) for identity in doomed}
        documents.sort(key=lambda doc: doc.id not in copies)
        forget_photos(self.store, documents)
        video.forget(self.store, documents)
        speech.forget(self.store, documents)
        self.store.delete_versions(documents)
        # The local note that it was recorded (the transaction stays in the book): only once the files are
        # really gone, so that one restored after a failed purge is not recorded a second time.
        for doc in documents:
            self.store.path(expense_key(doc.id, doc.version)).unlink(missing_ok=True)
        for identity in whole:  # its notes on the translation, purged above
            self.store.path(translation_key(identity)).unlink(missing_ok=True)
        for identity in doomed:  # empty parent folders
            root = self.store.path(f"documents/{identity}")
            if root.exists() and not any(root.iterdir()):
                shutil.rmtree(root, ignore_errors=True)
        return deleted_runs

    def _drop_from_index(self, filters: dict, namespace: str) -> None:
        for name, index in (("qdrant", self.index), ("bm25", self.sparse_index)):
            if hasattr(index, "delete_by_filter"):
                try:
                    index.delete_by_filter(filters, namespace)
                except Exception:
                    logger.warning("%s_delete_document_failed", name, extra={"namespace": namespace})

    def latest_runs(self) -> LatestRuns:
        """One manifest scan of the active namespace: newest completed run per version, newest version per document.

        The newest version is the one uploaded last among those with a completed run, so a version
        still being processed does not hide the one that is searchable.
        """
        newest: dict[tuple[str, str], tuple[str, float, str, bool]] = {}
        for manifest_path in self.store.path("runs").glob("*/manifest.json"):
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                mtime = manifest_path.stat().st_mtime
            except (OSError, ValueError):
                continue
            if manifest.get("status") != "completed":
                continue
            ns = (manifest.get("config") or {}).get("embedding_namespace")
            if ns and ns != self.namespace:
                continue
            doc_id, ver = manifest.get("document_id"), manifest.get("version")
            if not doc_id or not ver:
                continue
            ts = str(manifest.get("completed_at") or manifest.get("updated_at") or "")
            candidate = (
                ts, mtime, manifest.get("pipeline_run_id") or manifest_path.parent.name,
                manifest.get("dense_status") == "unavailable",
            )
            newest[(doc_id, ver)] = max(candidate, newest.get((doc_id, ver), candidate))

        versions: dict[str, tuple[str, float, str]] = {}
        for doc_id, ver in list(newest):
            metadata = self.store.path(f"documents/{doc_id}/{ver}/metadata.json")
            try:
                doc = self.store.document(doc_id, ver)
                if doc.status == "trashed":
                    del newest[(doc_id, ver)]
                    continue
                # Timestamps have whole seconds, so the file time orders uploads within one second.
                uploaded = (doc.current_since, metadata.stat().st_mtime, ver)
            except FileNotFoundError:
                uploaded = ("", 0.0, ver)
            versions[doc_id] = max(uploaded, versions.get(doc_id, uploaded))
        return LatestRuns(
            {k: v[2] for k, v in newest.items()},
            {k: v[2] for k, v in versions.items()},
            frozenset(k for k, v in newest.items() if v[3]),
        )

    def chunk_with_neighbors(self, chunk_id: str) -> tuple[Chunk, Chunk | None, Chunk | None]:
        """An indexed chunk with the chunks before and after it in the same run."""
        found = self.sparse_index.get(chunk_id, self.namespace)
        if found is None:
            raise FileNotFoundError(f"Chunk not found: {chunk_id}")
        try:
            rows = self.store.get(f"runs/{found.pipeline_run_id}/chunks.json")
        except FileNotFoundError:
            return found, None, None
        at = next((i for i, row in enumerate(rows) if row["id"] == chunk_id), None)
        if at is None:
            return found, None, None
        before = Chunk.model_validate(rows[at - 1]) if at else None
        after = Chunk.model_validate(rows[at + 1]) if at + 1 < len(rows) else None
        return found, before, after

    def _select_hits(self, hits: list[Evidence], limit: int, *, dedupe: bool, latest_only: bool) -> list[Evidence]:
        """Drop hits from older versions (``latest_only``), and from older runs or with repeated text (``dedupe``)."""
        if not hits or not (dedupe or latest_only):
            return hits[:limit]
        latest = self.latest_runs()
        selected: list[Evidence] = []
        seen_signatures: set[tuple[str, str, str]] = set()
        for hit in hits:
            chunk = hit.chunk
            if latest_only and latest.versions.get(chunk.document_id, chunk.version) != chunk.version:
                continue
            if dedupe:
                run_id = latest.runs.get((chunk.document_id, chunk.version), chunk.pipeline_run_id)
                sig = (chunk.document_id, chunk.version, " ".join(chunk.text.split()).lower())
                if chunk.pipeline_run_id != run_id or sig in seen_signatures:
                    continue
                seen_signatures.add(sig)
            selected.append(hit)
            if len(selected) >= limit:
                break
        return selected

    def search(
        self,
        query: str,
        limit: int,
        *,
        document_id: str | list[str] | None = None,
        version: str | None = None,
        pipeline_run_id: str | None = None,
        mode: SearchMode = "dense",
        dedupe: bool = True,
        rerank: RerankMode | None = None,
        mmr_lambda: float | None = None,
        filters: dict[str, str] | None = None,
        versions: VersionScope = "latest",
    ) -> list[Evidence]:
        """A list of ``document_id`` searches any of them; an empty one finds nothing. ``filters`` match chunk metadata: bank_id, mime_type, tags, element_type, language.

        ``versions`` is ignored when ``version`` or ``pipeline_run_id`` already names one.
        """
        if document_id == []:  # dropped as a filter below, it would search everything
            return []
        with action_log.span(
            "search", f"documents.{mode}", query=query, limit=limit, document_id=document_id,
            version=version, pipeline_run_id=pipeline_run_id, dedupe=dedupe, versions=versions,
        ) as span:
            hits = self._search(
                query, limit, document_id=document_id, version=version,
                pipeline_run_id=pipeline_run_id, mode=mode, dedupe=dedupe,
                rerank=rerank, mmr_lambda=mmr_lambda, span=span, filters=filters, versions=versions,
            )
            span["hits"] = len(hits)
            return hits

    def _search(
        self,
        query: str,
        limit: int,
        *,
        document_id: str | None = None,
        version: str | None = None,
        pipeline_run_id: str | None = None,
        mode: SearchMode = "dense",
        dedupe: bool = True,
        rerank: RerankMode | None = None,
        mmr_lambda: float | None = None,
        span: dict | None = None,
        filters: dict[str, str] | None = None,
        versions: VersionScope = "latest",
    ) -> list[Evidence]:
        if versions not in ("latest", "all"):
            raise ValueError(f"Unsupported versions: {versions}")
        filters = {
            k: v
            for k, v in {
                **(filters or {}),
                "document_id": document_id,
                "version": version,
                "pipeline_run_id": pipeline_run_id,
            }.items()
            if v
        } or None

        should_dedupe = dedupe and pipeline_run_id is None
        latest_only = versions == "latest" and not version and not pipeline_run_id
        fetch_limit = max(limit * 4, 40) if should_dedupe or latest_only else limit

        def select(hits: list[Evidence], count: int) -> list[Evidence]:
            return self._select_hits(hits, count, dedupe=should_dedupe, latest_only=latest_only)

        excluded = access.current(self.store).excluded

        def sparse(count: int) -> list[Evidence]:
            return self._without(
                excluded, lambda n: self.sparse_index.search(query, n, self.namespace, filters=filters), count
            )

        def dense(vector: list[float], count: int) -> list[Evidence]:
            return self._without(excluded, lambda n: self._dense_search(vector, n, filters), count)

        if mode == "sparse":
            return select(sparse(fetch_limit), limit)

        if mode == "dense":
            return select(dense(self.embedding.embed([query])[0], fetch_limit), limit)

        if mode == "graph":
            return self._graph_search(query, limit, filters, latest_only, should_dedupe, excluded)

        if mode == "hybrid":
            candidate_limit = max(fetch_limit * 2, 20)
            sparse_hits = sparse(candidate_limit)
            dense_hits: list[Evidence] = []
            try:
                dense_hits = dense(self.embedding.embed([query])[0], candidate_limit)
            except Exception as exc:
                logger.warning("hybrid_search_dense_unavailable_falling_back_to_sparse")
                action_log.record("search", "documents.hybrid.dense_fallback", status="error", error=f"{type(exc).__name__}: {exc}")
            rerank_mode = self.rerank.resolve(rerank)
            if rerank_mode == "none" and mmr_lambda is None and self.rerank.mmr_lambda is None:
                fused = fuse_evidence(dense_hits, sparse_hits, fetch_limit)
                return select(fused, limit)
            pool = max(limit, self.rerank.top_n)
            fused = select(fuse_evidence(dense_hits, sparse_hits, max(fetch_limit, pool)), pool)
            return self._rerank_evidence(query, fused, limit, rerank_mode, mmr_lambda, span)

        raise ValueError(f"Unsupported search mode: {mode}")

    @staticmethod
    def _without(
        excluded: frozenset[str], search: Callable[[int], list[Evidence]], count: int
    ) -> list[Evidence]:
        """``count`` hits of ``search(n)`` outside ``excluded`` documents, asking for more while some are left."""
        asked = count
        while True:
            raw = search(asked)
            kept = [hit for hit in raw if hit.chunk.document_id not in excluded]
            if len(kept) >= count or len(raw) < asked:
                return kept[:count]
            asked *= 4

    def _graph_search(
        self,
        query: str,
        limit: int,
        filters: dict[str, str] | None,
        latest_only: bool,
        dedupe: bool,
        excluded: frozenset[str],
    ) -> list[Evidence]:
        """Chunks that mention entities named in the query, in the newest run of each version."""
        words = normalize_name(query).split()
        names = {
            normalize_name(" ".join(words[start:end]))
            for start in range(len(words))
            for end in range(start + 1, min(start + MAX_ENTITY_WORDS, len(words)) + 1)
        } | {entity.normalized_name for entity in self.enrichment.extractor.extract_entities(query)}
        names |= {canonical_name(name) for name in names}
        latest = self.latest_runs()
        run_ids = [
            run_id
            for (document_id, version), run_id in latest.runs.items()
            if document_id not in excluded and (not latest_only or latest.versions[document_id] == version)
        ]
        if filters and filters.get("pipeline_run_id"):
            run_ids = [r for r in (filters["pipeline_run_id"],) if RUN_ID.fullmatch(r)]  # it becomes a file path
        if not names or not run_ids:
            return []
        # Filters apply to chunk metadata, which the graph does not hold: fetch more until enough match.
        fetch = max(limit * 20, 500)
        while True:
            scores = dict(self.graph.search_chunks(sorted(names), run_ids, fetch))
            hits = self._select_hits(
                [
                    Evidence(
                        chunk=chunk, score=scores[chunk.id], source_url=chunk.source_url,
                        score_breakdown={"graph_entities": scores[chunk.id]},
                    )
                    for chunk in self.sparse_index.get_many(list(scores), self.namespace, filters)
                ],
                limit, dedupe=dedupe, latest_only=latest_only,
            )
            if len(hits) >= limit or len(scores) < fetch:
                return hits
            fetch *= 10

    def _rerank_evidence(
        self,
        query: str,
        hits: list[Evidence],
        limit: int,
        mode: RerankMode,
        mmr_lambda: float | None,
        span: dict | None,
    ) -> list[Evidence]:
        if not hits:
            return hits
        candidates = [
            RerankCandidate(id=hit.chunk.id, text=hit.chunk.text, features=dict(hit.score_breakdown)) for hit in hits
        ]
        outcome = self.rerank.run(query, candidates, top_k=limit, mode=mode, mmr_lambda=mmr_lambda)
        if span is not None:
            span["rerank_used"] = outcome.mode
            span["low_confidence"] = outcome.low_confidence
            if outcome.fallback_reason:
                span["rerank_fallback"] = outcome.fallback_reason
        by_id = {hit.chunk.id: hit for hit in hits}
        out: list[Evidence] = []
        for result in outcome.results:
            hit = by_id[result.id]
            changed = outcome.mode in ("feature", "cross_encoder")
            out.append(
                hit.model_copy(
                    update={
                        "score": result.score if changed else hit.score,
                        "score_breakdown": {**hit.score_breakdown, **result.breakdown} if changed else hit.score_breakdown,
                        "low_confidence": outcome.low_confidence,
                    }
                )
            )
        return out

    def _dense_search(
        self, vector: list[float], limit: int, filters: dict[str, str] | None
    ) -> list[Evidence]:
        if filters:
            return self.index.search(vector, limit, self.namespace, filters=filters)
        return self.index.search(vector, limit, self.namespace)
