"""Photos of a space grouped by the person they seem to show (UC15).

Face data is biometric. Grouping is off until an administrator turns it on for a space, and one record per
space, ``drive/faces/{bank}/record.json``, holds all there is: for each face of a group the file, its version
and the box, plus the faces a user took out of a group. No vectors, crops or names are kept, and nothing goes
to Qdrant, logs, search or MCP. No record means off, so turning it off deletes everything. The directory of
a space holds nothing else, so a temporary copy left by a killed process goes with it.

Locks: those of documents first, then the one of the record. Every write of a record is under its lock.
"""

from __future__ import annotations

import math
import shutil
import uuid
from typing import TYPE_CHECKING, Any

from memory_lab.core.models import Document, utc_now_iso
from memory_lab.documents.images import scaled
from memory_lab.drive import access
from memory_lab.drive.insights import STALE_ERROR, shown_state
from memory_lab.drive.models import Conflict
from memory_lab.drive.photos import is_photo
from memory_lab.memory.service import validate_bank_id
from memory_lab.providers.swift_ml import SwiftMLError, Withdrawn
from memory_lab.storage.filesystem.store import FileStore

if TYPE_CHECKING:
    from memory_lab.drive.service import View
    from memory_lab.enterprise.jobs import JobQueue
    from memory_lab.enterprise.tenant_registry import TenantServices

JOB_TYPE = "faces"
# Limits of one /v1/media/faces/cluster request. The contract states none; the server refused 51 images and
# accepted 134 MB of JSON. Groups of two requests cannot be linked without face vectors, so one run is one
# request.
MAX_IMAGES = 50
MAX_BYTES = 100 * 1024 * 1024  # of the images, before base64
SEND_EDGE = 2048
MIN_FILES = 2  # a smaller group is neither kept nor shown
MAX_FACES_PER_IMAGE = 32  # the largest ones
SAME_FACE = 0.5  # overlap of two boxes on one version
UNREADABLE = "Không đọc được ảnh"
UNCONVERTED = "Chưa chuyển đổi được ảnh HEIC nên không gửi đi"
MAC_FAILED = "Máy Mac không trả lời hoặc báo lỗi: kiểm tra máy rồi thử lại"
RUN_FAILED = "Máy chủ gặp lỗi khi nhóm ảnh: hãy thử lại"
TOO_LARGE = "Ảnh lớn hơn giới hạn xử lý"
OVER_BUDGET = "Quá dung lượng của một lần nhóm"
OFF = "Không gian này chưa bật nhóm khuôn mặt"

Record = dict[str, Any]


def _directory(bank_id: str) -> str:
    return f"drive/faces/{validate_bank_id(bank_id)}"


def _key(bank_id: str) -> str:
    return f"{_directory(bank_id)}/record.json"


def _lock(store: FileStore, bank_id: str):
    return store.lock(f"faces_{validate_bank_id(bank_id)}")


def read(store: FileStore, bank_id: str) -> Record | None:
    """None = off. A damaged record counts as off."""
    try:
        return store.get(_key(bank_id))
    except (FileNotFoundError, ValueError):
        return None


def _on(store: FileStore, bank_id: str) -> Record:
    record = read(store, bank_id)
    if record is None:
        raise Conflict(OFF)
    return record


def _grouped(groups: list[Record], keep) -> list[Record]:
    """The groups with only the faces ``keep`` accepts; those left with too few files go."""
    found = []
    for group in groups:
        kept = [face for face in group["faces"] if keep(face)]
        if len({face["document_id"] for face in kept}) >= MIN_FILES:
            found.append({**group, "faces": kept})
    return found


def _drop_files(record: Record, keep) -> Record:
    """Forget everything about the files ``keep`` refuses (a face, removal or left-out row each)."""
    last = record.get("last_run")
    if last:
        last = {**last, "left_out": [row for row in last["left_out"] if keep(row)]}
    return {
        **record,
        "groups": _grouped(record["groups"], keep),
        "removed": [row for row in record["removed"] if keep(row)],
        "last_run": last,
    }


# --- Switching ---


def turn_on(store: FileStore, bank_id: str) -> None:
    """Nothing starts by itself; ``start`` does."""
    with _lock(store, bank_id):
        if read(store, bank_id) is None:
            store.put(_key(bank_id), {
                "bank_id": bank_id, "run": None, "job_id": None, "groups": [], "removed": [], "last_run": None,
            })


def turn_off(store: FileStore, bank_id: str) -> None:
    """Delete all face data of the space. A job under way finds no record and can write nothing."""
    with _lock(store, bank_id):
        _erase(store, bank_id)


def _erase(store: FileStore, bank_id: str) -> None:
    """The record and any temporary copy of it; the caller holds the lock."""
    directory = store.path(_directory(bank_id))
    if directory.exists():
        shutil.rmtree(directory)


def forget(store: FileStore, documents: list[Document]) -> None:
    """Purge: delete what is stored about these versions."""
    gone = {(doc.id, doc.version) for doc in documents}
    identities = {doc.id for doc in documents}

    def keep(row: Record) -> bool:
        version = row.get("version")  # a left-out row names the file only
        return (row["document_id"], version) not in gone if version else row["document_id"] not in identities

    for path in store.path("drive/faces").glob("*"):
        bank_id = path.name
        with _lock(store, bank_id):
            for temporary in path.glob(".tmp.*"):
                temporary.unlink(missing_ok=True)
            record = read(store, bank_id)
            if record is None:  # damaged, or turned off meanwhile
                _erase(store, bank_id)
            else:
                store.put(_key(bank_id), _drop_files(record, keep))


# --- Grouping ---


def last_job(services: TenantServices, queue: JobQueue, record: Record) -> dict[str, Any] | None:
    job = record.get("job_id") and queue.store.get_job(record["job_id"], tenant_id=services.tenant_id)
    return shown_state(job) if job else None


def start(services: TenantServices, queue: JobQueue, bank_id: str) -> dict[str, Any]:
    """The job under way for this space, else a new one."""
    store = services.store
    with _lock(store, bank_id):
        record = _on(store, bank_id)
        job = last_job(services, queue, record)
        if record["run"] and job and job["status"] in ("queued", "running"):
            return job
        run = uuid.uuid4().hex
        job = queue.enqueue(services.tenant_id, JOB_TYPE, {"bank_id": bank_id, "run": run})
        store.put(_key(bank_id), {**record, "run": run, "job_id": job["id"]})
        return job


def cancel(services: TenantServices, queue: JobQueue, bank_id: str) -> None:
    """The previous groups stay. A request already sent is not interrupted, its answer is dropped."""
    store = services.store
    with _lock(store, bank_id):
        record = _on(store, bank_id)
        job = last_job(services, queue, record)
        if not record["run"] or not job or job["status"] not in ("queued", "running"):
            return
        store.put(_key(bank_id), {**record, "run": None})
        queue.store.update_job(job["id"], status="cancelled", progress=100)


def _restricted(view: View, identity: str) -> bool:
    """Closed to everyone on the file or one of its folders, narrower than the space."""
    rule = access.file_rule(view.documents[identity], view.folders, view.spaces)
    return bool(rule.source and rule.source[0] != "spaces" and rule.policy.everyone == "none")


def _usable(view: View, bank_id: str, identity: str) -> Document | None:
    """The current version of a file that may appear in the groups of this space, for this caller."""
    versions = view.files.get(identity)  # active and visible to the caller
    if not versions or versions[-1].bank_id != bank_id:
        return None
    if identity in view.access.unsearchable or _restricted(view, identity):
        return None
    return versions[-1]


def group_faces(services: TenantServices, bank_id: str, run: str) -> bool:
    """Group the photos of the space; False when cancelled or turned off. Only success changes the groups."""
    store = services.store

    def wanted() -> bool:
        with _lock(store, bank_id):
            record = read(store, bank_id)
            return bool(record) and record["run"] == run

    if not wanted():
        return False
    try:
        return _group(services, bank_id, run, wanted)
    except Exception:
        if wanted():
            raise
        return False


def _group(services: TenantServices, bank_id: str, run: str, wanted) -> bool:
    client = services.pipeline.swift_ml
    if client is None or not client.configured:
        raise SwiftMLError("Chưa cấu hình xử lý Apple: đặt SWIFT_ML_BASE_URL")
    store = services.store
    view = services.drive.view()
    candidates = [doc for identity in view.files if (doc := _usable(view, bank_id, identity)) and is_photo(doc)]
    candidates.sort(key=lambda doc: (doc.created_at or "", doc.id), reverse=True)  # newest first
    sent: list[Document] = []
    images: list[tuple[str, bytes, str]] = []
    left_out: list[Record] = []
    total = 0
    for doc in candidates:
        reason = None
        if len(sent) >= MAX_IMAGES:
            reason = _over_limit()
        elif not wanted():
            return False
        else:
            try:
                if store.raw_info(doc)[0] > services.pipeline.max_index_bytes:
                    reason = TOO_LARGE
                else:  # upright, smaller and without EXIF; what cannot be decoded comes back as HEIC
                    content, mime = scaled(store.raw_path(doc).read_bytes(), doc.mime_type, SEND_EDGE)
                    if mime == "image/heic":  # could not be decoded: it would go as it is, EXIF and all
                        reason = UNCONVERTED
                    elif total + len(content) > MAX_BYTES:
                        reason = OVER_BUDGET
            except (ValueError, FileNotFoundError):
                reason = UNCONVERTED if doc.mime_type == "image/heic" else UNREADABLE
        if reason:
            left_out.append({"document_id": doc.id, "reason": reason})
            continue
        images.append((str(len(sent)), content, mime))  # the server learns no file id
        sent.append(doc)
        total += len(content)
    clusters: dict[str, list[tuple[Document, Record]]] = {}

    def unchanged() -> bool:
        return wanted() and len(_still(services, bank_id, sent)) == len(sent)

    while len(sent) >= MIN_FILES:
        try:  # checked once more when the request has its slot, which may have taken long
            answer = client.cluster_faces(images, ready=unchanged)
        except Withdrawn:
            if not wanted():
                return False
            still = {doc.id for doc in _still(services, bank_id, sent)}
            kept = [(doc, image) for doc, image in zip(sent, images, strict=True) if doc.id in still]
            sent = [doc for doc, _image in kept]
            images = [(str(number), content, mime) for number, (_doc, (_, content, mime)) in enumerate(kept)]
            continue
        clusters = _clusters(answer, sent)
        break
    return _commit(services, bank_id, run, sent, clusters, left_out)


def _over_limit() -> str:
    return f"Một lần nhóm chỉ nhận {MAX_IMAGES} ảnh mới nhất"


def _still(services: TenantServices, bank_id: str, documents: list[Document]) -> list[Document]:
    """Those that may still be grouped, read afresh."""
    view = services.drive.view()
    return [
        doc for doc in documents
        if (now := _usable(view, bank_id, doc.id)) is not None and now.version == doc.version
    ]


def _box(value: Any) -> Record | None:
    if not isinstance(value, dict):
        return None
    numbers = [value.get(key) for key in ("x", "y", "width", "height")]
    if not all(isinstance(n, int | float) and not isinstance(n, bool) and math.isfinite(n) for n in numbers):
        return None

    def inside(number: float) -> float:
        return min(1.0, max(0.0, float(number)))

    x, y, width, height = numbers
    left, top, right, bottom = inside(x), inside(y), inside(x + width), inside(y + height)
    if right <= left or bottom <= top:
        return None
    return {"x": left, "y": top, "width": right - left, "height": bottom - top}


def _clusters(answer: dict, sent: list[Document]) -> dict[str, list[tuple[Document, Record]]]:
    """The faces of each entity. Only the image, the entity and the box are read; the rest is dropped.
    The contract makes the entity optional: a face without one is in no group."""
    found = answer.get("faces")
    if not isinstance(found, list):
        raise SwiftMLError("swift-ml không trả về danh sách khuôn mặt hợp lệ")
    by_asset = {str(number): doc for number, doc in enumerate(sent)}
    usable: dict[str, list[tuple[str, Record]]] = {}  # asset -> (entity, box)
    readable = False
    for face in found:
        if not isinstance(face, dict):
            continue
        asset, entity, box = face.get("assetId"), face.get("entityId"), _box(face.get("box"))
        if not isinstance(asset, str) or asset not in by_asset or not box:
            continue
        readable = True
        if isinstance(entity, str) and entity:
            usable.setdefault(asset, []).append((entity, box))
    if found and not readable:  # an answer in another shape must not wipe the previous groups
        raise SwiftMLError("swift-ml trả về khuôn mặt không đọc được")
    clusters: dict[str, list[tuple[Document, Record]]] = {}
    for asset, faces in usable.items():
        faces.sort(key=lambda face: face[1]["width"] * face[1]["height"], reverse=True)
        for entity, box in faces[:MAX_FACES_PER_IMAGE]:
            clusters.setdefault(entity, []).append((by_asset[asset], box))
    return clusters


def _same_face(one: Record, other: Record) -> bool:
    width = min(one["x"] + one["width"], other["x"] + other["width"]) - max(one["x"], other["x"])
    height = min(one["y"] + one["height"], other["y"] + other["height"]) - max(one["y"], other["y"])
    if width <= 0 or height <= 0:
        return False
    shared = width * height
    return shared / (one["width"] * one["height"] + other["width"] * other["height"] - shared) >= SAME_FACE


def _commit(
    services: TenantServices,
    bank_id: str,
    run: str,
    sent: list[Document],
    clusters: dict[str, list[tuple[Document, Record]]],
    left_out: list[Record],
) -> bool:
    """Under the locks of the files, so that none is purged, trashed or moved between check and write."""
    store = services.store
    with store.lock_all(sorted({doc.id for doc in sent})):
        current = {doc.id for doc in _still(services, bank_id, sent)}
        with _lock(store, bank_id):
            record = read(store, bank_id)
            if not record or record["run"] != run:
                return False
            removed = record["removed"]

            def kept(face: Record) -> bool:
                return face["document_id"] in current and not any(
                    (row["document_id"], row["version"]) == (face["document_id"], face["version"])
                    and _same_face(row["box"], face["box"])
                    for row in removed
                )

            groups = [
                {"id": uuid.uuid4().hex[:16], "faces": [
                    {"document_id": doc.id, "version": doc.version, "box": box} for doc, box in members
                ]}
                for members in clusters.values()
            ]
            last = {
                "at": utc_now_iso(), "included": len(sent) if len(sent) >= MIN_FILES else 0,  # compared
                "left_out": [row for row in left_out if _staying(store, row["document_id"])],
            }
            store.put(_key(bank_id), {**record, "run": None, "groups": _grouped(groups, kept), "last_run": last})
    return True


def _staying(store: FileStore, identity: str) -> bool:
    """Whether a left-out file may be named. A purge holds its lock from ``forget`` to the removal of the
    metadata, so a file somebody holds is not written down."""
    try:
        with store.lock(identity, wait=False):
            return bool(store.versions(identity))
    except BlockingIOError:
        return False


# --- What the caller sees ---


def _forget_moved(view: View, bank_id: str, record: Record) -> Record:
    """A file that now belongs to another space takes no face data along."""

    def here(row: Record) -> bool:
        versions = view.documents.get(row["document_id"])
        return not versions or access.current_of(versions).bank_id == bank_id

    rows = [face for group in record["groups"] for face in group["faces"]] + record["removed"]
    if all(map(here, rows)):
        return record
    store = view.store
    with _lock(store, bank_id):
        record = read(store, bank_id)
        if record is None:
            raise Conflict(OFF)
        record = _drop_files(record, here)
        store.put(_key(bank_id), record)
    return record


def _shown_groups(view: View, bank_id: str, record: Record) -> list[tuple[str, list[dict[str, Any]]]]:
    """(group id, its files) for this caller, the largest first."""
    found = []
    for group in record["groups"]:
        files: dict[str, dict[str, Any]] = {}
        for face in group["faces"]:
            doc = _usable(view, bank_id, face["document_id"])
            if doc and doc.version == face["version"]:
                item = files.setdefault(doc.id, {
                    "id": doc.id, "version": doc.version, "filename": doc.filename, "boxes": [],
                    "can_remove": view.level(doc) == "edit" and view.access.role != "viewer",
                })
                item["boxes"].append(face["box"])
        if len(files) >= MIN_FILES:
            found.append((group["id"], sorted(files.values(), key=lambda f: (f["filename"], f["id"]))))
    return sorted(found, key=lambda row: (-len(row[1]), row[1][0]["filename"], row[0]))


def overview(services: TenantServices, queue: JobQueue, bank_id: str, *, manage: bool) -> dict[str, Any]:
    """The state of the space for the caller. Only ``manage`` sees the job and what a run left out."""
    state: dict[str, Any] = {
        "enabled": False, "available": services.pipeline.reads_images, "can_manage": manage,
    }
    record = read(services.store, bank_id)
    if record is None:
        return state
    view = services.drive.view()
    record = _forget_moved(view, bank_id, record)
    state["enabled"] = True
    # Numbered as shown, so that a gap says nothing about hidden groups.
    state["groups"] = [
        {"id": group_id, "name": f"Nhóm {number}", "files": files}
        for number, (group_id, files) in enumerate(_shown_groups(view, bank_id, record), start=1)
    ]
    if manage:
        job = last_job(services, queue, record)
        state["job"] = job and _shown_job(job)
        last = record["last_run"]
        state["last_run"] = None
        if last:
            left = [
                {"id": doc.id, "filename": doc.filename, "reason": row["reason"]}
                for row in last["left_out"]
                if (doc := _usable(view, bank_id, row["document_id"]))
            ]
            limited = any(row["reason"] in (_over_limit(), OVER_BUDGET) for row in left)
            state["last_run"] = {**last, "left_out": left, "limited": limited}
    return state


def _shown_job(job: dict[str, Any]) -> dict[str, Any]:
    """State only, with a message for people instead of the exception text."""
    error = job.get("error")
    if job["status"] == "failed" and error != STALE_ERROR:
        error = MAC_FAILED if str(error).startswith("SwiftMLError") else RUN_FAILED
    return {"id": job["id"], "status": job["status"], "error": error if job["status"] == "failed" else None}


def remove(services: TenantServices, bank_id: str, group_id: str, identity: str) -> None:
    """"Không phải người này": the faces of this file leave the group, and later runs leave them out."""
    store = services.store
    access.current(store).require_file(identity, edit=True)
    with store.lock(identity), _lock(store, bank_id):
        record = _on(store, bank_id)
        shown = dict(_shown_groups(services.drive.view(), bank_id, record))
        if identity not in {item["id"] for item in shown.get(group_id, [])}:
            raise FileNotFoundError(f"File not found in this group: {identity}")
        [group] = [g for g in record["groups"] if g["id"] == group_id]
        removed = [face for face in group["faces"] if face["document_id"] == identity]
        groups = [
            {**g, "faces": [f for f in g["faces"] if f["document_id"] != identity]} if g is group else g
            for g in record["groups"]
        ]
        store.put(_key(bank_id), {
            **record, "groups": _grouped(groups, lambda _face: True), "removed": record["removed"] + removed,
        })
