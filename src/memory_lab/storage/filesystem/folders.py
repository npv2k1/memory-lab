"""Drive folders and space settings as JSON files, with a copy in S3 when documents are stored there."""

from __future__ import annotations

import unicodedata
from uuid import uuid4

from memory_lab.core.models import Folder, SpaceSettings
from memory_lab.storage.filesystem.store import FileStore

RECORDS: dict[str, type[Folder] | type[SpaceSettings]] = {"folders": Folder, "spaces": SpaceSettings}


def name_key(name: str) -> str:
    """Folder names that differ only in case or Unicode form are the same name."""
    return unicodedata.normalize("NFC", name).casefold()


class FolderStore:
    """``drive/folders/{id}.json`` and ``drive/spaces/{bank}.json``."""

    def __init__(self, store: FileStore):
        self.store = store

    def lock(self, bank_id: str):
        """Held while the folders of a space change."""
        return self.store.lock(f"drive_{bank_id}")

    def _load(self, kind: str) -> list:
        records = []
        for path in self.store.path(f"drive/{kind}").glob("[!.]*.json"):
            try:
                records.append(RECORDS[kind].model_validate_json(path.read_text()))
            except FileNotFoundError:  # deleted since the listing
                continue
        return records

    def _save(self, kind: str, record_id: str, record: Folder | SpaceSettings) -> None:
        if self.store.blobs:
            self.store.blobs.put_record(kind, record_id, record.model_dump_json().encode())
        self.store.put(f"drive/{kind}/{record_id}.json", record.model_dump())

    def folders(self) -> dict[str, Folder]:
        return {folder.id: folder for folder in self._load("folders")}

    def spaces(self) -> dict[str, SpaceSettings]:
        return {space.bank_id: space for space in self._load("spaces")}

    def save_folder(self, folder: Folder) -> Folder:
        self._save("folders", folder.id, folder)
        return folder

    def save_space(self, space: SpaceSettings) -> SpaceSettings:
        self._save("spaces", space.bank_id, space)
        return space

    def delete_folder(self, folder_id: str) -> None:
        if self.store.blobs:
            self.store.blobs.delete_record("folders", folder_id)
        self.store.path(f"drive/folders/{folder_id}.json").unlink(missing_ok=True)

    def find(self, name: str, parent_id: str | None, bank_id: str) -> Folder | None:
        wanted = (bank_id, parent_id, name_key(name))
        matches = (f for f in self.folders().values() if (f.bank_id, f.parent_id, name_key(f.name)) == wanted)
        return min(matches, key=lambda f: (f.created_at, f.id), default=None)

    def new(self, name: str, parent_id: str | None, bank_id: str, created_by: str | None) -> Folder:
        """Store a folder. The caller holds ``lock(bank_id)`` and has checked the name."""
        folder = Folder(id=uuid4().hex, bank_id=bank_id, name=name, parent_id=parent_id, created_by=created_by)
        return self.save_folder(folder)

    def ensure(self, name: str, parent_id: str | None, bank_id: str, created_by: str | None) -> Folder:
        """The folder of this name at this place, made when it is missing."""
        with self.lock(bank_id):
            if parent_id and parent_id not in self.folders():  # it would hang loose and inherit nothing
                raise FileNotFoundError(f"Folder not found: {parent_id}")
            return self.find(name, parent_id, bank_id) or self.new(name, parent_id, bank_id, created_by)

    def copy_to_blobs(self) -> None:
        """Upload records written before the tenant used S3."""
        for kind in RECORDS:
            for record in self._load(kind):
                record_id = record.id if isinstance(record, Folder) else record.bank_id
                self._save(kind, record_id, record)

    def restore_from_blobs(self) -> dict[str, int]:
        """Write the records that are in the bucket but not on disk; returns how many per kind."""
        assert self.store.blobs is not None
        counts = dict.fromkeys(RECORDS, 0)
        for kind in RECORDS:
            for record_id, record in self.store.blobs.records(kind).items():
                if not self.store.path(f"drive/{kind}/{record_id}.json").exists():
                    self.store.put(f"drive/{kind}/{record_id}.json", record)
                    counts[kind] += 1
        return counts
