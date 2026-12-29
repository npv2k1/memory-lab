"""Listening to an indexed document (UC18).

The text is what the newest completed run of the version read, so what was redacted there stays redacted.
It is cut at sentence ends and each piece is spoken only when it is asked for. The audio is a
size-limited cache in ``drive/speech``, keyed by content hash, language, voice and text. The language and
voice found for a content hash are kept in ``drive/speech-voices`` and asked again when the text read changes
or they get old; while swift-ml does not answer the kept ones are used, so cached audio still plays.
"""

from __future__ import annotations

import os
import re
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from memory_lab.core.models import Document
from memory_lab.documents.parsers.apple import LABELS_PREFIX, NOTHING_FOUND
from memory_lab.drive.generated import language_sample, transcript_language
from memory_lab.drive.models import Conflict
from memory_lab.drive.photos import trim_cache
from memory_lab.providers.swift_ml import SwiftMLClient, SwiftMLError
from memory_lab.storage.filesystem.mime import file_kind
from memory_lab.storage.filesystem.store import FileStore, digest

if TYPE_CHECKING:
    from memory_lab.enterprise.jobs import JobQueue
    from memory_lab.enterprise.tenant_registry import TenantServices

PIECE_CHARS = 1500  # well under the 5000 the server takes, so that the first piece starts soon
DETECT_CHARS = 2000
VOICE_MAX_AGE = timedelta(days=7)
RETRY_AFTER = timedelta(minutes=10)  # a Mac that is off answers only when the timeout ends
_SENTENCE_END = re.compile(r"(?<=[.!?…。])\s+|\n+")
_LINK = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")
_URL = re.compile(r"\b(?:https?://|www\.)[^\s<>()\[\]\"']+")
# Headings, quotes, list and emphasis marks, and the start times of a transcript. Numbers are always spoken.
_MARKS = re.compile(r"^\s*(?:#{1,6}\s+|>\s?|[-*+•]\s+|\[(?:\d+:)?\d\d:\d\d\]\s*)|\*\*|__|`|<br>")
_OWN_LINE = re.compile(r"^\s*(?:#{1,6}\s|[-*+•]\s|\||\[(?:\d+:)?\d\d:\d\d\])")
_BULLET = re.compile(r"^\s*[-*+•]\s")
_NUMBERED = re.compile(r"^\s*\d{1,3}[.)]\s")  # also how a wrapped sentence may go on: "250. Trong đó"
_ENDS = (".", "!", "?", "…", "。", ":")
_TABLE_RULE = re.compile(r"^\s*\|?[\s:|-]*-{3}[\s:|-]*$")


def _site(found: re.Match) -> str:
    """A URL as the name of its site; the punctuation after it stays."""
    url = found[0].rstrip(".,;:!?")
    host = re.split(r"[/?#]", url.split("://", 1)[-1])[0].rsplit("@", 1)[-1]
    return host.removeprefix("www.") + found[0][len(url):]


def _paragraphs(text: str) -> list[str]:
    """Wrapped lines joined; a heading, list item, table row or timed paragraph stands on its own."""
    found: list[str] = []
    open_ = item = False  # whether the next line may continue the last one, which is a list item
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("```") or _TABLE_RULE.match(line):
            open_ = False
            continue
        numbered = bool(_NUMBERED.match(line)) and (not open_ or item or found[-1].endswith(_ENDS))
        starts = numbered or bool(_OWN_LINE.match(line))
        words = _URL.sub(_site, _MARKS.sub("", _LINK.sub(r"\1", line))).strip()
        if words.startswith("|"):
            words = ", ".join(cell.strip() for cell in words.strip("|").split("|") if cell.strip())
        if not words:
            continue
        if open_ and not starts:
            found[-1] = f"{found[-1]} {words}"
        else:
            found.append(words)
            item = numbered or bool(_BULLET.match(line))
        open_ = not line.lstrip().startswith(("#", "|"))
    # Without an end a heading or list item is read into what follows it.
    return [words if words.endswith((*_ENDS, ";", ",")) else f"{words}." for words in found]


def speakable(blocks: list[dict]) -> str:
    """The words of parsed blocks, without markup, codes and the placeholders of an empty image."""
    lines: list[str] = []
    for block in blocks:
        text = block.get("text") or ""
        if block.get("type") == "barcode" or text == NOTHING_FOUND or text.startswith(LABELS_PREFIX):
            continue
        lines.extend(_paragraphs(text))
    return "\n".join(lines)


def split_speech(text: str, limit: int = PIECE_CHARS) -> list[str]:
    """Pieces of at most ``limit`` characters that end with a sentence. A longer sentence is cut between
    words, and so is one that would leave a very short piece before it."""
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
            continue
        if pieces and len(pieces[-1]) < limit // 4:
            words = unit.split()
            while words and len(pieces[-1]) + 1 + len(words[0]) <= limit:
                pieces[-1] = f"{pieces[-1]} {words.pop(0)}"
            unit = " ".join(words)
        if unit:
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


def _blocks_of(services: TenantServices, doc: Document) -> list[dict]:
    """Empty for what is not an indexed text document."""
    if file_kind(doc.filename, doc.mime_type) != "document":
        return []
    completed = services.drive.view().runs.get((doc.id, doc.version), (None, None))[1]
    if not completed:
        return []
    try:
        return services.store.get(f"runs/{completed['pipeline_run_id']}/normalized.json")["blocks"]
    except FileNotFoundError:
        return []


def _voice_key(doc: Document) -> str:
    return f"drive/speech-voices/{doc.content_hash}.json"


def _spoken_by(
    services: TenantServices, doc: Document, client: SwiftMLClient, sample: str, known: str | None,
    interactive: bool,
) -> tuple[str, dict] | None:
    """(language, voice). Without a ``known`` language the start of ``sample`` is sent to swift-ml to detect
    it, so the answer is kept."""
    store = services.store
    start = sample[:DETECT_CHARS]
    asked = digest(f"{known}\0{start}".encode() if known else start.encode())
    now = datetime.now(UTC)
    try:
        kept = store.get(_voice_key(doc))
        old = (kept["language"], kept["voice"])
    except (FileNotFoundError, KeyError, ValueError):
        kept = old = None

    def keep(record: dict) -> None:
        with store.lock(doc.id):
            store.document(doc.id, doc.version)  # nothing is written for a version purged meanwhile
            store.put(_voice_key(doc), record)

    if kept:
        fresh = kept.get("text") == asked and (
            now - datetime.fromisoformat(kept["at"]) < VOICE_MAX_AGE
        )
        failed = kept.get("failed_at")
        if fresh or (failed and now - datetime.fromisoformat(failed) < RETRY_AFTER):
            return old
    try:
        language = known or client.detect_language(start, interactive=interactive)
        voice = pick_voice(client.voices(language, interactive=interactive), language) if language else None
    except SwiftMLError:
        if not kept:
            raise
        keep({**kept, "failed_at": now.isoformat()})
        return old
    if not voice:
        store.path(_voice_key(doc)).unlink(missing_ok=True)
        return None
    keep({"language": language, "voice": voice, "text": asked, "at": now.isoformat()})
    return language, voice


def reading(
    services: TenantServices, queue: JobQueue, doc: Document, *, interactive: bool = False
) -> tuple[str, dict, list[str]] | None:
    """(language, voice, pieces) of a document that can be listened to. ``interactive``: asked for by a page
    that loads, not by someone who wants to listen now."""
    client: SwiftMLClient | None = services.pipeline.swift_ml
    if client is None or not client.configured:
        return None
    blocks = _blocks_of(services, doc)
    if not (text := speakable(blocks)):
        return None
    sample = speakable(language_sample(services.store, doc.id, blocks)) or text
    spoken_by = _spoken_by(
        services, doc, client, sample, transcript_language(services, queue, doc), interactive
    )
    if not spoken_by:
        return None
    return *spoken_by, split_speech(text)


def audio(services: TenantServices, queue: JobQueue, doc: Document, number: int, cache_max: int) -> bytes:
    """One piece as WAV, made on the first request. The caller has checked that ``doc`` may be seen."""
    found = reading(services, queue, doc)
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
        try:
            content = services.pipeline.swift_ml.synthesize(pieces[number], voice=voice["identifier"])
        except SwiftMLError as exc:
            if exc.status and 400 <= exc.status < 500 and exc.status != 429:  # the voice may be gone
                store.path(_voice_key(doc)).unlink(missing_ok=True)
            raise
        with store.lock(doc.id):
            store.document(doc.id, doc.version)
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
        store.path(_voice_key(doc)).unlink(missing_ok=True)
        for path in store.path("drive/speech").glob(f"{doc.content_hash}-*"):
            path.unlink(missing_ok=True)
