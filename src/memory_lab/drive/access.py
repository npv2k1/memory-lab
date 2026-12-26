"""Who may see and change what in Drive (docs/drive.md, "Quyền"). Every access decision is made here.

The policy that applies to an item is the first one set along file -> folder -> parent folders -> space.
The API binds the caller to the request. Without a binding (CLI, workers, the crawler) there is no
caller to restrict; folders and spaces with indexing turned off still stay out of search.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from functools import cached_property
from typing import TYPE_CHECKING, Any, Literal, NamedTuple

from memory_lab.core.models import AccessPolicy, Document, Folder, SpaceSettings

if TYPE_CHECKING:  # the document store asks this module, so it cannot be imported here
    from memory_lab.storage.filesystem.store import FileStore

Level = Literal["edit", "view"] | None  # None = the item does not exist for the caller

READ_ONLY = {
    "files": "Bạn chỉ có quyền xem tệp này nên không thể thay đổi",
    "folders": "Bạn chỉ có quyền xem thư mục này nên không thể thay đổi",
    "spaces": "Bạn chỉ có quyền xem không gian này nên không thể thay đổi",
}


class Forbidden(Exception):
    """The caller may see the item but not change it (HTTP 403)."""


class Rule(NamedTuple):
    """The policy that applies to an item and where it was set."""

    policy: AccessPolicy
    owner: str | None  # of that place; always has "edit"
    source: tuple[str, str] | None  # ("files" | "folders" | "spaces", id); None = nothing is set


def person(principal: str | None) -> dict[str, str]:
    """``Person`` for an ``AuthContext.actor``."""
    if principal is None:
        return {"principal": "", "name": "Hệ thống"}
    if principal == "local-dev":
        return {"principal": principal, "name": "Bạn"}
    parts = principal.split(":", 2)  # key:{id}:{name}
    name = parts[2] if len(parts) == 3 and parts[0] == "key" else principal
    return {"principal": principal, "name": name}


def chain(folders: Mapping[str, Folder], folder_id: str | None) -> list[Folder]:
    """The folder and its parents, root first. A missing or repeated parent ends the walk."""
    found: list[Folder] = []
    seen: set[str] = set()
    while folder_id and folder_id not in seen and (folder := folders.get(folder_id)):
        seen.add(folder_id)
        found.append(folder)
        folder_id = folder.parent_id
    return found[::-1]


def subtree(folders: Mapping[str, Folder], folder_id: str) -> set[str]:
    """The ids of a folder and everything below it."""
    return {f for f in folders if any(parent.id == folder_id for parent in chain(folders, f))}


def current_of(versions: list[Document]) -> Document:
    """``versions`` oldest first: the newest active one, else the newest one."""
    active = [doc for doc in versions if doc.status == "active"]
    return (active or versions)[-1]


def owner_of(versions: list[Document]) -> str | None:
    return min(versions, key=lambda doc: doc.created_at or "").created_by


def folder_rule(
    folder_id: str | None, bank_id: str, folders: Mapping[str, Folder], spaces: Mapping[str, SpaceSettings]
) -> Rule:
    """What a folder passes on; ``folder_id=None`` = the root of the space."""
    for folder in reversed(chain(folders, folder_id)):
        if folder.access:
            return Rule(folder.access, folder.created_by, ("folders", folder.id))
    space = spaces.get(bank_id)
    if space and space.access:
        return Rule(space.access, None, ("spaces", bank_id))
    return Rule(AccessPolicy(), None, None)


def file_rule(
    versions: list[Document], folders: Mapping[str, Folder], spaces: Mapping[str, SpaceSettings]
) -> Rule:
    doc = current_of(versions)
    if doc.access:
        return Rule(doc.access, owner_of(versions), ("files", doc.id))
    return folder_rule(doc.folder_id, doc.bank_id, folders, spaces)


def index_enabled(
    bank_id: str, folder_id: str | None, folders: Mapping[str, Folder], spaces: Mapping[str, SpaceSettings]
) -> bool:
    """The nearest folder that says so decides, else the space."""
    for folder in reversed(chain(folders, folder_id)):
        if folder.index_enabled is not None:
            return folder.index_enabled
    space = spaces.get(bank_id)
    return space.index_enabled if space else True


class Visibility:
    """What one caller may see and change in one document store.

    The bulk sets (``hidden``, ``excluded``) are read once and kept until ``invalidate``. The ``require_*``
    checks read the disk every time, so they are right for items made or changed during the request.
    Admins (everyone with AUTH_MODE=disabled) have full access, decided without reading anything.
    """

    def __init__(self, store: FileStore, actor: str | None = None, role: str | None = None):
        self.store = store
        self.actor = actor
        self.role = role

    @property
    def full(self) -> bool:
        return self.actor is None or self.role == "admin"

    # --- Levels ---

    def level(self, rule: Rule, *, owned: bool = False) -> Level:
        if self.full:
            return "edit"
        if owned or rule.owner == self.actor:
            granted = "edit"
        else:
            granted = rule.policy.people.get(self.actor, rule.policy.everyone)
        if granted == "none":
            return None
        return "view" if self.role == "viewer" else granted

    def file_level(
        self,
        versions: list[Document],
        folders: Mapping[str, Folder] | None = None,
        spaces: Mapping[str, SpaceSettings] | None = None,
    ) -> Level:
        """``versions`` = every stored version of one file, oldest first, trashed ones included."""
        if self.full:
            return "edit"
        rule = file_rule(
            versions, self.folders if folders is None else folders, self.spaces if spaces is None else spaces
        )
        return self.level(rule, owned=owner_of(versions) == self.actor)

    def folder_level(
        self,
        folder: Folder,
        folders: Mapping[str, Folder] | None = None,
        spaces: Mapping[str, SpaceSettings] | None = None,
    ) -> Level:
        if self.full:
            return "edit"
        rule = folder_rule(
            folder.id,
            folder.bank_id,
            self.folders if folders is None else folders,
            self.spaces if spaces is None else spaces,
        )
        return self.level(rule)

    def space_level(self, bank_id: str, spaces: Mapping[str, SpaceSettings] | None = None) -> Level:
        if self.full:
            return "edit"
        return self.level(folder_rule(None, bank_id, {}, self.spaces if spaces is None else spaces))

    # --- What to leave out of lists, search and Knowledge ---

    @cached_property
    def folders(self) -> dict[str, Folder]:
        return self._records().folders()

    @cached_property
    def spaces(self) -> dict[str, SpaceSettings]:
        return self._records().spaces()

    @cached_property
    def _files(self) -> dict[str, list[Document]]:
        return self.store.files()

    @cached_property
    def hidden(self) -> frozenset[str]:
        """Ids of the documents that do not exist for the caller."""
        if self.full:
            return frozenset()
        return frozenset(i for i, versions in self._files.items() if self.file_level(versions) is None)

    @cached_property
    def unsearchable(self) -> frozenset[str]:
        """Ids of the documents whose folder or space has indexing turned off, for every caller."""
        if all(s.index_enabled for s in self.spaces.values()) and all(
            f.index_enabled is not False for f in self.folders.values()
        ):
            return frozenset()
        current = {identity: current_of(versions) for identity, versions in self._files.items()}
        return frozenset(
            identity
            for identity, doc in current.items()
            if not index_enabled(doc.bank_id, doc.folder_id, self.folders, self.spaces)
        )

    @property
    def excluded(self) -> frozenset[str]:
        """Ids that search and Knowledge must not use."""
        return self.hidden | self.unsearchable

    def invalidate(self) -> None:
        """Forget what was read, after folders, sharing or places changed."""
        for name in ("folders", "spaces", "_files", "hidden", "unsearchable"):
            self.__dict__.pop(name, None)

    def _records(self):
        from memory_lab.storage.filesystem.folders import (
            FolderStore,  # imports the store, which imports this
        )

        return FolderStore(self.store)

    # --- Checks: FileNotFoundError when hidden, Forbidden when read only ---

    def _require(self, level: Level, kind: str, item: str, edit: bool) -> None:
        if level is None:
            raise FileNotFoundError(f"Not found: {kind}/{item}")
        if edit and level != "edit":
            raise Forbidden(READ_ONLY[kind])

    def _now(self) -> tuple[dict[str, Folder], dict[str, SpaceSettings]]:
        records = self._records()
        return records.folders(), records.spaces()

    def require_file(self, identity: str, *, edit: bool = False) -> None:
        if self.full:
            return
        versions = self.store.versions(identity)
        level = self.file_level(versions, *self._now()) if versions else None
        self._require(level, "files", identity, edit)

    def require_folder(self, folder_id: str, *, edit: bool = False) -> None:
        if self.full:
            return
        folders, spaces = self._now()
        folder = folders.get(folder_id)
        level = self.folder_level(folder, folders, spaces) if folder else None
        self._require(level, "folders", folder_id, edit)

    def require_space(self, bank_id: str, *, edit: bool = False) -> None:
        if self.full:
            return
        self._require(self.space_level(bank_id, self._now()[1]), "spaces", bank_id, edit)

    def require_place(self, bank_id: str, folder_id: str | None) -> None:
        """Putting something into a folder or the root of a space, or taking it out."""
        if folder_id:
            self.require_folder(folder_id, edit=True)
        else:
            self.require_space(bank_id, edit=True)

    def require_run(self, run_id: str, *, edit: bool = False) -> None:
        if self.full:
            return
        manifest = self.store.get(f"runs/{run_id}/manifest.json")
        self.require_file(str(manifest.get("document_id")), edit=edit)

    def can_view(self, identity: str) -> bool:
        """False for unknown ids too."""
        try:
            self.require_file(identity)
        except FileNotFoundError:
            return False
        return True

    def guard(self, path_params: Mapping[str, Any], *, edit: bool) -> None:
        """Check every item the request path names, whatever the route does with it."""
        checks = (("identity", self.require_file), ("folder_id", self.require_folder), ("run_id", self.require_run))
        for name, require in checks:
            if name in path_params:
                require(str(path_params[name]), edit=edit)

    def upload_identity(self, first_choice: str, bank_id: str, content_hash: str) -> str:
        """The identity for content uploaded without one, ``first_choice`` being what the content hashes to.

        The same content is the same file only while it is that file's current version (or the whole
        file is in the trash, from where the upload brings it back). A file that has moved on, is hidden
        from the caller, or is read only and would have to change, is left alone: the next identity in
        a fixed sequence is tried, so uploading the same thing again finds the same new file.
        """
        identity, number = first_choice, 0
        while not self._takes(identity, content_hash):
            number += 1
            identity = hashlib.sha256(f"{bank_id}:{content_hash}:{number}".encode()).hexdigest()
        return identity

    def _takes(self, identity: str, content_hash: str) -> bool:
        versions = self.store.versions(identity)
        if not versions:
            return True
        level = "edit" if self.full else self.file_level(versions, *self._now())
        active = [doc for doc in versions if doc.status == "active"]
        if active:
            return level is not None and active[-1].version == content_hash
        return level == "edit"


_bound: ContextVar[Visibility | None] = ContextVar("drive_access", default=None)


def bind(store: FileStore, actor: str, role: str) -> None:
    """Restrict everything this request does with ``store`` to what the caller may see and change."""
    _bound.set(Visibility(store, actor, role))


def unbind() -> None:
    _bound.set(None)


@contextmanager
def acting(store: FileStore, actor: str | None, role: str):
    """Apply the rules of ``actor`` to what a worker does for them; no actor = no restriction."""
    token = _bound.set(Visibility(store, actor, role))
    try:
        yield
    finally:
        _bound.reset(token)


def current(store: FileStore) -> Visibility:
    bound = _bound.get()
    if bound is not None and bound.store.root == store.root:
        return bound
    return Visibility(store)
