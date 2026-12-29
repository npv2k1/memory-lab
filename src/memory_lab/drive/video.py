"""The key frame and highlights of a video (UC17).

The ``video`` job asks swift-ml for the time of the key frame and the highlights, takes the frame with
OpenCV (part of the Docling install), in a process of its own, and reads it like an image. What it read is kept in
``drive/videos/{id}-{version}.json`` and indexed as the video's own search entry, so processing the file
again needs no further analysis. A failure leaves the file as it was.
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
import sys
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from memory_lab.core.config import Settings
from memory_lab.core.models import Block, Document, ParsedDocument
from memory_lab.documents.parsers.apple import AppleParser
from memory_lab.drive import frame_reader
from memory_lab.providers.swift_ml import SwiftMLError
from memory_lab.storage.filesystem.mime import file_kind
from memory_lab.storage.filesystem.store import FileStore

if TYPE_CHECKING:
    from memory_lab.enterprise.jobs import JobQueue
    from memory_lab.enterprise.tenant_registry import TenantServices

logger = logging.getLogger(__name__)

JOB_TYPE = "video"
# What swift-ml reads. The type comes from the content, so a playlist named .mp4 never reaches the decoder.
VIDEO_TYPES = {"video/mp4", "video/quicktime"}
STALE_AFTER = timedelta(hours=1)
MAX_HIGHLIGHTS = 50
_BOXES = {b"ftyp", b"moov", b"mdat", b"wide", b"free", b"skip"}  # how an MP4 or MOV file may start
FRAME_TIMEOUT_S = 60
_FRAME_READER = Path(__file__).with_name("frame_reader.py")
# All that Python and OpenCV need: the decoder of a hostile file gets no keys or connection strings.
CHILD_ENV = (
    "PATH", "PYTHONPATH", "PYTHONHOME", "LD_LIBRARY_PATH", "HOME", "TMPDIR", "LANG", "LC_ALL",
    "OPENCV_FFMPEG_CAPTURE_OPTIONS", "OPENCV_LOG_LEVEL", "SYSTEMROOT",
)
_STDERR_KEPT = 4096
_STDERR_LOGGED = 500


class FrameError(Exception):
    """No picture could be taken from the video; the message says why."""


def is_video(doc: Document) -> bool:
    return doc.mime_type in VIDEO_TYPES and file_kind(doc.filename, doc.mime_type) == "video"


def record_key(identity: str, version: str) -> str:
    return f"drive/videos/{identity}-{version}.json"


def read_record(store: FileStore, identity: str, version: str) -> dict[str, Any] | None:
    try:
        return store.get(record_key(identity, version))
    except FileNotFoundError:
        return None


def clock(ms: int) -> str:
    seconds = ms // 1000
    hours, minutes = seconds // 3600, seconds // 60 % 60
    return f"{hours}:{minutes:02}:{seconds % 60:02}" if hours else f"{minutes:02}:{seconds % 60:02}"


def parsed(store: FileStore, doc: Document) -> ParsedDocument | None:
    """What the pipeline indexes for this video: the blocks of its key frame. None when there are none."""
    record = read_record(store, doc.id, doc.version)
    if not record or not record.get("blocks"):
        return None
    return ParsedDocument(
        blocks=[Block.model_validate(block) for block in record["blocks"]],
        artifact={"parser": "video", "key_frame_ms": record["key_frame_ms"], "pages": []},
    )


def extract_frame(path: Path, at_ms: int) -> tuple[bytes, int]:
    """(JPEG, the time it was taken at) of an MP4 or MOV file; the first frame when ``at_ms`` has none."""
    try:
        with path.open("rb") as handle:
            container = handle.read(8)[4:8] in _BOXES
    except OSError:
        container = False
    failed = FrameError("Không đọc được khung hình của video")
    if not container:
        raise failed
    returncode, output, errors = _run_reader(path, at_ms)
    if returncode == frame_reader.NO_OPENCV:
        raise FrameError("Máy chủ không có công cụ đọc khung hình video (OpenCV)")
    time_ms, _, jpeg = output.partition(b"\n")
    if returncode or not jpeg:
        logger.warning("video_frame_failed returncode=%s stderr=%s", returncode, _tail(errors, path))
        raise failed
    return jpeg, int(time_ms)


def _run_reader(path: Path, at_ms: int) -> tuple[int | None, bytes, bytes]:
    """(exit code, stdout, the end of stderr) of frame_reader; no exit code when it did not finish."""
    errors = bytearray()
    try:  # -P: nothing next to the script is imported
        process = subprocess.Popen(
            [sys.executable, "-P", str(_FRAME_READER), str(path), str(at_ms)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env={name: os.environ[name] for name in CHILD_ENV if name in os.environ},
        )
    except OSError:
        return None, b"", b""
    stream, process.stderr = process.stderr, None

    def drain() -> None:  # a broken file can make FFmpeg write without end
        with stream:
            while chunk := stream.read1(65536):
                errors.extend(chunk)
                del errors[:-_STDERR_KEPT]

    reader = threading.Thread(target=drain, daemon=True)
    reader.start()
    try:
        output, _ = process.communicate(timeout=FRAME_TIMEOUT_S)
        returncode = process.returncode
    except subprocess.TimeoutExpired:
        process.kill()
        process.communicate()
        output, returncode = b"", None
    reader.join()
    return returncode, output, bytes(errors)


def _tail(errors: bytes, path: Path) -> str:
    """The last words of the decoder, without the names and paths of files."""
    text = errors.decode("utf-8", "replace").replace(str(path), "[path]").replace(path.name, "[file]")
    text = re.sub(r"\S*[/\\]\S*", "[path]", text)
    return " ".join(text.split())[-_STDERR_LOGGED:]


def _time(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int | float) or not 0 <= value < 10**12:
        raise ValueError("time")
    return int(value)


def _analysis(data: dict) -> tuple[int, int, list[dict[str, int]]]:
    """(duration, key frame time, highlights) of the server's answer."""
    try:
        duration = _time(data["durationMs"])
        highlights = [
            {"start_ms": _time(item["startMs"]), "duration_ms": _time(item["durationMs"])}
            for item in data["highlights"][:MAX_HIGHLIGHTS]
        ]
        key = data.get("keyFrameTimestampMs")
        # Not cut to the duration, which the server has been seen to report far too short.
        return duration, duration // 2 if key is None else _time(key), highlights
    except (KeyError, TypeError, ValueError, AttributeError):
        raise SwiftMLError("swift-ml trả về kết quả phân tích video không đúng định dạng") from None


def indexed(services: TenantServices, identity: str, version: str) -> bool:
    return bool(services.drive.view().runs.get((identity, version), (None, None))[1])


def video_job(
    services: TenantServices, queue: JobQueue, doc: Document, *, again: bool
) -> dict[str, Any] | None:
    """The one job of this version: under way or done, else a new one. Without ``again``, which is what an
    upload passes, a version that had a job gets no other."""
    store = services.store
    with store.lock(doc.id):
        store.document(doc.id, doc.version)
        record = read_record(store, doc.id, doc.version) or {"document_id": doc.id, "version": doc.version}
        job = None
        if record.get("job_id"):
            if not again:
                return None
            job = queue.store.get_job(record["job_id"], tenant_id=services.tenant_id)
        if job:
            stale = job["status"] == "running" and (
                datetime.fromisoformat(job["updated_at"]) <= datetime.now(UTC) - STALE_AFTER
            )
            if job["status"] in ("queued", "running") and not stale:
                return job
            if job["status"] == "completed" and record.get("blocks") and indexed(services, doc.id, doc.version):
                return job
        job = queue.enqueue(services.tenant_id, JOB_TYPE, {"document_id": doc.id, "version": doc.version})
        store.put(record_key(doc.id, doc.version), {**record, "job_id": job["id"]})
        return job


def analyze_video(services: TenantServices, settings: Settings, identity: str, version: str) -> None:
    """Read the video once, then index what its key frame shows."""
    doc = services.drive.resolve_file(identity, version)
    if not is_video(doc):
        raise ValueError("Chỉ phân tích được video MP4 hoặc MOV")
    record = read_record(services.store, identity, version) or {"document_id": identity, "version": version}
    if not record.get("blocks"):
        record = {**record, **_read(services, doc)}
        with services.store.lock(identity):  # a purge holds it, so a purged version gets nothing again
            services.store.document(identity, version)
            services.store.put(record_key(identity, version), record)
    if record.get("blocks"):
        _index(services, settings, identity, version)


def _read(services: TenantServices, doc: Document) -> dict[str, Any]:
    client = services.pipeline.swift_ml
    if client is None or not client.configured:
        raise SwiftMLError("Chưa cấu hình xử lý Apple: đặt SWIFT_ML_BASE_URL")
    path = services.store.raw_path(doc)
    duration, key, highlights = _analysis(client.analyze_video(path, doc.mime_type))
    found: dict[str, Any] = {"duration_ms": duration, "key_frame_ms": key, "highlights": highlights, "note": None}
    try:
        frame, at = extract_frame(path, key)
    except FrameError as exc:
        return {**found, "note": str(exc)}
    blocks, _page = AppleParser(client).read_image(frame, "image/jpeg")
    heading = [f"Khung hình lúc {clock(at)}"]
    return {
        **found,
        "key_frame_ms": at,
        "blocks": [
            block.model_copy(update={"page": None, "bbox": None, "heading_hierarchy": heading}).model_dump()
            for block in blocks
        ],
    }


def _index(services: TenantServices, settings: Settings, identity: str, version: str) -> None:
    # Imported here: the pipeline imports this module.
    from memory_lab.enterprise.feature_settings import FeatureSettingsService

    pipeline = services.pipeline
    if services.store.document(identity, version).status == "trashed":
        return  # restored and asked again, the stored frame is indexed then
    config = FeatureSettingsService(settings).current(services.store).pipeline_config()
    try:
        pipeline.process(identity, version, config)
    except Exception:
        # A failed run would mark the file as failed, and it was fine before.
        pipeline.delete_failed_runs(identity, version)
        raise


def forget(store: FileStore, documents: list[Document]) -> None:
    """Purge."""
    for doc in documents:
        store.path(record_key(doc.id, doc.version)).unlink(missing_ok=True)
