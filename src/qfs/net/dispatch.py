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

"""Single-reader client dispatcher with deadlines, heartbeats, and cancellation."""

from __future__ import annotations

import threading
import time
from collections import deque
from collections.abc import Callable
from typing import Any

from qfs.errors import CancelledError, ProtocolError, RemoteError
from qfs.i18n import tr
from qfs.log import log_event
from qfs.net.limits import NetLimits
from qfs.terminal import sanitize_terminal_text
from qfs.net.protocol import (
    Frame,
    FrameType,
    Message,
    pack_envelope,
    unpack_envelope,
)
from qfs.net.transport import MessageTransport

SUPPORTED_CLIENT_FEATURES = ("heartbeat_v1", "client_heartbeat_v1")

_LONG_OPERATIONS = frozenset(
    {"hash", "table_get", "exec_begin", "exec_finish", "exec_abort"}
)

_REMOTE_ERROR_KEYS = {
    "permission_denied": "远端根“{root}”权限不足：需要 {required} 权限。",
    "root_not_found": "远端不存在根别名：{alias}",
    "invalid_root": "远端允许根目录无效：{alias}",
    "invalid_target": "远端目标路径不存在或不是真实目录。",
    "invalid_path": "远端路径无效。",
    "missing_table": "远端缺少 {role} 角色哈希表，请先在目标端执行 qfs hash。",
    "lock_busy": "远端目标正被其他操作占用：{root}",
    "hash_failed": "远端哈希计算失败。",
    "table_error": "远端哈希表读取失败。",
    "table_rebuild_required": "远端哈希表版本过旧，请先运行 qfs hash 重新建表。",
    "snapshot_too_large": "可移植快照超出大小限制。",
    "unknown_operation": "远端不支持的操作：{operation}",
    "invalid_request": "远端请求格式无效。",
    "unpaired": "尚未与该远端设备配对。",
    "trust_error": "信任状态不可读，已拒绝访问。",
    "internal_error": "远端内部错误。",
    "plan_invalid": "远端拒绝执行计划：存在未解决的路径类型冲突或无法安全移除的障碍。",
    "plan_mismatch": "远端重新生成的计划与发送端计划不一致，请重新运行。",
    "stale_plan": "目标端哈希表在规划后发生变化，请重新运行。",
    "unfinished_execution": (
        "目标端存在未完成或失败的历史执行记录；"
        "请重新哈希后再执行，不能复用旧表。"
    ),
    "insufficient_space": "远端目标可用空间不足：至少还需 {size}。",
    "audit_failed": "无法写入审计日志，已拒绝执行。",
    "create_dir_failed": "远端无法创建目标目录。",
    "receive_prepare_failed": "远端无法准备接收文件。",
    "invalid_job": "传输项与已确认的计划不一致。",
    "digest_mismatch": "远端校验 BLAKE3 摘要不一致。",
    "size_mismatch": "远端上传数据长度不完整。",
    "commit_failed": "远端无法提交目标文件。",
    "write_failed": "远端写入目标文件失败。",
    "too_many_streams": "远端并发上传流过多，请稍后重试。",
}


def remote_error_from_code(
    code: str, args: dict[str, Any] | None = None
) -> RemoteError:
    values = args or {}
    safe_code = sanitize_terminal_text(str(code), max_chars=128)
    template = _REMOTE_ERROR_KEYS.get(code)
    if template is None:
        message = tr("远端错误：{code}").format(code=safe_code)
    else:
        try:
            message = tr(template).format(**values)
        except (KeyError, IndexError):
            message = tr("远端错误：{code}").format(code=safe_code)
    message = sanitize_terminal_text(message)
    return RemoteError(message, code=code, args=dict(values))


class MessageStream:
    """Queue of messages that the dispatcher delivers for one stream id."""

    def __init__(self, dispatcher: "Dispatcher", stream_id: int) -> None:
        self._dispatcher = dispatcher
        self.stream_id = stream_id
        self._cond = threading.Condition()
        self._messages: deque[Message] = deque()
        self._error: BaseException | None = None
        self._closed = False

    def feed(self, message: Message) -> None:
        with self._cond:
            self._messages.append(message)
            self._cond.notify_all()

    def set_error(self, error: BaseException) -> None:
        with self._cond:
            if self._error is None:
                self._error = error
            self._cond.notify_all()

    def close(self) -> None:
        with self._cond:
            self._closed = True
            self._cond.notify_all()

    def recv(
        self,
        *,
        kind: str = "rpc",
        timeout: float | None = None,
        started: float | None = None,
        cancel_event: threading.Event | None = None,
        control: Any = None,
    ) -> Message:
        if started is None:
            started = self._dispatcher.now()
        while True:
            if control is not None:
                control.checkpoint()
            elif cancel_event is not None and cancel_event.is_set():
                raise CancelledError(tr("已取消。"))
            with self._cond:
                if self._messages:
                    return self._messages.popleft()
                if self._error is not None:
                    raise self._error
                if self._closed:
                    raise RemoteError(tr("远端连接已关闭。"))
            self._dispatcher.check_deadline(
                kind, started=started, timeout=timeout
            )
            with self._cond:
                if (
                    not self._messages
                    and self._error is None
                    and not self._closed
                ):
                    self._cond.wait(0.05)


class Dispatcher:
    """Demultiplex one connection with a single reader thread.

    All requests, execution channels, and server heartbeats share the same
    socket. The reader thread refreshes the last-activity timestamp on every
    inbound frame so idle deadlines only fire when the peer is truly silent.
    """

    def __init__(
        self,
        transport: MessageTransport,
        *,
        limits: NetLimits | None = None,
    ) -> None:
        self.transport = transport
        self.limits = limits if limits is not None else NetLimits.from_env()
        self._lock = threading.RLock()
        self._handlers: dict[int, Any] = {}
        self._fatal: BaseException | None = None
        self._last_activity = time.monotonic()
        self._closed = False
        self._negotiated = False
        self._features: frozenset[str] = frozenset()
        self._next_stream = 1
        self._stop = threading.Event()
        self._reader = threading.Thread(
            target=self._read_loop, name="qfs-net-reader", daemon=True
        )
        self._watch = threading.Thread(
            target=self._watch_loop, name="qfs-net-watch", daemon=True
        )
        self._heartbeat_thread: threading.Thread | None = None
        self._reader.start()
        self._watch.start()

    # ---- state ----------------------------------------------------------

    @property
    def negotiated(self) -> bool:
        return self._negotiated

    @property
    def features(self) -> frozenset[str]:
        return self._features

    @property
    def fatal(self) -> BaseException | None:
        return self._fatal

    @property
    def last_activity(self) -> float:
        return self._last_activity

    def now(self) -> float:
        return time.monotonic()

    def idle_limit(self, kind: str) -> float:
        if self._negotiated:
            if kind == "long":
                return self.limits.hash_idle
            return self.limits.rpc_idle
        if kind == "long":
            return self.limits.legacy_long_op_idle
        return self.limits.legacy_rpc_idle

    def check_deadline(
        self,
        kind: str,
        *,
        started: float,
        timeout: float | None,
    ) -> None:
        now = self.now()
        if timeout is not None:
            deadline = started + float(timeout)
        else:
            base = max(self._last_activity, started)
            deadline = base + self.idle_limit(kind)
        if now >= deadline:
            log_event(
                "warning",
                "net.client",
                "request.timeout",
                kind=kind,
                timeout=timeout,
            )
            raise RemoteError(tr("等待远端响应超时。"), code="timeout")

    # ---- stream bookkeeping ---------------------------------------------

    def allocate_stream(self) -> int:
        with self._lock:
            stream_id = self._next_stream
            self._next_stream += 2
            return stream_id

    def allocate_stream_block(self, count: int) -> int:
        with self._lock:
            base = self._next_stream
            self._next_stream += 2 * max(1, int(count))
            return base

    def attach(self, stream_id: int, handler: Any) -> None:
        fatal = self._fatal
        if fatal is not None:
            raise fatal
        with self._lock:
            self._handlers[stream_id] = handler

    def detach(self, stream_id: int) -> None:
        with self._lock:
            self._handlers.pop(stream_id, None)

    # ---- failure and shutdown -------------------------------------------

    def fail(self, error: BaseException) -> None:
        """Mark the connection unusable and wake every waiter."""
        with self._lock:
            first = self._fatal is None
            if first:
                self._fatal = error
            fatal = self._fatal
            handlers = list(self._handlers.values())
            self._handlers.clear()
            self._closed = True
        if first:
            code = getattr(error, "code", None)
            log_event(
                "warning"
                if code or not isinstance(error, RemoteError)
                else "debug",
                "net.client",
                "dispatcher.failed",
                error_code=code,
                exc=error,
            )
        self._stop.set()
        self.transport.close()
        for handler in handlers:
            try:
                handler.set_error(fatal)
            except Exception as exc:  # noqa: BLE001
                log_event(
                    "debug",
                    "net.client",
                    "stream.error_delivery_failed",
                    exc=exc,
                )

    def close(self) -> None:
        self.fail(RemoteError(tr("远端连接已关闭。")))
        current = threading.current_thread()
        threads = [self._reader, self._watch]
        if self._heartbeat_thread is not None:
            threads.append(self._heartbeat_thread)
        for thread in threads:
            if thread is not current and thread.is_alive():
                thread.join(timeout=0.5)

    # ---- negotiation and heartbeats -------------------------------------

    def negotiate(self) -> frozenset[str]:
        """Probe the peer; fall back to legacy timeouts on older agents."""
        try:
            header, _body = self.call(
                "capabilities",
                {"client_features": list(SUPPORTED_CLIENT_FEATURES)},
                timeout=self.limits.rpc_idle,
                abort_on_timeout=False,
            )
        except RemoteError as exc:
            fatal = self._fatal
            if fatal is not None:
                raise fatal
            if exc.code in ("unknown_operation", "invalid_request", "timeout"):
                self._negotiated = False
                self._features = frozenset()
                return self._features
            raise
        raw = header.get("features", [])
        if isinstance(raw, list):
            features = frozenset(
                item
                for item in raw
                if isinstance(item, str) and item in SUPPORTED_CLIENT_FEATURES
            )
        else:
            features = frozenset()
        self._features = features
        self._negotiated = "heartbeat_v1" in features
        if (
            "client_heartbeat_v1" in features
            and self._heartbeat_thread is None
        ):
            self._heartbeat_thread = threading.Thread(
                target=self._heartbeat_loop,
                name="qfs-net-heartbeat",
                daemon=True,
            )
            self._heartbeat_thread.start()
        return features

    def _heartbeat_loop(self) -> None:
        interval = max(0.01, float(self.limits.heartbeat))
        payload = pack_envelope({"type": "heartbeat"})
        while not self._stop.wait(interval):
            if self._fatal is not None:
                return
            if "client_heartbeat_v1" not in self._features:
                continue
            try:
                self.transport.send_message(FrameType.CONTROL, 0, payload)
            except RemoteError as exc:
                log_event(
                    "warning",
                    "net.client",
                    "heartbeat.failed",
                    exc=exc,
                )
                self.fail(exc)
                return

    def _watch_loop(self) -> None:
        poll = max(0.01, min(0.2, float(self.limits.send_stall) / 4.0))
        while not self._stop.wait(poll):
            since = self.transport.sending_since()
            if since is None:
                continue
            elapsed = time.monotonic() - since
            if elapsed >= self.limits.send_stall:
                log_event(
                    "warning",
                    "net.client",
                    "send.stalled",
                    elapsed=round(elapsed, 3),
                    limit=self.limits.send_stall,
                )
                self.fail(
                    RemoteError(tr("向远端发送数据超时。"), code="timeout")
                )
                return

    def _touch_activity(self) -> None:
        self._last_activity = time.monotonic()

    def _read_loop(self) -> None:
        try:
            while not self._stop.is_set():
                message = self.transport.recv_message(
                    on_activity=self._touch_activity
                )
                self._dispatch(message)
        except Exception as exc:  # noqa: BLE001
            if self._stop.is_set():
                return
            if isinstance(exc, RemoteError):
                error: RemoteError = exc
            else:
                error = RemoteError(
                    tr("远端连接处理失败：{error}").format(error=exc)
                )
            self.fail(error)

    def _dispatch(self, message: Message) -> None:
        with self._lock:
            self._last_activity = time.monotonic()
            handler = self._handlers.get(message.stream_id)
        if handler is not None:
            try:
                handler.feed(message)
            except Exception as exc:  # noqa: BLE001
                log_event(
                    "warning",
                    "net.client",
                    "stream.feed_failed",
                    stream_id=message.stream_id,
                    frame_type=str(message.ftype),
                    exc=exc,
                )

    # ---- sending --------------------------------------------------------

    @staticmethod
    def _cancel_check(
        cancel_event: threading.Event | None,
    ) -> Callable[[], None] | None:
        if cancel_event is None:
            return None

        def check() -> None:
            if cancel_event.is_set():
                raise CancelledError(tr("已取消。"))

        return check

    def send_message(
        self,
        ftype: FrameType,
        stream_id: int,
        payload: bytes,
        *,
        cancel_event: threading.Event | None = None,
        check: Callable[[], None] | None = None,
    ) -> None:
        fatal = self._fatal
        if fatal is not None:
            raise fatal
        combined = check
        cancel_check = self._cancel_check(cancel_event)
        if cancel_check is not None:
            if combined is None:
                combined = cancel_check
            else:
                first = combined

                def combined() -> None:
                    first()
                    cancel_check()

        try:
            self.transport.send_message(
                ftype, stream_id, payload, check=combined
            )
        except CancelledError as exc:
            self.fail(CancelledError(tr("已取消。")))
            raise exc
        except RemoteError as exc:
            self.fail(exc)
            current = self._fatal
            if current is not None and current is not exc:
                raise current from exc
            raise

    def send_frame(
        self,
        frame: Frame,
        *,
        cancel_event: threading.Event | None = None,
        check: Callable[[], None] | None = None,
    ) -> None:
        fatal = self._fatal
        if fatal is not None:
            raise fatal
        combined = check
        cancel_check = self._cancel_check(cancel_event)
        if cancel_check is not None:
            if combined is None:
                combined = cancel_check
            else:
                first = combined

                def combined() -> None:
                    first()
                    cancel_check()

        try:
            self.transport.send_frame(frame, check=combined)
        except CancelledError as exc:
            self.fail(CancelledError(tr("已取消。")))
            raise exc
        except RemoteError as exc:
            self.fail(exc)
            current = self._fatal
            if current is not None and current is not exc:
                raise current from exc
            raise

    # ---- requests -------------------------------------------------------

    def call(
        self,
        op: str,
        params: dict[str, Any],
        *,
        body: bytes = b"",
        progress: Callable[[dict[str, Any]], None] | None = None,
        timeout: float | None = None,
        kind: str | None = None,
        cancel_event: threading.Event | None = None,
        abort_on_timeout: bool = True,
    ) -> tuple[dict[str, Any], bytes]:
        fatal = self._fatal
        if fatal is not None:
            raise fatal
        if kind is None:
            kind = "long" if op in _LONG_OPERATIONS else "rpc"
        stream_id = self.allocate_stream()
        stream = MessageStream(self, stream_id)
        self.attach(stream_id, stream)
        started = self.now()
        try:
            payload = pack_envelope({"op": op, "params": params}, body)
            self.send_message(
                FrameType.REQUEST,
                stream_id,
                payload,
                cancel_event=cancel_event,
            )
            return self._await_response(
                stream,
                progress=progress,
                timeout=timeout,
                kind=kind,
                started=started,
                cancel_event=cancel_event,
                abort_on_timeout=abort_on_timeout,
            )
        finally:
            self.detach(stream_id)
            stream.close()

    def _await_response(
        self,
        stream: MessageStream,
        *,
        progress: Callable[[dict[str, Any]], None] | None,
        timeout: float | None,
        kind: str,
        started: float,
        cancel_event: threading.Event | None,
        abort_on_timeout: bool,
    ) -> tuple[dict[str, Any], bytes]:
        while True:
            try:
                message = stream.recv(
                    kind=kind,
                    timeout=timeout,
                    started=started,
                    cancel_event=cancel_event,
                )
            except RemoteError as exc:
                if exc.code == "timeout" and abort_on_timeout:
                    self.fail(exc)
                raise
            if message.ftype is FrameType.CONTROL:
                if progress is not None:
                    try:
                        control_header, control_body = unpack_envelope(
                            message.payload
                        )
                    except ProtocolError:
                        continue
                    if (
                        not control_body
                        and control_header.get("type") == "hash_progress"
                    ):
                        try:
                            progress(control_header)
                        except Exception as exc:  # noqa: BLE001
                            log_event(
                                "warning",
                                "net.client",
                                "progress.callback_failed",
                                exc=exc,
                            )
                continue
            if message.ftype is FrameType.ERROR:
                try:
                    header, _body = unpack_envelope(message.payload)
                except ProtocolError:
                    raise RemoteError(
                        tr("远端错误：{code}").format(code="error_frame")
                    ) from None
                error = header.get("error", {})
                if not isinstance(error, dict):
                    error = {}
                code = str(error.get("code", "internal_error"))
                args = error.get("args", {})
                if not isinstance(args, dict):
                    args = {}
                raise remote_error_from_code(code, args)
            if message.ftype is not FrameType.RESPONSE:
                continue
            try:
                header, body = unpack_envelope(message.payload)
            except ProtocolError as exc:
                raise RemoteError(tr("远端响应格式无效。")) from exc
            if not header.get("ok", False):
                error = header.get("error", {})
                if not isinstance(error, dict):
                    error = {}
                code = str(error.get("code", "internal_error"))
                args = error.get("args", {})
                if not isinstance(args, dict):
                    args = {}
                raise remote_error_from_code(code, args)
            return header, body
