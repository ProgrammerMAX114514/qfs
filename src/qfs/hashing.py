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

"""BLAKE3 hashing and incremental hash-table construction."""

from __future__ import annotations

import os
import stat
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

import blake3

from qfs import safeio
from qfs.concurrency import run_jobs, worker_limits
from qfs.errors import (
    CancelledError,
    ScanError,
    TableError,
    TableVersionError,
)
from qfs.exclude import ExcludeRules
from qfs.i18n import tr
from qfs.log import log_event
from qfs.fs import (
    _stat_is_reparse,
    api_path,
    file_fingerprint,
    make_path_key,
    scan_tree,
)
from qfs.models import Entry, EntryKind, HashSnapshot, JobOutcome, Role
from qfs.pathprofiles import default_profile_name
from qfs.tables import (
    load_snapshot,
    table_exists,
    write_snapshot,
)

_READ_CHUNK = 1024 * 1024
_MMAP_THRESHOLD = 8 * 1024 * 1024

if TYPE_CHECKING:
    from qfs.ui import HashProgressUI


class HashProgressSink(Protocol):
    def start(self, total_files: int, total_bytes: int) -> None: ...

    def add_file(self, byte_count: int) -> None: ...

    def stop(self) -> None: ...


def _raise_if_cancelled(cancel_event: threading.Event | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise CancelledError(tr("已取消。"))


def _stat_signature(st: os.stat_result) -> tuple[int, int, int, int]:
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)


def _digest_fd(
    fd: int,
    cancel_event: threading.Event | None = None,
) -> bytes:
    hasher = blake3.blake3()
    while True:
        _raise_if_cancelled(cancel_event)
        chunk = os.read(fd, _READ_CHUNK)
        if not chunk:
            break
        hasher.update(chunk)
    return hasher.digest()


def hash_file_stable(
    path: Path,
    *,
    threads: int = 1,
    cancel_event: threading.Event | None = None,
    root: Path | None = None,
    rel_path: str | None = None,
) -> tuple[bytes, os.stat_result]:
    """Hash a regular file, retrying if its identity or metadata changes.

    The file is opened through safeio (POSIX openat/O_NOFOLLOW, Windows handle
    validation) and hashed from that descriptor, so a concurrent swap to a
    symlink/reparse point is rejected before any bytes from outside are read.
    """
    _ = threads
    raw = api_path(path)
    last_problem = tr("文件在读取期间持续变化")
    for _attempt in range(3):
        _raise_if_cancelled(cancel_event)
        try:
            before = os.lstat(raw)
        except OSError as exc:
            raise ScanError(
                tr("无法读取文件元数据：{exc}").format(exc=exc)
            ) from exc
        if _stat_is_reparse(before) or not stat.S_ISREG(before.st_mode):
            raise ScanError(tr("路径不再是普通文件"))
        try:
            if root is not None and rel_path is not None:
                fd = safeio.open_beneath(
                    root, rel_path, expected=before
                )
            else:
                fd = safeio.open_regular_readonly(path, expected=before)
        except OSError as exc:
            last_problem = tr("读取失败：{exc}").format(exc=exc)
            continue
        try:
            try:
                digest = _digest_fd(fd, cancel_event)
                opened = os.fstat(fd)
            finally:
                os.close(fd)
            after = os.lstat(raw)
        except CancelledError:
            raise
        except OSError as exc:
            last_problem = tr("读取失败：{exc}").format(exc=exc)
            continue
        except (ValueError, RuntimeError) as exc:
            log_event(
                "warning",
                "qfs.hashing",
                "hash_failed",
                path=path,
                exc=exc,
            )
            last_problem = tr("哈希计算失败：{exc}").format(exc=exc)
            continue
        _raise_if_cancelled(cancel_event)
        before_sig = _stat_signature(before)
        if (
            before_sig == _stat_signature(after)
            and before_sig == _stat_signature(opened)
        ):
            return digest, after
        last_problem = tr("文件在计算期间发生变化")
    raise ScanError(last_problem)


@dataclass(slots=True)
class HashTask:
    entry: Entry
    threads: int = 1


@dataclass(slots=True)
class HashBuildResult:
    snapshot: HashSnapshot
    warnings: list[str] = field(default_factory=list)
    cache_hits: int = 0
    hashed_files: int = 0
    hashed_bytes: int = 0


def _load_old_snapshot(
    root: Path, role: Role
) -> tuple[HashSnapshot | None, list[str]]:
    if not table_exists(root, role):
        return None, []
    try:
        return load_snapshot(root, role), []
    except TableVersionError as exc:
        return None, [
            tr(
                "检测到旧版哈希表（版本 {version}），正在重建为版本 {current}。"
            ).format(version=exc.found, current=exc.current)
        ]


def _cache_entry_matches(cached: Entry | None, current: Entry) -> bool:
    if (
        cached is None
        or cached.kind is not EntryKind.FILE
        or current.kind is not EntryKind.FILE
    ):
        return False
    if (
        cached.size != current.size
        or cached.mtime_ns != current.mtime_ns
        or cached.digest is None
        or len(cached.digest) != 32
    ):
        return False
    if current.file_id is not None and cached.file_id is not None:
        if current.ctime_ns is None or cached.ctime_ns is None:
            return False
        return (
            current.ctime_ns == cached.ctime_ns
            and current.file_id == cached.file_id
        )
    return True


def hash_root(
    root: Path,
    role: Role,
    rules: ExcludeRules,
    *,
    rehash: bool = False,
    jobs: int | None = None,
    progress: "HashProgressSink | None" = None,
    cancel_event: threading.Event | None = None,
) -> HashBuildResult:
    """Scan one root and atomically build its role-specific hash table."""
    _raise_if_cancelled(cancel_event)
    old, notices = _load_old_snapshot(root, role)
    scanned = scan_tree(root, rules)
    _raise_if_cancelled(cancel_event)
    if scanned.errors:
        raise ScanError(tr("扫描未能生成完整哈希表。"), scanned.errors)

    entries: dict[str, Entry] = {}
    tasks: list[HashTask] = []
    cache_hits = 0

    for key, entry in scanned.entries.items():
        if entry.kind is not EntryKind.FILE:
            entries[key] = entry
            continue
        cached = old.entries.get(key) if old is not None else None
        if not rehash and _cache_entry_matches(cached, entry):
            entries[key] = Entry(
                rel_path=entry.rel_path,
                path_key=key,
                kind=EntryKind.FILE,
                size=entry.size,
                mtime_ns=entry.mtime_ns,
                digest=cached.digest,
                ctime_ns=entry.ctime_ns,
                file_id=entry.file_id,
            )
            cache_hits += 1
        else:
            entries[key] = entry
            tasks.append(HashTask(entry=entry, threads=1))

    if tasks:
        limits = worker_limits("hash", jobs=jobs)
        single_large = (
            cancel_event is None
            and len(tasks) == 1
            and (tasks[0].entry.size or 0) >= _MMAP_THRESHOLD
        )
        if single_large:
            tasks[0].threads = min(4, limits.logical_cpus)

        def do_hash(task: HashTask) -> Entry:
            _raise_if_cancelled(cancel_event)
            digest, st = hash_file_stable(
                root.joinpath(*task.entry.rel_path.split("/")),
                threads=task.threads,
                cancel_event=cancel_event,
                root=root,
                rel_path=task.entry.rel_path,
            )
            _raise_if_cancelled(cancel_event)
            if progress is not None:
                progress.add_file(st.st_size)
            ctime_ns, file_id = file_fingerprint(st)
            return Entry(
                rel_path=task.entry.rel_path,
                path_key=task.entry.path_key,
                kind=EntryKind.FILE,
                size=st.st_size,
                mtime_ns=st.st_mtime_ns,
                digest=digest,
                ctime_ns=ctime_ns,
                file_id=file_id,
            )

        def weight(task: object) -> int:
            if isinstance(task, HashTask):
                return max(1, task.entry.size or 1)
            return 1

        if progress is not None:
            progress.start(
                len(tasks),
                sum(max(0, task.entry.size or 0) for task in tasks),
            )
        try:
            outcomes = run_jobs(
                tasks,
                do_hash,
                maximum=limits.maximum,
                initial=limits.initial,
                job_weight=weight,
                cancel_event=cancel_event,
            )
        finally:
            if progress is not None:
                progress.stop()
        errors: list[str] = []
        hashed_bytes = 0
        hashed_files = 0
        for outcome in outcomes:
            task = outcome.item
            if not isinstance(task, HashTask):
                continue
            if outcome.error is not None:
                if isinstance(outcome.error, CancelledError):
                    raise outcome.error
                errors.append(f"{task.entry.rel_path}: {outcome.error}")
                continue
            result = outcome.value
            if not isinstance(result, Entry):
                errors.append(
                    tr("{path}: 哈希结果类型异常").format(
                        path=task.entry.rel_path
                    )
                )
                continue
            entries[result.path_key] = result
            hashed_files += 1
            hashed_bytes += result.size or 0
        _raise_if_cancelled(cancel_event)
        if errors:
            raise ScanError(tr("哈希计算未能生成完整哈希表。"), errors)
    else:
        hashed_bytes = 0
        hashed_files = 0

    created_ns = write_snapshot(root, role, rules, entries)
    snapshot = HashSnapshot(
        role=role,
        rules=rules.patterns,
        rules_json=rules.canonical_json,
        rules_sha256=rules.digest,
        created_ns=created_ns,
        entries=entries,
        profile=default_profile_name(),
    )
    return HashBuildResult(
        snapshot=snapshot,
        warnings=[*notices, *scanned.warnings],
        cache_hits=cache_hits,
        hashed_files=hashed_files,
        hashed_bytes=hashed_bytes,
    )
