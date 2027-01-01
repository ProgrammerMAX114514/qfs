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

import sqlite3
from pathlib import Path

import blake3

from qfs.exclude import ExcludeRules
from qfs.fs import make_path_key
from qfs.models import Entry, EntryKind, HashSnapshot, Role, TransferItem
from qfs.pathprofiles import default_profile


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


def write_v1_table(
    root: Path,
    role: Role,
    entries: list[Entry],
    *,
    rules: ExcludeRules | None = None,
) -> Path:
    """Write a legacy schema-v1 table for rebuild/error compatibility tests."""
    active_rules = rules or ExcludeRules(())
    state = root / ".qfs"
    state.mkdir(parents=True, exist_ok=True)
    path = state / f"hashes-{role.value}.sqlite3"
    conn = sqlite3.connect(str(path))
    try:
        conn.executescript(
            """
            CREATE TABLE meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE entries (
                path_key TEXT PRIMARY KEY,
                rel_path TEXT NOT NULL UNIQUE,
                kind TEXT NOT NULL CHECK (kind IN ('file', 'dir', 'special')),
                size INTEGER,
                mtime_ns INTEGER,
                digest BLOB
            );
            """
        )
        meta_rows = [
            ("schema_version", "1"),
            ("role", role.value),
            ("qfs_version", "0.1.0b2"),
            ("created_ns", "1"),
            ("rules_json", active_rules.canonical_json),
            ("rules_sha256", active_rules.digest),
            ("path_profile", default_profile().name),
        ]
        conn.executemany(
            "INSERT INTO meta(key, value) VALUES (?, ?)", meta_rows
        )
        conn.executemany(
            "INSERT INTO entries"
            " (path_key, rel_path, kind, size, mtime_ns, digest)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            [
                (
                    item.path_key,
                    item.rel_path,
                    item.kind.value,
                    item.size,
                    item.mtime_ns,
                    item.digest,
                )
                for item in entries
            ],
        )
        conn.commit()
    finally:
        conn.close()
    return path
