"""Listening to an indexed document (UC18).

The text is what the newest completed run of the version read, so what was redacted there stays redacted.
It is cut at sentence ends and each piece is spoken only when it is asked for. The audio is a
size-limited cache in ``drive/speech``, keyed by content hash, language, voice and text.
"""

from __future__ import annotations

import os
import re
from typing import TYPE_CHECKING, Any

from memory_lab.core.models import Document
from memory_lab.documents.parsers.apple import LABELS_PREFIX, NOTHING_FOUND
from memory_lab.drive.models import Conflict
from memory_lab.drive.photos import trim_cache
from memory_lab.providers.swift_ml import SwiftMLClient
from memory_lab.storage.filesystem.mime import file_kind
from memory_lab.storage.filesystem.store import FileStore, digest

if TYPE_CHECKING:
    from memory_lab.enterprise.tenant_registry import TenantServices

PIECE_CHARS = 1500  # well under the 5000 the server takes, so that the first piece starts soon
DETECT_CHARS = 2000
_SENTENCE_END = re.compile(r"(?<=[.!?…。])\s+|\n+")
_LINK = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")
# Headings, quotes, list and emphasis marks, and the start times of a transcript.
_MARKS = re.compile(r"^\s*(?:#{1,6}\s+|>\s?|[-*+•]\s+|\[(?:\d+:)?\d\d:\d\d\]\s*)|\*\*|__|`|<br>")
_TABLE_RULE = re.compile(r"^\s*\|?[\s:|-]*-{3}[\s:|-]*$")


def speakable(blocks: list[dict]) -> str:
    """The words of parsed blocks, without markup, codes and the placeholders of an empty image."""
    lines = []
    for block in blocks:
        text = block.get("text") or ""
        if block.get("type") == "barcode" or text == NOTHING_FOUND or text.startswith(LABELS_PREFIX):
            continue
        for line in text.splitlines():
            if line.lstrip().startswith("```") or _TABLE_RULE.match(line):
                continue
            line = _MARKS.sub("", _LINK.sub(r"\1", line)).strip()
            if line.startswith("|"):
                line = ", ".join(cell.strip() for cell in line.strip("|").split("|") if cell.strip())
            if line:
                lines.append(line)
    return "\n".join(lines)


def split_speech(text: str, limit: int = PIECE_CHARS) -> list[str]:
    """Pieces of at most ``limit`` characters that end with a sentence; a longer sentence is cut
    between words."""
    units: list[str] = []
    for sentence in _SENTENCE_END.split(text):
        sentence = sentence.strip()
        if len(sentence) <= limit:
            units.append(sentence)
            continue
        for word in sentence.split():
            units.extend(word[start:start + limit] for start in range(0, len(word), limit))
    pieces: list[str] = []
    for unit in filter(None, units):
        if pieces and len(pieces[-1]) + 1 + len(unit) <= limit:
            pieces[-1] = f"{pieces[-1]} {unit}"
        else:
            pieces.append(unit)
    return pieces


def pick_voice(voices: list[dict], language: str | None) -> dict | None:
    """The best voice for a detected language, None when there is none."""
    if not language:
        return None
    base = language.split("-")[0].lower()

    def rank(voice: dict) -> tuple[int, int, bool, str]:
        identifier = str(voice["identifier"])
        quality = {"premium": 2, "enhanced": 1}.get(str(voice.get("quality")), 0)
        # Apple's novelty voices ("Bad News", "Bubbles") are of the oldest family.
        family = 2 if identifier.startswith("com.apple.voice.") else (
            0 if identifier.startswith("com.apple.speech.synthesis.") else 1
        )
        usual = str(voice["language"]).lower() in ("en-us", f"{base}-{base}")
        return quality, family, usual, identifier

    found = [
        voice for voice in voices
        if isinstance(voice, dict) and voice.get("identifier")
        and str(voice.get("language", "")).split("-")[0].lower() == base
    ]
    return max(found, key=rank, default=None)


def _text_of(services: TenantServices, doc: Document) -> str:
    """"" for what is not an indexed text document."""
    if file_kind(doc.filename, doc.mime_type) != "document":
        return ""
    completed = services.drive.view().runs.get((doc.id, doc.version), (None, None))[1]
    if not completed:
        return ""
    try:
        blocks = services.store.get(f"runs/{completed['pipeline_run_id']}/normalized.json")["blocks"]
    except FileNotFoundError:
        return ""
    return speakable(blocks)


def reading(services: TenantServices, doc: Document) -> tuple[str, dict, list[str]] | None:
    """(language, voice, pieces) of a document that can be listened to."""
    client: SwiftMLClient | None = services.pipeline.swift_ml
    if client is None or not client.configured or not (text := _text_of(services, doc)):
        return None
    language = client.detect_language(text[:DETECT_CHARS])
    if not language or not (voice := pick_voice(client.voices(language), language)):
        return None
    return language, voice, split_speech(text)


def audio(services: TenantServices, doc: Document, number: int, cache_max: int) -> bytes:
    """One piece as WAV, made on the first request. The caller has checked that ``doc`` may be seen."""
    found = reading(services, doc)
    if not found:
        raise Conflict("Không đọc được tệp này thành tiếng")
    language, voice, pieces = found
    if not 0 <= number < len(pieces):
        raise FileNotFoundError(f"Speech piece not found: {number}")
    store = services.store
    spoken = digest(f"{voice['identifier']}\0{pieces[number]}".encode())[:24]
    key = f"drive/speech/{doc.content_hash}-{re.sub(r'[^A-Za-z-]', '', language)}-{spoken}.wav"
    path = store.path(key)
    with store.lock(f"speech_{spoken}"):  # one call however many ask at once
        try:
            content = path.read_bytes()
            os.utime(path)  # the least recently used goes first
            return content
        except FileNotFoundError:
            pass
        content = services.pipeline.swift_ml.synthesize(pieces[number], voice=voice["identifier"])
        with store.lock(doc.id):
            store.document(doc.id, doc.version)  # nothing is written for a version purged meanwhile
            store.write(key, content)
    trim_cache(path.parent, cache_max)
    return content


def describe(found: tuple[str, dict, list[str]] | None) -> dict[str, Any]:
    if not found:
        return {"available": False, "language": None, "voice": None, "pieces": 0}
    language, voice, pieces = found
    return {
        "available": bool(pieces), "language": language, "pieces": len(pieces),
        "voice": {name: voice.get(name) for name in ("identifier", "name", "language")},
    }


def forget(store: FileStore, documents: list[Document]) -> None:
    """Purge."""
    for doc in documents:
        for path in store.path("drive/speech").glob(f"{doc.content_hash}-*"):
            path.unlink(missing_ok=True)
