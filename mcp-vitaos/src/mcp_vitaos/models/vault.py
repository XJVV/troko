from typing import Literal

from pydantic import BaseModel, Field


class VaultListInput(BaseModel):
    """Validated limits for a recursive vault listing."""

    path: str = ""
    depth: int = Field(default=2, ge=1, le=4)
    max_entries: int = Field(default=120, ge=1, le=1000)


class VaultEntry(BaseModel):
    """One file or folder returned by the vault listing."""

    name: str
    path: str
    kind: Literal["folder", "file"]


class VaultListResult(BaseModel):
    """Bounded recursive listing result."""

    path: str
    depth: int
    count: int
    truncated: bool
    entries: list[VaultEntry]


class ReadNoteInput(BaseModel):
    """Validated, bounded read request for a note."""

    path: str = Field(min_length=1)
    max_chars: int = Field(default=6000, ge=1, le=50000)
    offset: int = Field(default=0, ge=0)


class ReadNoteResult(BaseModel):
    """A slice of note content with pagination metadata."""

    path: str
    content: str
    offset: int
    returned_chars: int
    total_chars: int
    truncated: bool
    next_offset: int | None = None
