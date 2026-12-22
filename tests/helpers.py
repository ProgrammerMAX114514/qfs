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

from __future__ import annotations

from pathlib import Path

import blake3

from qfs.exclude import ExcludeRules
from qfs.fs import make_path_key
from qfs.models import Entry, EntryKind, HashSnapshot, Role, TransferItem


def entry(
    rel_path: str,
    *,
    kind: EntryKind = EntryKind.FILE,
    data: bytes = b"",
    mtime_ns: int = 1_000_000_000,
    digest: bytes | None = None,
) -> Entry:
    key = make_path_key(rel_path)
    if kind is EntryKind.FILE:
        return Entry(
            rel_path=rel_path,
            path_key=key,
            kind=kind,
            size=len(data),
            mtime_ns=mtime_ns,
            digest=digest if digest is not None else blake3.blake3(data).digest(),
        )
    return Entry(rel_path=rel_path, path_key=key, kind=kind, mtime_ns=mtime_ns)


def snapshot(
    role: Role,
    rules: ExcludeRules,
    entries: list[Entry],
    *,
    created_ns: int = 1,
) -> HashSnapshot:
    return HashSnapshot(
        role=role,
        rules=rules.patterns,
        rules_json=rules.canonical_json,
        rules_sha256=rules.digest,
        created_ns=created_ns,
        entries={item.path_key: item for item in entries},
    )


def transfer_item(rel_path: str, data: bytes, mtime_ns: int = 1_000_000_000) -> TransferItem:
    return TransferItem(
        entry=entry(rel_path, data=data, mtime_ns=mtime_ns),
        overwrite=True,
    )


def write_file(root: Path, rel_path: str, data: bytes, mtime_ns: int | None = None) -> Path:
    path = root / rel_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    if mtime_ns is not None:
        import os

        os.utime(path, ns=(mtime_ns, mtime_ns))
    return path
