"""The language of files the app writes, transcripts and translations.

Their Vietnamese title or header and the times would decide what is detected, so they are left out of the
sample. Which file is one is told by the app's own records, never by its name or tags.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from memory_lab.core.models import Document
from memory_lab.drive.transcribe import TRANSCRIPT_TITLE, transcript_record
from memory_lab.storage.filesystem.store import FileStore

if TYPE_CHECKING:
    from memory_lab.enterprise.jobs import JobQueue
    from memory_lab.enterprise.tenant_registry import TenantServices

_TIME = re.compile(r"\[(?:\d+:)?\d\d:\d\d\]\s*")


def _without_line(blocks: list[dict], start: str) -> list[dict]:
    """Without the first line that begins with ``start``, after heading or quote marks."""
    line = re.compile(rf"^[ \t]*(?:(?:#{{1,6}}|>)[ \t]*)?{re.escape(start)}.*$", re.MULTILINE)
    found: list[dict] = []
    removed = 0
    for block in blocks:
        text = block.get("text") or ""
        if not removed:
            text, removed = line.subn("", text, count=1)
        if text.strip():
            found.append({**block, "text": text})
    return found


def language_sample(store: FileStore, identity: str, blocks: list[dict]) -> list[dict]:
    """The parsed blocks to detect the language from: all of them for a file a user made."""
    # Imported here: translate imports insights, which imports this module.
    from memory_lab.drive import translate

    if transcript_record(store, identity):
        return [
            {**block, "text": _TIME.sub("", block.get("text") or "")}
            for block in _without_line(blocks, TRANSCRIPT_TITLE)
        ]
    if translate.is_translation(store, identity):
        return _without_line(blocks, translate.HEADER_START)
    return blocks


def transcript_language(services: TenantServices, queue: JobQueue, doc: Document) -> str | None:
    """The language of the locale a transcript version was made in, as detection would name it. None for
    other files, the TRANSCRIBE_* service, or when the last job of the recording did not make this version."""
    record = transcript_record(services.store, doc.id)
    if not record or not record.get("locale"):
        return None
    job = queue.store.get_job(record["job_id"], tenant_id=services.tenant_id)
    if not job or job["status"] != "completed" or (job.get("result") or {}).get("version") != doc.version:
        return None
    base, *rest = record["locale"].split("-")
    if base == "zh":
        return "zh-Hant" if {"Hant", "TW", "HK", "MO"} & set(rest) else "zh-Hans"
    return base
