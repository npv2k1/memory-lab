"""Photos of a space grouped by the person they seem to show (UC15).

Face data is biometric. Grouping is off until an administrator turns it on for a space, and one record per
space, ``drive/faces/{bank}.json``, holds all there is: for each face of a group the file, its version and
the box, plus the faces a user took out of a group. No vectors, crops or names are kept, and nothing goes
to Qdrant, logs, search or MCP. No record means off, so turning it off deletes everything.

Locks: those of documents first, then the one of the record.
"""

from __future__ import annotations

import math
import uuid
from typing import TYPE_CHECKING, Any

from memory_lab.core.models import Document, utc_now_iso
from memory_lab.documents.images import scaled
from memory_lab.drive import access
from memory_lab.drive.insights import shown_state
from memory_lab.drive.models import Conflict
from memory_lab.drive.photos import is_photo
from memory_lab.memory.service import validate_bank_id
from memory_lab.providers.swift_ml import SwiftMLError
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
SAME_FACE = 0.5  # overlap of two boxes on one version
UNREADABLE = "Không đọc được ảnh"
TOO_LARGE = "Ảnh lớn hơn giới hạn xử lý"
OVER_BUDGET = "Quá dung lượng của một lần nhóm"
OFF = "Không gian này chưa bật nhóm khuôn mặt"

Record = dict[str, Any]


def _key(bank_id: str) -> str:
    return f"drive/faces/{validate_bank_id(bank_id)}.json"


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
        store.path(_key(bank_id)).unlink(missing_ok=True)


def forget(store: FileStore, documents: list[Document]) -> None:
    """Purge: delete what is stored about these versions."""
    gone = {(doc.id, doc.version) for doc in documents}
    identities = {doc.id for doc in documents}

    def keep(row: Record) -> bool:
        version = row.get("version")  # a left-out row names the file only
        return (row["document_id"], version) not in gone if version else row["document_id"] not in identities

    for path in store.path("drive/faces").glob("[!.]*.json"):
        with _lock(store, path.stem):
            record = read(store, path.stem)
            if record is None:  # damaged, or turned off meanwhile
                path.unlink(missing_ok=True)
            else:
                store.put(_key(path.stem), _drop_files(record, keep))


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
            reason = f"Một lần nhóm chỉ nhận {MAX_IMAGES} ảnh mới nhất"
        elif not wanted():
            return False
        else:
            try:
                if store.raw_info(doc)[0] > services.pipeline.max_index_bytes:
                    reason = TOO_LARGE
                else:  # upright, smaller and without EXIF; HEIC goes as it is
                    content, mime = scaled(store.raw_path(doc).read_bytes(), doc.mime_type, SEND_EDGE)
                    if total + len(content) > MAX_BYTES:
                        reason = OVER_BUDGET
            except ValueError as exc:  # says what is wrong with the image
                reason = str(exc)
            except FileNotFoundError:
                reason = UNREADABLE
        if reason:
            left_out.append({"document_id": doc.id, "reason": reason})
            continue
        images.append((str(len(sent)), content, mime))  # the server learns no file id
        sent.append(doc)
        total += len(content)
    clusters: dict[str, list[tuple[Document, Record]]] = {}
    if len(sent) >= MIN_FILES:
        if not wanted():
            return False
        clusters = _clusters(client.cluster_faces(images), sent)
    return _commit(services, bank_id, run, sent, clusters, left_out)


def _box(value: Any) -> Record | None:
    if not isinstance(value, dict):
        return None
    numbers = [value.get(key) for key in ("x", "y", "width", "height")]
    if not all(isinstance(n, int | float) and not isinstance(n, bool) and math.isfinite(n) for n in numbers):
        return None
    x, y, width, height = (min(1.0, max(0.0, float(n))) for n in numbers)
    return {"x": x, "y": y, "width": width, "height": height} if width and height else None


def _clusters(answer: dict, sent: list[Document]) -> dict[str, list[tuple[Document, Record]]]:
    """The faces of each entity. Only the image, the entity and the box are read; the rest is dropped."""
    found = answer.get("faces")
    if not isinstance(found, list):
        raise SwiftMLError("swift-ml không trả về danh sách khuôn mặt hợp lệ")
    by_asset = {str(number): doc for number, doc in enumerate(sent)}
    clusters: dict[str, list[tuple[Document, Record]]] = {}
    for face in found:
        if not isinstance(face, dict):
            continue
        asset, entity, box = face.get("assetId"), face.get("entityId"), _box(face.get("box"))
        if isinstance(asset, str) and isinstance(entity, str) and entity and box and asset in by_asset:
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
        current = set()
        for doc in sent:
            active = [v for v in store.versions(doc.id) if v.status == "active"]
            if active and (active[-1].version, active[-1].bank_id) == (doc.version, bank_id):
                current.add(doc.id)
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
                "at": utc_now_iso(), "included": len(sent),
                "left_out": [row for row in left_out if store.versions(row["document_id"])],
            }
            store.put(_key(bank_id), {**record, "run": None, "groups": _grouped(groups, kept), "last_run": last})
    return True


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
        state["job"] = last_job(services, queue, record)
        last = record["last_run"]
        state["last_run"] = last and {**last, "left_out": [
            {"id": doc.id, "filename": doc.filename, "reason": row["reason"]}
            for row in last["left_out"]
            if (doc := _usable(view, bank_id, row["document_id"]))
        ]}
    return state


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
