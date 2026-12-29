"""Drive endpoints that read what a file holds: preview, diff, extract, transcribe and insights (docs/drive.md)."""

from collections.abc import Callable, Iterable
from itertools import chain
from pathlib import Path
from typing import IO, Any

from fastapi import FastAPI, HTTPException, Query, Request, Response

from apps.api.drive_access import shown_job
from memory_lab.core.config import Settings
from memory_lab.core.models import AccessPolicy, Document, Folder
from memory_lab.documents import images
from memory_lab.drive import access
from memory_lab.drive.archive import iter_zip_files
from memory_lab.drive.diff import diff_text
from memory_lab.drive.insights import (
    completed_run,
    insight_job,
    last_job,
    outdated,
    read_record,
    shown_state,
)
from memory_lab.drive.models import MAX_NAME, Conflict
from memory_lab.drive.preview import build_preview, preview_without_content, read_text
from memory_lab.drive.transcribe import choose_locale, speech_options, transcript_job
from memory_lab.drive import photos, translate
from memory_lab.drive import speech, video
from memory_lab.enterprise.jobs import JobQueue
from memory_lab.enterprise.tenant_registry import TenantServices
from memory_lab.providers import swift_ml
from memory_lab.storage.blob import BlobStoreError
from memory_lab.storage.filesystem.mime import clean_filename, file_kind
from memory_lab.storage.filesystem.store import QuotaExceeded

MAX_DIFF_BYTES = 2 * 1024 * 1024  # of each version
MAX_EXTRACT_FILES = 500  # the request waits for all of them, and each one is checked against the quota
MAX_EXTRACT_DEPTH = 16
MAX_EXTRACT_FOLDERS = 500
TOTAL_PER_UPLOAD_LIMIT = 4  # an archive may unpack to this many times MAX_UPLOAD_BYTES


class _Left(Exception):
    """An archive entry that is not stored; the message says why."""


def _lookup(svc: TenantServices, identity: str, version: str | None = None) -> tuple[Document, dict[str, Any]]:
    """(the version asked for, the file's detail). Unknown and hidden files are the same 404."""
    detail = svc.drive.file_detail(identity)
    return svc.drive.resolve_file(identity, version), detail


def _require_write(svc: TenantServices, detail: dict[str, Any]) -> None:
    """Edit on the file and on the place new files go: its folder, or the space."""
    # Where the file really is: ``detail`` shows a file in a hidden folder at the nearest visible place,
    # and writing there instead would show its content to people the folder keeps out.
    view = svc.drive.view()
    folder_id = view.folder_of(view.files[detail["id"]][-1])
    try:
        place = (
            svc.drive.folder_view(svc.drive.folder(folder_id))
            if folder_id else svc.drive.space_view(detail["bank_id"])
        )
    except FileNotFoundError:  # a folder the caller cannot see
        place = {"my_access": None}
    if detail["my_access"] != "edit" or place["my_access"] != "edit":
        raise HTTPException(403, "Bạn không có quyền sửa tệp hoặc thư mục chứa tệp")


def _latest_blocks(svc: TenantServices, doc: Document) -> list[dict] | None:
    """Parsed blocks of the newest run of this version; None when it was never read."""
    latest, completed = svc.drive.view().runs.get((doc.id, doc.version), (None, None))
    for run in (completed, latest):
        if run:
            try:
                return svc.store.get(f"runs/{run['pipeline_run_id']}/normalized.json")["blocks"]
            except FileNotFoundError:  # failed before parsing, or invalidated
                continue
    return None


def _preview_part(svc: TenantServices, doc: Document) -> dict[str, Any]:
    described = {
        "filename": doc.filename,
        "mime_type": doc.mime_type,
        "kind": file_kind(doc.filename, doc.mime_type),
    }
    if doc.mime_type == "image/heic":
        # An AVIF under a generic brand is typed as HEIC, and the browser shows it as before.
        if photos.holds_avif(svc.store, doc):
            shown = preview_without_content(**described)
            if shown and shown["type"] == "image":
                return {**shown, "mime_type": "image/avif"}
        # No browser shows HEIC: the viewer asks for the JPEG at derived/preview instead of the original.
        elif svc.pipeline.reads_images:
            if images.can_decode_heic():
                return {"type": "image", "converted": True}
            return {"type": "none", "reason": f"{images.NO_HEIC} nên chưa xem trước được"}
    blocks = _latest_blocks(svc, doc) if doc.filename.lower().endswith(".docx") else None
    # Asked first so that a video in S3 is not downloaded just to say that it is a video.
    return (
        preview_without_content(**described, blocks=blocks)
        or build_preview(svc.store.raw_path(doc), **described)
    )


def _version_text(svc: TenantServices, doc: Document) -> tuple[str, bool]:
    """(text, was cut off) of a version that can be compared."""
    textual = doc.mime_type.startswith("text/") or doc.mime_type in ("", "image/svg+xml")
    read = read_text(svc.store.raw_path(doc), MAX_DIFF_BYTES) if textual else None
    if read is None:
        raise HTTPException(422, "Chỉ so sánh được tệp văn bản")
    text, _encoding, truncated = read
    return text, truncated


def _new_folder(svc: TenantServices, name: str, parent_id: str | None, bank_id: str, actor: str) -> Folder:
    """A folder named ``name``, or "name (2)" and so on when that is taken."""
    for number in range(1, 100):
        suffix = "" if number == 1 else f" ({number})"
        try:
            return svc.drive.create_folder(f"{name[:MAX_NAME - len(suffix)]}{suffix}", parent_id, bank_id, actor)
        except Conflict:
            continue
    raise Conflict(f"Đã có quá nhiều thư mục tên “{name}”")


def _extraction_folder(svc: TenantServices, archive: Document, detail: dict[str, Any], actor: str) -> Folder:
    name = clean_filename(Path(archive.filename).stem) or "Giải nén"
    folder = _new_folder(svc, name, detail["folder_id"], detail["bank_id"], actor)
    if archive.access is None:  # inherits the same policy as the archive does
        return folder
    # A restricted archive must not unpack into something more widely readable.
    owner = detail["owner"]["principal"]
    people = {**archive.access.people, owner: "edit"} if owner else archive.access.people
    access = AccessPolicy(everyone=archive.access.everyone, people=people)
    return svc.drive.records.save_folder(folder.model_copy(update={"access": access}))


def _inner_folder(svc: TenantServices, root: Folder, parts: tuple[str, ...], actor: str, made: dict) -> str:
    """The id of the folder for an entry, keeping the structure inside the archive."""
    parent = root.id
    for depth in range(1, len(parts)):
        key = parts[:depth]
        if key not in made:
            if len(made) >= MAX_EXTRACT_FOLDERS:
                raise _Left("Quá nhiều thư mục con")
            name = clean_filename(parts[depth - 1]) or "_"
            made[key] = svc.drive.ensure_folder(name, parent, root.bank_id, actor).id
        parent = made[key]
    return parent


def _store_entry(
    svc: TenantServices, root: Folder, parts: tuple[str, ...], handle: IO[bytes], actor: str, made: dict
) -> Document:
    if not handle.read(1):
        raise _Left("Tệp rỗng")
    handle.seek(0)
    if len(parts) > MAX_EXTRACT_DEPTH:
        raise _Left("Thư mục lồng quá sâu")
    folder_id = _inner_folder(svc, root, parts, actor, made)
    doc = svc.ingestion.ingest(parts[-1], handle, bank_id=root.bank_id, created_by=actor, folder_id=folder_id)
    if doc.status == "trashed":  # as with an upload, the same file again leaves the trash
        doc = svc.drive.revive(doc, folder_id)
    if doc.folder_id != folder_id:  # one file per content in a space: it stays where it already is
        raise _Left("Đã có tệp cùng nội dung trong không gian này")
    return doc


def _store_entries(
    svc: TenantServices,
    root: Folder,
    entries: Iterable[tuple[tuple[str, ...], IO[bytes]]],
    actor: str,
    skipped: list[dict[str, str]],
    stored: Callable[[Document], None],
) -> tuple[list[str], Exception | None]:
    """(ids of the files stored, the quota or storage error that stopped the rest)."""
    file_ids: dict[str, None] = {}  # ordered, without repeats
    made: dict[tuple[str, ...], str] = {}
    stopped, failure = None, None
    for parts, handle in entries:
        name = "/".join(parts)
        try:
            if stopped:
                raise _Left(stopped)
            doc = _store_entry(svc, root, parts, handle, actor, made)
            if doc.id in file_ids:
                raise _Left("Trùng nội dung với một tệp khác trong tệp nén")
            file_ids[doc.id] = None
            stored(doc)
        except _Left as exc:
            skipped.append({"name": name, "reason": str(exc)})
        except (QuotaExceeded, BlobStoreError) as exc:
            cause = "hết hạn mức" if isinstance(exc, QuotaExceeded) else "lỗi kho lưu trữ"
            stopped, failure = f"Đã dừng giải nén vì {cause}", exc
            skipped.append({"name": name, "reason": f"{stopped}: {exc}"})
    return list(file_ids), failure


def register(app: FastAPI, resolve: Callable, *, settings: Settings, job_queue: JobQueue) -> None:
    """``resolve(request, role)`` authenticates and returns ``(AuthContext, TenantServices)``."""

    @app.get("/drive/files/{identity}/preview")
    def preview(request: Request, identity: str, version: str | None = Query(None)):
        _ctx, svc = resolve(request, "viewer")
        doc, _detail = _lookup(svc, identity, version)
        return {
            "kind": file_kind(doc.filename, doc.mime_type),
            "mime_type": doc.mime_type,
            "size_bytes": svc.store.raw_info(doc)[0],
            "filename": doc.filename,
            "version": doc.version,
            **_preview_part(svc, doc),
        }

    @app.get("/drive/files/{identity}/diff")
    def diff(request: Request, identity: str, old: str = Query(alias="from"), new: str = Query(alias="to")):
        _ctx, svc = resolve(request, "viewer")
        old_doc, _detail = _lookup(svc, identity, old)
        new_doc = svc.drive.resolve_file(identity, new)
        old_text, old_cut = _version_text(svc, old_doc)
        new_text, new_cut = _version_text(svc, new_doc)
        result = diff_text(old_text, new_text)
        return {
            "from": old, "to": new, "rows": result["rows"],
            "truncated": result["truncated"] or old_cut or new_cut,
        }

    @app.post("/drive/files/{identity}/extract", status_code=201)
    def extract(request: Request, identity: str):
        ctx, svc = resolve(request, "editor")
        archive, detail = _lookup(svc, identity)
        _require_write(svc, detail)
        if detail["kind"] != "archive":
            raise HTTPException(422, "Chỉ giải nén được tệp zip")
        skipped: list[dict[str, str]] = []
        entries = iter_zip_files(
            svc.store.raw_path(archive),
            max_files=MAX_EXTRACT_FILES,
            max_total_bytes=TOTAL_PER_UPLOAD_LIMIT * settings.max_upload_bytes,
            max_file_bytes=settings.max_upload_bytes,
            skipped=skipped,
        )
        first = next(entries, None)  # a file that is not a zip fails here, before a folder is made
        root = _extraction_folder(svc, archive, detail, ctx.actor)
        file_ids, failure = [], None
        if first:
            # One after the other: an entry's file is closed once the next one is asked for.
            file_ids, failure = _store_entries(
                svc, root, chain([first], entries), ctx.actor, skipped,
                lambda doc: job_queue.video_by_itself(app.state.registry, svc, doc),
            )
        if not file_ids:  # for example the same archive extracted twice
            svc.drive.delete_folder(root.id)
            if failure:  # nothing was stored because of it, so it is the answer
                raise failure
            reason = skipped[0]["reason"] if skipped else "tệp nén rỗng"
            raise HTTPException(409, f"Không giải nén được tệp nào: {reason}")
        return {
            "folder": svc.drive.folder_view(root),
            "files": len(file_ids),
            "skipped": skipped,
            "file_ids": file_ids,
        }

    @app.get("/drive/files/{identity}/transcribe")
    def transcribe_options(request: Request, identity: str):
        """The services and languages this server offers for a recording."""
        _ctx, svc = resolve(request, "viewer")
        _lookup(svc, identity)
        return speech_options(settings, svc.pipeline.swift_ml)

    @app.post("/drive/files/{identity}/transcribe", status_code=202)
    def transcribe(request: Request, identity: str, locale: str | None = Query(None, max_length=35)):
        _ctx, svc = resolve(request, "editor")
        doc, detail = _lookup(svc, identity)
        _require_write(svc, detail)
        chosen = choose_locale(settings, svc.pipeline.swift_ml, locale)
        if detail["kind"] not in ("audio", "video"):
            raise HTTPException(422, "Chỉ chép lời được tệp âm thanh hoặc video")
        if chosen and svc.store.raw_info(doc)[0] > swift_ml.MAX_MEDIA_BYTES:
            raise HTTPException(422, swift_ml.MEDIA_TOO_LARGE)
        # A job already done names the transcript, which may have been shared differently since.
        return shown_job(svc, transcript_job(svc, job_queue, doc, chosen))

    @app.get("/drive/files/{identity}/speech")
    def speech_info(request: Request, identity: str, version: str | None = Query(None)):
        """Whether a document can be listened to, and in how many pieces (UC18)."""
        _ctx, svc = resolve(request, "viewer")
        doc, _detail = _lookup(svc, identity, version)
        return speech.describe(speech.reading(svc, doc))

    @app.get("/drive/files/{identity}/speech/{number}")
    def speech_piece(request: Request, identity: str, number: int, version: str | None = Query(None)):
        _ctx, svc = resolve(request, "viewer")
        doc, _detail = _lookup(svc, identity, version)
        content = speech.audio(svc, doc, number, settings.speech_cache_max_bytes)
        return Response(content, media_type="audio/wav", headers={"Cache-Control": "private, no-store"})

    @app.get("/drive/files/{identity}/video")
    def video_info(request: Request, identity: str, version: str | None = Query(None)):
        """Highlights and key frame time of a video (UC17)."""
        _ctx, svc = resolve(request, "viewer")
        doc, _detail = _lookup(svc, identity, version)
        record = video.read_record(svc.store, doc.id, doc.version) or {}
        job = job_queue.store.get_job(record["job_id"], tenant_id=svc.tenant_id) if record.get("job_id") else None
        fields = ("duration_ms", "key_frame_ms", "highlights", "note")
        return {
            "available": svc.pipeline.reads_images,
            "applicable": video.is_video(doc),
            "video": {name: record[name] for name in fields} if "highlights" in record else None,
            "indexed": video.indexed(svc, doc.id, doc.version),
            "job": shown_job(svc, job) if job else None,
        }

    @app.post("/drive/files/{identity}/video", status_code=202)
    def analyze_video(request: Request, identity: str):
        _ctx, svc = resolve(request, "editor")
        doc, detail = _lookup(svc, identity)
        if detail["my_access"] != "edit":
            raise HTTPException(403, "Bạn không có quyền sửa tệp này")
        if not svc.pipeline.reads_images:
            raise HTTPException(409, "Chưa cấu hình xử lý Apple: đặt SWIFT_ML_BASE_URL")
        if not video.is_video(doc):
            raise HTTPException(422, "Chỉ phân tích được video MP4 hoặc MOV")
        if svc.store.raw_info(doc)[0] > swift_ml.MAX_MEDIA_BYTES:
            raise HTTPException(422, swift_ml.MEDIA_TOO_LARGE)
        return shown_job(svc, video.video_job(svc, job_queue, doc, again=True))

    @app.get("/drive/files/{identity}/insights")
    def insights(request: Request, identity: str, version: str | None = Query(None)):
        _ctx, svc = resolve(request, "viewer")
        doc, _detail = _lookup(svc, identity, version)
        record = read_record(svc.store, doc.id, doc.version)
        job = last_job(svc, job_queue, record)
        return {
            "available": svc.pipeline.reads_images,
            "insights": record,
            "job": shown_job(svc, shown_state(job)) if job else None,
            "outdated": outdated(svc, doc, record),
        }

    @app.post("/drive/files/{identity}/insights", status_code=202)
    def analyze(request: Request, identity: str):
        _ctx, svc = resolve(request, "editor")
        doc, detail = _lookup(svc, identity)
        if detail["my_access"] != "edit":
            raise HTTPException(403, "Bạn không có quyền sửa tệp này")
        if not svc.pipeline.reads_images:
            raise HTTPException(409, "Chưa cấu hình xử lý Apple: đặt SWIFT_ML_BASE_URL")
        completed_run(svc, doc)  # 409 for a file that was never processed
        return insight_job(svc, job_queue, doc, again=True)

    @app.get("/drive/files/{identity}/translation")
    def translation(request: Request, identity: str):
        """The translation of the current version, or what a translation file was made from (UC10)."""
        _ctx, svc = resolve(request, "viewer")
        doc, _detail = _lookup(svc, identity)
        record = read_record(svc.store, doc.id, doc.version)
        language = record["language"] if record else None
        copy = translate.translation_of(svc, doc.id)
        if copy and not access.current(svc.store).can_view(copy.id):
            copy = None
        source = None
        if translate.is_translation(svc.store, doc.id):
            origin = translate.source_of_translation(svc.store, doc.id)
            if origin and access.current(svc.store).can_view(origin) and (found := svc.drive.versions(origin)):
                source = {"file_id": origin, "outdated": translate.outdated(svc.store, origin, found[-1].version)}
        job = translate.last_job(svc, job_queue, doc)
        return {
            "available": svc.pipeline.reads_images,
            "language": language,
            "translatable": bool(
                svc.pipeline.reads_images and translate.source_of(language) and not translate.is_translation(svc.store, doc.id)
            ),
            "job": shown_job(svc, job) if job else None,
            "translation": copy and {
                "file_id": copy.id, "outdated": translate.outdated(svc.store, doc.id, doc.version),
            },
            "source": source,
        }

    @app.post("/drive/files/{identity}/translation", status_code=202)
    def start_translation(request: Request, identity: str):
        _ctx, svc = resolve(request, "editor")
        doc, detail = _lookup(svc, identity)
        _require_write(svc, detail)
        if not svc.pipeline.reads_images:
            raise HTTPException(409, "Chưa cấu hình xử lý Apple: đặt SWIFT_ML_BASE_URL")
        if translate.is_translation(svc.store, doc.id):
            raise HTTPException(422, "Đây đã là một bản dịch")
        completed_run(svc, doc)  # 409 for a file that was never processed
        record = read_record(svc.store, doc.id, doc.version)
        language = record["language"] if record else None
        if not translate.source_of(language):
            raise HTTPException(422, "Chỉ dịch được tệp đã phân tích, viết bằng một ngôn ngữ khác được hỗ trợ")
        return shown_job(svc, translate.translation_job(svc, job_queue, doc, language))
