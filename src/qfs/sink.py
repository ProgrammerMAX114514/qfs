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

"""Shared local file receiver used by local and remote sync transports."""

from __future__ import annotations

import json
import os
import stat
import threading
import time
from collections.abc import Callable
from pathlib import Path

import blake3

from qfs import safeio
from qfs.errors import CancelledError, RootError, TransferError
from qfs.fs import (
    _stat_is_reparse,
    api_path,
    atomic_replace,
    ensure_safe_parents,
    ensure_state_subdir,
    file_fingerprint,
    fs_join,
    fsync_path,
)
from qfs.i18n import tr
from qfs.models import Entry, EntryKind, TransferItem

RESUME_VERSION = 1
COPY_CHUNK = 1 * 1024 * 1024
CHECKPOINT_BYTES = 32 * 1024 * 1024
CHECKPOINT_SECONDS = 2.0


class PermanentTransferError(TransferError):
    """A failure that retrying the same job cannot fix."""


class PrefixValidationError(TransferError):
    """The saved partial prefix could not be verified and must restart."""


class DigestMismatchError(TransferError):
    """The received bytes did not match the planned BLAKE3 digest."""


def job_key_for(entry: Entry) -> str:
    if entry.digest is None or entry.size is None:
        raise TransferError(
            tr("传输条目缺少摘要或大小：{path}").format(path=entry.rel_path)
        )
    material = (
        "qfs-transfer-v1\0"
        f"{entry.path_key}\0{entry.digest.hex()}\0{entry.size}"
    ).encode("utf-8")
    return blake3.blake3(material).hexdigest()[:32]


def _write_all(handle, data: bytes) -> None:
    view = memoryview(data)
    total = 0
    while total < len(view):
        written = handle.write(view[total:])
        if written is None or written <= 0:
            raise OSError(tr("写入未取得进展"))
        total += written


def _write_resume_state(
    meta_path: Path,
    *,
    job_key: str,
    entry: Entry,
    committed: int,
) -> None:
    payload = {
        "version": RESUME_VERSION,
        "job_key": job_key,
        "path_key": entry.path_key,
        "rel_path": entry.rel_path,
        "digest": entry.digest.hex() if entry.digest is not None else "",
        "size": entry.size,
        "committed": committed,
    }
    tmp = meta_path.with_name(meta_path.name + ".tmp")
    with open(api_path(tmp), "w", encoding="utf-8", newline="\n") as handle:
        json.dump(payload, handle, ensure_ascii=False, separators=(",", ":"))
        handle.flush()
        os.fsync(handle.fileno())
    fsync_path(tmp)
    atomic_replace(tmp, meta_path)


def _stat_if_regular(path: Path) -> os.stat_result | None:
    try:
        st = os.lstat(api_path(path))
    except FileNotFoundError:
        return None
    if _stat_is_reparse(st) or not stat.S_ISREG(st.st_mode):
        return None
    return st


def valid_committed(
    meta_path: Path, part_path: Path, job_key: str, entry: Entry
) -> int | None:
    meta_st = _stat_if_regular(meta_path)
    part_st = _stat_if_regular(part_path)
    if meta_st is None or part_st is None:
        return None
    if meta_st.st_size > 64 * 1024:
        return None
    try:
        fd = safeio.open_regular_readonly(meta_path, expected=meta_st)
        try:
            raw = safeio.read_all_fd(fd)
        finally:
            os.close(fd)
        data = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError, UnicodeError):
        return None
    if not isinstance(data, dict):
        return None
    if data.get("version") != RESUME_VERSION:
        return None
    if data.get("job_key") != job_key:
        return None
    if data.get("path_key") != entry.path_key:
        return None
    if data.get("rel_path") != entry.rel_path:
        return None
    if data.get("digest") != (entry.digest.hex() if entry.digest else ""):
        return None
    if data.get("size") != entry.size:
        return None
    committed = data.get("committed")
    if not isinstance(committed, int) or isinstance(committed, bool):
        return None
    if entry.size is None or committed < 0 or committed > entry.size:
        return None
    return committed


def remove_qfs_file(path: Path) -> None:
    raw = api_path(path)
    try:
        st = os.lstat(raw)
    except FileNotFoundError:
        return
    if _stat_is_reparse(st) or stat.S_ISDIR(st.st_mode):
        raise PermanentTransferError(
            tr("续传状态路径不是普通文件：{path}").format(path=path)
        )
    try:
        os.unlink(raw)
    except FileNotFoundError:
        pass


def discard_resume(part_path: Path, meta_path: Path) -> None:
    remove_qfs_file(meta_path)
    remove_qfs_file(part_path)
    tmp = meta_path.with_name(meta_path.name + ".tmp")
    try:
        remove_qfs_file(tmp)
    except PermanentTransferError:
        pass


def _truncate_part(
    part_path: Path, length: int, *, expected: os.stat_result | None = None
) -> None:
    fd = safeio.open_regular_update(part_path, expected=expected)
    try:
        os.ftruncate(fd, length)
        os.fsync(fd)
    finally:
        os.close(fd)


def _hash_part_prefix(
    part_path: Path,
    length: int,
    checkpoint: Callable[[], None] | None = None,
    *,
    expected: os.stat_result | None = None,
) -> blake3.blake3 | None:
    hasher = blake3.blake3()
    remaining = length
    try:
        fd = safeio.open_regular_readonly(part_path, expected=expected)
        try:
            while remaining > 0:
                if checkpoint is not None:
                    checkpoint()
                chunk = os.read(fd, min(COPY_CHUNK, remaining))
                if not chunk:
                    return None
                hasher.update(chunk)
                remaining -= len(chunk)
        finally:
            os.close(fd)
    except TransferError:
        raise
    except OSError:
        return None
    return hasher


def _is_job_artifact(name: str) -> bool:
    for suffix in (".json.tmp", ".part", ".json"):
        if name.endswith(suffix):
            stem = name[: -len(suffix)]
            return len(stem) == 32 and all(
                ch in "0123456789abcdef" for ch in stem
            )
    return False


def cleanup_orphan_partials(
    dst_root: Path,
    active_job_keys: set[str],
    *,
    cancel_event: threading.Event | None = None,
) -> list[str]:
    """Remove qfs-owned partial artifacts that no pending job references."""
    if cancel_event is not None and cancel_event.is_set():
        raise CancelledError(tr("已取消。"))
    try:
        partial_dir = ensure_state_subdir(dst_root, "partial")
    except RootError:
        return []
    removed: list[str] = []
    try:
        with os.scandir(api_path(partial_dir)) as iterator:
            names = sorted(entry.name for entry in iterator)
    except OSError:
        return removed
    for name in names:
        if cancel_event is not None and cancel_event.is_set():
            raise CancelledError(tr("已取消。"))
        if not _is_job_artifact(name):
            continue
        stem = name.split(".", 1)[0]
        if stem in active_job_keys:
            continue
        path = partial_dir / name
        raw = api_path(path)
        try:
            st = os.lstat(raw)
            if _stat_is_reparse(st) or stat.S_ISDIR(st.st_mode):
                continue
            os.unlink(raw)
            removed.append(name)
        except OSError:
            continue
    return removed


class LocalFileSink:
    """Receive one planned file into a destination root with checkpoints."""

    def __init__(
        self,
        dst_root: Path,
        item: TransferItem,
        *,
        resume: bool = True,
        checkpoint: Callable[[], None] | None = None,
        checkpoint_bytes: int | None = None,
        checkpoint_seconds: float | None = None,
    ) -> None:
        self.dst_root = dst_root
        self.item = item
        self.entry = item.entry
        self.target_rel = item.target_rel_path or self.entry.rel_path
        self.target_key = item.target_path_key or self.entry.path_key
        self.resume = bool(resume)
        self._checkpoint_cb = checkpoint
        self._checkpoint_bytes = max(
            1,
            int(CHECKPOINT_BYTES if checkpoint_bytes is None else checkpoint_bytes),
        )
        self._checkpoint_seconds = max(
            0.001,
            float(
                CHECKPOINT_SECONDS
                if checkpoint_seconds is None
                else checkpoint_seconds
            ),
        )
        self._entry_valid()
        ensure_safe_parents(dst_root, self.target_rel)
        self.target = fs_join(dst_root, self.target_rel)
        self.parent = self.target.parent
        self.parent_st = self._check_parent()
        self.partial_dir = ensure_state_subdir(dst_root, "partial")
        self.job_key = job_key_for(self.entry)
        self.part_path = self.partial_dir / f"{self.job_key}.part"
        self.meta_path = self.partial_dir / f"{self.job_key}.json"
        self.committed = 0
        self.prefix_committed = 0
        self._since_checkpoint = 0
        self._last_checkpoint = time.monotonic()
        self._handle = None
        self._closed = False
        self._digest = self.entry.digest

    def _entry_valid(self) -> None:
        entry = self.entry
        if (
            entry.kind is not EntryKind.FILE
            or entry.digest is None
            or entry.size is None
            or entry.mtime_ns is None
        ):
            raise PermanentTransferError(
                tr("无效的传输条目：{path}").format(path=entry.rel_path)
            )

    def _check_parent(self) -> os.stat_result:
        try:
            st = os.lstat(api_path(self.parent))
        except FileNotFoundError as exc:
            raise PermanentTransferError(
                tr("目标父目录不存在：{path}").format(path=self.parent)
            ) from exc
        if _stat_is_reparse(st) or not stat.S_ISDIR(st.st_mode):
            raise PermanentTransferError(
                tr("目标父路径不是真实目录：{path}").format(path=self.parent)
            )
        return st

    def prepare(self) -> int:
        """Validate resume state and open the partial file for appending."""
        if not self.resume:
            discard_resume(self.part_path, self.meta_path)
        committed = (
            valid_committed(
                self.meta_path, self.part_path, self.job_key, self.entry
            )
            if self.resume
            else None
        )
        if committed is None:
            discard_resume(self.part_path, self.meta_path)
            committed = 0
        else:
            part_st = _stat_if_regular(self.part_path)
            if part_st is None or part_st.st_size < committed:
                discard_resume(self.part_path, self.meta_path)
                committed = 0
            elif part_st.st_size > committed:
                _truncate_part(self.part_path, committed, expected=part_st)

        self.prefix_committed = committed
        if committed > 0:
            hasher = _hash_part_prefix(
                self.part_path,
                committed,
                self._checkpoint_cb,
                expected=part_st,
            )
            if hasher is None:
                discard_resume(self.part_path, self.meta_path)
                raise PrefixValidationError(
                    tr("续传前缀校验失败：{path}").format(
                        path=self.entry.rel_path
                    )
                )
        else:
            hasher = blake3.blake3()
        self._hasher = hasher
        self.committed = committed
        self._handle = open(
            api_path(self.part_path),
            "ab" if committed else "wb",
            buffering=0,
        )
        self._since_checkpoint = 0
        self._last_checkpoint = time.monotonic()
        return committed

    @property
    def digest(self) -> blake3.blake3:
        return self._hasher

    def write_chunk(self, chunk: bytes) -> int:
        if self._handle is None:
            raise TransferError(tr("接收器尚未准备。"))
        _write_all(self._handle, chunk)
        self._hasher.update(chunk)
        size = len(chunk)
        self.committed += size
        self._since_checkpoint += size
        return self.committed

    def maybe_checkpoint(self, now: float | None = None) -> bool:
        if self._handle is None:
            return False
        current = time.monotonic() if now is None else now
        if self._since_checkpoint >= self._checkpoint_bytes or (
            self._since_checkpoint > 0
            and current - self._last_checkpoint >= self._checkpoint_seconds
        ):
            self.checkpoint(force=True, now=current)
            return True
        return False

    def checkpoint(
        self, *, force: bool = False, now: float | None = None
    ) -> None:
        if self._handle is None:
            return
        if not force and self._since_checkpoint <= 0:
            return
        os.fsync(self._handle.fileno())
        _write_resume_state(
            self.meta_path,
            job_key=self.job_key,
            entry=self.entry,
            committed=self.committed,
        )
        self._since_checkpoint = 0
        self._last_checkpoint = (
            time.monotonic() if now is None else now
        )

    def close_handle(self) -> None:
        if self._handle is not None:
            try:
                self._handle.close()
            finally:
                self._handle = None

    def finish(self) -> Entry:
        """Verify the digest, atomically replace target and return entry."""
        try:
            self.close_handle()
            self._closed = True
            if self.entry.size == 0:
                with open(api_path(self.part_path), "wb", buffering=0):
                    pass
            fsync_path(self.part_path)
            if self.committed > 0:
                _write_resume_state(
                    self.meta_path,
                    job_key=self.job_key,
                    entry=self.entry,
                    committed=self.committed,
                )
            final_digest = self._hasher.digest()
            if final_digest != self._digest:
                discard_resume(self.part_path, self.meta_path)
                raise DigestMismatchError(
                    tr(
                        "复制后的 BLAKE3 与计划不一致（源内容变化或读写异常）：{path}"
                    ).format(path=self.entry.rel_path)
                )
            os.utime(
                api_path(self.part_path),
                ns=(self.entry.mtime_ns, self.entry.mtime_ns),
            )
            try:
                ensure_safe_parents(
                    self.dst_root,
                    self.target_rel,
                    expected_parent=self.parent_st,
                )
            except RootError as exc:
                raise PermanentTransferError(str(exc)) from exc
            try:
                atomic_replace(self.part_path, self.target)
            except OSError as exc:
                raise TransferError(
                    tr("无法替换目标文件：{exc}").format(exc=exc)
                ) from exc
            try:
                remove_qfs_file(self.meta_path)
            except (OSError, TransferError):
                pass
            ctime_ns: int | None = None
            file_id: str | None = None
            try:
                ctime_ns, file_id = file_fingerprint(
                    os.lstat(api_path(self.target))
                )
            except OSError:
                pass
            return Entry(
                rel_path=self.target_rel,
                path_key=self.target_key,
                kind=EntryKind.FILE,
                size=self.entry.size,
                mtime_ns=self.entry.mtime_ns,
                digest=self._digest,
                ctime_ns=ctime_ns,
                file_id=file_id,
            )
        except BaseException:
            self.close_handle()
            raise

    def abort(self) -> None:
        """Close the partial handle without removing saved checkpoints."""
        self.close_handle()

    def discard(self) -> None:
        self.close_handle()
        discard_resume(self.part_path, self.meta_path)

    def saved_committed(self) -> int:
        return valid_committed(
            self.meta_path, self.part_path, self.job_key, self.entry
        ) or 0


def saved_bytes_for_item(dst_root: Path, item: TransferItem) -> int:
    """Read a validated resume offset without creating a receiver."""
    entry = item.entry
    try:
        partial_dir = ensure_state_subdir(dst_root, "partial")
        key = job_key_for(entry)
        committed = valid_committed(
            partial_dir / f"{key}.json",
            partial_dir / f"{key}.part",
            key,
            entry,
        )
    except (OSError, TransferError, RootError):
        return 0
    return committed or 0
