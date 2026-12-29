"""Drive endpoints for images: state and hints, similar images and derived views (docs/drive.md, "Kho ảnh")."""

from collections.abc import Callable
from pathlib import Path
from urllib.parse import quote

from fastapi import FastAPI, HTTPException, Query, Request, Response

from apps.api.drive_access import shown_job
from memory_lab.core.config import Settings
from memory_lab.core.models import Document
from memory_lab.drive import photos
from memory_lab.drive.insights import shown_state
from memory_lab.enterprise.jobs import JobQueue
from memory_lab.enterprise.tenant_registry import TenantServices

OFF = "Chưa cấu hình xử lý Apple: đặt SWIFT_ML_BASE_URL"
NAMES = {"scan": "ban-quet", "cutout": "tach-nen", "thumbnail": "thu-nho", "preview": "xem-truoc"}


def _file(svc: TenantServices, identity: str, version: str | None) -> Document:
    """Unknown, hidden and trashed files are the same 404."""
    svc.drive.file_detail(identity)
    return svc.drive.resolve_file(identity, version)


def register(app: FastAPI, resolve: Callable, *, settings: Settings, job_queue: JobQueue) -> None:
    """``resolve(request, role)`` authenticates and returns ``(AuthContext, TenantServices)``."""

    def _usable(svc: TenantServices, doc: Document) -> None:
        if not svc.pipeline.reads_images:
            raise HTTPException(409, OFF)
        if not photos.is_photo(doc):
            raise HTTPException(422, "Chỉ dùng được cho tệp ảnh")
        if svc.store.raw_info(doc)[0] > settings.max_index_bytes:
            raise HTTPException(422, f"Ảnh lớn hơn {settings.max_index_bytes // (1024 * 1024)} MB nên không xử lý")

    @app.get("/drive/files/{identity}/photo")
    def state(request: Request, identity: str, version: str | None = Query(None)):
        _ctx, svc = resolve(request, "viewer")
        doc = _file(svc, identity, version)
        record = photos.read_record(svc.store, doc.id, doc.version)
        job = photos.last_job(svc, job_queue, record)
        return {
            "available": svc.pipeline.reads_images,
            "applicable": photos.is_photo(doc),
            "comparable": photos.comparable(doc, record),
            "heic_unreadable": photos.heic_unreadable(svc.store, doc),
            "analyzed": bool(record and record.get("analyzed_at")),
            "hints": photos.hints(record),
            "job": shown_job(svc, shown_state(job)) if job else None,
        }

    @app.post("/drive/files/{identity}/photo", status_code=202)
    def analyze(request: Request, identity: str, version: str | None = Query(None)):
        _ctx, svc = resolve(request, "editor")
        doc = _file(svc, identity, version)
        if svc.drive.file_detail(identity)["my_access"] != "edit":
            raise HTTPException(403, "Bạn không có quyền sửa tệp này")
        _usable(svc, doc)
        return photos.photo_job(svc, job_queue, doc, again=True)

    @app.get("/drive/files/{identity}/similar")
    def similar(request: Request, identity: str, version: str | None = Query(None)):
        _ctx, svc = resolve(request, "viewer")
        doc = _file(svc, identity, version)
        if not svc.pipeline.reads_images or not photos.is_photo(doc):
            return {"ready": False, "items": [], "best": False}
        return photos.similar(svc, doc)

    @app.get("/drive/files/{identity}/derived/{operation}")
    def derived(
        request: Request,
        identity: str,
        operation: str,
        version: str | None = Query(None),
        download: bool = Query(False),
    ):
        _ctx, svc = resolve(request, "viewer")
        doc = _file(svc, identity, version)
        preview = operation == photos.PREVIEW and doc.mime_type == "image/heic"
        if operation not in photos.OPERATIONS and not preview:
            raise HTTPException(404, "Không có bản tạo thêm này")
        _usable(svc, doc)
        try:
            content, mime = photos.derived(
                svc.store, svc.pipeline.swift_ml, doc, operation, settings.photo_cache_max_bytes
            )
        except photos.Refused as exc:
            raise HTTPException(422, str(exc)) from exc
        # Making it takes a while: sharing or the trash may have changed meanwhile.
        _file(svc, identity, doc.version)
        name = f"{Path(doc.filename).stem}-{NAMES[operation]}.{'png' if mime == 'image/png' else 'jpg'}"
        disposition = "attachment" if download else "inline"
        return Response(content, media_type=mime, headers={
            "Content-Disposition": f"{disposition}; filename*=utf-8''{quote(name)}",
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, no-store",
        })
