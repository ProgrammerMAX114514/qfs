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

"""Persistent agent execution records under ``<root>/.qfs/executions``."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import time
from pathlib import Path

from qfs.fs import api_path, ensure_state_subdir
from qfs.models import Entry, EntryKind

_RECORD_NAME = re.compile(r"^[0-9a-f]{16,32}\.sqlite3$")
_BATCH_ENTRIES = 32
_BATCH_SECONDS = 1.0


def executions_dir(root: Path, *, create: bool = False) -> Path:
    return ensure_state_subdir(root, "executions") if create else root / ".qfs" / "executions"


def _record_files(root: Path) -> list[Path]:
    directory = executions_dir(root)
    try:
        names = sorted(os.listdir(api_path(directory)))
    except OSError:
        return []
    result: list[Path] = []
    for name in names:
        if _RECORD_NAME.match(name):
            result.append(directory / name)
        elif name.endswith(".sqlite3-journal") or name.endswith(
            ".sqlite3-wal"
        ) or name.endswith(".sqlite3-shm"):
            # Stray SQLite sidecar files are removed together with their db.
            stem = name.split(".sqlite3", 1)[0] + ".sqlite3"
            if _RECORD_NAME.match(stem):
                result.append(directory / name)
    return result


def _record_status(path: Path) -> str | None:
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2.0)
        row = conn.execute(
            "SELECT value FROM meta WHERE key = 'status'"
        ).fetchone()
        return str(row[0]) if row else None
    except sqlite3.Error:
        return None
    finally:
        if conn is not None:
            conn.close()


def unfinished_records(root: Path) -> int:
    """Count execution records that were not cleaned after success."""
    count = 0
    for path in _record_files(root):
        if not path.name.endswith(".sqlite3"):
            continue
        status = _record_status(path)
        if status != "completed":
            count += 1
    return count


def clear_unfinished_records(root: Path) -> int:
    """Remove stale records after a fresh (non-reuse) execution starts."""
    removed = 0
    for path in _record_files(root):
        try:
            os.unlink(api_path(path))
            removed += 1
        except OSError:
            continue
    return removed


class ExecutionRecord:
    def __init__(
        self,
        root: Path,
        exec_id: str,
        *,
        plan_digest: str,
        baseline_digest: str,
    ) -> None:
        directory = executions_dir(root, create=True)
        self.path = directory / f"{exec_id}.sqlite3"
        self._conn = sqlite3.connect(
            str(api_path(self.path)),
            timeout=5.0,
            isolation_level=None,
        )
        self._conn.execute("PRAGMA synchronous=FULL")
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL)"
        )
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS completed("
            "job_key TEXT PRIMARY KEY, rel_path TEXT NOT NULL, data TEXT NOT NULL)"
        )
        now = str(time.time_ns())
        self._conn.execute("BEGIN IMMEDIATE")
        self._conn.executemany(
            "INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
            [
                ("exec_id", exec_id),
                ("status", "running"),
                ("plan_digest", plan_digest),
                ("baseline_digest", baseline_digest),
                ("created_ns", now),
                ("updated_ns", now),
            ],
        )
        self._conn.execute("COMMIT")
        self._pending: list[tuple[str, str, str]] = []
        self._last_flush = time.monotonic()
        self._closed = False

    def set_meta(self, values: dict[str, str]) -> None:
        if self._closed:
            return
        values = dict(values)
        values["updated_ns"] = str(time.time_ns())
        try:
            self._conn.execute("BEGIN IMMEDIATE")
            self._conn.executemany(
                "INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
                list(values.items()),
            )
            self._conn.execute("COMMIT")
        except sqlite3.Error:
            try:
                self._conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass

    def add_completed(self, job_key: str, entry: Entry) -> None:
        if self._closed:
            return
        payload = {
            "rel_path": entry.rel_path,
            "path_key": entry.path_key,
            "kind": entry.kind.value,
            "size": entry.size,
            "mtime_ns": entry.mtime_ns,
            "digest": entry.digest.hex() if entry.digest is not None else "",
        }
        self._pending.append(
            (job_key, entry.rel_path, json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
        )
        self.maybe_flush()

    def maybe_flush(self, *, force: bool = False) -> None:
        if self._closed:
            return
        now = time.monotonic()
        if not force:
            if len(self._pending) < _BATCH_ENTRIES and (
                now - self._last_flush < _BATCH_SECONDS
            ):
                return
        if self._pending:
            try:
                self._conn.execute("BEGIN IMMEDIATE")
                self._conn.executemany(
                    "INSERT OR REPLACE INTO completed(job_key, rel_path, data) VALUES (?, ?, ?)",
                    self._pending,
                )
                self._conn.execute(
                    "INSERT OR REPLACE INTO meta(key, value) VALUES ('updated_ns', ?)",
                    (str(time.time_ns()),),
                )
                self._conn.execute("COMMIT")
                self._pending.clear()
            except sqlite3.Error:
                try:
                    self._conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
        self._last_flush = now

    def close(self) -> None:
        if self._closed:
            return
        self.maybe_flush(force=True)
        self._closed = True
        try:
            self._conn.close()
        except sqlite3.Error:
            pass

    def remove(self) -> None:
        self.close()
        try:
            os.unlink(api_path(self.path))
        except OSError:
            pass
        for suffix in ("-journal", "-wal", "-shm"):
            sidecar = Path(str(self.path) + suffix)
            try:
                os.unlink(api_path(sidecar))
            except OSError:
                pass

    def completed_count(self) -> int:
        try:
            row = self._conn.execute(
                "SELECT COUNT(*) FROM completed"
            ).fetchone()
            return int(row[0]) if row else 0
        except sqlite3.Error:
            return 0
