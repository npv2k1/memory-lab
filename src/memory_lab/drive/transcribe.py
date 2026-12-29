"""Speech to text through an OpenAI-like ``POST {base_url}/audio/transcriptions``, and the transcript file.

As in providers/og.py, the key only goes into the Authorization header and is never logged.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from glob import escape
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx

from memory_lab.core.config import Settings
from memory_lab.core.models import AccessPolicy, Document
from memory_lab.observability import action_log
from memory_lab.storage.filesystem.mime import clean_filename
from memory_lab.storage.filesystem.store import FileStore, digest

if TYPE_CHECKING:
    from memory_lab.enterprise.jobs import JobQueue
    from memory_lab.enterprise.tenant_registry import TenantServices

JOB_TYPE = "transcribe"
TRANSCRIPT_TAG = "chép lời"
STALE_AFTER = timedelta(hours=1)  # far above the request timeout: the worker of such a job has died


class TranscriptionError(RuntimeError):
    """Not configured, unreachable, or an unusable answer."""


class TranscriptionClient:
    def __init__(
        self,
        base_url: str,
        model: str,
        api_key: str = "",
        timeout: float = 600.0,
        *,
        transport: httpx.BaseTransport | None = None,
    ):
        self.base_url = base_url.strip().rstrip("/")
        self.model = model.strip()
        self._api_key = api_key.strip()
        self.timeout = timeout
        self._transport = transport

    @classmethod
    def from_settings(cls, settings: Settings) -> TranscriptionClient:
        return cls(settings.transcribe_base_url, settings.transcribe_model, settings.transcribe_api_key)

    @property
    def configured(self) -> bool:
        """A self-hosted server may need no key."""
        return bool(self.base_url and self.model)

    def transcribe(self, path: Path, *, filename: str, mime_type: str) -> str:
        if not self.configured:
            raise TranscriptionError("Chưa cấu hình chép lời: đặt TRANSCRIBE_BASE_URL và TRANSCRIBE_MODEL")
        headers = {"Authorization": f"Bearer {self._api_key}"} if self._api_key else {}
        with action_log.span(
            "provider", "transcribe", base_url=self.base_url, path="audio/transcriptions",
            model=self.model, bytes=path.stat().st_size,
        ) as span:
            try:
                with path.open("rb") as handle, httpx.Client(
                    timeout=self.timeout, headers=headers, transport=self._transport
                ) as client:
                    response = client.post(
                        f"{self.base_url}/audio/transcriptions",
                        data={"model": self.model, "response_format": "json"},
                        files={"file": (filename, handle, mime_type or "application/octet-stream")},
                    )
            except httpx.HTTPError as exc:
                raise TranscriptionError(f"Không gọi được dịch vụ chép lời: {type(exc).__name__}") from exc
            span["http_status"] = response.status_code
            if response.is_error:
                span["response_body"] = response.text[:300]
                reason = ": tệp quá lớn đối với dịch vụ" if response.status_code == 413 else ""
                raise TranscriptionError(f"Dịch vụ chép lời trả về HTTP {response.status_code}{reason}")
            try:
                text = response.json()["text"].strip()
            except (ValueError, KeyError, TypeError, AttributeError) as exc:
                raise TranscriptionError("Dịch vụ chép lời trả về dữ liệu không đúng định dạng") from exc
            if not text:
                raise TranscriptionError("Không nhận được lời nào từ bản ghi")
            span["chars"] = len(text)
            return text


def _transcript_of(identity: str, version: str) -> str:
    return digest(f"transcript:{identity}:{version}".encode())


def transcript_id(source: Document) -> str:
    """One transcript per version of a recording, so repeating the work never makes a second file."""
    return _transcript_of(source.id, source.version)


def transcripts_of(store: FileStore, identity: str) -> list[str]:
    """The identities the transcripts of a recording have, or would have."""
    versions = {doc.version for doc in store.versions(identity)}
    # The job records also name the versions of the recording that have been purged since.
    records = store.path("drive/transcripts").glob(f"{escape(identity)}-*.json")
    versions.update(path.stem.removeprefix(f"{identity}-") for path in records)
    return [_transcript_of(identity, version) for version in sorted(versions)]


def locked_transcripts(store: FileStore, identity: str) -> list[str]:
    """The transcripts that exist or have a job record: those a caller has to hold locks for."""
    records = store.path("drive/transcripts").glob(f"{escape(identity)}-*.json")
    recorded = {_transcript_of(identity, path.stem.removeprefix(f"{identity}-")) for path in records}
    return [t for t in transcripts_of(store, identity) if t in recorded or store.path(f"documents/{t}").exists()]


def share_transcripts(store: FileStore, identity: str, policy: AccessPolicy | None) -> None:
    """Give the transcripts of a recording its new policy, trashed ones included.

    The caller holds ``store.lock(identity)``, as ``save_transcript`` does while it writes one.
    """
    for output in transcripts_of(store, identity):
        with store.lock(output):
            for doc in store.versions(output):
                store.save_document(doc.model_copy(update={"access": policy}), keep_order=True)


def _still_good(job: dict[str, Any], services: TenantServices, source: Document) -> bool:
    if job["status"] == "queued":
        return True
    if job["status"] == "running":
        return datetime.fromisoformat(job["updated_at"]) > datetime.now(UTC) - STALE_AFTER
    return job["status"] == "completed" and bool(services.drive.versions(transcript_id(source)))


def transcript_job(services: TenantServices, queue: JobQueue, source: Document) -> dict[str, Any]:
    """The job transcribing this version: the one under way or done, else a new one."""
    key = f"drive/transcripts/{source.id}-{source.version}.json"
    with services.store.lock(f"transcript_{source.id}_{source.version}"):
        if services.store.path(key).exists():
            job = queue.store.get_job(services.store.get(key)["job_id"], tenant_id=services.tenant_id)
            if job and _still_good(job, services, source):
                return job
        job = queue.enqueue(services.tenant_id, JOB_TYPE, {"document_id": source.id, "version": source.version})
        services.store.put(key, {"job_id": job["id"]})
        return job


def save_transcript(services: TenantServices, client: TranscriptionClient, identity: str, version: str) -> Document:
    """Transcribe a recording into a Markdown file next to it, shared the same way."""
    source = services.drive.resolve_file(identity, version)
    text = client.transcribe(services.store.raw_path(source), filename=source.filename, mime_type=source.mime_type)
    # Held so that the recording's sharing cannot change between reading it and writing the transcript.
    with services.store.lock(identity):
        # The provider takes minutes: the recording may have been moved, shared differently or trashed.
        source = services.drive.resolve_file(identity, version)
        title = f"Bản chép lời - {Path(source.filename).stem}"
        output = transcript_id(source)
        existing = services.store.versions(output)
        doc = services.ingestion.ingest(
            clean_filename(f"{title}.md"),
            f"# {title}\n\n{text}\n".encode(),
            output,
            bank_id=source.bank_id,
            tags=None if existing else [TRANSCRIPT_TAG],
            # The recording's owner, so that owning it and owning its transcript go together.
            created_by=min(services.store.versions(identity), key=lambda d: d.created_at or "").created_by,
            folder_id=source.folder_id,
            access=source.access,
        )
        if doc.status == "trashed":
            return services.drive.revive(doc, source.folder_id)
        if existing:  # a new text of a transcript in the trash: what was trashed with it comes back too
            services.pipeline.follow_source(output)
        return doc
