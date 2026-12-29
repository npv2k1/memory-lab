"""Translation into Vietnamese (UC10): ``<name>.vi.md`` beside its source, one file per source file.

A new version of the source is translated into a new version of that file; until then the translation is
outdated. ``drive/translations/{source id}.json`` notes the job of each source version and which version
of the translation it became, and is what makes a file a translation. Nothing is written unless every
paragraph was translated.

A translation is in its source's folder with its source's access, and goes to the trash, comes back and
is purged with it (documents/pipeline/service.py). It is not moved or shared on its own.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from memory_lab.core.models import AccessPolicy, Document, utc_now_iso
from memory_lab.documents.parsers.text import markdown_blocks
from memory_lab.drive.insights import completed_run
from memory_lab.providers.swift_ml import SwiftMLClient, SwiftMLError
from memory_lab.storage.filesystem.mime import clean_filename
from memory_lab.storage.filesystem.store import FileStore, digest

if TYPE_CHECKING:
    from memory_lab.enterprise.jobs import JobQueue
    from memory_lab.enterprise.tenant_registry import TenantServices

JOB_TYPE = "translate"
TRANSLATION_TAG = "bản dịch"  # a label for people; the record says what is a translation
TARGET = "vi"
HEADER_START = "Bản dịch máy (Apple Translation) của tệp "  # the first line of a translation
STALE_AFTER = timedelta(hours=1)
MAX_CHARS = 200_000  # of one document
MAX_UNIT_CHARS = 1500  # longer paragraphs are sent sentence by sentence
# Detected language -> (code of the translation service, Vietnamese name). Its list of 29.12.2026.
LANGUAGES = {
    "ar": ("ar-AE", "tiếng Ả Rập"), "de": ("de", "tiếng Đức"), "en": ("en", "tiếng Anh"),
    "es": ("es", "tiếng Tây Ban Nha"), "fr": ("fr", "tiếng Pháp"), "hi": ("hi", "tiếng Hindi"),
    "id": ("id", "tiếng Indonesia"), "it": ("it", "tiếng Ý"), "ja": ("ja", "tiếng Nhật"),
    "ko": ("ko", "tiếng Hàn"), "nl": ("nl", "tiếng Hà Lan"), "pl": ("pl", "tiếng Ba Lan"),
    "pt": ("pt", "tiếng Bồ Đào Nha"), "ru": ("ru", "tiếng Nga"), "th": ("th", "tiếng Thái"),
    "tr": ("tr", "tiếng Thổ Nhĩ Kỳ"), "uk": ("uk", "tiếng Ukraina"),
    "zh-Hans": ("zh", "tiếng Trung giản thể"), "zh-Hant": ("zh-TW", "tiếng Trung phồn thể"),
}

# What a translator must not touch.
_KEEP = re.compile(
    r"`[^`\n]+`"  # inline code
    r"|(?<=\]\()[^)\s]+(?=\))"  # the target of a Markdown link
    r"|(?:(?:https?|ftp)://|www\.)[^\s<>\[\]()\"']*[^\s<>\[\]()\"'.,;:!?]"
    r"|[\w.+-]+@[\w-]+(?:\.[\w-]+)+"  # e-mail
    r"|⟦\d+⟧"  # our own placeholders, should a document hold one
    r"|(?<!\w)[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+(?!\w)"  # CONSTANTS
    # Codes: letters and digits together, but not "2nd" or "1990s".
    r"|(?<![\w./#-])(?!\d+(?:st|nd|rd|th|s)(?!\w))(?=[A-Za-z0-9_./#-]*\d)(?=[A-Za-z0-9_./#-]*[A-Za-z_])"
    r"[A-Za-z0-9_]+(?:[./#-][A-Za-z0-9_]+)*"
    r"|\+\d[\d .()-]{6,}\d"  # phone numbers
    r"|(?<!\w)\d+(?:[.,/:-]\d+)+"  # amounts, dates, versions
    r"|(?<!\w)\d{4,}"
)
_PLACEHOLDER = re.compile(r"⟦(\d+)⟧")
_SENTENCE_END = re.compile(r"(?<=[.!?。！？])\s+")
_MARKER = re.compile(r"\s*(?:>\s*)*(?:(?:[-*+]|\d+[.)])\s+(?:\[[ xX]\]\s+)?)?")
_PIPE = re.compile(r"(?<!\\)\|")
_INDENTED = re.compile(r"(?: {4}| {0,3}\t)")
_HEADING = re.compile(r"\s{0,3}(#{1,6})\s+(.*?)[\s#]*$")
_TABLE_RULE = re.compile(r"[\s|:-]+")


class TranslationError(RuntimeError):
    """This document cannot be translated; the message says why."""


def source_of(language: str | None) -> str | None:
    """The code of the translation service, None for Vietnamese and what it does not know."""
    found = LANGUAGES.get(language or "")
    return found[0] if found else None


def protect(text: str) -> tuple[str, list[str]]:
    """(``text`` with a numbered placeholder for every value to keep, the values)."""
    kept: list[str] = []

    def put(match: re.Match) -> str:
        kept.append(match[0])
        return f"⟦{len(kept) - 1}⟧"

    return _KEEP.sub(put, text), kept


def _words(text: str) -> bool:
    return any(char.isalpha() for char in _PLACEHOLDER.sub("", text))


def _restored(text: str, kept: list[str]) -> str | None:
    """None unless the translator kept every placeholder exactly once."""
    if sorted(map(int, _PLACEHOLDER.findall(text))) != list(range(len(kept))):
        return None
    return _PLACEHOLDER.sub(lambda match: kept[int(match[1])], text)


def _translate_all(client: SwiftMLClient, texts: list[str], source: str) -> list[str]:
    """Each text with its values kept. Text without a word is left as it is."""
    protected = [protect(text) for text in texts]
    wanted = [index for index, (text, _kept) in enumerate(protected) if _words(text)]
    answers = client.translate([protected[index][0] for index in wanted], TARGET, source) if wanted else []
    result = list(texts)
    for index, answer in zip(wanted, answers, strict=True):
        kept = protected[index][1]
        found = _restored(answer, kept)
        result[index] = found if found is not None else _around(client, *protected[index], source)
    return result


def _around(client: SwiftMLClient, text: str, kept: list[str], source: str) -> str:
    """The translator lost a placeholder: translate only what stands between the values."""
    pieces = _PLACEHOLDER.split(text)  # text, number, text, number, ..., text
    between = [index for index in range(0, len(pieces), 2) if _words(pieces[index])]
    answers = client.translate([pieces[index].strip() for index in between], TARGET, source) if between else []
    for index, answer in zip(between, answers, strict=True):
        piece = pieces[index]
        lead, trail = piece[: len(piece) - len(piece.lstrip())], piece[len(piece.rstrip()) :]
        pieces[index] = f"{lead}{answer}{trail}"
    return "".join(kept[int(piece)] if index % 2 else piece for index, piece in enumerate(pieces))


class _Units:
    """The texts to translate, collected while the outline of the document is built."""

    def __init__(self) -> None:
        self.texts: list[str] = []

    def add(self, text: str) -> Callable[[list[str]], str]:
        """A function of the translations that gives this text's."""
        sentences = [text]
        if len(text) > MAX_UNIT_CHARS:
            sentences = [part for part in _SENTENCE_END.split(text) if part]
        start = len(self.texts)
        self.texts.extend(sentences)
        end = len(self.texts)
        return lambda done: " ".join(done[start:end])


def _lines(block: str) -> list[tuple[str, str]]:
    """(marker, text) of each paragraph, list item or quoted line; wrapped lines are joined."""
    found: list[tuple[str, str]] = []
    previous = ""
    for line in block.splitlines():
        marker = _MARKER.match(line)[0]
        text = line[len(marker) :].strip()
        # A long line that does not end a sentence goes on in the next one; short lines stay apart.
        wrapped = len(previous) >= 60 and not previous.rstrip().endswith((".", "!", "?", ":"))
        if found and wrapped and not marker.strip() and text:
            found[-1] = (found[-1][0], f"{found[-1][1]} {text}")
        else:
            found.append((marker, text))
        previous = line
    return found


def translate_markdown(client: SwiftMLClient, blocks: list[tuple[str, str, int]], source: str) -> str:
    """``blocks`` as (type, text, heading level), translated in order; code stays as it is."""
    units = _Units()
    outline: list[Callable[[list[str]], str]] = []
    for kind, text, level in blocks:
        heading = _HEADING.match(text) if "\n" not in text.strip() else None
        if "code" in kind:
            outline.append(lambda _done, text=text: text)
        elif heading or "heading" in kind or "title" in kind:
            marks, title = (heading[1], heading[2]) if heading else ("#" * min(max(level, 1), 6), text.strip())
            translated = units.add(" ".join(title.split()))
            outline.append(lambda done, marks=marks, translated=translated: f"{marks} {translated(done)}")
        elif all(line.strip().startswith("|") for line in text.strip().splitlines()):
            rows = []
            for line in text.strip().splitlines():
                if _TABLE_RULE.fullmatch(line):
                    rows.append(line.strip())
                else:
                    rows.append([units.add(cell.strip()) for cell in _PIPE.split(line.strip().strip("|"))])
            outline.append(lambda done, rows=rows: "\n".join(
                row if isinstance(row, str)
                else "| " + " | ".join(_PIPE.sub(r"\\|", cell(done)) for cell in row) + " |"
                for row in rows
            ))
        else:
            lines = [(marker, units.add(text)) for marker, text in _lines(text)]
            outline.append(lambda done, lines=lines: "\n".join(marker + line(done) for marker, line in lines))
    done = _translate_all(client, units.texts, source)
    return "\n\n".join(part(done) for part in outline) + "\n"


def _with_indented_code(blocks: list[tuple[str, str, int]]) -> list[tuple[str, str, int]]:
    """Mark the indented code of a Markdown file, which the parser reads as paragraphs. After a list,
    indented paragraphs belong to its items."""
    found, in_list = [], False
    for kind, text, level in blocks:
        indented = all(_INDENTED.match(line) for line in text.splitlines() if line.strip())
        if not indented:
            in_list = kind == "list"
        elif not in_list:
            kind = "code"
        found.append((kind, text, level))
    return found


def _source_blocks(services: TenantServices, doc: Document) -> list[tuple[str, str, int]]:
    """A Markdown or text file as written; anything else as the parser read it."""
    run_id = completed_run(services, doc)
    found = None
    if Path(doc.filename).suffix.lower() in (".md", ".markdown", ".txt"):
        try:
            found = markdown_blocks(services.store.raw_path(doc).read_text(encoding="utf-8-sig"))
        except UnicodeDecodeError:
            found = None
    if found is not None:
        blocks = [(block.type, block.text, len(block.heading_hierarchy)) for block in found]
        if Path(doc.filename).suffix.lower() != ".txt":
            blocks = _with_indented_code(blocks)
    else:
        stored = services.store.get(f"runs/{run_id}/normalized.json")["blocks"]
        blocks = [
            (block.get("type", "text").lower(), block["text"], len(block.get("heading_hierarchy") or []))
            for block in stored
        ]
    blocks = [block for block in blocks if block[1].strip()]
    if not blocks:
        raise TranslationError("Tệp không có chữ để dịch")
    if sum(len(block[1]) for block in blocks) > MAX_CHARS:
        raise TranslationError(f"Tài liệu dài hơn {MAX_CHARS} ký tự: chưa dịch được")
    return blocks


# --- The files ---


def record_key(identity: str) -> str:
    return f"drive/translations/{identity}.json"


def output_id(identity: str) -> str:
    """One translation file per source file."""
    return digest(f"translation:{identity}".encode())


def _record(store: FileStore, identity: str) -> dict[str, Any]:
    try:
        return store.get(record_key(identity))
    except FileNotFoundError:
        return {"jobs": {}, "versions": {}}


def is_translation(store: FileStore, identity: str) -> bool:
    return source_of_translation(store, identity) is not None


def translation_of(services: TenantServices, identity: str) -> Document | None:
    """The current version of the translation of a file, None when there is none or it is in the trash."""
    found = services.drive.versions(output_id(identity))
    return found[-1] if found else None


def outdated(store: FileStore, identity: str, version: str) -> bool:
    """Whether the translation written last was made from another version."""
    return _record(store, identity).get("latest") != version


def translations(store: FileStore) -> dict[str, str]:
    """The source of every file that is, or was asked to be, a translation."""
    return {output_id(path.stem): path.stem for path in store.path("drive/translations").glob("*.json")}


def source_of_translation(store: FileStore, identity: str) -> str | None:
    """The source file of a translation file."""
    return translations(store).get(identity)


def trashed_with_source(store: FileStore, identity: str) -> list[str]:
    """The versions of the translation that went to the trash because the source did."""
    return _record(store, identity).get("trashed_with_source", [])


def note_trashed_with_source(store: FileStore, identity: str, versions: list[str]) -> None:
    """The caller holds ``store.lock(identity)``."""
    record = _record(store, identity)
    record["trashed_with_source"] = sorted(versions)
    store.put(record_key(identity), record)


def _still_good(job: dict[str, Any], services: TenantServices, source: Document) -> bool:
    if job["status"] == "queued":
        return True
    if job["status"] == "running":
        return datetime.fromisoformat(job["updated_at"]) > datetime.now(UTC) - STALE_AFTER
    record = _record(services.store, source.id)
    made = record["versions"].get(source.version)
    versions = services.drive.versions(output_id(source.id))
    current = record.get("latest") == source.version and any(doc.version == made for doc in versions)
    return job["status"] == "completed" and current


def translation_job(services: TenantServices, queue: JobQueue, source: Document, language: str) -> dict[str, Any]:
    """The job translating this version: the one under way or done, else a new one."""
    store = services.store
    with store.lock(source.id):
        record = _record(store, source.id)
        if job_id := record["jobs"].get(source.version):
            job = queue.store.get_job(job_id, tenant_id=services.tenant_id)
            if job and _still_good(job, services, source):
                return job
        payload = {"document_id": source.id, "version": source.version, "language": language}
        job = queue.enqueue(services.tenant_id, JOB_TYPE, payload)
        record["jobs"][source.version] = job["id"]
        store.put(record_key(source.id), record)
        return job


def last_job(services: TenantServices, queue: JobQueue, source: Document) -> dict[str, Any] | None:
    job_id = _record(services.store, source.id)["jobs"].get(source.version)
    return queue.store.get_job(job_id, tenant_id=services.tenant_id) if job_id else None


def save_translation(services: TenantServices, identity: str, version: str, language: str) -> Document:
    client = services.pipeline.swift_ml
    if client is None or not client.configured:
        raise SwiftMLError("Chưa cấu hình xử lý Apple: đặt SWIFT_ML_BASE_URL")
    code, name = LANGUAGES[language]
    source = services.drive.resolve_file(identity, version)
    status = client.translation_status(code, TARGET)
    if status != "installed":
        if status != "supported":
            raise TranslationError(f"Máy Mac không dịch được từ {name} sang tiếng Việt")
        raise TranslationError(
            f"Máy Mac chưa cài cặp dịch {name} → tiếng Việt. Cài ở System Settings → General → "
            "Language & Region → Translation Languages rồi thử lại"
        )
    body = translate_markdown(client, _source_blocks(services, source), code)
    store = services.store
    # Held so that the source cannot be moved or shared differently while the file is written.
    with store.lock(identity):
        source = services.drive.resolve_file(identity, version)
        stored = store.versions(identity)
        number = [doc.version for doc in stored].index(version) + 1
        header = (
            f"> {HEADER_START}“{source.filename}”, phiên bản {number} "
            f"({version[:12]}), từ {name}. Có thể sai: hãy đối chiếu bản gốc."
        )
        output = output_id(identity)
        # An earlier translation is put where its source is, with its access, before it gets this content.
        with store.lock(output):
            move_translation(store, identity, source.folder_id)
        share_translation(store, identity, source.access)
        existing = store.versions(output)
        name = Path(source.filename)
        stem = name.stem if name.suffix.lower() == ".md" else name.name  # report.pdf and report.docx differ
        doc = services.ingestion.ingest(
            existing[-1].filename if existing else clean_filename(f"{stem}.vi.md"),
            f"{header}\n\n{body}".encode(),
            output,
            bank_id=source.bank_id,
            tags=None if existing else [TRANSLATION_TAG],
            # The source's owner, so that owning it and owning its translation go together.
            created_by=min(stored, key=lambda d: d.created_at or "").created_by,
            folder_id=source.folder_id,
            access=source.access,
        )
        if doc.status == "trashed":
            doc = services.drive.revive(doc, source.folder_id)
        if existing and services.drive.versions(output)[-1].version != doc.version:  # the text of an older one
            doc = store.save_document(doc.model_copy(update={"fetched_at": utc_now_iso()}))
        record = _record(store, identity)
        record["versions"][version] = doc.version
        record["latest"] = version
        store.put(record_key(identity), record)
        return doc


def share_translation(store: FileStore, identity: str, policy: AccessPolicy | None) -> None:
    """Give the translation of a file its new policy, trashed versions included.

    The caller holds ``store.lock(identity)``, as ``save_translation`` does while it writes.
    """
    output = output_id(identity)
    with store.lock(output):
        for doc in store.versions(output):
            if doc.access != policy:
                store.save_document(doc.model_copy(update={"access": policy}), keep_order=True)


def move_translation(store: FileStore, identity: str, folder_id: str | None) -> None:
    """A moved file takes its translation along, so that the folder gives both the same access.

    The caller holds ``store.lock(identity)`` and the lock of the translation.
    """
    for doc in store.versions(output_id(identity)):
        if doc.folder_id != folder_id:
            store.save_document(doc.model_copy(update={"folder_id": folder_id}), keep_order=True)
