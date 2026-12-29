"""Drive endpoints for grouping the photos of a space by face (docs/drive.md, "Nhóm khuôn mặt")."""

from collections.abc import Callable

from fastapi import FastAPI, HTTPException, Path, Request
from pydantic import BaseModel, ConfigDict, Field

from apps.api.drive_photos import OFF
from memory_lab.core.models import BANK_ID_PATTERN
from memory_lab.drive import faces
from memory_lab.enterprise.jobs import JobQueue
from memory_lab.enterprise.tenant_registry import TenantServices


class Switch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool
    confirmed: bool = False  # the client showed what is stored and where it is processed


class Removal(BaseModel):
    """In the body: the audit table and the action log keep paths, and must not tie a file to a face group."""

    model_config = ConfigDict(extra="forbid")

    group_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    file_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")


def _space(svc: TenantServices, bank_id: str) -> None:
    """Unknown and hidden spaces are the same 404."""
    view = svc.drive.view()
    if bank_id not in svc.drive._bank_ids(view) or view.space_level(bank_id) is None:
        raise FileNotFoundError(f"Space not found: {bank_id}")


def _administrator(resolve: Callable, request: Request, bank_id: str) -> TenantServices:
    """Others are told so for a space they see, and get the usual 404 for any other."""
    ctx, svc = resolve(request, "editor")
    if ctx.role != "admin":
        _space(svc, bank_id)
        raise HTTPException(403, "Bạn không có quyền: chỉ quản trị viên được bật, chạy, huỷ hoặc tắt nhóm khuôn mặt")
    return svc


def register(app: FastAPI, resolve: Callable, *, job_queue: JobQueue) -> None:
    """``resolve(request, role)`` authenticates and returns ``(AuthContext, TenantServices)``."""
    base = "/drive/spaces/{bank_id}/faces"
    bank = Path(pattern=BANK_ID_PATTERN)

    @app.get(base)
    def state(request: Request, bank_id: str = bank):
        ctx, svc = resolve(request, "viewer")
        _space(svc, bank_id)
        return faces.overview(svc, job_queue, bank_id, manage=ctx.role == "admin")

    @app.put(base)
    def switch(request: Request, payload: Switch, bank_id: str = bank):
        svc = _administrator(resolve, request, bank_id)
        if not payload.enabled:  # always possible, even for a space nothing is left in
            faces.turn_off(svc.store, bank_id)
        else:
            _space(svc, bank_id)
            if not svc.pipeline.reads_images:
                raise HTTPException(409, OFF)
            if not payload.confirmed:
                raise HTTPException(422, "Cần xác nhận trước khi bật nhóm khuôn mặt")
            faces.turn_on(svc.store, bank_id)
        return faces.overview(svc, job_queue, bank_id, manage=True)

    @app.post(base + "/run", status_code=202)
    def start(request: Request, bank_id: str = bank):
        svc = _administrator(resolve, request, bank_id)
        if not svc.pipeline.reads_images:
            raise HTTPException(409, OFF)
        return faces.start(svc, job_queue, bank_id)

    @app.delete(base + "/run")
    def cancel(request: Request, bank_id: str = bank):
        svc = _administrator(resolve, request, bank_id)
        faces.cancel(svc, job_queue, bank_id)
        return faces.overview(svc, job_queue, bank_id, manage=True)

    @app.post(base + "/remove")
    def remove(request: Request, payload: Removal, bank_id: str = bank):
        ctx, svc = resolve(request, "editor")
        _space(svc, bank_id)
        faces.remove(svc, bank_id, payload.group_id, payload.file_id)  # checks that the file may be changed
        return faces.overview(svc, job_queue, bank_id, manage=ctx.role == "admin")
