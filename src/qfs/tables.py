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

"""SQLite hash-table persistence with explicit src/dst roles."""

from __future__ import annotations

import json
import os
import sqlite3
import time
import uuid
from collections.abc import Iterable
from pathlib import Path

from qfs import __version__
from qfs.errors import QfsError, RootError, TableError, TableVersionError
from qfs.exclude import ExcludeRules
from qfs.i18n import tr
from qfs.fs import (
    api_path,
    atomic_replace,
    ensure_state_subdir,
    fsync_path,
    make_path_key,
    state_dir,
    validate_rel_path,
)
from qfs.models import Entry, EntryKind, HashSnapshot, Role
from qfs.pathprofiles import PathProfile, default_profile, resolve_profile

SCHEMA_VERSION = 2
_ROLE_FILES = {
    Role.SRC: "hashes-src.sqlite3",
    Role.DST: "hashes-dst.sqlite3",
}

_SCHEMA_SQL = """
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
    digest BLOB,
    ctime_ns INTEGER,
    file_id TEXT
);
"""


def table_path(root: Path, role: Role) -> Path:
    return state_dir(root, create=False) / _ROLE_FILES[role]


def temp_table_path(root: Path) -> Path:
    tmp_dir = ensure_state_subdir(root, "tmp")
    return tmp_dir / f"hashes-{uuid.uuid4().hex}.sqlite3"


def _validate_entry_for_write(
    entry: Entry, profile: PathProfile | None = None
) -> None:
    active_profile = profile or default_profile()
    if isinstance(entry.rel_path, str) and any(
        part.lower() == ".qfs" for part in entry.rel_path.split("/")
    ):
        raise TableError(
            tr("保留路径不得写入哈希表：{path}").format(path=entry.rel_path)
        )
    try:
        validate_rel_path(entry.rel_path, active_profile)
    except RootError as exc:
        raise TableError(str(exc)) from exc
    if entry.path_key != make_path_key(entry.rel_path, active_profile):
        raise TableError(
            tr("路径键与相对路径不一致：{path}").format(path=entry.rel_path)
        )
    if entry.ctime_ns is not None and (
        not isinstance(entry.ctime_ns, int)
        or isinstance(entry.ctime_ns, bool)
    ):
        raise TableError(
            tr("条目指纹无效：{path}").format(path=entry.rel_path)
        )
    if entry.file_id is not None and (
        not isinstance(entry.file_id, str)
        or not entry.file_id
        or len(entry.file_id) > 256
    ):
        raise TableError(
            tr("条目指纹无效：{path}").format(path=entry.rel_path)
        )
    if entry.kind is EntryKind.FILE:
        if entry.size is None or entry.size < 0 or entry.mtime_ns is None:
            raise TableError(
                tr("文件条目不完整：{path}").format(path=entry.rel_path)
            )
        if entry.digest is None or len(entry.digest) != 32:
            raise TableError(
                tr("文件摘要无效：{path}").format(path=entry.rel_path)
            )
    elif entry.kind in (EntryKind.DIR, EntryKind.SPECIAL):
        if entry.digest is not None:
            raise TableError(
                tr("非普通文件不应带有摘要：{path}").format(path=entry.rel_path)
            )
    else:
        raise TableError(
            tr("未知条目类型：{kind}").format(kind=entry.kind)
        )


def _insert_rows(
    conn: sqlite3.Connection,
    entries: Iterable[Entry],
    profile: PathProfile | None = None,
) -> None:
    rows = []
    for entry in entries:
        _validate_entry_for_write(entry, profile)
        rows.append(
            (
                entry.path_key,
                entry.rel_path,
                entry.kind.value,
                entry.size,
                entry.mtime_ns,
                entry.digest,
                entry.ctime_ns,
                entry.file_id,
            )
        )
    conn.executemany(
        "INSERT OR REPLACE INTO entries"
        " (path_key, rel_path, kind, size, mtime_ns, digest, ctime_ns, file_id)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        rows,
    )


def write_snapshot(
    root: Path,
    role: Role,
    rules: ExcludeRules,
    entries: dict[str, Entry],
    *,
    profile: PathProfile | None = None,
) -> int:
    """Atomically replace one role's hash table with a complete snapshot."""
    active_profile = profile or default_profile()
    created_ns = time.time_ns()
    final = table_path(root, role) if _table_file_exists(root, role) else None
    if final is None:
        final = state_dir(root, create=True) / _ROLE_FILES[role]
    tmp = temp_table_path(root)
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(str(tmp))
        conn.execute("PRAGMA journal_mode=DELETE")
        conn.execute("PRAGMA synchronous=FULL")
        conn.executescript(_SCHEMA_SQL)
        meta_rows = [
            ("schema_version", str(SCHEMA_VERSION)),
            ("role", role.value),
            ("qfs_version", __version__),
            ("created_ns", str(created_ns)),
            ("rules_json", rules.canonical_json),
            ("rules_sha256", rules.digest),
            ("path_profile", active_profile.name),
        ]
        conn.executemany("INSERT INTO meta(key, value) VALUES (?, ?)", meta_rows)
        _insert_rows(conn, entries.values(), active_profile)
        conn.commit()
        conn.close()
        conn = None
        fsync_path(tmp)
        atomic_replace(tmp, final)
        return created_ns
    except (sqlite3.Error, OSError, QfsError) as exc:
        if conn is not None:
            conn.close()
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        if isinstance(exc, QfsError):
            raise
        raise TableError(
            tr("写入哈希表失败：{exc}").format(exc=exc)
        ) from exc


def table_exists(root: Path, role: Role) -> bool:
    """Return whether the role table exists, without creating any directory."""
    return _table_file_exists(root, role)


def _table_file_exists(root: Path, role: Role) -> bool:
    try:
        return table_path(root, role).is_file()
    except RootError:
        return False


def load_snapshot(root: Path, role: Role, *, hint: str | None = None) -> HashSnapshot:
    path = table_path(root, role)
    if not path.exists():
        message = tr("缺少 {role} 角色哈希表：{path}").format(
            role=role.value, path=path
        )
        if hint:
            message += tr("；{hint}").format(hint=hint)
        raise TableError(message)
    if path.is_symlink():
        raise TableError(
            tr("哈希表不能是符号链接：{path}").format(path=path)
        )
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(str(path))
        conn.execute("PRAGMA query_only=ON")
        meta_rows = conn.execute("SELECT key, value FROM meta").fetchall()
        meta = {str(key): str(value) for key, value in meta_rows}
        _check_meta(meta, role)
        rules_json = meta["rules_json"]
        parsed_rules = json.loads(rules_json)
        if not isinstance(parsed_rules, list) or not all(
            isinstance(item, str) for item in parsed_rules
        ):
            raise TableError(tr("rules_json 格式无效。"))
        rules = tuple(parsed_rules)
        canonical = json.dumps(list(rules), ensure_ascii=False, separators=(",", ":"))
        if canonical != rules_json:
            raise TableError(tr("rules_json 不是规范格式。"))
        profile_name = meta.get("path_profile", default_profile().name)
        try:
            profile = resolve_profile(profile_name)
        except ValueError as exc:
            raise TableError(
                tr("不支持的路径规则：{profile}").format(profile=profile_name)
            ) from exc
        import hashlib

        digest = hashlib.sha256(rules_json.encode("utf-8")).hexdigest()
        if digest != meta["rules_sha256"]:
            raise TableError(tr("排除规则校验和不匹配。"))
        created_ns = int(meta["created_ns"])
        entries: dict[str, Entry] = {}
        cursor = conn.execute(
            "SELECT path_key, rel_path, kind, size, mtime_ns, digest,"
            " ctime_ns, file_id FROM entries"
        )
        for (
            path_key,
            rel_path,
            kind_text,
            size,
            mtime_ns,
            digest_blob,
            ctime_ns,
            file_id,
        ) in cursor:
            _validate_rel_path_as_table(rel_path, profile)
            if path_key != make_path_key(rel_path, profile):
                raise TableError(
                    tr("路径键不匹配：{path}").format(path=rel_path)
                )
            if ctime_ns is not None and (
                not isinstance(ctime_ns, int) or isinstance(ctime_ns, bool)
            ):
                raise TableError(
                    tr("条目指纹无效：{path}").format(path=rel_path)
                )
            if file_id is not None and (
                not isinstance(file_id, str)
                or not file_id
                or len(file_id) > 256
            ):
                raise TableError(
                    tr("条目指纹无效：{path}").format(path=rel_path)
                )
            try:
                kind = EntryKind(kind_text)
            except ValueError as exc:
                raise TableError(
                    tr("未知条目类型：{kind}").format(kind=kind_text)
                ) from exc
            if kind is EntryKind.FILE:
                if (
                    not isinstance(size, int)
                    or size < 0
                    or not isinstance(mtime_ns, int)
                    or not isinstance(digest_blob, bytes)
                    or len(digest_blob) != 32
                ):
                    raise TableError(
                        tr("文件条目损坏：{path}").format(path=rel_path)
                    )
                entry = Entry(
                    rel_path=rel_path,
                    path_key=path_key,
                    kind=kind,
                    size=size,
                    mtime_ns=mtime_ns,
                    digest=digest_blob,
                    ctime_ns=ctime_ns,
                    file_id=file_id,
                )
            else:
                if digest_blob is not None:
                    raise TableError(
                        tr("非文件条目带有摘要：{path}").format(path=rel_path)
                    )
                entry = Entry(
                    rel_path=rel_path,
                    path_key=path_key,
                    kind=kind,
                    size=size if isinstance(size, int) else None,
                    mtime_ns=mtime_ns if isinstance(mtime_ns, int) else None,
                    ctime_ns=ctime_ns,
                    file_id=file_id,
                )
            entries[path_key] = entry
        return HashSnapshot(
            role=role,
            rules=rules,
            rules_json=rules_json,
            rules_sha256=meta["rules_sha256"],
            created_ns=created_ns,
            entries=entries,
            profile=profile.name,
        )
    except TableError:
        raise
    except (sqlite3.Error, OSError, ValueError, TypeError) as exc:
        raise TableError(
            tr("读取哈希表失败：{path}：{exc}").format(path=path, exc=exc)
        ) from exc
    finally:
        if conn is not None:
            conn.close()


def _validate_rel_path_as_table(
    rel_path: object, profile: PathProfile | None = None
) -> None:
    if not isinstance(rel_path, str):
        raise TableError(tr("条目相对路径不是字符串。"))
    if any(part.lower() == ".qfs" for part in rel_path.split("/")):
        raise TableError(
            tr("哈希表包含保留路径：{path}").format(path=rel_path)
        )
    try:
        validate_rel_path(rel_path, profile or default_profile())
    except RootError as exc:
        raise TableError(str(exc)) from exc


def _check_meta(meta: dict[str, str], role: Role) -> None:
    required = (
        "schema_version",
        "role",
        "qfs_version",
        "created_ns",
        "rules_json",
        "rules_sha256",
    )
    missing = [key for key in required if key not in meta]
    if missing:
        raise TableError(
            tr("哈希表缺少元数据：{missing}").format(missing=", ".join(missing))
        )
    if meta["schema_version"] != str(SCHEMA_VERSION):
        recorded = meta["schema_version"]
        try:
            recorded_number = int(recorded)
        except ValueError:
            recorded_number = None
        if (
            recorded_number is not None
            and 0 < recorded_number < SCHEMA_VERSION
        ):
            raise TableVersionError(
                tr(
                    "哈希表版本过旧：{version}（当前为 {current}）；"
                    "请先运行 qfs hash 重新建表。"
                ).format(version=recorded, current=SCHEMA_VERSION),
                found=recorded_number,
                current=SCHEMA_VERSION,
            )
        raise TableError(
            tr(
                "不支持的哈希表版本：{version}（当前为 {current}），请重新建表。"
            ).format(version=recorded, current=SCHEMA_VERSION)
        )
    if meta["role"] != role.value:
        raise TableError(
            tr(
                "哈希表角色不符：文件记录为 {recorded}，本次需要 {required}。"
            ).format(recorded=meta["role"], required=role.value)
        )
    try:
        int(meta["created_ns"])
    except ValueError as exc:
        raise TableError(tr("created_ns 无效。")) from exc


def update_snapshot_entries(
    root: Path,
    role: Role,
    *,
    upserts: Iterable[Entry] = (),
    delete_path_keys: Iterable[str] = (),
) -> None:
    """Apply transfer/delete results to an existing destination table."""
    upsert_list = list(upserts)
    delete_list = list(delete_path_keys)
    if not upsert_list and not delete_list:
        return
    path = table_path(root, role)
    if not path.exists():
        raise TableError(
            tr("缺少 {role} 角色哈希表：{path}").format(
                role=role.value, path=path
            )
        )
    if path.is_symlink():
        raise TableError(
            tr("哈希表不能是符号链接：{path}").format(path=path)
        )
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(str(path))
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("BEGIN IMMEDIATE")
        meta_rows = dict(conn.execute("SELECT key, value FROM meta").fetchall())
        _check_meta({str(k): str(v) for k, v in meta_rows.items()}, role)
        profile_name = str(meta_rows.get("path_profile", default_profile().name))
        try:
            profile = resolve_profile(profile_name)
        except ValueError as exc:
            raise TableError(
                tr("不支持的路径规则：{profile}").format(profile=profile_name)
            ) from exc
        conn.executemany(
            "DELETE FROM entries WHERE path_key = ?",
            [(key,) for key in delete_list],
        )
        for entry in upsert_list:
            _validate_entry_for_write(entry, profile)
            conn.execute("DELETE FROM entries WHERE path_key = ?", (entry.path_key,))
        _insert_rows(conn, upsert_list, profile)
        conn.commit()
    except TableError:
        if conn is not None:
            conn.rollback()
        raise
    except (sqlite3.Error, OSError, QfsError) as exc:
        if conn is not None:
            conn.rollback()
        if isinstance(exc, QfsError):
            raise
        raise TableError(
            tr("更新哈希表失败：{exc}").format(exc=exc)
        ) from exc
    finally:
        if conn is not None:
            conn.close()
