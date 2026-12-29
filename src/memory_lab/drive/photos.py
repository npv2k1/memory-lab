"""Photo library: fingerprints, quality hints and derived views of images (UC11-UC14).

One record per version at ``drive/photos/{id}-{version}.json``, written by the ``photo`` job. It keeps
the fingerprint, so the Qdrant collection can be filled again without asking swift-ml. Derived views are a
size-limited cache keyed by content hash and operation; nothing here changes or removes an original.
"""

from __future__ import annotations

import io
import math
import os
import re
import time
import unicodedata
import uuid
from collections import Counter
from difflib import SequenceMatcher
from pathlib import Path
from typing import TYPE_CHECKING, Any

from PIL import Image

from memory_lab.core.models import Document, utc_now_iso
from memory_lab.documents import images
from memory_lab.documents.images import prepare_image, scaled
from memory_lab.documents.parsers.apple import LABELS_PREFIX, NOTHING_FOUND, REDACTED
from memory_lab.drive.insights import shown_state
from memory_lab.providers.swift_ml import SwiftMLClient, SwiftMLError
from memory_lab.storage.filesystem.mime import READABLE_IMAGES, file_kind
from memory_lab.storage.filesystem.store import FileStore
from memory_lab.storage.qdrant.index import QdrantIndex

if TYPE_CHECKING:
    from memory_lab.drive.service import View
    from memory_lab.enterprise.jobs import JobQueue
    from memory_lab.enterprise.tenant_registry import TenantServices

JOB_TYPE = "photo"
NAMESPACE = "photos"  # its own collection, next to those of the text embeddings
VECTOR_SIZE = 768
# Larger images are scaled down to this, or a resized copy scores far lower than it should. Smaller ones
# stay as they are: scaling them up did not make them match better.
FINGERPRINT_EDGE = 360
# Cosine of two fingerprints, measured on synthetic images (docs/drive.md, "Kho ảnh").
DUPLICATE_SCORE = 0.99
SIMILAR_SCORE = 0.85
MAX_SIMILAR = 20
# Of the recognised text of two look-alikes, with the same numbers (docs/drive.md, "Kho ảnh").
SAME_TEXT = 0.98
MAX_COMPARED_CHARS = 20_000  # longer texts must be equal
TEXT_BUDGET_S = 2.0  # for comparing texts in one request; what is left over is "Tương tự"
MAX_WORD_PAIRS = 1_000_000  # bounds one comparison: a few words repeated thousands of times are not compared
MAX_HUNK_CHARS = 200  # a longer run of differing words counts as different
_RESTORING = "drive/photos.restoring"  # present while the collection is being filled
_STALE_TEMPORARY_S = 300
FIRST_CANDIDATES = 100  # more are fetched while hidden ones leave the list short
BLUR_CONFIDENCE = 0.9
TILT_DEGREES = (3.0, 45.0)  # beyond that the picture is turned, not crooked
SKIPPED_STATUS = (404, 415, 422, 501)  # the server cannot say this about this image
REFUSALS = {"no_foreground": "Ảnh không có chủ thể rõ ràng", "no_document": "Không tìm thấy trang giấy trong ảnh"}
THUMBNAIL_EDGE = 320
OPERATIONS = ("scan", "cutout", "thumbnail")
PREVIEW = "preview"  # HEIC only: the picture as a browser can show it
_EXTENSIONS = {"image/jpeg": "jpg", "image/png": "png"}


class Refused(Exception):
    """swift-ml cannot make this view of this image; the message says why."""


def is_photo(doc: Document) -> bool:
    return doc.mime_type in READABLE_IMAGES and file_kind(doc.filename, doc.mime_type) == "image"


def comparable(doc: Document, record: dict[str, Any] | None = None) -> bool:
    """Whether this server can fingerprint the file: HEIC only when it can decode it, or already has."""
    record = record or {}
    if doc.mime_type != "image/heic" or record.get("vector"):
        return True
    return images.can_decode_heic() and not record.get("not_comparable")


def holds_avif(store: FileStore, doc: Document) -> bool:
    """An AVIF under a generic brand is typed as HEIC. Reads the start of the file."""
    with store.raw_path(doc).open("rb") as handle:
        return images.holds_avif(handle.read(4096))


def heic_unreadable(store: FileStore, doc: Document) -> bool:
    """A real HEIC on a server that cannot decode it."""
    return doc.mime_type == "image/heic" and not images.can_decode_heic() and not holds_avif(store, doc)


def record_key(identity: str, version: str) -> str:
    return f"drive/photos/{identity}-{version}.json"


def read_record(store: FileStore, identity: str, version: str) -> dict[str, Any] | None:
    try:
        return store.get(record_key(identity, version))
    except FileNotFoundError:
        return None


def _point_id(tenant_id: str, identity: str, version: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"photo/{tenant_id}/{identity}/{version}"))


def _upsert(store: FileStore, index: QdrantIndex, tenant_id: str, identity: str, version: str, vector: list) -> None:
    """The caller holds the lock of the document."""
    payload = {"tenant_id": tenant_id, "document_id": identity, "version": version}
    with store.lock("photos_index"):  # two workers must not both create the collection
        index.upsert_points([_point_id(tenant_id, identity, version)], [vector], [payload], NAMESPACE)


def restore(store: FileStore, index: QdrantIndex, tenant_id: str) -> int:
    """Fill the collection from the records, without any call to swift-ml."""
    with store.lock("photos_restore"):
        return _restore(store, index, tenant_id)


def _restore(store: FileStore, index: QdrantIndex, tenant_id: str) -> int:
    """The caller holds the restore lock. The marker stays when this stops halfway."""
    paths = sorted(store.path("drive/photos").glob("*.json"))
    if paths:
        store.write(_RESTORING, b"")
    restored = 0
    for path in paths:
        try:
            row = store.get(f"drive/photos/{path.name}")
            identity, version = row["document_id"], row["version"]
        except (FileNotFoundError, KeyError, ValueError):  # being purged, or damaged
            continue
        with store.lock(identity):
            record = read_record(store, identity, version)
            if record and record.get("vector"):
                _upsert(store, index, tenant_id, identity, version, record["vector"])
                restored += 1
    store.path(_RESTORING).unlink(missing_ok=True)
    return restored


def _ensure_index(services: TenantServices) -> None:
    """Restore a collection that is missing, or that an earlier restore left unfinished."""
    store, index = services.store, services.pipeline.index
    with store.lock("photos_restore"):
        if store.path(_RESTORING).exists() or not index.client.collection_exists(index.name(NAMESPACE)):
            _restore(store, index, services.tenant_id)


def drop_vectors(store: FileStore, index: Any, tenant_id: str, documents: list[Document]) -> None:
    """The first step of a purge: when Qdrant cannot delete, the error reaches the caller before anything
    else is gone, and the purge can simply be repeated. Only versions with a fingerprint need Qdrant."""
    fingerprinted = [d for d in documents if (read_record(store, d.id, d.version) or {}).get("vector")]
    if fingerprinted and hasattr(index, "delete_points"):
        index.delete_points([_point_id(tenant_id, d.id, d.version) for d in fingerprinted], NAMESPACE)


def forget(store: FileStore, documents: list[Document]) -> None:
    """Purge: the records and derived files of these versions, after ``drop_vectors``."""
    for doc in documents:
        store.path(record_key(doc.id, doc.version)).unlink(missing_ok=True)
        for path in store.path("drive/derived").glob(f"{doc.content_hash}-*"):
            path.unlink(missing_ok=True)


# --- Job ---


def photo_job(services: TenantServices, queue: JobQueue, doc: Document, *, again: bool) -> dict[str, Any] | None:
    """The job under way for this version, else a new one. Without ``again`` a finished version is left
    alone and None is returned."""
    store = services.store
    with store.lock(doc.id):
        store.document(doc.id, doc.version)
        record = read_record(store, doc.id, doc.version) or {"document_id": doc.id, "version": doc.version}
        job = last_job(services, queue, record)
        if job and shown_state(job)["status"] in ("queued", "running"):
            return job
        # A HEIC analysed before it could be decoded has no fingerprint yet, and gets one now.
        able = comparable(doc, record)
        if record.get("analyzed_at") and (record.get("vector") or not able):
            if not again:
                return None
            if job and not able:  # asking again would change nothing
                return job
        job = queue.enqueue(services.tenant_id, JOB_TYPE, {"document_id": doc.id, "version": doc.version})
        store.put(record_key(doc.id, doc.version), {**record, "job_id": job["id"]})
        return job


def last_job(services: TenantServices, queue: JobQueue, record: dict[str, Any] | None) -> dict[str, Any] | None:
    if not record or not record.get("job_id"):
        return None
    return queue.store.get_job(record["job_id"], tenant_id=services.tenant_id)


def _number(value: Any) -> float | None:
    usable = isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value)
    return float(value) if usable else None


def analyze_photo(services: TenantServices, identity: str, version: str) -> None:
    """Fingerprint first, so that it stays when a hint fails; a later job completes the record."""
    client = services.pipeline.swift_ml
    if client is None or not client.configured:
        raise SwiftMLError("Chưa cấu hình xử lý Apple: đặt SWIFT_ML_BASE_URL")
    doc = services.drive.resolve_file(identity, version)
    if not is_photo(doc):
        raise ValueError("Tệp không phải ảnh đọc được")
    # Once for every call below; the client passes a prepared image through.
    content, mime = prepare_image(services.store.raw_path(doc).read_bytes(), doc.mime_type)

    def save(changes: dict[str, Any]) -> None:
        """A purge holds the same lock, so a purged version gets nothing again."""
        with services.store.lock(identity):
            services.store.document(identity, version)  # FileNotFoundError once purged
            record = read_record(services.store, identity, version) or {"document_id": identity, "version": version}
            services.store.put(record_key(identity, version), {**record, **changes})
            if vector := changes.get("vector"):
                _upsert(services.store, services.pipeline.index, services.tenant_id, identity, version, vector)

    small = scaled(content, mime, FINGERPRINT_EDGE)
    # Still HEIC: not brought to the size of the others, so not compared.
    if small[1] == "image/heic":
        if images.can_decode_heic():  # an AVIF inside: no later try would do better
            save({"not_comparable": True})
    else:
        vector = client.featureprint(*small)
        if len(vector) != VECTOR_SIZE or not all(map(math.isfinite, vector)) or not any(vector):
            raise SwiftMLError("swift-ml không trả về vector đặc trưng hợp lệ")
        _ensure_index(services)
        save({"vector": vector})
    metrics: dict[str, float] = {}
    failure = None
    for name, ask, key in (
        ("aesthetics", client.aesthetics, "overallScore"),
        ("smudge", client.lens_smudge, "confidence"),
        ("angle", client.horizon, "angleDegrees"),
    ):
        try:
            answer = ask(content, mime).get("metrics")
        except SwiftMLError as exc:
            if exc.status not in SKIPPED_STATUS:
                failure = exc
            if exc.unreachable:  # e.g. the Mac sleeps: the other calls would only time out too
                break
            continue
        value = _number(answer.get(key)) if isinstance(answer, dict) else None
        if value is not None:
            metrics[name] = value
    save({"metrics": metrics, "analyzed_at": None if failure else utc_now_iso()})
    if failure:
        raise failure


def hints(record: dict[str, Any] | None) -> list[str]:
    metrics = (record or {}).get("metrics") or {}
    found = []
    if metrics.get("smudge", 0) >= BLUR_CONFIDENCE:
        found.append("blurry")
    if TILT_DEGREES[0] <= abs(metrics.get("angle", 0)) <= TILT_DEGREES[1]:
        found.append("tilted")
    return found


# --- Similar images ---


def similar(services: TenantServices, doc: Document) -> dict[str, Any]:
    """Visible, current files that look like ``doc``, closest first. Nothing about other files leaves here."""
    record = read_record(services.store, doc.id, doc.version)
    if not record or not record.get("vector"):
        return {"ready": False, "items": [], "best": False}
    _ensure_index(services)
    view = services.drive.view()
    unsearchable = view.access.unsearchable
    limit = FIRST_CANDIDATES
    while True:
        hits = services.pipeline.index.search_points(
            record["vector"], limit, NAMESPACE, {"tenant_id": services.tenant_id}
        )
        found: list[tuple[float, Document]] = []
        for _point, score, payload in hits:
            identity = payload.get("document_id")
            versions = view.files.get(identity)
            if score < SIMILAR_SCORE or len(found) == MAX_SIMILAR:
                break
            if identity == doc.id or identity in unsearchable or not versions:
                continue
            if versions[-1].version == payload.get("version"):
                found.append((score, versions[-1]))
        if len(found) == MAX_SIMILAR or len(hits) < limit or hits[-1][1] < SIMILAR_SCORE:
            break
        limit *= 4
    duplicates = _duplicates(services, view, doc, found)
    best = _best(services.store, [doc, *(other for _score, other in found if other.id in duplicates)])
    items = [
        {
            "id": other.id,
            "version": other.version,
            "filename": other.filename,
            "size_bytes": services.store.raw_info(other)[0],
            "score": round(min(score, 1.0), 4),
            "duplicate": other.id in duplicates,
            "best": other.id == best,
            "hints": hints(read_record(services.store, other.id, other.version)),
        }
        for score, other in found
    ]
    return {"ready": True, "items": items, "best": best == doc.id}


def _duplicates(
    services: TenantServices, view: View, doc: Document, found: list[tuple[float, Document]]
) -> set[str]:
    """Ids of the look-alikes that may be the same picture. ``found`` holds only files the caller sees."""
    close = [other for score, other in found if score >= DUPLICATE_SCORE]
    if not close:
        return set()
    text = _recognised_text(services, view, doc)
    deadline = time.monotonic() + TEXT_BUDGET_S
    return {other.id for other in close if _same_words(text, _recognised_text(services, view, other), deadline)}


def _recognised_text(services: TenantServices, view: View, doc: Document) -> str | None:
    """The indexed text of this version, "" when the image has none, None when that is not known."""
    latest, completed = view.runs.get((doc.id, doc.version), (None, None))
    if not completed or latest.get("status") == "processing":
        return None
    try:
        blocks = services.store.get(f"runs/{completed['pipeline_run_id']}/normalized.json")["blocks"]
    except FileNotFoundError:
        return None
    return "\n".join(
        b["text"] for b in blocks if b["text"] != NOTHING_FOUND and not b["text"].startswith(LABELS_PREFIX)
    )


def _same_words(one: str | None, other: str | None, deadline: float) -> bool:
    """Whether the text of two look-alikes allows calling them duplicates: a filled-in template looks the
    same whoever it is for. Without any text the fingerprints decide alone."""
    if one is None or other is None:  # not read yet: nothing is known until both are
        return False
    if not one or not other:
        return one == other
    if REDACTED in one or REDACTED in other:  # what was hidden may differ
        return False
    (numbers, words), (other_numbers, other_words) = _reading(one), _reading(other)
    if numbers != other_numbers:
        return False
    if words == other_words:
        return True
    shorter, longer = sorted((len(words), len(other_words)))
    if longer > MAX_COMPARED_CHARS or 2 * shorter < SAME_TEXT * (shorter + longer) or time.monotonic() > deadline:
        return False
    if SequenceMatcher(None, words, other_words, autojunk=False).quick_ratio() < SAME_TEXT:  # an upper bound
        return False
    return _likeness(words.split(), other_words.split()) >= SAME_TEXT


def _likeness(one: list[str], other: list[str]) -> float:
    """The share of characters two texts have in common, as ``SequenceMatcher`` counts it on the whole
    strings, but found word by word: only the words that differ are compared character by character."""
    counts = Counter(other)
    if sum(counts[word] for word in one) > MAX_WORD_PAIRS:
        return 0.0
    same = 0
    for tag, start, end, other_start, other_end in SequenceMatcher(None, one, other, autojunk=False).get_opcodes():
        if tag == "equal":
            same += sum(len(word) + 1 for word in one[start:end])
        elif tag == "replace":
            a, b = (f"{' '.join(part)} " for part in (one[start:end], other[other_start:other_end]))
            if max(len(a), len(b)) <= MAX_HUNK_CHARS:
                same += sum(m.size for m in SequenceMatcher(None, a, b, autojunk=False).get_matching_blocks())
    return 2 * same / sum(len(word) + 1 for word in (*one, *other))


def _reading(text: str) -> tuple[Counter, str]:
    """(every number as often as it is written, the words), without case, punctuation or table marks."""
    text = unicodedata.normalize("NFC", text).casefold()
    numbers = Counter(re.sub(r"[.,]", ".", number) for number in re.findall(r"\d+(?:[.,]\d+)*", text))
    return numbers, " ".join(re.findall(r"\w+", text))


def _best(store: FileStore, group: list[Document]) -> str | None:
    """The one to keep among duplicates: not blurred, then the highest aesthetics score. None without
    a score for each."""
    if len(group) < 2:
        return None
    ranked = []
    for doc in group:
        record = read_record(store, doc.id, doc.version)
        score = ((record or {}).get("metrics") or {}).get("aesthetics")
        if score is None:
            return None
        ranked.append((("blurry" not in hints(record), score), doc.id))
    return max(ranked, key=lambda row: row[0])[1]


# --- Derived views ---


def derived(store: FileStore, client: SwiftMLClient, doc: Document, operation: str, cache_max: int) -> tuple[bytes, str]:
    """(bytes, mime type) of a view of this version, made on the first request and then cached."""
    stem = f"drive/derived/{doc.content_hash}-{operation}"
    if hit := _cached(store, stem):
        return hit
    with store.lock(f"derived_{doc.content_hash}_{operation}"):  # one call however many ask at once
        if hit := _cached(store, stem):
            return hit
        content = store.raw_path(doc).read_bytes()
        try:
            made, mime = _make(client, content, doc.mime_type, operation)
        except SwiftMLError as exc:
            if exc.code not in REFUSALS:
                raise
            _keep(store, doc, f"{stem}.{exc.code}", b"", cache_max)  # the same image gets the same answer
            raise Refused(REFUSALS[exc.code]) from exc
        if mime not in _EXTENSIONS:
            raise SwiftMLError("swift-ml không trả về tệp kết quả hợp lệ")
        _keep(store, doc, f"{stem}.{_EXTENSIONS[mime]}", made, cache_max)
        return made, mime


def _cached(store: FileStore, stem: str) -> tuple[bytes, str] | None:
    for code, message in REFUSALS.items():
        if store.path(f"{stem}.{code}").exists():
            raise Refused(message)
    for mime, extension in _EXTENSIONS.items():
        path = store.path(f"{stem}.{extension}")
        try:
            content = path.read_bytes()
            os.utime(path)  # the least recently used goes first
        except FileNotFoundError:
            continue
        return content, mime
    return None


def _keep(store: FileStore, doc: Document, key: str, content: bytes, cache_max: int) -> None:
    with store.lock(doc.id):
        store.document(doc.id, doc.version)  # nothing is written for a version purged meanwhile
        store.write(key, content)
    trim_cache(store.path("drive/derived"), cache_max)


def trim_cache(directory: Path, cache_max: int) -> None:
    files = []
    for path in directory.iterdir():
        try:
            stat = path.stat()
        except FileNotFoundError:
            continue
        if path.name.startswith(".tmp."):  # another view being written, unless its writer was killed
            if stat.st_mtime < time.time() - _STALE_TEMPORARY_S:
                path.unlink(missing_ok=True)
            continue
        files.append((stat.st_mtime_ns, stat.st_size, path))
    total = sum(size for _mtime, size, _path in files)
    for _mtime, size, path in sorted(files):
        if total <= cache_max:
            break
        path.unlink(missing_ok=True)
        total -= size


def _make(client: SwiftMLClient, content: bytes, mime_type: str, operation: str) -> tuple[bytes, str]:
    if operation == PREVIEW:
        made, mime = prepare_image(content, mime_type)  # the very picture swift-ml reads, so boxes fit
        if mime != "image/jpeg":
            if not (images.can_decode_heic() or images.holds_avif(content)):
                raise Refused(f"{images.NO_HEIC} nên chưa xem trước được")
            raise Refused("Chưa xem trước được ảnh này")
        return made, mime
    if operation == "scan":
        return client.document_scan(content, mime_type)
    if operation == "cutout":
        return client.foreground(content, mime_type)
    small, small_mime = scaled(content, mime_type, 4 * THUMBNAIL_EDGE)
    if small_mime == "image/heic":
        if images.can_decode_heic() or images.holds_avif(content):
            raise Refused("Chưa cắt được ảnh thu nhỏ cho ảnh này")
        raise Refused(f"{images.NO_HEIC} nên chưa cắt được ảnh thu nhỏ")
    annotations = client.saliency(small, small_mime).get("annotations") or []
    with Image.open(io.BytesIO(small)) as image:
        crop = image.crop(_square(image.size, [a.get("box") for a in annotations if isinstance(a, dict)]))
        crop.thumbnail((THUMBNAIL_EDGE, THUMBNAIL_EDGE), Image.Resampling.LANCZOS)
        buffer = io.BytesIO()
        crop.save(buffer, "JPEG", quality=90)
    return buffer.getvalue(), "image/jpeg"


def _square(size: tuple[int, int], boxes: list) -> tuple[int, int, int, int]:
    """A square around the salient boxes (0-1 from the top left), inside the picture."""
    width, height = size
    usable = []
    for box in boxes:
        if not isinstance(box, dict):
            continue
        values = [_number(box.get(key)) for key in ("x", "y", "width", "height")]
        if None not in values and values[2] > 0 and values[3] > 0:
            usable.append(values)
    short = min(width, height)
    if usable:
        left = min(x for x, _y, _w, _h in usable) * width
        top = min(y for _x, y, _w, _h in usable) * height
        right = max(x + w for x, _y, w, _h in usable) * width
        bottom = max(y + h for _x, y, _w, h in usable) * height
        # A little air around the subject, never so small that it is all blur, never outside.
        side = min(short, max(1, round(max(right - left, bottom - top) * 1.15), short // 3))
        middle = ((left + right) / 2, (top + bottom) / 2)
    else:
        side, middle = short, (width / 2, height / 2)
    x = min(max(0, round(middle[0] - side / 2)), width - side)
    y = min(max(0, round(middle[1] - side / 2)), height - side)
    return x, y, x + side, y + side
