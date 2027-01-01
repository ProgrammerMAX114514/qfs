# Copyright 2026 ProgrammerMAX
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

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
    ctime_ns: int | None = None
    file_id: str | None = None


@dataclass(slots=True)
class HashSnapshot:
    role: Role
    rules: tuple[str, ...]
    rules_json: str
    rules_sha256: str
    created_ns: int
    entries: dict[str, Entry] = field(default_factory=dict)
    profile: str | None = None


@dataclass(frozen=True, slots=True)
class TransferItem:
    entry: Entry
    overwrite: bool
    target_rel_path: str | None = None
    target_path_key: str | None = None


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
