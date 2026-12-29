"""Drive: a file is a ``Document`` with all its versions; folders and spaces arrange and share them."""

from __future__ import annotations

import json
import time
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timedelta
from functools import cached_property, partial
from typing import Any, BinaryIO

from memory_lab.core.models import (
    Document,
    EnrichmentArtifact,
    Folder,
    SpaceSettings,
    utc_iso,
    utc_now_iso,
)
from memory_lab.documents.enrichment.extractor import fold_ascii
from memory_lab.documents.pipeline.service import DocumentPipeline
from memory_lab.drive import access, activity, derived, insights, translate
from memory_lab.drive.access import Forbidden, Level, chain, person, subtree
from memory_lab.drive.models import MAX_NAME, Conflict
from memory_lab.knowledge.service import KnowledgeService
from memory_lab.memory.service import MemoryService, validate_bank_id
from memory_lab.storage.filesystem.folders import FolderStore, name_key
from memory_lab.storage.filesystem.mime import (
    Kind,
    clean_filename,
    extension_of,
    file_kind,
    is_indexable,
)
from memory_lab.storage.filesystem.store import Busy, FileStore

DEFAULT_SPACE = "default"
FILE_PATIENCE_S = 1.0  # a folder delete waits this long for a file, then lets go of the space
Runs = tuple[dict | None, dict | None]  # newest run of a version, newest completed run


def _folder_name(name: str) -> str:
    cleaned = clean_filename(name)
    if not cleaned or cleaned != name.strip() or len(cleaned) > MAX_NAME:
        raise ValueError("Tên thư mục không hợp lệ: không được chứa / \\ hoặc ký tự điều khiển")
    return cleaned


def _renamed(old: str, new: str) -> str:
    """The new file name. The extension cannot change, and is added when it is left out."""
    name = clean_filename(new)
    if not name:
        raise ValueError("Tên tệp không hợp lệ")
    kept, given = extension_of(old), extension_of(name)
    if not given:
        return clean_filename(name + kept)
    if given.lower() != kept.lower():
        raise ValueError(f"Đổi tên không được đổi phần mở rộng ({kept or 'không có'})")
    return name


def _with_extension_of(name: str, filename: str) -> str:
    """``name`` for a version whose extension differs: a rename must not lose its original."""
    new, own = extension_of(name), extension_of(filename)
    return name if new.lower() == own.lower() else name.removesuffix(new) + own


def _fold(text: str) -> str:
    return fold_ascii(text).casefold()


class View:
    """What one request reads from disk, each part once, and what the caller may see of it."""

    def __init__(self, service: DriveService):
        self.service = service
        self.store = service.store
        self.access = access.current(service.store)
        self.access.invalidate()  # this request may have changed folders or sharing since it last read them

    def level(self, item: Document | Folder) -> Level:
        """What the caller may do with a file or folder; None = it does not exist for them."""
        if self.access.full:
            return "edit"
        if isinstance(item, Folder):
            return self.access.folder_level(item, self.folders, self.spaces)
        return self.access.file_level(self.documents.get(item.id) or [item], self.folders, self.spaces)

    def visible(self, item: Document | Folder) -> bool:
        """What listings, summaries, counts and the trash show."""
        return self.level(item) is not None

    def space_level(self, bank_id: str) -> Level:
        return self.access.space_level(bank_id, self.spaces)

    @cached_property
    def folders(self) -> dict[str, Folder]:
        """Every folder, visible or not: paths and inheritance need them all."""
        return self.service.records.folders()

    @cached_property
    def spaces(self) -> dict[str, SpaceSettings]:
        return self.service.records.spaces()

    @cached_property
    def documents(self) -> dict[str, list[Document]]:
        """Every version of every document, oldest first, trashed ones included."""
        return self.store.files()

    @cached_property
    def files(self) -> dict[str, list[Document]]:
        """The visible files: their active versions, oldest first, so the last one is current."""
        active = {i: [d for d in docs if d.status == "active"] for i, docs in self.documents.items()}
        return {i: docs for i, docs in active.items() if docs and self.visible(docs[-1])}

    @cached_property
    def runs(self) -> dict[tuple[str, str], Runs]:
        found: dict[tuple[str, str], list] = {}
        for path in self.store.path("runs").glob("*/manifest.json"):
            try:
                run = json.loads(path.read_text(encoding="utf-8"))
                mtime = path.stat().st_mtime
            except (OSError, ValueError):  # being deleted, or damaged
                continue
            namespace = (run.get("config") or {}).get("embedding_namespace")
            if namespace and namespace != self.service.pipeline.namespace:  # search does not see it
                continue
            at = str(run.get("completed_at") or run.get("updated_at") or run.get("started_at") or "")
            found.setdefault((run.get("document_id"), run.get("version")), []).append((at, mtime, run))
        result = {}
        for key, rows in found.items():
            ordered = [run for *_order, run in sorted(rows, key=lambda row: row[:2])]
            completed = [run for run in ordered if run.get("status") == "completed"]
            result[key] = (ordered[-1], completed[-1] if completed else None)
        return result

    @cached_property
    def kinds_by_folder(self) -> dict[str, Counter]:
        """How many visible files of each kind every folder holds, subfolders included."""
        counts: dict[str, Counter] = {}
        for docs in self.files.values():
            kind = file_kind(docs[-1].filename, docs[-1].mime_type)
            for folder in self.path_to(self.folder_of(docs[-1])):
                counts.setdefault(folder.id, Counter())[kind] += 1
        return counts

    def folder(self, folder_id: str) -> Folder:
        folder = self.folders.get(folder_id)
        if folder is None or not self.visible(folder):
            raise FileNotFoundError(f"Folder not found: {folder_id}")
        return folder

    def folder_of(self, doc: Document) -> str | None:
        """Where the file is; the root when its folder is gone."""
        return doc.folder_id if doc.folder_id in self.folders else None

    def parent_of(self, folder: Folder) -> str | None:
        return folder.parent_id if folder.parent_id in self.folders else None

    def path_to(self, folder_id: str | None) -> list[Folder]:
        """The visible folders from the root down to ``folder_id``; hidden ones are left out."""
        return [folder for folder in chain(self.folders, folder_id) if self.visible(folder)]

    def shown_in(self, folder_id: str | None) -> str | None:
        """Where the caller sees something that is in ``folder_id``: the nearest visible folder, else the root.

        Something shared on its own inside a hidden folder stays reachable this way.
        """
        path = self.path_to(folder_id)
        return path[-1].id if path else None

    def space_index_enabled(self, bank_id: str) -> bool:
        space = self.spaces.get(bank_id)
        return space.index_enabled if space else True

    def index_enabled(self, bank_id: str, folder_id: str | None) -> bool:
        """The nearest folder that says so decides, else the space."""
        return access.index_enabled(bank_id, folder_id, self.folders, self.spaces)


class DriveService:
    def __init__(
        self, store: FileStore, pipeline: DocumentPipeline, knowledge: KnowledgeService, memory: MemoryService
    ):
        self.store = store
        self.pipeline = pipeline
        self.knowledge = knowledge
        self.memory = memory
        self.records = FolderStore(store)

    def view(self) -> View:
        return View(self)

    # --- Files --------------------------------------------------------------------------

    def versions(self, identity: str) -> list[Document]:
        """Active versions, oldest first."""
        return [doc for doc in self.store.versions(identity) if doc.status == "active"]

    def resolve_file(self, identity: str, version: str | None = None) -> Document:
        """An active version of a file the caller may see; ``None`` = the current one."""
        access.current(self.store).require_file(identity)
        versions = self.versions(identity)
        found = [doc for doc in versions if version in (None, doc.version)]
        if not found:
            raise FileNotFoundError(f"File not found: {identity}")
        return found[-1]

    def file_view(self, doc: Document) -> dict[str, Any]:
        """``File`` of the contract, describing this version."""
        return self._file(self.view(), doc)

    def file_detail(self, identity: str) -> dict[str, Any]:
        """The current ``File`` and ``versions``, newest first."""
        view = self.view()
        versions = view.files.get(identity)
        if not versions:
            raise FileNotFoundError(f"File not found: {identity}")
        current = versions[-1]
        rows = [
            {
                "version": doc.version,
                "number": number,
                "size_bytes": self.store.raw_info(doc)[0],
                "created_at": doc.created_at or "",
                "created_by": person(doc.created_by),
                "current": doc.version == current.version,
            }
            for number, doc in enumerate(versions, start=1)
        ]
        return {**self._file(view, current), "versions": rows[::-1]}

    def _file(self, view: View, doc: Document) -> dict[str, Any]:
        versions = view.files.get(doc.id)
        if not versions:
            raise FileNotFoundError(f"File not found: {doc.id}")
        numbers = {v.version: number for number, v in enumerate(versions, start=1)}
        first = min(view.documents[doc.id], key=lambda d: d.created_at or "")
        newest_upload = max(v.created_at or "" for v in versions)
        # A version that became current again (web page, same file uploaded) changed later than it was made.
        reverted = (doc.created_at or "") < newest_upload
        place = view.folder_of(doc)
        folder_id = view.shown_in(place)
        return {
            "id": doc.id,
            "version": doc.version,
            "filename": doc.filename,
            "extension": extension_of(doc.filename)[1:].lower(),
            "kind": file_kind(doc.filename, doc.mime_type),
            "mime_type": doc.mime_type,
            "size_bytes": self.store.raw_info(doc)[0],
            "owner": person(first.created_by),
            "created_at": first.created_at or "",
            "modified_at": doc.current_since if reverted else doc.created_at or "",
            "modified_by": person(doc.created_by),
            "bank_id": doc.bank_id,
            "folder_id": folder_id,
            "path": [{"id": f.id, "name": f.name} for f in view.path_to(folder_id)],
            "tags": doc.tags,
            "source": doc.source,
            "source_uri": doc.source_uri,
            "version_number": numbers.get(doc.version, len(versions)),
            "version_count": len(versions),
            "search": self._search_state(view, doc, place),
            # A client processes what says True, so nothing is where indexing is turned off.
            "auto_index": (
                is_indexable(doc, self.pipeline.max_index_bytes, images=self.pipeline.reads_images)
                and view.index_enabled(doc.bank_id, place)
            ),
            "my_access": view.level(doc),
            "shared": doc.access is not None,
            "has_translation": any(
                d.status == "active" for d in view.documents.get(translate.output_id(doc.id), [])
            ),
        }

    def _search_state(self, view: View, doc: Document, folder_id: str | None) -> dict[str, Any]:
        latest, completed = view.runs.get((doc.id, doc.version), (None, None))
        status = latest.get("status") if latest else None
        if status == "processing":
            state, run = "processing", latest
        elif completed:
            state = "searchable" if view.index_enabled(doc.bank_id, folder_id) else "excluded"
            run = completed
        elif status == "failed":
            state, run = "failed", latest
        else:
            readable = is_indexable(doc, self.pipeline.max_index_bytes, images=self.pipeline.reads_images)
            state = "not_indexed" if readable else "storage_only"
            run = None
        shown = run or {}
        counts = completed or {}
        return {
            "state": state,
            "chunk_count": counts.get("chunk_count", 0),
            "entity_count": (counts.get("enrichment_summary") or {}).get("entity_count", 0),
            "run_id": shown.get("pipeline_run_id"),
            "progress": shown.get("progress", 0),
            "stage": shown.get("current_stage"),
            "stages": shown.get("stages") or {},
            # Also set when processing again failed and the older run is what search uses.
            "error": latest.get("error_message") if status == "failed" else None,
            "updated_at": shown.get("completed_at") or shown.get("updated_at") or shown.get("started_at"),
        }

    def update_file(self, identity: str, changes: dict[str, Any]) -> Document:
        """Rename, move or retag a file: every version, trashed ones included."""
        access.current(self.store).require_file(identity, edit=True)
        with self._changing(identity, move="folder_id" in changes):
            current = self.resolve_file(identity)
            update: dict[str, Any] = {}
            if changes.get("filename") is not None:
                update["filename"] = _renamed(current.filename, changes["filename"])
            if changes.get("tags") is not None:
                update["tags"] = list(dict.fromkeys(t.strip() for t in changes["tags"] if t.strip()))
            if "folder_id" in changes:
                folder_id = changes["folder_id"] or None
                if folder_id and self.folder(folder_id).bank_id != current.bank_id:
                    raise ValueError("Thư mục thuộc không gian khác")
                source = self.view().folder_of(current)
                if folder_id != source:
                    if translate.is_translation(self.store, identity):
                        raise Conflict("Bản dịch luôn nằm cùng thư mục với tệp gốc: hãy chuyển tệp gốc")
                    self._require_leaving(current.bank_id, source)
                    access.current(self.store).require_place(current.bank_id, folder_id)
                    update["folder_id"] = folder_id
            for doc in self.store.versions(identity):
                own = dict(update)
                if "filename" in own:
                    own["filename"] = _with_extension_of(own["filename"], doc.filename)
                changed = doc.model_copy(update=own)
                if "filename" in own or "tags" in own:  # search results show both
                    self.pipeline.sync_metadata(changed)  # indexes first: after an error, send it again
                if changed != doc:
                    self.store.save_document(changed, keep_order=True)
            if "folder_id" in update:
                derived.move_derived(self.store, identity, source, update["folder_id"], self.view().folder_of)
        self._record_changes(identity, current, update)
        return self.resolve_file(identity)

    @contextmanager
    def _changing(self, identity: str, *, move: bool):
        """The locks to change a file. A move holds the space too, so the destination cannot be deleted
        or closed to the caller between the check and the write, and everything made from the file, all
        taken at once (see ``derived``)."""
        if not move:
            with self.store.lock(identity):
                yield
            return
        space = f"drive_{self.resolve_file(identity).bank_id}"
        while True:
            made = derived.made_from(self.store, identity)
            with self.store.lock_all([identity, space, *made]):
                if made == derived.made_from(self.store, identity):  # else a version arrived meanwhile
                    yield
                    return

    def _require_leaving(self, bank_id: str, folder_id: str | None) -> None:
        """Moving something out changes that place too. A hidden one is refused without saying what it is."""
        try:
            access.current(self.store).require_place(bank_id, folder_id)
        except FileNotFoundError:
            raise Forbidden("Bạn không có quyền chuyển mục này ra khỏi nơi đang chứa nó") from None

    def _record_changes(self, identity: str, before: Document, update: dict[str, Any]) -> None:
        if update.get("filename", before.filename) != before.filename:
            activity.record("renamed", identity, detail=f"{before.filename} → {update['filename']}")
        if update.get("tags", before.tags) != before.tags:
            activity.record("tagged", identity, detail=", ".join(update["tags"]))
        if "folder_id" in update:
            activity.record("moved", identity, folder_id=update["folder_id"])

    def add_version(self, identity: str, filename: str, content: BinaryIO, created_by: str) -> Document:
        """A new current version; it keeps the file's name, folder, sharing and tags."""
        access.current(self.store).require_file(identity, edit=True)
        current = self.resolve_file(identity)
        extension = extension_of(current.filename)
        if extension_of(clean_filename(filename)).lower() != extension.lower():
            raise ValueError(f"Phiên bản mới phải cùng phần mở rộng ({extension or 'không có'})")
        doc = self.store.ingest(
            current.filename, content, identity, bank_id=current.bank_id, created_by=created_by
        )
        if doc.status == "trashed":
            self.pipeline.restore_document(doc.id, doc.version)
            doc = self.store.document(doc.id, doc.version)
        if self.resolve_file(identity).version != doc.version:  # the content of an older version
            doc = self.store.save_document(doc.model_copy(update={"fetched_at": utc_now_iso()}))
            activity.record("versioned", identity, detail="Dùng lại nội dung cũ", version=doc.version)
        return doc

    def revive(self, doc: Document, folder_id: str | None) -> Document:
        """A trashed file uploaded again leaves the trash, into the folder it was uploaded to."""
        was_gone = not self.versions(doc.id)
        self.pipeline.restore_document(doc.id, doc.version)
        if was_gone and not translate.is_translation(self.store, doc.id):  # that stays with its source
            try:
                self.update_file(doc.id, {"folder_id": folder_id})
            except Forbidden:  # it may not leave the folder it was trashed from, so it is restored there
                pass
        return self.store.document(doc.id, doc.version)

    # --- Folders ------------------------------------------------------------------------

    def folders(self, bank_id: str | None = None) -> list[Folder]:
        return self._folders(self.view(), bank_id)

    def _folders(self, view: View, bank_id: str | None) -> list[Folder]:
        found = (f for f in view.folders.values() if bank_id in (None, f.bank_id) and view.visible(f))
        return sorted(found, key=lambda f: (f.bank_id, name_key(f.name), f.id))

    def folder(self, folder_id: str) -> Folder:
        return self.view().folder(folder_id)

    def ancestors(self, folder_id: str | None) -> list[Folder]:
        """The parents of a folder, root first, without the folder itself."""
        return chain(self.records.folders(), folder_id)[:-1]

    def folder_path(self, folder_id: str | None) -> list[Folder]:
        """Root first, down to and including ``folder_id``."""
        return chain(self.records.folders(), folder_id)

    def _check_name_free(
        self, view: View, name: str, parent_id: str | None, bank_id: str, folder_id: str | None = None
    ) -> None:
        """Against visible folders only: a clash must not tell that a hidden one exists."""
        wanted = (bank_id, parent_id, name_key(name))
        for other in view.folders.values():
            found = (other.bank_id, view.parent_of(other), name_key(other.name))
            if other.id != folder_id and found == wanted and view.visible(other):
                raise Conflict(f"Đã có thư mục “{name}” ở đây")

    def _check_parent(self, view: View, parent_id: str | None, bank_id: str) -> None:
        if parent_id and view.folder(parent_id).bank_id != bank_id:
            raise ValueError("Thư mục cha thuộc không gian khác")

    def create_folder(self, name: str, parent_id: str | None, bank_id: str, created_by: str | None) -> Folder:
        name, bank_id, parent_id = _folder_name(name), validate_bank_id(bank_id), parent_id or None
        with self.records.lock(bank_id):
            view = self.view()
            self._check_parent(view, parent_id, bank_id)
            view.access.require_place(bank_id, parent_id)
            self._check_name_free(view, name, parent_id, bank_id)
            return self.records.new(name, parent_id, bank_id, created_by)

    def ensure_folder(self, name: str, parent_id: str | None, bank_id: str, created_by: str | None) -> Folder:
        """The folder of this name at this place, made when it is missing."""
        return self.records.ensure(_folder_name(name), parent_id, validate_bank_id(bank_id), created_by)

    def update_folder(self, folder_id: str, changes: dict[str, Any]) -> Folder:
        with self.records.lock(self.folder(folder_id).bank_id):
            view = self.view()
            folder = view.folder(folder_id)
            view.access.require_folder(folder_id, edit=True)
            name = folder.name if changes.get("name") is None else _folder_name(changes["name"])
            parent_id = (changes["parent_id"] or None) if "parent_id" in changes else folder.parent_id
            update: dict[str, Any] = {"name": name, "parent_id": parent_id}
            if "index_enabled" in changes:
                update["index_enabled"] = changes["index_enabled"]
            if parent_id != folder.parent_id:
                self._check_parent(view, parent_id, folder.bank_id)
                if parent_id and parent_id in subtree(view.folders, folder_id):
                    raise ValueError("Không thể chuyển thư mục vào chính nó hoặc thư mục con")
                self._require_leaving(folder.bank_id, view.parent_of(folder))
                view.access.require_place(folder.bank_id, parent_id)
            if (name, parent_id) != (folder.name, folder.parent_id):
                self._check_name_free(view, name, parent_id, folder.bank_id, folder_id)
            return self.records.save_folder(folder.model_copy(update=update))

    def delete_folder(self, folder_id: str) -> dict[str, Any]:
        """Trash every file inside, subfolders included, then delete the folders."""
        bank_id = self.folder(folder_id).bank_id
        trashed: list[str] = []
        while True:
            try:
                # Uploads and moves commit under this lock too: nothing arrives while the tree goes.
                with self.records.lock(bank_id):
                    return self._delete_tree(folder_id, trashed)
            except Busy:
                # Whoever holds one of the files may be waiting for the space (a transcript being
                # saved): let go of it, then look at the tree again.
                time.sleep(0.1)

    def _delete_tree(self, folder_id: str, trashed: list[str]) -> dict[str, Any]:
        """The caller holds the lock of the space; ``trashed`` collects the files across attempts."""
        view = self.view()
        view.folder(folder_id)  # deleted meanwhile?
        folders = view.folders
        inside = subtree(folders, folder_id)
        self._check_all_editable(view, inside)
        identities = [
            identity for identity, docs in view.documents.items() if access.current_of(docs).folder_id in inside
        ]
        self.pipeline.trash_files(
            identities, partial(self._leaving, view), patience=FILE_PATIENCE_S, into=trashed
        )
        # Deepest first: an interrupted delete leaves a whole tree that can be deleted again.
        for inner in sorted(inside, key=lambda f: len(chain(folders, f)), reverse=True):
            self.records.delete_folder(inner)
        return {"deleted": True, "trashed_files": len(set(trashed)), "folders": len(inside)}

    def _check_all_editable(self, view: View, inside: set[str]) -> None:
        """Deleting a tree changes everything in it, so the caller must be allowed to change all of it."""
        folders = [view.folders[folder_id] for folder_id in inside]
        # From ``documents``, not ``files``: the hidden ones are exactly what must stop the delete.
        files = [
            docs[-1] for docs in view.documents.values()
            if any(d.status == "active" for d in docs) and access.current_of(docs).folder_id in inside
        ]
        if any(view.level(item) != "edit" for item in (*folders, *files)):
            raise Forbidden("Thư mục có tệp hoặc thư mục con mà bạn không được sửa")

    def _leaving(self, view: View, versions: list[Document]) -> dict[str, Any]:
        """What a file takes along when its folder goes: it moves to the root of the space and,
        since files outlive their folders, keeps a copy of the sharing it inherited from them."""
        rule = access.file_rule(versions, view.folders, view.spaces)
        if rule.source is None or rule.source[0] != "folders":
            return {"folder_id": None}  # its own sharing, or that of the space, stays with it anyway
        people = {**rule.policy.people, rule.owner: "edit"} if rule.owner else rule.policy.people
        return {"folder_id": None, "access": rule.policy.model_copy(update={"people": people})}

    def folder_view(self, folder: Folder) -> dict[str, Any]:
        return self._folder(self.view(), folder)

    def folder_views(self, bank_id: str | None = None) -> list[dict[str, Any]]:
        view = self.view()
        return [self._folder(view, folder) for folder in self._folders(view, bank_id)]

    def _folder(self, view: View, folder: Folder) -> dict[str, Any]:
        kinds = view.kinds_by_folder.get(folder.id, Counter())
        parent_id = view.shown_in(view.parent_of(folder))
        return {
            "id": folder.id,
            "name": folder.name,
            "bank_id": folder.bank_id,
            "parent_id": parent_id,
            "path": [{"id": f.id, "name": f.name} for f in view.path_to(view.parent_of(folder))],
            "owner": person(folder.created_by),
            "created_at": folder.created_at,
            "file_count": sum(kinds.values()),
            "kinds": dict(kinds),
            "index_enabled": view.index_enabled(folder.bank_id, folder.id),
            "my_access": view.level(folder),
            "shared": folder.access is not None,
            "shared_with": len(folder.access.people) if folder.access else 0,
        }

    # --- Spaces -------------------------------------------------------------------------

    def space_index_enabled(self, bank_id: str) -> bool:
        return self.view().space_index_enabled(bank_id)

    def index_enabled(self, bank_id: str, folder_id: str | None) -> bool:
        """Whether files at this place belong to search and Knowledge."""
        return self.view().index_enabled(bank_id, folder_id)

    def _bank_ids(self, view: View) -> list[str]:
        banks = {DEFAULT_SPACE, *(bank.id for bank in self.memory.list_banks()), *view.spaces}
        banks = {bank for bank in banks if view.space_level(bank) is not None}
        # A space the caller may not see is still listed when something in it is shared with them.
        banks.update(folder.bank_id for folder in view.folders.values() if view.visible(folder))
        banks.update(docs[-1].bank_id for docs in view.files.values())
        return sorted(banks | {DEFAULT_SPACE}, key=lambda bank: (bank != DEFAULT_SPACE, bank))

    def spaces(self) -> list[dict[str, Any]]:
        view = self.view()
        return [self._space(view, bank_id) for bank_id in self._bank_ids(view)]

    def space_view(self, bank_id: str) -> dict[str, Any]:
        return self._space(self.view(), bank_id)

    def _space(self, view: View, bank_id: str) -> dict[str, Any]:
        level = view.space_level(bank_id)
        files = [docs for docs in view.files.values() if docs[-1].bank_id == bank_id]
        if level is None and bank_id != DEFAULT_SPACE and bank_id not in self._bank_ids(view):
            return self._unknown_space(view, bank_id)  # hidden looks exactly like never used
        bank = self.memory.get_bank(bank_id) if self.memory.bank_exists(bank_id) else None
        settings = view.spaces.get(bank_id)
        return {
            "bank_id": bank_id,
            "name": bank.name if bank else bank_id,
            "description": bank.description if bank else "",
            "index_enabled": view.space_index_enabled(bank_id),
            "file_count": len(files),
            "bytes": sum(self.store.raw_info(doc)[0] for docs in files for doc in docs),
            "my_access": level or "view",
            "shared": bool(settings and settings.access),
        }

    def _unknown_space(self, view: View, bank_id: str) -> dict[str, Any]:
        return {
            "bank_id": bank_id, "name": bank_id, "description": "", "index_enabled": True, "file_count": 0,
            "bytes": 0, "my_access": view.access.level(access.folder_rule(None, bank_id, {}, {})), "shared": False,
        }

    def update_space(self, bank_id: str, index_enabled: bool) -> dict[str, Any]:
        validate_bank_id(bank_id)
        with self.records.lock(bank_id):
            view = self.view()
            if bank_id not in self._bank_ids(view):
                raise FileNotFoundError(f"Space not found: {bank_id}")
            view.access.require_space(bank_id, edit=True)
            settings = view.spaces.get(bank_id) or SpaceSettings(bank_id=bank_id)
            self.records.save_space(settings.model_copy(update={"index_enabled": index_enabled}))
        return self.space_view(bank_id)

    # --- Listing and counts -------------------------------------------------------------

    def listing(
        self,
        bank_id: str | None = None,
        folder_id: str | None = None,
        *,
        recursive: bool = False,
        q: str = "",
        kind: Kind | None = None,
        ranges: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """One folder, or the root of a space. ``q``, ``kind`` and ``ranges`` (date and amount ranges of
        the quick data, see ``insights.matches``) narrow the files."""
        view = self.view()
        folder = view.folder(folder_id) if folder_id else None
        if folder:
            if bank_id not in (None, folder.bank_id):
                raise FileNotFoundError(f"Folder not found in this space: {folder_id}")
            bank_id = folder.bank_id
        bank_id = validate_bank_id(bank_id or DEFAULT_SPACE)
        # None = no limit on the place.
        places = {folder_id} if not recursive else subtree(view.folders, folder_id) if folder_id else None
        wanted = _fold(q.strip())
        ranged = ranges is not None and any(value is not None for value in ranges.values())
        files = []
        for docs in view.files.values():
            current = docs[-1]
            if current.bank_id != bank_id:
                continue
            if places is not None and view.shown_in(view.folder_of(current)) not in places:
                continue
            if wanted not in _fold(current.filename):
                continue
            if kind and file_kind(current.filename, current.mime_type) != kind:
                continue
            if ranged and not insights.matches(self.store, current.id, current.version, **ranges):
                continue
            files.append(self._file(view, current))
        children = [
            f for f in view.folders.values()
            if f.bank_id == bank_id and view.visible(f) and view.shown_in(view.parent_of(f)) == folder_id
        ]
        return {
            "space": self._space(view, bank_id),
            "folder": self._folder(view, folder) if folder else None,
            "folders": [self._folder(view, f) for f in sorted(children, key=lambda f: (name_key(f.name), f.id))],
            "files": sorted(files, key=lambda f: (f["modified_at"], f["filename"]), reverse=True),
            "usage": self._usage(view),
        }

    def _usage(self, view: View) -> dict[str, Any]:
        """Bytes of the whole tenant, as the quota counts them: trash included, equal S3 objects once."""
        everything: dict[str, int] = {}
        trash: dict[str, int] = {}
        for docs in view.documents.values():
            for doc in docs:
                key = doc.storage_key or f"{doc.id}/{doc.version}"
                everything[key] = self.store.raw_info(doc)[0]
                if doc.status == "trashed":
                    trash[key] = everything[key]
        limits = self.store.limits()
        return {
            "bytes": sum(everything.values()),
            "limit_bytes": int(limits["max_storage_bytes"]) if limits else None,
            "trash_bytes": sum(trash.values()),
            "backend": "s3" if self.store.blobs else "local",
        }

    def summary(self, bank_id: str | None = None) -> dict[str, int]:
        """Counts for one space, or all of them. The chunk sizes are added by the API."""
        view = self.view()
        files = [
            self._file(view, docs[-1]) for docs in view.files.values() if bank_id in (None, docs[-1].bank_id)
        ]
        states = Counter(f["search"]["state"] for f in files)
        searchable = [f["search"] for f in files if f["search"]["state"] == "searchable"]
        entities, relations = self._graph_counts([s["run_id"] for s in searchable])
        banks = [bank.id for bank in self.memory.list_banks() if bank_id in (None, bank.id)]
        trashed = [
            identity for identity, docs in view.documents.items()
            if bank_id in (None, docs[-1].bank_id) and view.visible(docs[-1])
            and any(doc.status == "trashed" for doc in docs)
        ]
        return {
            "files": len(files),
            "indexed_files": states["searchable"],
            "storage_only_files": states["storage_only"],
            "processing": states["processing"],
            "failed": states["failed"],
            "chunks": sum(s["chunk_count"] for s in searchable),
            "entities": entities,
            "relations": relations,
            "memories": sum(len(self.memory.bank(bank).records.list()) for bank in banks),
            "trash": len(trashed),
        }

    def _graph_counts(self, run_ids: list[str]) -> tuple[int, int]:
        """Distinct entities and relations of the runs search uses."""
        entities: set[str] = set()
        relations: set[tuple[str, str, str]] = set()
        for run_id in run_ids:
            try:
                found = EnrichmentArtifact.model_validate(self.store.get(f"runs/{run_id}/enriched.json"))
            except FileNotFoundError:  # processed without enrichment, or invalidated
                continue
            entities.update(e.normalized_name for e in found.entities)
            relations.update((r.subject, r.predicate, r.object) for r in found.relations)
        return len(entities), len(relations)

    # --- Trash --------------------------------------------------------------------------

    def trashed_documents(self) -> list[dict[str, Any]]:
        """``GET /documents?status=trashed``: each version with ``trashed_at``, ``chunk_count`` and ``my_access``.

        ``my_access`` "view" = the caller may neither restore nor delete it.
        """
        view = self.view()
        rows = []
        for row in self.knowledge.documents_with_status("trashed"):
            docs = view.documents.get(row["id"])
            if docs and (level := view.level(docs[-1])):
                has_translation = translate.output_id(row["id"]) in view.documents
                rows.append({**row, "my_access": level, "has_translation": has_translation})
        for row in rows:
            _latest, completed = view.runs.get((row["id"], row["version"]), (None, None))
            row["chunk_count"] = completed.get("chunk_count", 0) if completed else 0
            if not row["trashed_at"] and row["purge_after"]:  # trashed before the time was recorded
                trashed_at = datetime.fromisoformat(row["purge_after"]) - timedelta(days=self.pipeline.trash_days)
                row["trashed_at"] = utc_iso(trashed_at)
        return rows

    def empty_trash(self) -> int:
        """Delete every trashed version for good; returns how many files were affected."""
        view = self.view()
        identities = [
            identity for identity, docs in view.documents.items()
            if any(doc.status == "trashed" for doc in docs) and view.level(docs[-1]) == "edit"
        ]
        return len(self.pipeline.purge_trashed(identities))
