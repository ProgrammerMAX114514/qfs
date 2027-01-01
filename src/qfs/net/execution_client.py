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

"""Client-side multiplexed execution channel for remote sync."""

from __future__ import annotations

import os
import stat
import threading
from collections import deque
from pathlib import Path
from typing import TYPE_CHECKING, Any

from qfs import safeio
from qfs.errors import (
    CancelledError,
    ProtocolError,
    RemoteError,
    SourceChangedError,
    TransferError,
)
from qfs.exclude import ExcludeRules
from qfs.fs import _stat_is_reparse, api_path, fs_join
from qfs.i18n import tr
from qfs.log import log_event
from qfs.models import Entry, EntryKind, HashSnapshot
from qfs.net.client import RemoteSession, remote_error_from_code
from qfs.net.protocol import (
    Frame,
    FrameType,
    Message,
    pack_envelope,
    unpack_envelope,
)
from qfs.net.uri import RemoteTarget
from qfs.portable import encode_snapshot, from_hash_snapshot
from qfs.sink import COPY_CHUNK, PermanentTransferError, job_key_for
from qfs.sync import SyncOptions

if TYPE_CHECKING:
    from qfs.control import TransferControl


def _cancel_check(control: "TransferControl | None"):
    if control is None:
        return None

    def check() -> None:
        if control.cancelled:
            raise CancelledError(tr("传输已取消。"))

    return check


class _Channel:
    def __init__(self, execution: "RemoteExecution", stream_id: int) -> None:
        self.execution = execution
        self.stream_id = stream_id
        self._cond = threading.Condition()
        self.credit = 0
        self.committed = 0
        self._responses: deque[tuple[dict[str, Any], bytes]] = deque()
        self._error: BaseException | None = None
        self._abandoned = False

    def feed(self, message: Message) -> None:
        if message.ftype is FrameType.CONTROL:
            try:
                header, _body = unpack_envelope(message.payload)
            except ProtocolError:
                return
            if header.get("type") == "credit":
                with self._cond:
                    credit = header.get("bytes", 0)
                    committed = header.get("committed", 0)
                    if isinstance(credit, int) and credit > 0:
                        self.credit += credit
                    if isinstance(committed, int) and committed > self.committed:
                        self.committed = committed
                    self._cond.notify_all()
            return
        if message.ftype in (FrameType.RESPONSE, FrameType.ERROR):
            try:
                header, body = unpack_envelope(message.payload)
            except ProtocolError as exc:
                self.set_error(exc)
                return
            if message.ftype is FrameType.ERROR:
                error = header.get("error", {})
                if not isinstance(error, dict):
                    error = {}
                self.set_error(
                    remote_error_from_code(
                        str(error.get("code", "internal_error")),
                        error.get("args") if isinstance(error.get("args"), dict) else {},
                    )
                )
                return
            if header.get("ok", False):
                with self._cond:
                    self._responses.append((header, body))
                    self._cond.notify_all()
            else:
                error = header.get("error", {})
                if not isinstance(error, dict):
                    error = {}
                self.set_error(
                    remote_error_from_code(
                        str(error.get("code", "internal_error")),
                        error.get("args") if isinstance(error.get("args"), dict) else {},
                    )
                )

    def set_error(self, error: BaseException) -> None:
        with self._cond:
            if self._error is None:
                self._error = error
            self._cond.notify_all()

    def wake(self) -> None:
        with self._cond:
            self._cond.notify_all()

    def send_request(
        self,
        op: str,
        params: dict[str, Any],
        *,
        control: "TransferControl | None" = None,
    ) -> None:
        self.execution._send_message(
            FrameType.REQUEST,
            self.stream_id,
            pack_envelope({"op": op, "params": params}),
            check=_cancel_check(control),
        )

    def _check_deadline(self, kind: str, started: float) -> None:
        dispatcher = self.execution.dispatcher
        now = dispatcher.now()
        base = max(dispatcher.last_activity, started)
        if now - base >= dispatcher.idle_limit(kind):
            error = RemoteError(tr("等待远端响应超时。"), code="timeout")
            dispatcher.fail(error)
            raise error

    def wait_response(
        self,
        *,
        control: "TransferControl | None" = None,
        kind: str = "rpc",
    ) -> tuple[dict[str, Any], bytes]:
        started = self.execution.dispatcher.now()
        while True:
            if control is not None:
                control.checkpoint()
            with self._cond:
                if self._responses:
                    return self._responses.popleft()
                if self._error is not None:
                    raise self._error
                fatal = self.execution.dispatcher.fatal
                if fatal is not None:
                    raise fatal
            self._check_deadline(kind, started)
            with self._cond:
                if (
                    not self._responses
                    and self._error is None
                    and self.execution.dispatcher.fatal is None
                ):
                    self._cond.wait(0.05)

    def wait_credit(self, control: "TransferControl | None") -> int:
        started = self.execution.dispatcher.now()
        while True:
            if control is not None:
                control.checkpoint()
            with self._cond:
                if self._error is not None:
                    raise self._error
                fatal = self.execution.dispatcher.fatal
                if fatal is not None:
                    raise fatal
                if self.credit > 0:
                    return self.credit
            self._check_deadline("rpc", started)
            with self._cond:
                if (
                    self.credit <= 0
                    and self._error is None
                    and self.execution.dispatcher.fatal is None
                ):
                    self._cond.wait(0.05)

    def consume_credit(self, amount: int) -> None:
        with self._cond:
            self.credit = max(0, self.credit - max(0, amount))


class RemoteExecution:
    """One authenticated execution session multiplexing file streams."""

    def __init__(
        self,
        session: RemoteSession,
        *,
        target: RemoteTarget,
        src_root: Path,
        exec_id: str,
        plan_digest: str,
    ) -> None:
        self.session = session
        self.transport = session.transport
        self.dispatcher = session.dispatcher
        self.target = target
        self.src_root = src_root
        self.exec_id = exec_id
        self.plan_digest = plan_digest
        self._lock = threading.Lock()
        self._channels: dict[int, _Channel] = {}
        self._next_stream = self.dispatcher.allocate_stream_block(65536)
        self._done = False
        self._closed = False

    @property
    def _fatal(self) -> BaseException | None:
        return self.dispatcher.fatal

    @classmethod
    def begin(
        cls,
        session: RemoteSession,
        *,
        target: RemoteTarget,
        src_root: Path,
        rules: ExcludeRules,
        options: SyncOptions,
        src_snapshot: HashSnapshot,
        baseline_digest: str,
        plan_digest: str,
        use_existing_tables: bool,
    ) -> "RemoteExecution":
        portable = from_hash_snapshot(src_snapshot)
        body = encode_snapshot(portable, compress=True)
        params = {
            "alias": target.alias,
            "subpath": target.subpath,
            "rules": list(rules.patterns),
            "baseline_digest": baseline_digest,
            "plan_digest": plan_digest,
            "use_existing_tables": bool(use_existing_tables),
            "options": {
                "delete": bool(options.delete),
                "force": bool(options.force),
                "no_quarantine": bool(options.no_quarantine),
                "resume": bool(options.resume),
            },
        }
        header, _ = session.call("exec_begin", params, body=body)
        server_digest = header.get("plan_digest")
        if not isinstance(server_digest, str) or server_digest != plan_digest:
            raise RemoteError(
                tr("远端重新生成的计划与发送端计划不一致，请重新运行。"),
                code="plan_mismatch",
            )
        exec_id = header.get("exec_id")
        if not isinstance(exec_id, str):
            raise RemoteError(tr("远端响应格式无效。"))
        return cls(
            session,
            target=target,
            src_root=src_root,
            exec_id=exec_id,
            plan_digest=plan_digest,
        )

    # ---- transport ------------------------------------------------------

    def _send_message(
        self,
        ftype: FrameType,
        stream_id: int,
        payload: bytes,
        *,
        check=None,
    ) -> None:
        self.dispatcher.send_message(
            ftype, stream_id, payload, check=check
        )

    def _new_channel(self) -> _Channel:
        with self._lock:
            fatal = self.dispatcher.fatal
            if fatal is not None:
                raise fatal
            if self._done:
                raise RemoteError(tr("远端连接已关闭。"))
            stream_id = self._next_stream
            self._next_stream += 2
            channel = _Channel(self, stream_id)
            self._channels[stream_id] = channel
        try:
            self.dispatcher.attach(stream_id, channel)
        except BaseException:
            self._drop_channel(stream_id)
            raise
        return channel

    def _drop_channel(self, stream_id: int) -> None:
        with self._lock:
            self._channels.pop(stream_id, None)
        self.dispatcher.detach(stream_id)

    # ---- file upload ----------------------------------------------------

    def _validate_source(self, item) -> tuple[Path, int]:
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
        src_path = fs_join(self.src_root, entry.rel_path)
        try:
            st = os.lstat(api_path(src_path))
        except FileNotFoundError as exc:
            raise SourceChangedError(
                tr("源文件已不存在：{path}").format(path=entry.rel_path)
            ) from exc
        if _stat_is_reparse(st) or not stat.S_ISREG(st.st_mode):
            raise SourceChangedError(
                tr("源路径不再是普通文件：{path}").format(path=entry.rel_path)
            )
        if st.st_size != entry.size:
            raise SourceChangedError(
                tr("源文件大小已变化：{path}").format(path=entry.rel_path)
            )
        return src_path, entry.size

    def _open_source(self, item) -> int:
        entry = item.entry
        src_path = fs_join(self.src_root, entry.rel_path)
        try:
            st = os.lstat(api_path(src_path))
        except FileNotFoundError as exc:
            raise SourceChangedError(
                tr("源文件已不存在：{path}").format(path=entry.rel_path)
            ) from exc
        if _stat_is_reparse(st) or not stat.S_ISREG(st.st_mode):
            raise SourceChangedError(
                tr("源路径不再是普通文件：{path}").format(path=entry.rel_path)
            )
        if st.st_size != entry.size:
            raise SourceChangedError(
                tr("源文件大小已变化：{path}").format(path=entry.rel_path)
            )
        try:
            fd = safeio.open_beneath(
                self.src_root, entry.rel_path, expected=st
            )
        except OSError as exc:
            raise SourceChangedError(
                tr("源路径不再是普通文件：{path}").format(path=entry.rel_path)
            ) from exc
        if os.fstat(fd).st_size != entry.size:
            os.close(fd)
            raise SourceChangedError(
                tr("源文件大小已变化：{path}").format(path=entry.rel_path)
            )
        return fd

    def upload(
        self,
        item,
        *,
        control: "TransferControl | None",
        token: int | None,
        retries: int = 3,
    ) -> Entry:
        entry = item.entry
        src_path, size = self._validate_source(item)
        job_key = job_key_for(entry)
        last_error: BaseException | None = None
        retries = max(0, int(retries))
        for attempt in range(retries + 1):
            if control is not None:
                control.checkpoint()
            if attempt > 0 and control is not None:
                delay = min(2.0, 0.25 * (2 ** (attempt - 1)))
                control.sleep(delay)
            channel = self._new_channel()
            completed = False
            try:
                channel.send_request(
                    "file_begin",
                    {
                        "job_key": job_key,
                        "rel_path": entry.rel_path,
                        "digest": entry.digest.hex(),
                        "size": entry.size,
                        "mtime_ns": entry.mtime_ns,
                        "overwrite": bool(item.overwrite),
                        "target_rel_path": item.target_rel_path or entry.rel_path,
                    },
                    control=control,
                )
                header, _body = channel.wait_response(control=control)
                offset = header.get("offset")
                credit = header.get("credit")
                if (
                    not isinstance(offset, int)
                    or isinstance(offset, bool)
                    or offset < 0
                    or offset > size
                    or not isinstance(credit, int)
                    or credit <= 0
                ):
                    raise RemoteError(tr("远端响应格式无效。"))
                with channel._cond:
                    channel.credit = credit
                if control is not None and token is not None:
                    control.set_progress(token, offset)
                remaining = size - offset
                sent = offset
                if remaining > 0:
                    src_fd = self._open_source(item)
                    try:
                        os.lseek(src_fd, offset, os.SEEK_SET)
                        while remaining > 0:
                            if control is not None:
                                control.checkpoint()
                            available = channel.wait_credit(control)
                            chunk_len = min(COPY_CHUNK, remaining, available)
                            chunk = os.read(src_fd, chunk_len)
                            if not chunk:
                                raise SourceChangedError(
                                    tr("源文件在读取时缩短：{path}").format(
                                        path=entry.rel_path
                                    )
                                )
                            if control is not None:
                                control.acquire_rate(len(chunk))
                                control.checkpoint()
                            channel.consume_credit(len(chunk))
                            try:
                                self.dispatcher.send_frame(
                                    Frame(
                                        ftype=FrameType.DATA,
                                        stream_id=channel.stream_id,
                                        payload=chunk,
                                    ),
                                    check=_cancel_check(control),
                                )
                            except (RemoteError, CancelledError):
                                raise
                            except (OSError, ValueError, TypeError) as exc:
                                log_event(
                                    "warning",
                                    "net.execution_client",
                                    "file.send_failed",
                                    rel_path=entry.rel_path,
                                    stream_id=channel.stream_id,
                                    exc=exc,
                                )
                                raise TransferError(
                                    tr("向远端发送数据失败：{error}").format(
                                        error=exc
                                    )
                                ) from exc
                            sent += len(chunk)
                            remaining -= len(chunk)
                            if control is not None and token is not None:
                                control.set_progress(token, sent, len(chunk))
                    finally:
                        os.close(src_fd)
                channel.send_request("file_end", {}, control=control)
                header, _body = channel.wait_response(control=control)
                raw_entry = header.get("entry")
                if not isinstance(raw_entry, dict):
                    raise RemoteError(tr("远端响应格式无效。"))
                result = _entry_from_wire(raw_entry)
                if (
                    result.digest != entry.digest
                    or result.size != entry.size
                    or result.kind is not EntryKind.FILE
                ):
                    raise RemoteError(
                        tr("远端返回的文件信息与计划不一致。"),
                        code="invalid_response",
                    )
                completed = True
                if control is not None and token is not None:
                    control.clear_retry(token)
                log_event(
                    "debug",
                    "net.execution_client",
                    "file.uploaded",
                    rel_path=entry.rel_path,
                    size=entry.size,
                    attempts=attempt + 1,
                )
                return result
            except (
                SourceChangedError,
                CancelledError,
                PermanentTransferError,
            ) as exc:
                log_event(
                    "info" if isinstance(exc, CancelledError) else "warning",
                    "net.execution_client",
                    "file.upload_aborted",
                    rel_path=entry.rel_path,
                    error_code=type(exc).__name__,
                    exc=exc,
                )
                raise
            except RemoteError as exc:
                if self._fatal is not None:
                    raise self._fatal from exc
                last_error = exc
                if exc.code in (
                    "permission_denied",
                    "root_not_found",
                    "invalid_job",
                    "invalid_request",
                    "unpaired",
                    "trust_error",
                ):
                    raise
                if attempt >= retries:
                    break
                if control is not None and token is not None:
                    control.set_retry(token, attempt + 1, retries + 1)
            except (TransferError, OSError) as exc:
                if self._fatal is not None:
                    raise self._fatal from exc
                last_error = exc
                if attempt >= retries:
                    break
                if control is not None and token is not None:
                    control.set_retry(token, attempt + 1, retries + 1)
            finally:
                if not completed:
                    try:
                        self.transport.send_frame(
                            Frame(
                                ftype=FrameType.CANCEL,
                                stream_id=channel.stream_id,
                                payload=b"",
                            )
                        )
                    except (RemoteError, OSError) as exc:
                        log_event(
                            "debug",
                            "net.execution_client",
                            "file.cancel_send_failed",
                            rel_path=entry.rel_path,
                            stream_id=channel.stream_id,
                            exc=exc,
                        )
                self._drop_channel(channel.stream_id)
        if control is not None and token is not None:
            control.clear_retry(token)
        log_event(
            "warning",
            "net.execution_client",
            "file.upload_failed",
            rel_path=entry.rel_path,
            attempts=retries + 1,
            exc=last_error,
        )
        raise TransferError(
            tr("{path}: 重试 {retries} 次后仍失败：{error}").format(
                path=entry.rel_path,
                retries=retries,
                error=last_error,
            )
        )

    # ---- finish / abort / close ----------------------------------------

    def _control_call(
        self, op: str, params: dict[str, Any], *, mark_done: bool
    ) -> dict[str, Any]:
        channel = self._new_channel()
        try:
            channel.send_request(op, params)
            header, _body = channel.wait_response(kind="long")
            summary = header.get("summary")
            if not isinstance(summary, dict):
                raise RemoteError(tr("远端响应格式无效。"))
            return summary
        finally:
            self._drop_channel(channel.stream_id)
            if mark_done:
                self._done = True

    def finish(self) -> dict[str, Any]:
        return self._control_call("exec_finish", {}, mark_done=True)

    def abort(self) -> dict[str, Any] | None:
        if self._fatal is not None:
            return None
        try:
            return self._control_call("exec_abort", {}, mark_done=True)
        except RemoteError:
            self._done = True
            return None

    def close(self) -> None:
        self._done = True
        with self._lock:
            channels = list(self._channels.values())
            self._channels.clear()
        for channel in channels:
            self.dispatcher.detach(channel.stream_id)
            channel.wake()

    def cancel(self) -> None:
        """Abort the connection so cancelled or stuck workers unblock."""
        self.dispatcher.fail(CancelledError(tr("传输已取消。")))


def _entry_from_wire(raw: dict[str, Any]) -> Entry:
    try:
        rel_path = str(raw["rel_path"])
        path_key = str(raw["path_key"])
        kind = EntryKind(str(raw["kind"]))
        size = raw.get("size")
        mtime_ns = raw.get("mtime_ns")
        digest_text = str(raw.get("digest", ""))
        if size is not None and (
            not isinstance(size, int) or isinstance(size, bool) or size < 0
        ):
            raise ValueError
        if mtime_ns is not None and (
            not isinstance(mtime_ns, int) or isinstance(mtime_ns, bool)
        ):
            raise ValueError
        digest = bytes.fromhex(digest_text) if digest_text else None
        if digest is not None and len(digest) != 32:
            raise ValueError
        ctime_ns = raw.get("ctime_ns")
        if ctime_ns is not None and (
            not isinstance(ctime_ns, int) or isinstance(ctime_ns, bool)
        ):
            raise ValueError
        file_id = raw.get("file_id")
        if file_id is not None and (
            not isinstance(file_id, str)
            or not file_id
            or len(file_id) > 256
        ):
            raise ValueError
        return Entry(
            rel_path=rel_path,
            path_key=path_key,
            kind=kind,
            size=size,
            mtime_ns=mtime_ns,
            digest=digest,
            ctime_ns=ctime_ns,
            file_id=file_id,
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise RemoteError(tr("远端响应格式无效。")) from exc
