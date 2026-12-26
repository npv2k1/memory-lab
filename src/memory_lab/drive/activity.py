"""What happened to a file, and which of the caller's searches returned it (docs/drive.md).

Changes are written to the tenant's audit log as ``drive.*`` entries; uploads, versions and indexing
are read from the versions and runs themselves. The API binds the audit writer to the request.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

from memory_lab.core.models import Document, utc_now_iso
from memory_lab.drive.access import person

if TYPE_CHECKING:  # the pipeline records changes, and the store imports the drive package
    from memory_lab.storage.filesystem.store import FileStore

logger = logging.getLogger(__name__)

AUDIT_PREFIX = "drive."
CITATIONS_KEY = "drive/citations.jsonl"
MAX_CITATIONS = 2000  # searches kept per tenant, all callers together
COMPACT_BYTES = 8 * 1024 * 1024  # many passages per search: then fewer than MAX_CITATIONS are kept
MAX_QUERY = 500

Writer = Callable[[str, str, dict[str, Any]], None]  # (action, resource, metadata)
_writer: ContextVar[Writer | None] = ContextVar("drive_activity", default=None)


def resource_of(identity: str) -> str:
    """The audit log resource of a file."""
    return f"/drive/files/{identity}"


def bind(writer: Writer) -> None:
    _writer.set(writer)


def unbind() -> None:
    _writer.set(None)


def record(action: str, identity: str, **metadata: Any) -> None:
    """Note a change made by the current request. The change is already done, so a failure is only logged."""
    writer = _writer.get()
    if writer is None:
        return
    try:
        writer(f"{AUDIT_PREFIX}{action}", resource_of(identity), metadata)
    except Exception:
        logger.warning("drive_activity_write_failed", exc_info=True)


def _entry(at: str, actor: str | None, action: str, detail: str = "", version: str | None = None) -> dict[str, Any]:
    return {"at": at, "actor": person(actor), "action": action, "detail": detail, "version": version}


def history(
    versions: list[Document],
    runs: list[dict[str, Any]],
    audit: list[dict[str, Any]],
    transcripts: list[tuple[str, Document]],
    folder_name: Callable[[str | None], str],
) -> list[dict[str, Any]]:
    """``Activity[]``, newest first.

    ``versions`` = all of the file, oldest first; ``audit`` = its ``drive.*`` rows, newest first;
    ``transcripts`` = (version transcribed, transcript) pairs; ``folder_name`` returns "" for a folder
    the caller may not know about.
    """
    active = [doc for doc in versions if doc.status == "active"]
    numbers = {doc.version: number for number, doc in enumerate(active, start=1)}
    found = []
    for position, doc in enumerate(sorted(versions, key=lambda d: d.created_at or "")):
        number = numbers.get(doc.version)
        detail = f"Phiên bản {number}" if number else "Phiên bản đã xoá"
        action = "versioned" if position else "uploaded"
        found.append(_entry(doc.created_at or "", doc.created_by, action, detail, doc.version))
    for run in runs:
        status = run.get("status")
        at = str(run.get("completed_at") or run.get("updated_at") or run.get("started_at") or "")
        if status == "completed":
            detail = f"{run.get('chunk_count', 0)} đoạn"
            found.append(_entry(at, None, "indexed", detail, run.get("version")))
        elif status == "failed":
            found.append(_entry(at, None, "index_failed", str(run.get("error_message") or ""), run.get("version")))
    for version, transcript in transcripts:
        found.append(_entry(transcript.created_at or "", None, "transcribed", transcript.filename, version))
    for row in reversed(audit):
        metadata = row.get("metadata") or {}
        action = row["action"].removeprefix(AUDIT_PREFIX)
        detail = folder_name(metadata.get("folder_id")) if action == "moved" else str(metadata.get("detail") or "")
        found.append(_entry(row["created_at"], row["actor"], action, detail, metadata.get("version")))
    # Times have whole seconds; among equal ones the later entry of this list counts as newer.
    found.reverse()  # sorting is stable, also in reverse
    return sorted(found, key=lambda entry: entry["at"], reverse=True)


# --- Citations: the searches of a user that returned passages of a file ---
#
# One JSON line per search, appended. The file is cut back only when it grows past COMPACT_BYTES, so a
# search costs one small write.


def _lines(store: FileStore) -> list[bytes]:
    try:
        return store.path(CITATIONS_KEY).read_bytes().splitlines()
    except FileNotFoundError:
        return []


def _compact(store: FileStore) -> None:
    """Keep the newest searches: at most MAX_CITATIONS, and half of COMPACT_BYTES."""
    kept: list[bytes] = []
    size = 0
    for line in reversed(_lines(store)[-MAX_CITATIONS:]):
        size += len(line) + 1
        if size > COMPACT_BYTES // 2 and kept:
            break
        kept.append(line)
    store.write(CITATIONS_KEY, b"".join(line + b"\n" for line in reversed(kept)))


def record_citations(store: FileStore, actor: str, query: str, hits: list[dict[str, Any]]) -> None:
    """``hits`` = {document_id, chunk_id, chunk_index, heading}. Never fails the search that calls it."""
    if not hits:
        return
    try:
        entry = {"actor": actor, "query": query[:MAX_QUERY], "at": utc_now_iso(), "hits": hits}
        line = json.dumps(entry, ensure_ascii=False).encode() + b"\n"
        path = store.path(CITATIONS_KEY)
        path.parent.mkdir(parents=True, exist_ok=True)
        with store.lock("citations"):
            with path.open("a+b") as log:
                end = log.seek(0, 2)
                if end:
                    log.seek(end - 1)
                    if log.read(1) != b"\n":  # a write was cut off: do not glue this search onto it
                        line = b"\n" + line
                log.write(line)  # appends, wherever the position is
            if end + len(line) > COMPACT_BYTES:
                _compact(store)
    except Exception:
        logger.warning("drive_citations_write_failed", exc_info=True)


def citations(store: FileStore, actor: str, identity: str) -> list[dict[str, Any]]:
    """The caller's own searches that returned passages of the file, newest first, each passage once."""
    found: dict[tuple[str, str], dict[str, Any]] = {}
    wanted = identity.encode()
    for line in _lines(store)[-MAX_CITATIONS:]:  # oldest first
        if wanted not in line:
            continue
        try:
            entry = json.loads(line)
            if entry["actor"] != actor:
                continue
            for hit in entry["hits"]:
                if hit["document_id"] != identity:
                    continue
                key = (entry["query"], hit["chunk_id"])
                found.pop(key, None)  # the newest search moves it to the end
                fields = {name: hit[name] for name in ("chunk_id", "chunk_index", "heading")}
                found[key] = {"query": entry["query"], **fields, "at": entry["at"]}
        except (ValueError, KeyError, TypeError):  # a damaged line costs only that search
            logger.warning("drive_citations_damaged")
    return list(found.values())[::-1]
