"""Request bodies and errors of the Drive API (docs/drive.md)."""

from pydantic import BaseModel, Field

from memory_lab.core.models import BANK_ID_PATTERN

MAX_NAME = 255
MAX_TAGS = 20


class Conflict(RuntimeError):
    """The change collides with what is already there (HTTP 409)."""


class FolderCreate(BaseModel):
    name: str = Field(min_length=1, max_length=MAX_NAME)
    parent_id: str | None = None
    bank_id: str = Field(pattern=BANK_ID_PATTERN)


class FolderUpdate(BaseModel):
    """Only the fields sent change; ``null`` moves to the root or goes back to inherited indexing."""

    name: str | None = Field(default=None, min_length=1, max_length=MAX_NAME)
    parent_id: str | None = None
    index_enabled: bool | None = None


class FileUpdate(BaseModel):
    """Only the fields sent change; ``folder_id: null`` moves to the root."""

    filename: str | None = Field(default=None, min_length=1, max_length=MAX_NAME)
    folder_id: str | None = None
    tags: list[str] | None = Field(default=None, max_length=MAX_TAGS)


class SpaceUpdate(BaseModel):
    index_enabled: bool
