"""Endpoints of the expense draft (UC8, docs/drive.md).

One book serves the whole installation, so only the default tenant reaches it, with the editor role and
edit access to the file.
"""

from collections.abc import Callable
from datetime import date
from typing import Literal

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt

from memory_lab.core.config import Settings
from memory_lab.drive import expense
from memory_lab.drive.insights import read_record
from memory_lab.providers.ezbookkeeping import EzBookkeepingClient, EzBookkeepingError

_ID = r"^[0-9]{1,20}$"


class ExpenseBody(BaseModel):
    """What the user saw and confirmed."""

    model_config = ConfigDict(extra="forbid")

    version: str
    amount: StrictInt = Field(ge=1, le=expense.MAX_AMOUNT)  # đồng
    date: date
    seller: str = Field(default="", max_length=expense.MAX_COMMENT)
    note: str = Field(default="", max_length=expense.MAX_COMMENT)
    account_id: str = Field(pattern=_ID)
    category_id: str = Field(pattern=_ID)
    confirmed_amount: StrictInt | None = None  # needed for a record that needs review
    acknowledge_previous: StrictBool = False  # another version is already in the book
    acknowledge_similar: StrictBool = False  # another file seems to hold the same invoice


class ResolveBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: str
    attempt: StrictInt
    action: Literal["recorded", "resend"]


def register(app: FastAPI, resolve: Callable, *, settings: Settings) -> None:
    """``resolve(request, role)`` authenticates and returns ``(AuthContext, TenantServices)``."""
    app.state.ezbookkeeping = EzBookkeepingClient.from_settings  # tests put a fake server here

    @app.exception_handler(EzBookkeepingError)
    async def book_failed(_request, exc):
        return JSONResponse(status_code=502, content={"detail": str(exc)})

    def client() -> EzBookkeepingClient:
        return app.state.ezbookkeeping(settings)

    def writer(request: Request, identity: str):
        """(caller, services, client, current version) of someone allowed to write."""
        ctx, svc = resolve(request, "editor")
        if ctx.tenant_id != settings.default_tenant_id:
            raise HTTPException(403, "Sổ chi tiêu chỉ dùng được ở không gian mặc định của máy chủ")
        book = client()
        if not book.configured:
            raise HTTPException(409, "Chưa cấu hình ezBookkeeping")
        return ctx, svc, book, svc.drive.resolve_file(identity)

    def same_version(doc, version: str) -> None:
        if version != doc.version:
            raise HTTPException(409, "Tệp đã có phiên bản mới: tải lại trang")

    @app.get("/drive/files/{identity}/expense")
    def state(request: Request, identity: str):
        """Whether to offer the draft, and what became of this version. Never calls the book."""
        ctx, svc = resolve(request, "viewer")
        doc = svc.drive.resolve_file(identity)
        allowed = (
            client().configured
            and ctx.tenant_id == settings.default_tenant_id
            and ctx.has_role("editor")
            and svc.drive.file_detail(identity)["my_access"] == "edit"
        )
        record = expense.current_record(svc.store, doc.id, doc.version) if allowed else None
        if allowed and record is None:
            found = read_record(svc.store, doc.id, doc.version)
            allowed = bool(found and found["analyzed_at"] and found["doc_type"] in expense.DRAFTED_TYPES)
        return {"available": allowed, "version": doc.version, "record": expense.public(record)}

    @app.get("/drive/files/{identity}/expense/draft")
    def draft(request: Request, identity: str):
        _ctx, svc, book, doc = writer(request, identity)
        return expense.draft(
            svc, book, doc,
            account_id=settings.ezbookkeeping_account_id.strip(),
            category_id=settings.ezbookkeeping_category_id.strip(),
        )

    @app.post("/drive/files/{identity}/expense")
    def confirm(request: Request, identity: str, payload: ExpenseBody):
        # A page of another site can post a form here without asking first, but not JSON.
        if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
            raise HTTPException(422, "Cần Content-Type: application/json")
        ctx, svc, book, doc = writer(request, identity)
        same_version(doc, payload.version)
        record, similar = expense.submit(svc, book, doc, payload.model_dump(), actor=ctx.actor)
        if similar:
            return {"record": None, "similar": similar}
        return {"record": expense.public(record)}

    @app.post("/drive/files/{identity}/expense/resolve")
    def decide(request: Request, identity: str, payload: ResolveBody):
        _ctx, svc, book, doc = writer(request, identity)
        same_version(doc, payload.version)
        record = expense.resolve(svc, book, doc, attempt=payload.attempt, action=payload.action)
        return {"record": expense.public(record)}
