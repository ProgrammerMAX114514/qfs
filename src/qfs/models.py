"""Core data model for hash snapshots and sync plans."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum


class Role(StrEnum):
    SRC = "src"
    DST = "dst"


class EntryKind(StrEnum):
    FILE = "file"
    DIR = "dir"
    SPECIAL = "special"


@dataclass(frozen=True, slots=True)
class Entry:
    rel_path: str
    path_key: str
    kind: EntryKind
    size: int | None = None
    mtime_ns: int | None = None
    digest: bytes | None = None


@dataclass(slots=True)
class HashSnapshot:
    role: Role
    rules: tuple[str, ...]
    rules_json: str
    rules_sha256: str
    created_ns: int
    entries: dict[str, Entry] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class TransferItem:
    entry: Entry
    overwrite: bool


@dataclass(frozen=True, slots=True)
class Conflict:
    rel_path: str
    path_key: str
    src_kind: EntryKind
    dst_kind: EntryKind


@dataclass(slots=True)
class SyncPlan:
    transfers: list[TransferItem] = field(default_factory=list)
    mkdirs: list[Entry] = field(default_factory=list)
    deletions: list[Entry] = field(default_factory=list)
    conflicts: list[Conflict] = field(default_factory=list)
    special_skips: list[Entry] = field(default_factory=list)
    noop_files: int = 0

    @property
    def transfer_bytes(self) -> int:
        return sum(item.entry.size or 0 for item in self.transfers)

    @property
    def delete_files(self) -> list[Entry]:
        return [e for e in self.deletions if e.kind is EntryKind.FILE]

    @property
    def delete_dirs(self) -> list[Entry]:
        return [e for e in self.deletions if e.kind is EntryKind.DIR]


@dataclass(frozen=True, slots=True)
class JobOutcome:
    item: object
    value: object | None = None
    error: BaseException | None = None
