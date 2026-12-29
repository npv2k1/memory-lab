"""Drive endpoints (docs/drive.md): spaces, listing, folders, files, versions and the trash."""

import os
from collections.abc import Callable
from datetime import date

from fastapi import FastAPI, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import JSONResponse

from memory_lab.core.config import Settings
from memory_lab.core.models import BANK_ID_PATTERN
from memory_lab.drive.models import Conflict, FileUpdate, FolderCreate, FolderUpdate, SpaceUpdate
from memory_lab.drive.service import person
from memory_lab.enterprise.feature_settings import FeatureSettingsService
from memory_lab.storage.filesystem.mime import Kind


def check_upload(file: UploadFile, settings: Settings) -> None:
    size = file.file.seek(0, os.SEEK_END)
    file.file.seek(0)
    if size > settings.max_upload_bytes:
        raise HTTPException(413, "File exceeds MAX_UPLOAD_BYTES")
    if not size:
        raise HTTPException(422, "File is empty")


def register(
    app: FastAPI, resolve: Callable, *, settings: Settings, feature_settings: FeatureSettingsService
) -> None:
    """``resolve(request, role)`` authenticates and returns ``(AuthContext, TenantServices)``."""

    @app.exception_handler(Conflict)
    async def conflict(_request, exc):
        return JSONResponse(status_code=409, content={"detail": str(exc)})

    @app.get("/drive/summary")
    def summary(request: Request, bank_id: str | None = Query(None, pattern=BANK_ID_PATTERN)):
        _ctx, svc = resolve(request, "viewer")
        config = feature_settings.current(svc.store).pipeline_config()
        sizes = config.model_dump(include={"size_unit", "chunk_size", "overlap"})
        return {**svc.drive.summary(bank_id), **sizes}

    @app.get("/drive/settings")
    def drive_settings(request: Request):
        ctx, svc = resolve(request, "viewer")
        return {
            "transcription": bool(settings.transcribe_base_url and settings.transcribe_model),
            "swift_ml": svc.pipeline.reads_images,
            "max_upload_bytes": settings.max_upload_bytes,
            "max_index_bytes": settings.max_index_bytes,
            "backend": "s3" if svc.store.blobs else "local",
            "auth_enabled": settings.auth_mode != "disabled",
            "me": {**person(ctx.actor), "role": ctx.role},
            "my_role": ctx.role,
        }

    # --- Spaces and listing ---

    @app.get("/drive/spaces")
    def spaces(request: Request):
        _ctx, svc = resolve(request, "viewer")
        return svc.drive.spaces()

    @app.patch("/drive/spaces/{bank_id}")
    def update_space(request: Request, bank_id: str, payload: SpaceUpdate):
        _ctx, svc = resolve(request, "editor")
        return svc.drive.update_space(bank_id, payload.index_enabled)

    @app.get("/drive")
    def listing(
        request: Request,
        bank_id: str | None = Query(None, pattern=BANK_ID_PATTERN),
        folder_id: str | None = Query(None),
        recursive: bool = Query(False),
        q: str = Query("", max_length=200),
        kind: Kind | None = Query(None),
        date_from: date | None = Query(None),
        date_to: date | None = Query(None),
        amount_min: int | None = Query(None, ge=0),
        amount_max: int | None = Query(None, ge=0),
        language: str | None = Query(None, pattern=r"^[A-Za-z]{2,3}(-[A-Za-z]{2,4})?$"),
    ):
        _ctx, svc = resolve(request, "viewer")
        ranges = {
            "date_from": date_from and date_from.isoformat(), "date_to": date_to and date_to.isoformat(),
            "amount_min": amount_min, "amount_max": amount_max, "language": language,
        }
        return svc.drive.listing(bank_id, folder_id, recursive=recursive, q=q, kind=kind, ranges=ranges)

    # --- Folders ---

    @app.get("/drive/folders")
    def folders(request: Request, bank_id: str | None = Query(None, pattern=BANK_ID_PATTERN)):
        _ctx, svc = resolve(request, "viewer")
        return svc.drive.folder_views(bank_id)

    @app.post("/drive/folders", status_code=201)
    def create_folder(request: Request, payload: FolderCreate):
        ctx, svc = resolve(request, "editor")
        folder = svc.drive.create_folder(payload.name, payload.parent_id, payload.bank_id, ctx.actor)
        return svc.drive.folder_view(folder)

    @app.patch("/drive/folders/{folder_id}")
    def update_folder(request: Request, folder_id: str, payload: FolderUpdate):
        _ctx, svc = resolve(request, "editor")
        folder = svc.drive.update_folder(folder_id, payload.model_dump(exclude_unset=True))
        return svc.drive.folder_view(folder)

    @app.delete("/drive/folders/{folder_id}")
    def delete_folder(request: Request, folder_id: str):
        _ctx, svc = resolve(request, "editor")
        return svc.drive.delete_folder(folder_id)

    # --- Files and versions ---

    @app.get("/drive/files/{identity}")
    def get_file(request: Request, identity: str):
        _ctx, svc = resolve(request, "viewer")
        return svc.drive.file_detail(identity)

    @app.patch("/drive/files/{identity}")
    def update_file(request: Request, identity: str, payload: FileUpdate):
        _ctx, svc = resolve(request, "editor")
        doc = svc.drive.update_file(identity, payload.model_dump(exclude_unset=True))
        return svc.drive.file_view(doc)

    @app.post("/drive/files/{identity}/versions", status_code=201)
    def add_version(request: Request, identity: str, file: UploadFile = File(...)):
        ctx, svc = resolve(request, "editor")
        check_upload(file, settings)
        doc = svc.drive.add_version(identity, file.filename or "", file.file, ctx.actor)
        app.state.job_queue.video_by_itself(app.state.registry, svc, doc)
        return svc.drive.file_view(doc)

    # --- Trash ---

    @app.post("/drive/trash/empty")
    def empty_trash(request: Request):
        _ctx, svc = resolve(request, "editor")
        return {"purged": svc.drive.empty_trash()}
