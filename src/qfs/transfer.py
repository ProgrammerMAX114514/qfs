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

"""Verified atomic transfer with checkpointed resume (local sender)."""

from __future__ import annotations

import os
import random
import stat
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING

from qfs import safeio
from qfs.errors import (
    CancelledError,
    RootError,
    SourceChangedError,
    TransferError,
)
from qfs.fs import _stat_is_reparse, api_path, ensure_state_subdir, fs_join
from qfs.i18n import tr
from qfs.models import Entry, EntryKind, TransferItem
from qfs.sink import (
    CHECKPOINT_BYTES,
    CHECKPOINT_SECONDS,
    COPY_CHUNK,
    DigestMismatchError,
    LocalFileSink,
    PermanentTransferError,
    PrefixValidationError,
    cleanup_orphan_partials,
    job_key_for,
    valid_committed,
)

if TYPE_CHECKING:
    from qfs.control import TransferControl

__all__ = [
    "CHECKPOINT_BYTES",
    "CHECKPOINT_SECONDS",
    "COPY_CHUNK",
    "PermanentTransferError",
    "cleanup_orphan_partials",
    "job_key_for",
    "saved_progress_bytes",
    "transfer_file",
]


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

    def checkpoint_cb() -> None:
        _checkpoint(control, cancel_event)

    try:
        sink = LocalFileSink(
            dst_root,
            item,
            resume=resume,
            checkpoint=checkpoint_cb,
        )
    except RootError as exc:
        raise PermanentTransferError(str(exc)) from exc

    try:
        committed = sink.prepare()
    except PrefixValidationError as exc:
        sink.abort()
        if not allow_restart:
            raise TransferError(str(exc)) from exc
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

    prefix_committed = sink.prefix_committed
    _set_progress(control, token, committed)
    _checkpoint(control, cancel_event)

    remaining = entry.size - committed
    try:
        if remaining > 0:
            try:
                src_fd = safeio.open_beneath(
                    src_root, entry.rel_path, expected=src_st
                )
            except OSError as exc:
                raise SourceChangedError(
                    tr("源路径不再是普通文件：{path}").format(
                        path=entry.rel_path
                    )
                ) from exc
            try:
                if os.fstat(src_fd).st_size != entry.size:
                    raise SourceChangedError(
                        tr("源文件大小已变化：{path}").format(
                            path=entry.rel_path
                        )
                    )
                os.lseek(src_fd, committed, os.SEEK_SET)
                while remaining > 0:
                    _checkpoint(control, cancel_event)
                    chunk = os.read(src_fd, min(COPY_CHUNK, remaining))
                    if not chunk:
                        raise SourceChangedError(
                            tr("源文件在读取时缩短：{path}").format(
                                path=entry.rel_path
                            )
                        )
                    if control is not None:
                        control.acquire_rate(len(chunk))
                    _checkpoint(control, cancel_event)
                    committed = sink.write_chunk(chunk)
                    remaining -= len(chunk)
                    _set_progress(control, token, committed, len(chunk))
                    sink.maybe_checkpoint()
            finally:
                os.close(src_fd)
        _checkpoint(control, cancel_event)
        try:
            return sink.finish()
        except DigestMismatchError as exc:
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
            raise SourceChangedError(str(exc)) from exc
    except BaseException:
        sink.abort()
        raise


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
            entry = _transfer_once(
                src_root,
                dst_root,
                item,
                resume=resume,
                cancel_event=cancel_event,
                allow_restart=True,
                control=control,
                token=token,
            )
            if control is not None and token is not None:
                control.clear_retry(token)
            return entry
        except (SourceChangedError, CancelledError, PermanentTransferError):
            raise
        except (OSError, TransferError) as exc:
            last_error = exc
            if attempt >= retries:
                break
            if control is not None and token is not None:
                control.set_retry(token, attempt + 1, retries + 1)
            delay = min(2.0, 0.25 * (2**attempt)) + random.uniform(0.0, 0.1)
            if control is not None:
                control.sleep(delay)
            elif cancel_event is not None:
                if cancel_event.wait(delay):
                    raise CancelledError(tr("已取消。")) from exc
            else:
                time.sleep(delay)
    if control is not None and token is not None:
        control.clear_retry(token)
    raise TransferError(
        tr("{path}: 重试 {retries} 次后仍失败：{error}").format(
            path=item.entry.rel_path,
            retries=retries,
            error=last_error,
        )
    )


def saved_progress_bytes(dst_root: Path, entry: Entry) -> int:
    """Return a validated checkpoint offset for space estimation."""
    try:
        partial_dir = ensure_state_subdir(dst_root, "partial")
        key = job_key_for(entry)
        part = partial_dir / f"{key}.part"
        meta = partial_dir / f"{key}.json"
        committed = valid_committed(meta, part, key, entry)
    except (OSError, TransferError, RootError):
        return 0
    return committed or 0
