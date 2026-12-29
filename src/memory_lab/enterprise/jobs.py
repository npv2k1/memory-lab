import logging
import socket
import threading
import time
from collections.abc import Callable
from typing import Any
from memory_lab.core.config import Settings
from memory_lab.core.models import Document, PipelineConfig
from memory_lab.documents.pipeline.service import DocumentPipeline
from memory_lab.documents.web.crawler import WebCrawler
from memory_lab.documents.web.fetcher import SafeFetcher
from memory_lab.drive.faces import JOB_TYPE as FACES_JOB, group_faces
from memory_lab.drive.insights import JOB_TYPE as ANALYZE_JOB, analyze, automatic, insight_job
from memory_lab.drive.photos import JOB_TYPE as PHOTO_JOB, analyze_photo, is_photo, photo_job
from memory_lab.drive.transcribe import JOB_TYPE as TRANSCRIBE_JOB
from memory_lab.drive.transcribe import AppleTranscriber, TranscriptionClient, save_transcript
from memory_lab.drive.translate import JOB_TYPE as TRANSLATE_JOB, is_translation, save_translation
from memory_lab.drive.video import JOB_TYPE as VIDEO_JOB, analyze_video, is_video, video_job
from memory_lab.enterprise.embedding_settings import EmbeddingSettingsService
from memory_lab.enterprise.feature_settings import FeatureSettingsService
from memory_lab.enterprise.store import EnterpriseStore
from memory_lab.enterprise.tenant_registry import TenantContextRegistry, TenantServices
from memory_lab.providers import swift_ml
from memory_lab.storage.filesystem.mime import is_indexable

logger = logging.getLogger(__name__)
REDIS_QUEUE_KEY = "mlab:jobs:queue"
# Read in this order: each list only when those before it are empty.
REDIS_ANALYSIS_KEY = "mlab:jobs:analysis"  # analyses queued by themselves: nobody waits for them
REDIS_BACKGROUND_KEY = "mlab:jobs:background"  # photo and video jobs
SCHEDULE_INTERVAL_S = 600  # how often a worker looks for periodic work that is due


class JobQueue:
    """Distributed async job queue backed by EnterpriseStore (Postgres/SQLite) + optional Redis wake-up list."""

    def __init__(self, store: EnterpriseStore, *, redis_url: str = ""):
        self.store = store
        self.fetcher_factory: Callable[[Settings], SafeFetcher] = SafeFetcher.from_settings
        self.periodic: list[Callable[[TenantContextRegistry], Any]] = []
        self._redis: Any = None
        if redis_url.strip():
            try:
                import redis  # type: ignore[import-not-found]
                self._redis = redis.Redis.from_url(redis_url, socket_connect_timeout=2, socket_timeout=5)
            except Exception:
                self._redis = None

    def enqueue_document_process(
        self,
        *,
        tenant_id: str,
        document_id: str,
        version: str,
        config: PipelineConfig,
    ) -> dict[str, Any]:
        payload = {"document_id": document_id, "version": version, "config": config.model_dump()}
        if config.parser_from_defaults:
            payload["parser_from_defaults"] = True
        return self.enqueue(tenant_id, "document_process", payload)

    def enqueue(self, tenant_id: str, job_type: str, payload: dict[str, Any]) -> dict[str, Any]:
        job = self.store.create_job(tenant_id, job_type, payload)
        if job_type in (PHOTO_JOB, VIDEO_JOB):
            self.wake(job["id"], key=REDIS_BACKGROUND_KEY)
        elif job_type == ANALYZE_JOB and payload.get("auto"):
            self.wake(job["id"], key=REDIS_ANALYSIS_KEY)
        else:
            self.wake(job["id"])
        return job

    def promote(self, job: dict[str, Any]) -> dict[str, Any]:
        """A job queued by itself that someone now waits for goes in front with the others."""
        payload = {name: value for name, value in job["payload"].items() if name != "auto"}
        if not self.store.update_queued_payload(job["id"], payload):
            return job  # already running
        self.wake(job["id"])
        return {**job, "payload": payload}

    def watch(self, registry: TenantContextRegistry) -> None:
        """Queue the insight job (SWIFT_ML_INSIGHTS) and the photo job of a file once it is indexed."""

        def indexed(pipeline: DocumentPipeline, identity: str, version: str) -> None:
            self._analyze_by_itself(registry, pipeline, identity, version)
            self._photo_by_itself(registry, pipeline, identity, version)

        registry.watch_indexing(indexed)

    def _analyze_by_itself(
        self, registry: TenantContextRegistry, pipeline: DocumentPipeline, identity: str, version: str
    ) -> None:
        """Queue the analysis of a file that is analysed without being asked, unless it is up to date."""
        if registry.settings.swift_ml_insights and pipeline.reads_images:
            doc = pipeline.store.document(identity, version)
            if automatic(doc) and not is_translation(pipeline.store, doc.id):
                insight_job(registry.get(pipeline.tenant_id), self, doc, again=False)

    def _photo_by_itself(
        self, registry: TenantContextRegistry, pipeline: DocumentPipeline, identity: str, version: str
    ) -> None:
        """Queue the fingerprint and quality hints of an image that has none yet."""
        if pipeline.reads_images:
            doc = pipeline.store.document(identity, version)
            if is_photo(doc):
                photo_job(registry.get(pipeline.tenant_id), self, doc, again=False)

    def video_by_itself(self, registry: TenantContextRegistry, services: TenantServices, doc: Document) -> None:
        """Queue the reading of an uploaded video (SWIFT_ML_VIDEO), unless indexing is off where it is.
        Never fails the upload."""
        settings = registry.settings
        if not (settings.swift_ml_video and services.pipeline.reads_images and is_video(doc)):
            return
        try:
            view = services.drive.view()
            fits = services.store.raw_info(doc)[0] <= swift_ml.MAX_MEDIA_BYTES
            if fits and doc.status != "trashed" and view.index_enabled(doc.bank_id, view.folder_of(doc)):
                video_job(services, self, doc, again=False)
        except Exception:
            logger.warning("video_not_queued", extra={"document_id": doc.id}, exc_info=True)

    def wake(self, job_id: str, *, key: str = REDIS_QUEUE_KEY) -> None:
        """Tell workers waiting on Redis; without it they find the job on their next poll."""
        if self._redis is not None:
            try:
                self._redis.lpush(key, job_id)
            except Exception:
                logger.warning("redis_job_push_failed", extra={"job_id": job_id})

    def execute_job(
        self,
        job: dict[str, Any],
        registry: TenantContextRegistry,
        *,
        worker_id: str | None = None,
    ) -> dict[str, Any]:
        wid = worker_id or socket.gethostname()
        job_id = job["id"]
        self.store.update_job(job_id, status="running", progress=25, worker_id=wid)
        try:
            tenant_services = registry.get(job["tenant_id"])
            # Another process may have saved a new embedding provider since this one started.
            EmbeddingSettingsService().apply_persisted_if_exists(
                tenant_services.store, tenant_services.tenant_id, registry.settings.default_tenant_id,
                tenant_services.pipeline, tenant_services.memory,
            )
            if job["job_type"] == "document_process":
                payload = job["payload"]
                config = PipelineConfig.model_validate(payload["config"])
                config.parser_from_defaults = payload.get("parser_from_defaults", False)
                manifest = tenant_services.pipeline.process(
                    payload["document_id"], payload["version"], config
                )
                return self.store.update_job(
                    job_id, status="completed", progress=100, result=manifest, worker_id=wid
                ) or job
            if job["job_type"] == "web_crawl":
                config = FeatureSettingsService(registry.settings).current(tenant_services.store).pipeline_config()
                with self.fetcher_factory(registry.settings) as fetcher:
                    summary = WebCrawler(tenant_services.pipeline, fetcher, config).crawl(
                        job["payload"]["source_id"],
                        lambda percent: self.store.update_job(job_id, status="running", progress=percent),
                    )
                return self.store.update_job(
                    job_id, status="completed", progress=100, result=summary, worker_id=wid
                ) or job
            if job["job_type"] == TRANSCRIBE_JOB:
                result = self._transcribe(job, tenant_services, registry.settings)
                return self.store.update_job(
                    job_id, status="completed", progress=100, result=result, worker_id=wid
                ) or job
            if job["job_type"] == TRANSLATE_JOB:
                payload = job["payload"]
                doc = save_translation(
                    tenant_services, payload["document_id"], payload["version"], payload["language"]
                )
                result = self._process_new(job["tenant_id"], tenant_services, registry.settings, doc)
                return self.store.update_job(
                    job_id, status="completed", progress=100, result=result, worker_id=wid
                ) or job
            if job["job_type"] == ANALYZE_JOB:
                payload = job["payload"]
                analyze(tenant_services, self, payload["document_id"], payload["version"])
                done = self.store.update_job(
                    job_id, status="completed", progress=100, result=payload, worker_id=wid
                ) or job
                # The file may have been processed again while the model was reading it.
                try:
                    self._analyze_by_itself(
                        registry, tenant_services.pipeline, payload["document_id"], payload["version"]
                    )
                except Exception:
                    logger.warning("reanalyze_not_queued", extra={"job_id": job_id}, exc_info=True)
                return done
            if job["job_type"] == FACES_JOB:
                payload = job["payload"]
                done = group_faces(tenant_services, payload["bank_id"], payload["run"])
                return self.store.update_job(
                    job_id, status="completed" if done else "cancelled", progress=100,
                    result={"bank_id": payload["bank_id"]}, worker_id=wid,
                ) or job
            if job["job_type"] == PHOTO_JOB:
                payload = job["payload"]
                analyze_photo(tenant_services, payload["document_id"], payload["version"])
                return self.store.update_job(
                    job_id, status="completed", progress=100, result=payload, worker_id=wid
                ) or job
            if job["job_type"] == VIDEO_JOB:
                payload = job["payload"]
                analyze_video(tenant_services, registry.settings, payload["document_id"], payload["version"])
                return self.store.update_job(
                    job_id, status="completed", progress=100, result=payload, worker_id=wid
                ) or job
            raise ValueError(f"Unsupported job_type: {job['job_type']}")
        except Exception as exc:
            logger.exception("worker_job_failed", extra={"job_id": job_id, "tenant_id": job["tenant_id"]})
            return self.store.update_job(
                job_id,
                status="failed",
                progress=100,
                error=f"{type(exc).__name__}: {exc}",
                worker_id=wid,
            ) or job

    def _transcribe(self, job: dict[str, Any], services: TenantServices, settings: Settings) -> dict[str, Any]:
        payload = job["payload"]
        if locale := payload.get("locale"):
            client = AppleTranscriber(services.pipeline.swift_ml, locale)
        else:
            client = TranscriptionClient.from_settings(settings)
        doc = save_transcript(services, client, payload["document_id"], payload["version"])
        return self._process_new(job["tenant_id"], services, settings, doc)

    def _process_new(
        self, tenant_id: str, services: TenantServices, settings: Settings, doc: Document
    ) -> dict[str, Any]:
        """The result of a job that made a file, which is indexed like an upload."""
        result = {"document_id": doc.id, "version": doc.version}
        if is_indexable(doc, settings.max_index_bytes, images=services.pipeline.reads_images):
            config = FeatureSettingsService(settings).current(services.store).pipeline_config()
            process = self.enqueue_document_process(
                tenant_id=tenant_id, document_id=doc.id, version=doc.version, config=config
            )
            result["process_job_id"] = process["id"]
        return result

    def pop_and_execute(
        self,
        registry: TenantContextRegistry,
        *,
        worker_id: str | None = None,
        block_seconds: int = 2,
    ) -> dict[str, Any] | None:
        wid = worker_id or socket.gethostname()
        if self._redis is not None:
            try:
                popped = self._redis.brpop(
                    [REDIS_QUEUE_KEY, REDIS_ANALYSIS_KEY, REDIS_BACKGROUND_KEY], timeout=block_seconds
                )
                if popped:
                    raw_id = popped[1]
                    job_id = raw_id.decode("utf-8") if isinstance(raw_id, bytes) else str(raw_id)
                    # Claimed before it runs: a promoted job is named in two lists.
                    if job := self.store.claim_job(job_id, wid):
                        return self.execute_job(job, registry, worker_id=wid)
            except Exception:
                pass

        claimed = self.store.claim_next_queued_job(wid)
        if not claimed:
            return None
        return self.execute_job(claimed, registry, worker_id=wid)

    def work(
        self,
        registry: TenantContextRegistry,
        stop: threading.Event,
        *,
        worker_id: str | None = None,
        poll_interval: float = 1.0,
    ) -> None:
        """Run queued jobs and due periodic work until ``stop`` is set. Several workers can run at once."""
        next_schedule = 0.0
        while not stop.is_set():
            try:
                if time.monotonic() >= next_schedule:
                    next_schedule = time.monotonic() + SCHEDULE_INTERVAL_S
                    for task in self.periodic:
                        task(registry)
                job = self.pop_and_execute(registry, worker_id=worker_id)
            except Exception:  # e.g. the database is restarting: keep the worker alive
                logger.exception("worker_loop_failed")
                job = None
            if job:
                logger.info("worker_finished_job job_id=%s status=%s", job["id"], job["status"])
            else:
                stop.wait(poll_interval)
