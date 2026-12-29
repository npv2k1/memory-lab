"""Speech to text, and the transcript file.

``POST {base_url}/audio/transcriptions`` of an OpenAI-like service (``TRANSCRIBE_*``) is used unless a
language of swift-ml was picked or is set; Vietnamese always stays with that service. Neither one is
tried when the other fails, as the recording would go to another place.

As in providers/og.py, the key only goes into the Authorization header and is never logged.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from glob import escape
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx

from memory_lab.core.config import Settings
from memory_lab.core.models import AccessPolicy, Document
from memory_lab.drive.models import Conflict
from memory_lab.observability import action_log
from memory_lab.providers.swift_ml import SwiftMLClient, SwiftMLError
from memory_lab.storage.filesystem.mime import clean_filename
from memory_lab.storage.filesystem.store import FileStore, digest

if TYPE_CHECKING:
    from memory_lab.enterprise.jobs import JobQueue
    from memory_lab.enterprise.tenant_registry import TenantServices

JOB_TYPE = "transcribe"
TRANSCRIPT_TAG = "chép lời"
TRANSCRIPT_TITLE = "Bản chép lời - "  # what the app heads a transcript with
STALE_AFTER = timedelta(hours=1)  # far above the request timeout: the worker of such a job has died
NOT_CONFIGURED = "Chưa cấu hình chép lời: đặt TRANSCRIBE_BASE_URL và TRANSCRIBE_MODEL"
PARAGRAPH_GAP_MS = 2000  # a pause this long starts a new paragraph
PARAGRAPH_CHARS = 300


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
            raise TranscriptionError(NOT_CONFIGURED)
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
                body = response.json()
                text = body["text"].strip()
            except (ValueError, KeyError, TypeError, AttributeError) as exc:
                raise TranscriptionError("Dịch vụ chép lời trả về dữ liệu không đúng định dạng") from exc
            if not text:
                raise TranscriptionError("Không nhận được lời nào từ bản ghi")
            span["chars"] = len(text)
            return text


def _clock(ms: int) -> str:
    seconds = ms // 1000
    hours, minutes = seconds // 3600, seconds // 60 % 60
    tail = f"{minutes:02}:{seconds % 60:02}"
    return f"{hours}:{tail}" if hours else tail


def timed_text(segments: Iterable[tuple[int, int, str]]) -> str:
    """Paragraphs headed by their start time, from (start ms, duration ms, words) in order. A paragraph
    ends with a sentence, a pause or its length."""
    paragraphs: list[tuple[int, list[str]]] = []
    end = 0
    closed = True
    for start, duration, words in segments:
        words = " ".join(words.split())
        if not words:
            continue
        if closed or start - end >= PARAGRAPH_GAP_MS:
            paragraphs.append((start, []))
        held = paragraphs[-1][1]
        held.append(words)
        end = start + duration
        closed = words.endswith((".", "?", "!", "…", "。")) or sum(map(len, held)) >= PARAGRAPH_CHARS
    return "\n\n".join(f"[{_clock(start)}] {' '.join(held)}" for start, held in paragraphs)


def _milliseconds(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int | float) or not 0 <= value < 10**12:
        raise ValueError("time")
    return int(value)


class AppleTranscriber:
    """swift-ml's /speech/transcribe in one language; it is never asked to download a language."""

    def __init__(self, client: SwiftMLClient | None, locale: str):
        self.client, self.locale = client, locale

    def transcribe(self, path: Path, *, filename: str, mime_type: str) -> str:
        if self.client is None or not self.client.configured:
            raise TranscriptionError("Chưa cấu hình xử lý Apple: đặt SWIFT_ML_BASE_URL")
        try:
            data = self.client.transcribe(path, mime_type, self.locale)
        except SwiftMLError as exc:
            if exc.code == "language_not_installed":  # the server's own message speaks of translation
                raise TranscriptionError(
                    f"Máy Apple chưa cài gói nhận giọng nói cho {self.locale}. Hãy cài trên máy chạy swift-ml "
                    "(Memory Lab không tự tải), hoặc chọn ngôn ngữ hay dịch vụ khác."
                ) from exc
            raise TranscriptionError(str(exc)) from exc
        try:
            text = timed_text(
                (_milliseconds(s["startMs"]), _milliseconds(s["durationMs"]), str(s["text"]))
                for s in data["segments"]
            ) or data["text"].strip()
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            raise TranscriptionError("Dịch vụ chép lời trả về dữ liệu không đúng định dạng") from exc
        if not text:
            raise TranscriptionError("Không nhận được lời nào từ bản ghi")
        return text


def _vietnamese(locale: str) -> bool:
    return locale.split("-")[0].lower() == "vi"


def apple_locales(client: SwiftMLClient | None) -> list[str]:
    """The languages swift-ml is offered for: those it says are installed, without Vietnamese."""
    if client is None or not client.configured:
        return []
    return [
        item["identifier"] for item in client.speech_locales()
        if isinstance(item, dict) and item.get("status") == "installed"
        and isinstance(item.get("identifier"), str) and not _vietnamese(item["identifier"])
    ]


def speech_options(settings: Settings, client: SwiftMLClient | None) -> dict[str, Any]:
    """What a recording can be transcribed with. ``locale`` "" is the TRANSCRIBE_* service."""
    other = TranscriptionClient.from_settings(settings).configured
    options = [{"locale": "", "service": "transcribe"}] if other else []
    note = None
    try:
        options += [{"locale": locale, "service": "swift_ml"} for locale in apple_locales(client)]
    except SwiftMLError as exc:
        note = str(exc)
    offered = [o["locale"] for o in options]
    preset = settings.swift_ml_speech_locale.strip()
    if preset and not _vietnamese(preset) and client is not None and client.configured:
        default = preset if preset in offered else None  # never another service than the one set
    else:
        default = "" if other else None
    return {"options": options, "default": default, "note": note}


def choose_locale(settings: Settings, client: SwiftMLClient | None, asked: str | None) -> str:
    """The language to transcribe with, "" for the TRANSCRIBE_* service. ``asked`` None means that nothing
    was picked: the recording then never goes to swift-ml while the TRANSCRIBE_* service is there."""
    apple = client is not None and client.configured
    other = TranscriptionClient.from_settings(settings).configured
    if asked is None:
        asked = settings.swift_ml_speech_locale if apple and not other else ""
    locale = asked.strip()
    if not locale or _vietnamese(locale):
        if other:
            return ""
        raise Conflict("Hãy chọn một ngôn ngữ mà swift-ml chép lời được" if apple else NOT_CONFIGURED)
    if not apple:
        raise Conflict("Chưa cấu hình xử lý Apple: đặt SWIFT_ML_BASE_URL")
    if locale not in apple_locales(client):
        raise ValueError(f"swift-ml không chép lời được ngôn ngữ {locale}: hãy chọn trong danh sách")
    return locale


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


def transcript_record(store: FileStore, identity: str) -> dict[str, Any] | None:
    """The job record of the recording ``identity`` is the transcript of; None when it is not one."""
    for path in store.path("drive/transcripts").glob("*.json"):
        source, _, version = path.stem.rpartition("-")
        if _transcript_of(source, version) == identity:
            return store.get(f"drive/transcripts/{path.name}")
    return None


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


def transcript_job(
    services: TenantServices, queue: JobQueue, source: Document, locale: str = ""
) -> dict[str, Any]:
    """The job transcribing this version: the one under way, or done in this language, else a new one."""
    key = f"drive/transcripts/{source.id}-{source.version}.json"
    with services.store.lock(f"transcript_{source.id}_{source.version}"):
        if services.store.path(key).exists():
            record = services.store.get(key)
            job = queue.store.get_job(record["job_id"], tenant_id=services.tenant_id)
            if job and _still_good(job, services, source):
                if job["status"] != "completed" or record.get("locale", "") == locale:
                    return job
        payload = {"document_id": source.id, "version": source.version, **({"locale": locale} if locale else {})}
        job = queue.enqueue(services.tenant_id, JOB_TYPE, payload)
        services.store.put(key, {"job_id": job["id"], **({"locale": locale} if locale else {})})
        return job


def save_transcript(
    services: TenantServices, client: TranscriptionClient | AppleTranscriber, identity: str, version: str
) -> Document:
    """Transcribe a recording into a Markdown file next to it, shared the same way."""
    source = services.drive.resolve_file(identity, version)
    text = client.transcribe(services.store.raw_path(source), filename=source.filename, mime_type=source.mime_type)
    # Held so that the recording's sharing cannot change between reading it and writing the transcript.
    with services.store.lock(identity):
        # The provider takes minutes: the recording may have been moved, shared differently or trashed.
        source = services.drive.resolve_file(identity, version)
        title = f"{TRANSCRIPT_TITLE}{Path(source.filename).stem}"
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
