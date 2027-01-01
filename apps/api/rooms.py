"""Internal Room API. Web authenticates room members; only its workload may call this API."""

from collections.abc import Callable
from contextlib import closing
import hmac
import shutil
from uuid import UUID

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request, Response, UploadFile
from pydantic import BaseModel, ConfigDict, Field
import pypdfium2 as pdfium

from apps.api.drive import check_upload
from memory_lab.core.config import Settings
from memory_lab.core.models import Block, Document, NormalizedDocument
from memory_lab.documents.chunkers.metadata import annotate_chunks
from memory_lab.documents.chunkers.strategies import FixedChunker
from memory_lab.documents.ingestion.service import IngestionService
from memory_lab.documents.parsers.apple import PDFIUM_LOCK, _page_text
from memory_lab.memory.service import MemoryService
from memory_lab.retrieval.sparse import BM25Index
from memory_lab.storage.blob import DocumentBlobs
from memory_lab.storage.filesystem.store import FileStore


class RoomAccess(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    suspended: bool


class RoomSearch(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    query: str = Field(min_length=1, max_length=2000)
    limit: int = Field(default=5, ge=1, le=20)
    document_id: str | None = Field(default=None, pattern="^[0-9a-f]{64}$")


def _pages(file: UploadFile, settings: Settings) -> list[Block]:
    check_upload(file, settings)
    if file.file.seek(0, 2) > min(20 * 1024**2, settings.max_index_bytes):
        raise HTTPException(413, "PDF exceeds the room indexing limit")
    file.file.seek(0)
    if file.file.read(5) != b"%PDF-" or not (file.filename or "").lower().endswith(".pdf"):
        raise HTTPException(415, "A PDF is required")
    file.file.seek(0)
    blocks = []
    try:
        with PDFIUM_LOCK, closing(pdfium.PdfDocument(file.file, autoclose=False)) as pdf:
            for number in range(1, len(pdf) + 1):
                with closing(pdf[number - 1]) as page:
                    if text := _page_text(page):
                        blocks.append(Block(id=str(number), page=number, text=text))
    except pdfium.PdfiumError:
        raise HTTPException(422, "Invalid or password-protected PDF") from None
    file.file.seek(0)
    if not blocks:
        raise HTTPException(422, "PDF contains no extractable text")
    return blocks


def _index(store: FileStore, doc: Document, pages: list[Block]) -> None:
    # Never merge text across pages: each excerpt must resolve to exactly one PDF page.
    chunker = FixedChunker(1200, 120)
    chunks = []
    for page in pages:
        source = NormalizedDocument(document_id=doc.id, version=doc.version, blocks=[page])
        chunks.extend(chunker.chunk(source, {}, f"{doc.id}:{doc.version}:{page.id}"))
    if not chunks:
        raise HTTPException(422, "PDF contains no extractable text")
    annotated = annotate_chunks(chunks, doc, pages, tenant_id=doc.bank_id, parser="pdfium", chunker="fixed")
    BM25Index(store).upsert(annotated, doc.bank_id)
    store.put(f"indexed/{doc.id}.json", {"version": doc.version})


def _info(store: FileStore, doc: Document) -> dict:
    # Uploads are content-addressed and immutable. A different PDF gets a different id.
    ready = store.path(f"indexed/{doc.id}.json").exists()
    return {"document_id": doc.id, "filename": doc.filename, "version": 1, "status": "ready" if ready else "failed"}


def _suspended(store: FileStore) -> bool:
    return store.path("suspended.json").exists()


def _status(store: FileStore, bank: str, *, admin: bool = False) -> dict:
    # Indexing is synchronous under the room lock. An unmarked upload needs retry.
    docs = [versions[-1] for versions in store.files().values()
            if versions[-1].bank_id == bank and versions[-1].status == "active"]
    failed = [doc.id for doc in docs if not store.path(f"indexed/{doc.id}.json").exists()]
    result = {
        "bank_id": bank,
        "document_count": len(docs),
        "storage_bytes": sum(doc.size_bytes or 0 for doc in docs),
        "failed_count": len(failed),
        "suspended": _suspended(store),
    }
    if admin:
        result.update(room_id=bank.removeprefix("room-"), indexed_count=len(docs) - len(failed),
                      failed_document_ids=failed)
    return result


def register(app: FastAPI, settings: Settings, root: FileStore, memory: MemoryService, resolve_admin: Callable) -> None:
    token = settings.vdaily_room_service_token.strip()
    if len(token) < 32:
        return

    def authorize(request: Request):
        supplied = request.headers.get("Authorization", "")
        if not hmac.compare_digest(supplied.encode(), f"Bearer {token}".encode()):
            raise HTTPException(401, "Room service authentication required")
        if request.query_params or "X-Memory-Bank" in request.headers or "X-Tenant-ID" in request.headers:
            raise HTTPException(400, "Room scope comes only from the path")

    router = APIRouter(prefix="/internal/rooms/{room_id}", dependencies=[Depends(authorize)], include_in_schema=False)

    def room_store(
        bank: str, *, provision: bool = False, deleting: bool = False, management: bool = False,
    ) -> FileStore:
        # Separate from the public tenants directory, default bank, MCP registry and S3 key space.
        if not deleting and root.path(f"room-tombstones/{bank}.json").exists():
            raise HTTPException(410, "Room deleted")
        path = root.path(f"room-data/{bank}")
        if not provision and not deleting and not path.is_dir():
            raise HTTPException(404, "Room not provisioned")
        blobs = None
        if root.blobs:
            blobs = DocumentBlobs(
                root.blobs.store, bank, prefix=f"{settings.s3_prefix.rstrip('/')}/room-data",
                cache_max_bytes=settings.blob_cache_max_bytes,
            )
        store = FileStore(path, blobs)
        if not deleting:
            if not (management or provision) and _suspended(store):
                raise HTTPException(423, "Room bank suspended")
            registry = MemoryService(store, memory.vector.embedding, None, bank)
            if provision:
                registry.create_bank(bank)
            elif not registry.bank_exists(bank):
                raise HTTPException(404, "Room not provisioned")
        return store

    @router.get("/status")
    def status(room_id: UUID, response: Response):
        response.headers["Cache-Control"] = "no-store"
        bank = f"room-{room_id}"
        with root.lock(bank):
            return _status(room_store(bank, management=True), bank)

    @router.put("")
    def provision(room_id: UUID):
        bank = f"room-{room_id}"
        with root.lock(bank):
            room_store(bank, provision=True)
            return {"bank_id": bank}

    @router.delete("")
    def delete(room_id: UUID):
        bank = f"room-{room_id}"
        with root.lock(bank):
            # Durable denial precedes cleanup; retry DELETE even after a partial purge.
            root.put(f"room-tombstones/{bank}.json", {"bank_id": bank})
            store = room_store(bank, deleting=True)
            if store.blobs:
                store.blobs.delete_prefix(store.blobs.root)
            shutil.rmtree(store.root)
            return {"bank_id": bank, "deleted": True}

    @router.post("/documents", status_code=201)
    def upload(room_id: UUID, file: UploadFile):
        bank = f"room-{room_id}"
        with root.lock(bank):
            store = room_store(bank)
            pages = _pages(file, settings)
            doc = IngestionService(store).ingest(file.filename, file.file, bank_id=bank, created_by="vdaily-web")
            if not store.path(f"indexed/{doc.id}.json").exists():
                _index(store, doc, pages)
            return _info(store, doc)

    @router.get("/documents")
    def documents(room_id: UUID):
        bank = f"room-{room_id}"
        with root.lock(bank):
            store = room_store(bank)
            return {"documents": [
                _info(store, versions[-1]) for versions in store.files().values()
                if versions[-1].bank_id == bank and versions[-1].status == "active"
            ]}

    @router.get("/documents/{document_id}/versions/{version}/source")
    def source(room_id: UUID, document_id: str, version: int):
        bank = f"room-{room_id}"
        with root.lock(bank):
            store = room_store(bank)
            versions = store.files().get(document_id)
            if not versions or version != 1 or versions[0].bank_id != bank or versions[0].status != "active":
                raise HTTPException(404, "Document not found")
            # Read under the lock so a simultaneous DELETE cannot unlink a pending file response.
            return Response(store.raw_path(versions[0]).read_bytes(), media_type="application/pdf",
                            headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"})

    @router.post("/search")
    def search(room_id: UUID, payload: RoomSearch):
        bank = f"room-{room_id}"
        with root.lock(bank):
            store = room_store(bank)
            filters = {"bank_id": bank}
            if payload.document_id:
                if not store.path(f"indexed/{payload.document_id}.json").exists():
                    raise HTTPException(404, "Document not found")
                filters["document_id"] = payload.document_id
            results = BM25Index(store).search(payload.query, payload.limit, bank, filters)
            return {"hits": [
                {"document_id": hit.chunk.document_id, "filename": hit.chunk.filename, "version": 1,
                 "page": hit.chunk.page_start, "chunk_id": hit.chunk.id, "excerpt": hit.chunk.text}
                for hit in results
            ]}

    app.include_router(router)

    # Existing operator auth (including its explicit bootstrap check in local mode).
    # A room workload bearer alone is never an admin credential.
    admin = APIRouter(prefix="/admin/rooms", dependencies=[Depends(resolve_admin)])

    @admin.get("")
    def list_banks(response: Response):
        response.headers["Cache-Control"] = "no-store"
        rooms = []
        for path in sorted(root.path("room-data").glob("room-*")):
            try:
                bank = f"room-{UUID(path.name.removeprefix('room-'))}"
            except ValueError:
                continue
            if path.name != bank or not path.is_dir():
                continue
            with root.lock(bank):
                try:
                    store = room_store(bank, management=True)
                except HTTPException as exc:
                    if exc.status_code in (404, 410):  # concurrently removed
                        continue
                    raise
                rooms.append(_status(store, bank, admin=True))
        return {"rooms": rooms}

    @admin.patch("/{room_id}")
    def change_access(room_id: UUID, payload: RoomAccess):
        bank = f"room-{room_id}"
        with root.lock(bank):
            store = room_store(bank, management=True)
            if payload.suspended:
                store.put("suspended.json", {"suspended": True})
            else:
                store.path("suspended.json").unlink(missing_ok=True)
            return _status(store, bank, admin=True)

    @admin.post("/{room_id}/documents/{document_id}/reindex")
    def reindex(room_id: UUID, document_id: str):
        bank = f"room-{room_id}"
        with root.lock(bank):
            store = room_store(bank, management=True)
            versions = store.files().get(document_id)
            if not versions or versions[-1].bank_id != bank or versions[-1].status != "active":
                raise HTTPException(404, "Document not found")
            doc = versions[-1]
            if store.path(f"indexed/{doc.id}.json").exists():
                raise HTTPException(409, "Document already indexed")
            try:
                with store.raw_path(doc).open("rb") as source:
                    pages = _pages(UploadFile(file=source, filename=doc.filename), settings)
                _index(store, doc, pages)
            except Exception:
                # Neither parser diagnostics nor storage errors may expose the file to operators.
                raise HTTPException(422, "Could not re-index this document") from None
            return _status(store, bank, admin=True)

    app.include_router(admin)
