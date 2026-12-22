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

"""Verified atomic transfer with checkpointed resume."""

from __future__ import annotations

import json
import os
import random
import stat
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING

import blake3

from qfs.errors import (
    CancelledError,
    RootError,
    SourceChangedError,
    TransferError,
)
from qfs.fs import (
    _stat_is_reparse,
    api_path,
    atomic_replace,
    ensure_safe_parents,
    ensure_state_subdir,
    fs_join,
    fsync_path,
    lstat_entry,
)
from qfs.i18n import tr
from qfs.models import Entry, EntryKind, TransferItem

if TYPE_CHECKING:
    from qfs.control import TransferControl

RESUME_VERSION = 1
COPY_CHUNK = 1 * 1024 * 1024
CHECKPOINT_BYTES = 32 * 1024 * 1024
CHECKPOINT_SECONDS = 2.0


def _checkpoint(
    control: "TransferControl | None",
    cancel_event: threading.Event | None,
) -> None:
    if control is not None:
        control.checkpoint()
    elif cancel_event is not None and cancel_event.is_set():
        raise CancelledError(tr("已取消。"))


def _set_progress(
    control: "TransferControl | None",
    token: int | None,
    done: int,
    written_delta: int = 0,
) -> None:
    if control is not None and token is not None:
        control.set_progress(token, done, written_delta)


class PermanentTransferError(TransferError):
    """A failure that retrying the same job cannot fix."""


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


def _valid_committed(meta_path: Path, part_path: Path, job_key: str, entry: Entry) -> int | None:
    meta_st = _stat_if_regular(meta_path)
    part_st = _stat_if_regular(part_path)
    if meta_st is None or part_st is None:
        return None
    if meta_st.st_size > 64 * 1024:
        return None
    try:
        with open(api_path(meta_path), "r", encoding="utf-8") as handle:
            data = json.load(handle)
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


def _remove_qfs_file(path: Path) -> None:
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


def _discard_resume(part_path: Path, meta_path: Path) -> None:
    _remove_qfs_file(meta_path)
    _remove_qfs_file(part_path)
    tmp = meta_path.with_name(meta_path.name + ".tmp")
    try:
        _remove_qfs_file(tmp)
    except PermanentTransferError:
        pass


def _truncate_part(part_path: Path, length: int) -> None:
    flags = os.O_RDWR
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    fd = os.open(api_path(part_path), flags)
    try:
        os.ftruncate(fd, length)
        os.fsync(fd)
    finally:
        os.close(fd)


def _hash_part_prefix(
    part_path: Path,
    length: int,
    control: "TransferControl | None" = None,
    cancel_event: threading.Event | None = None,
) -> blake3.blake3 | None:
    hasher = blake3.blake3()
    remaining = length
    try:
        with open(api_path(part_path), "rb", buffering=0) as handle:
            while remaining > 0:
                _checkpoint(control, cancel_event)
                chunk = handle.read(min(COPY_CHUNK, remaining))
                if not chunk:
                    return None
                hasher.update(chunk)
                remaining -= len(chunk)
    except CancelledError:
        raise
    except OSError:
        return None
    return hasher


def _transfer_once(
    src_root: Path,
    dst_root: Path,
    item: TransferItem,
    *,
    resume: bool,
    cancel_event: threading.Event | None,
    allow_restart: bool,
    control: "TransferControl | None" = None,
    token: int | None = None,
) -> Entry:
    entry = item.entry
    if (
        entry.kind is not EntryKind.FILE
        or entry.digest is None
        or entry.size is None
        or entry.mtime_ns is None
    ):
        raise PermanentTransferError(
            tr("无效的传输条目：{path}").format(path=entry.rel_path)
        )

    try:
        ensure_safe_parents(dst_root, entry.rel_path)
    except RootError as exc:
        raise PermanentTransferError(str(exc)) from exc

    target = fs_join(dst_root, entry.rel_path)
    parent_raw = api_path(target.parent)
    try:
        parent_st = os.lstat(parent_raw)
    except FileNotFoundError as exc:
        raise PermanentTransferError(
            tr("目标父目录不存在：{path}").format(path=target.parent)
        ) from exc
    if _stat_is_reparse(parent_st) or not stat.S_ISDIR(parent_st.st_mode):
        raise PermanentTransferError(
            tr("目标父路径不是真实目录：{path}").format(path=target.parent)
        )

    src_path = fs_join(src_root, entry.rel_path)
    try:
        src_st = os.lstat(api_path(src_path))
    except FileNotFoundError as exc:
        raise SourceChangedError(
            tr("源文件已不存在：{path}").format(path=entry.rel_path)
        ) from exc
    if _stat_is_reparse(src_st) or not stat.S_ISREG(src_st.st_mode):
        raise SourceChangedError(
            tr("源路径不再是普通文件：{path}").format(path=entry.rel_path)
        )
    if src_st.st_size != entry.size:
        raise SourceChangedError(
            tr("源文件大小已变化：{path}").format(path=entry.rel_path)
        )

    partial_dir = ensure_state_subdir(dst_root, "partial")
    job_key = job_key_for(entry)
    part_path = partial_dir / f"{job_key}.part"
    meta_path = partial_dir / f"{job_key}.json"

    if not resume:
        _discard_resume(part_path, meta_path)

    committed = (
        _valid_committed(meta_path, part_path, job_key, entry)
        if resume
        else None
    )
    if committed is None:
        _discard_resume(part_path, meta_path)
        committed = 0
    else:
        part_st = _stat_if_regular(part_path)
        if part_st is None or part_st.st_size < committed:
            _discard_resume(part_path, meta_path)
            committed = 0
        elif part_st.st_size > committed:
            _truncate_part(part_path, committed)

    prefix_committed = committed
    if committed > 0:
        hasher = _hash_part_prefix(
            part_path,
            committed,
            control=control,
            cancel_event=cancel_event,
        )
        if hasher is None:
            _discard_resume(part_path, meta_path)
            committed = 0
            prefix_committed = 0
            if not allow_restart:
                raise TransferError(
                    tr("续传前缀校验失败：{path}").format(path=entry.rel_path)
                )
            return _transfer_once(
                src_root,
                dst_root,
                item,
                resume=False,
                cancel_event=cancel_event,
                allow_restart=False,
                control=control,
                token=token,
            )
    else:
        hasher = blake3.blake3()

    _set_progress(control, token, committed)
    _checkpoint(control, cancel_event)

    remaining = entry.size - committed
    if remaining > 0:
        try:
            src_handle = open(api_path(src_path), "rb", buffering=0)
        except OSError as exc:
            raise TransferError(
                tr("无法打开源文件：{exc}").format(exc=exc)
            ) from exc
        try:
            src_handle.seek(committed)
            with open(api_path(part_path), "ab" if committed else "wb", buffering=0) as out:
                since_checkpoint = 0
                last_checkpoint = time.monotonic()
                while remaining > 0:
                    _checkpoint(control, cancel_event)
                    chunk = src_handle.read(min(COPY_CHUNK, remaining))
                    if not chunk:
                        raise SourceChangedError(
                            tr("源文件在读取时缩短：{path}").format(
                                path=entry.rel_path
                            )
                        )
                    if control is not None:
                        control.acquire_rate(len(chunk))
                    _checkpoint(control, cancel_event)
                    _write_all(out, chunk)
                    hasher.update(chunk)
                    committed += len(chunk)
                    remaining -= len(chunk)
                    since_checkpoint += len(chunk)
                    _set_progress(control, token, committed, len(chunk))
                    now = time.monotonic()
                    should_checkpoint = since_checkpoint >= CHECKPOINT_BYTES or (
                        since_checkpoint > 0
                        and now - last_checkpoint >= CHECKPOINT_SECONDS
                    )
                    if should_checkpoint:
                        os.fsync(out.fileno())
                        _write_resume_state(
                            meta_path,
                            job_key=job_key,
                            entry=entry,
                            committed=committed,
                        )
                        since_checkpoint = 0
                        last_checkpoint = now
        finally:
            src_handle.close()

    if entry.size == 0:
        with open(api_path(part_path), "wb", buffering=0):
            pass

    _checkpoint(control, cancel_event)
    fsync_path(part_path)
    if committed > 0:
        _write_resume_state(
            meta_path,
            job_key=job_key,
            entry=entry,
            committed=committed,
        )

    final_digest = hasher.digest()
    if final_digest != entry.digest:
        _discard_resume(part_path, meta_path)
        if prefix_committed > 0 and allow_restart:
            return _transfer_once(
                src_root,
                dst_root,
                item,
                resume=False,
                cancel_event=cancel_event,
                allow_restart=False,
                control=control,
                token=token,
            )
        raise SourceChangedError(
            tr(
                "复制后的 BLAKE3 与计划不一致（源内容变化或读写异常）：{path}"
            ).format(path=entry.rel_path)
        )

    _checkpoint(control, cancel_event)
    os.utime(
        api_path(part_path),
        ns=(entry.mtime_ns, entry.mtime_ns),
    )
    try:
        atomic_replace(part_path, target)
    except OSError as exc:
        raise TransferError(
            tr("无法替换目标文件：{exc}").format(exc=exc)
        ) from exc
    try:
        _remove_qfs_file(meta_path)
    except (OSError, TransferError):
        pass
    return Entry(
        rel_path=entry.rel_path,
        path_key=entry.path_key,
        kind=EntryKind.FILE,
        size=entry.size,
        mtime_ns=entry.mtime_ns,
        digest=entry.digest,
    )


def transfer_file(
    src_root: Path,
    dst_root: Path,
    item: TransferItem,
    *,
    resume: bool = True,
    retries: int = 3,
    cancel_event: threading.Event | None = None,
    control: "TransferControl | None" = None,
    token: int | None = None,
) -> Entry:
    """Transfer one file with bounded retries, preserving valid resume state."""
    retries = max(0, retries)
    last_error: BaseException | None = None
    for attempt in range(retries + 1):
        _checkpoint(control, cancel_event)
        try:
            return _transfer_once(
                src_root,
                dst_root,
                item,
                resume=resume,
                cancel_event=cancel_event,
                allow_restart=True,
                control=control,
                token=token,
            )
        except (SourceChangedError, CancelledError, PermanentTransferError):
            raise
        except (OSError, TransferError) as exc:
            last_error = exc
            if attempt >= retries:
                break
            delay = min(2.0, 0.25 * (2**attempt)) + random.uniform(0.0, 0.1)
            if control is not None:
                control.sleep(delay)
            elif cancel_event is not None:
                if cancel_event.wait(delay):
                    raise CancelledError(tr("已取消。")) from exc
            else:
                time.sleep(delay)
    raise TransferError(
        tr("{path}: 重试 {retries} 次后仍失败：{error}").format(
            path=item.entry.rel_path,
            retries=retries,
            error=last_error,
        )
    )


def _is_job_artifact(name: str) -> bool:
    for suffix in (".json.tmp", ".part", ".json"):
        if name.endswith(suffix):
            stem = name[: -len(suffix)]
            return len(stem) == 32 and all(
                ch in "0123456789abcdef" for ch in stem
            )
    return False


def saved_progress_bytes(dst_root: Path, entry: Entry) -> int:
    """Return a validated checkpoint offset for space estimation."""
    try:
        partial_dir = ensure_state_subdir(dst_root, "partial")
        key = job_key_for(entry)
        part = partial_dir / f"{key}.part"
        meta = partial_dir / f"{key}.json"
        committed = _valid_committed(meta, part, key, entry)
    except (OSError, TransferError, RootError):
        return 0
    return committed or 0


def cleanup_orphan_partials(dst_root: Path, active_job_keys: set[str]) -> list[str]:
    """Remove qfs-owned partial artifacts that no pending job references."""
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
