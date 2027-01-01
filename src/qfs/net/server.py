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

"""Foreground qfs agent server: TLS listener, pairing, and read-only RPCs."""

from __future__ import annotations

import hashlib
import heapq
import os
import socket
import ssl
import stat
import threading
import time
from contextlib import nullcontext
from pathlib import Path
from typing import Any

from qfs.agent_config import AgentConfig, resolve_target
from qfs.errors import (
    LockError,
    PortableError,
    ProtocolError,
    QfsError,
    RemoteError,
    RootError,
    ScanError,
    TableError,
    TableVersionError,
    UsageError,
)
from qfs.exclude import ExcludeRules
from qfs.fs import (
    _stat_is_reparse,
    api_path,
    locked_roots,
    validate_rel_path,
)
from qfs.hashing import hash_root
from qfs.i18n import tr
from qfs.log import log_event
from qfs.models import Role
from qfs.net.audit import AuditLog
from qfs.net.identity import (
    TrustedClients,
    agent_state_dir,
    ensure_private_dir,
    load_or_create_identity,
)
from qfs.net.limits import NetLimits
from qfs.net.registry import Connection, ConnectionRegistry, close_socket
from qfs.net.execution import AgentExecution, serve_execution
from qfs.net.pairing import (
    PairingManager,
    server_pair_handshake,
)
from qfs.net.permissions import RootMode, mode_allows
from qfs.net.protocol import FrameType, Message, pack_envelope, unpack_envelope
from qfs.net.transport import (
    ALPN_PAIR,
    ALPN_SESSION,
    MessageTransport,
    accept_server_tls,
    create_server_ssl_context,
)
from qfs.net.uri import validate_alias
from qfs.pathprofiles import MAX_REL_PATH_BYTES
from qfs.portable import (
    DEFAULT_MAX_ENTRIES,
    encode_snapshot,
    from_hash_snapshot,
)
from qfs.tables import load_snapshot, table_exists

HEARTBEAT_FEATURE = "heartbeat_v1"
CLIENT_HEARTBEAT_FEATURE = "client_heartbeat_v1"
SUPPORTED_FEATURES = (HEARTBEAT_FEATURE, CLIENT_HEARTBEAT_FEATURE)
DIR_LIST_HARD_LIMIT = 10_000
DIR_LIST_PAGE_LIMIT = 1_000
DIR_LIST_CURSOR_MAX = 4096
RULES_MAX_COUNT = 512
RULES_MAX_PATTERN_CHARS = 1024
RULES_MAX_TOTAL_BYTES = 65_536


def _is_heartbeat_message(message: Message) -> bool:
    if message.stream_id != 0:
        return False
    try:
        header, body = unpack_envelope(message.payload)
    except ProtocolError:
        return False
    return not body and header.get("type") == "heartbeat"


def _require_mode(
    config: AgentConfig, alias: str, required: RootMode
) -> RootMode:
    root = config.root(alias)
    if root is None:
        raise RemoteError(
            tr("远端不存在根别名：{alias}").format(alias=alias),
            code="root_not_found",
            args={"alias": alias},
        )
    if not mode_allows(root.mode, required):
        raise RemoteError(
            tr("远端根“{root}”权限不足：需要 {required} 权限。").format(
                root=alias, required=required.value
            ),
            code="permission_denied",
            args={"root": alias, "required": required.value},
        )
    return root.mode


def _require_str(params: dict[str, Any], key: str, *, max_len: int = 4096) -> str:
    value = params.get(key)
    if not isinstance(value, str) or len(value) > max_len:
        raise RemoteError(tr("远端请求格式无效。"), code="invalid_request")
    return value


def _optional_str(
    params: dict[str, Any], key: str, *, default: str = "", max_len: int = 4096
) -> str:
    if key not in params or params[key] is None:
        return default
    return _require_str(params, key, max_len=max_len)


def _invalid_request() -> RemoteError:
    return RemoteError(tr("远端请求格式无效。"), code="invalid_request")


def _audit_target(params: dict[str, Any]) -> tuple[str | None, str]:
    raw_alias = params.get("alias")
    alias: str | None = None
    if isinstance(raw_alias, str):
        try:
            alias = validate_alias(raw_alias)
        except UsageError:
            alias = None
    raw_subpath = params.get("subpath")
    subpath = ""
    if isinstance(raw_subpath, str) and raw_subpath:
        try:
            validate_rel_path(raw_subpath)
        except RootError:
            subpath = ""
        else:
            subpath = raw_subpath
    return alias, subpath


def _validate_hash_params(params: dict[str, Any]) -> dict[str, Any]:
    alias = _require_str(params, "alias", max_len=128)
    subpath = _optional_str(params, "subpath", max_len=MAX_REL_PATH_BYTES)
    role_text = _require_str(params, "role", max_len=8)
    if role_text not in ("src", "dst"):
        raise _invalid_request()
    raw_rules = params.get("rules", [])
    if not isinstance(raw_rules, list) or not all(
        isinstance(item, str) for item in raw_rules
    ):
        raise _invalid_request()
    if len(raw_rules) > RULES_MAX_COUNT:
        raise _invalid_request()
    total_bytes = 0
    for pattern in raw_rules:
        if len(pattern) > RULES_MAX_PATTERN_CHARS:
            raise _invalid_request()
        total_bytes += len(pattern.encode("utf-8"))
        if total_bytes > RULES_MAX_TOTAL_BYTES:
            raise _invalid_request()
    rehash = params.get("rehash", False)
    if not isinstance(rehash, bool):
        raise _invalid_request()
    jobs = params.get("jobs")
    if jobs is not None and (
        not isinstance(jobs, int) or isinstance(jobs, bool) or jobs < 1
    ):
        raise _invalid_request()
    return {
        "alias": alias,
        "subpath": subpath,
        "role": Role(role_text),
        "rules": tuple(raw_rules),
        "rehash": rehash,
        "jobs": jobs,
    }


def _iter_dir_entries(directory: Path):
    with os.scandir(api_path(directory)) as iterator:
        for child in iterator:
            if child.name == ".qfs":
                continue
            try:
                st = child.stat(follow_symlinks=False)
            except OSError:
                continue
            if _stat_is_reparse(st):
                kind = "special"
            elif stat.S_ISDIR(st.st_mode):
                kind = "dir"
            elif stat.S_ISREG(st.st_mode):
                kind = "file"
            else:
                kind = "special"
            yield child.name, kind


def _scan_dir_page(
    directory: Path,
    *,
    limit: int,
    cursor: str | None = None,
) -> tuple[list[dict[str, str]], str | None, bool]:
    def candidates():
        for name, kind in _iter_dir_entries(directory):
            if cursor is not None and name <= cursor:
                continue
            yield name, kind

    selected = heapq.nsmallest(
        limit + 1, candidates(), key=lambda item: item[0]
    )
    has_more = len(selected) > limit
    page = [
        {"name": name, "kind": kind} for name, kind in selected[:limit]
    ]
    next_cursor = page[-1]["name"] if has_more and page else None
    return page, next_cursor, has_more


def _validate_dir_params(
    params: dict[str, Any],
) -> tuple[int, str | None]:
    raw_limit = params.get("limit")
    raw_cursor = params.get("cursor")
    paginated = raw_limit is not None or raw_cursor is not None
    if raw_limit is None:
        limit = DIR_LIST_PAGE_LIMIT if paginated else DIR_LIST_HARD_LIMIT
    else:
        if (
            not isinstance(raw_limit, int)
            or isinstance(raw_limit, bool)
            or raw_limit < 1
            or raw_limit > DIR_LIST_HARD_LIMIT
        ):
            raise _invalid_request()
        limit = raw_limit
    cursor: str | None = None
    if raw_cursor is not None:
        if (
            not isinstance(raw_cursor, str)
            or len(raw_cursor) > DIR_LIST_CURSOR_MAX
        ):
            raise _invalid_request()
        cursor = raw_cursor or None
    return limit, cursor


class _HashRpcProgress:
    """Stream hash progress to the requesting client over CONTROL frames."""

    def __init__(
        self,
        transport: MessageTransport,
        stream_id: int,
        *,
        interval: float = 0.2,
    ) -> None:
        self._transport = transport
        self._stream_id = stream_id
        self._interval = max(0.01, float(interval))
        self._lock = threading.Lock()
        self._total_files = 0
        self._total_bytes = 0
        self._done_files = 0
        self._done_bytes = 0
        self._last_sent = 0.0
        self.cancel_event = threading.Event()

    def _send_locked(self, payload: dict[str, Any]) -> None:
        try:
            self._transport.send_message(
                FrameType.CONTROL,
                self._stream_id,
                pack_envelope(payload),
            )
        except (RemoteError, OSError) as exc:
            # The peer is likely gone; stop hashing so the root lock is freed.
            log_event(
                "warning",
                "net.server",
                "hash.progress_send_failed",
                stream_id=self._stream_id,
                exc=exc,
            )
            self.cancel_event.set()

    def _payload_locked(self, phase: str) -> dict[str, Any]:
        return {
            "type": "hash_progress",
            "phase": phase,
            "files_done": self._done_files,
            "files_total": self._total_files,
            "bytes_done": self._done_bytes,
            "bytes_total": self._total_bytes,
        }

    def _maybe_send_locked(self, *, force: bool = False) -> None:
        now = time.monotonic()
        if not force and now - self._last_sent < self._interval:
            return
        self._last_sent = now
        self._send_locked(self._payload_locked("hashing"))

    def send_scanning(self) -> None:
        with self._lock:
            self._send_locked(self._payload_locked("scanning"))

    def start(self, total_files: int, total_bytes: int) -> None:
        with self._lock:
            self._total_files = max(0, int(total_files))
            self._total_bytes = max(0, int(total_bytes))
            self._done_files = 0
            self._done_bytes = 0
            self._maybe_send_locked(force=True)

    def add_file(self, byte_count: int) -> None:
        with self._lock:
            self._done_files += 1
            self._done_bytes += max(0, int(byte_count))
            force = (
                self._total_files > 0
                and self._done_files >= self._total_files
            )
            self._maybe_send_locked(force=force)

    def stop(self) -> None:
        return None

    def finish(self) -> None:
        with self._lock:
            self._send_locked(self._payload_locked("done"))


class AgentServer:
    """TCP+TLS 1.3 listener implementing the qfs remote agent protocol."""

    def __init__(
        self,
        config: AgentConfig,
        *,
        state_dir: Path | None = None,
        host: str | None = None,
        port: int | None = None,
        checkpoint_bytes: int | None = None,
        checkpoint_seconds: float | None = None,
        max_streams: int = 64,
        limits: NetLimits | None = None,
    ) -> None:
        self.config = config
        self.checkpoint_bytes = checkpoint_bytes
        self.checkpoint_seconds = checkpoint_seconds
        self.max_streams = max(1, int(max_streams))
        self.limits = limits if limits is not None else NetLimits.from_env()
        self.state_dir = ensure_private_dir(
            state_dir if state_dir is not None else agent_state_dir()
        )
        self.identity = load_or_create_identity(self.state_dir)
        self.trusted = TrustedClients(self.state_dir)
        self.invitations = PairingManager()
        self.audit = AuditLog(self.state_dir)
        self._listen_host = host if host is not None else config.listen_host
        self._listen_port = int(port if port is not None else config.listen_port)
        self._server_sock: socket.socket | None = None
        self._bound_port: int | None = None
        self._thread: threading.Thread | None = None
        self._watchdog_thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._registry = ConnectionRegistry(self.limits)
        self._workers: set[threading.Thread] = set()
        self._workers_lock = threading.Lock()
        self._context_lock = threading.Lock()
        self._ssl_context: ssl.SSLContext | None = None
        self._ssl_token: bytes | None = None

    @property
    def address(self) -> tuple[str, int]:
        return (
            self._listen_host,
            self._bound_port
            if self._bound_port is not None
            else self._listen_port,
        )

    def bind(self) -> tuple[str, int]:
        if self._server_sock is not None:
            return self.address
        family = socket.AF_INET6 if ":" in self._listen_host else socket.AF_INET
        sock = socket.socket(family, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((self._listen_host, self._listen_port))
            sock.listen(16)
            sock.settimeout(0.3)
        except OSError as exc:
            sock.close()
            raise RemoteError(
                tr("无法监听 {address}：{error}").format(
                    address=f"{self._listen_host}:{self._listen_port}",
                    error=exc,
                )
            ) from exc
        self._server_sock = sock
        self._bound_port = sock.getsockname()[1]
        return self.address

    def _start_watchdog(self) -> None:
        with self._workers_lock:
            thread = self._watchdog_thread
            if thread is not None and thread.is_alive():
                return
            thread = threading.Thread(
                target=self._watchdog_loop,
                name="qfs-agent-watchdog",
                daemon=True,
            )
            self._watchdog_thread = thread
            thread.start()

    def _watchdog_loop(self) -> None:
        interval = self.limits.watchdog
        while not self._stop.wait(interval):
            closed_idle = self._registry.close_idle(
                session_idle=self.limits.session_idle,
                exec_idle=self.limits.exec_idle,
                handshake=self.limits.handshake,
            )
            if closed_idle:
                log_event(
                    "info",
                    "net.server",
                    "session.idle_closed",
                    count=closed_idle,
                )
            self._enforce_trust()
            self._send_due_heartbeats()

    def _enforce_trust(self) -> None:
        """Disconnect authenticated sessions revoked since they connected."""
        try:
            snapshot = self.trusted.snapshot()
        except RemoteError as exc:
            # Unreadable or corrupt trust store: fail closed for every
            # authenticated connection.
            log_event(
                "error",
                "net.server",
                "trust.unreadable",
                exc=exc,
            )
            closed = self._registry.close_untrusted(None)
            if closed:
                log_event(
                    "warning",
                    "net.server",
                    "session.revoked_closed",
                    count=closed,
                    fail_closed=True,
                )
            return
        closed = self._registry.close_untrusted(snapshot.device_ids)
        if closed:
            log_event(
                "warning",
                "net.server",
                "session.revoked_closed",
                count=closed,
                fail_closed=False,
            )

    def _send_due_heartbeats(self) -> None:
        due = self._registry.due_heartbeats(
            time.monotonic(),
            self.limits.heartbeat,
            required_feature=HEARTBEAT_FEATURE,
        )
        for record in due:
            transport = record.transport
            if transport is None:
                continue
            try:
                transport.send_message(
                    FrameType.CONTROL,
                    0,
                    pack_envelope({"type": "heartbeat"}),
                    timeout=max(0.05, min(1.0, self.limits.heartbeat)),
                )
            except (RemoteError, OSError) as exc:
                log_event(
                    "debug",
                    "net.server",
                    "heartbeat.send_failed",
                    conn_id=record.conn_id,
                    exc=exc,
                )
                self._registry.close_connection(record)

    def start_background(self) -> threading.Thread:
        self.bind()
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._accept_loop, name="qfs-agent", daemon=True
        )
        self._thread.start()
        self._start_watchdog()
        return self._thread

    def serve_forever(self) -> None:
        self.bind()
        self._stop.clear()
        self._start_watchdog()
        self._accept_loop()

    def wait(self, timeout: float | None = None) -> None:
        thread = self._thread
        if thread is not None:
            thread.join(timeout)

    def _join_bounded(
        self,
        threads: list[threading.Thread],
        *,
        deadline: float,
    ) -> None:
        current = threading.current_thread()
        for thread in threads:
            if thread is current or not thread.is_alive():
                continue
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            thread.join(timeout=remaining)

    def stop(self) -> None:
        self._stop.set()
        sock = self._server_sock
        self._server_sock = None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        deadline = time.monotonic() + self.limits.stop_join
        self._registry.close_all()
        with self._workers_lock:
            accept_thread = self._thread
            watchdog_thread = self._watchdog_thread
            workers = list(self._workers)
        self._join_bounded(
            [thread for thread in (accept_thread, watchdog_thread) if thread is not None],
            deadline=deadline,
        )
        self._join_bounded(workers, deadline=deadline)

    def __enter__(self) -> "AgentServer":
        self.start_background()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.stop()

    def _accept_loop(self) -> None:
        sock = self._server_sock
        if sock is None:
            return
        while not self._stop.is_set():
            try:
                conn, addr = sock.accept()
            except socket.timeout:
                continue
            except OSError:
                if self._stop.is_set():
                    break
                continue
            peer_host = str(addr[0]) if addr else ""
            record = self._registry.admit(conn, peer_host)
            if record is None:
                log_event(
                    "warning",
                    "net.server",
                    "connection.rejected",
                    reason="limit",
                )
                close_socket(conn)
                continue
            log_event(
                "debug",
                "net.server",
                "connection.accepted",
                conn_id=record.conn_id,
            )
            thread = threading.Thread(
                target=self._run_connection,
                args=(record,),
                name=f"qfs-conn-{record.conn_id}",
                daemon=True,
            )
            with self._workers_lock:
                self._workers.add(thread)
            thread.start()

    def _run_connection(self, record: Connection) -> None:
        try:
            self._handle_connection(record)
        finally:
            with self._workers_lock:
                self._workers.discard(threading.current_thread())

    def _get_ssl_context(self) -> ssl.SSLContext:
        snapshot, pems = self.trusted.snapshot_with_certs()
        token = bytes.fromhex(snapshot.digest)
        with self._context_lock:
            if self._ssl_context is not None and self._ssl_token == token:
                return self._ssl_context
            context = create_server_ssl_context(self.identity, list(pems))
            self._ssl_context = context
            self._ssl_token = token
            return context

    def _send_error(
        self,
        transport: MessageTransport,
        stream_id: int,
        code: str,
        args: dict[str, Any] | None = None,
    ) -> None:
        header = {"ok": False, "error": {"code": code, "args": args or {}}}
        try:
            transport.send_message(
                FrameType.RESPONSE, stream_id, pack_envelope(header)
            )
        except RemoteError:
            pass

    def _handle_connection(self, record: Connection) -> None:
        tls: ssl.SSLSocket | None = None
        raw = record.sock
        try:
            context = self._get_ssl_context()
            try:
                tls = accept_server_tls(
                    raw, context, timeout=self.limits.handshake
                )
            except (OSError, ssl.SSLError, RemoteError, ProtocolError) as exc:
                log_event(
                    "warning",
                    "net.server",
                    "tls.handshake_failed",
                    conn_id=record.conn_id,
                    exc=exc,
                )
                return
            if not self._registry.update_socket(record, tls):
                return
            self._registry.set_stage(record, "tls")
            alpn = tls.selected_alpn_protocol()
            if alpn == ALPN_PAIR:
                if not self._registry.set_alpn(record, pair=True):
                    return
                self._registry.set_stage(record, "pair")
                outcome = server_pair_handshake(
                    tls,
                    identity=self.identity,
                    trusted_clients=self.trusted,
                    invitations=self.invitations,
                    source=record.peer_ip,
                )
                result = "ok" if outcome.success else (
                    "denied"
                    if outcome.error_code
                    in (
                        "pairing_failed",
                        "invitation_used",
                        "invitation_expired",
                        "no_invitation",
                        "invitation_unavailable",
                        "rate_limited",
                    )
                    else "error"
                )
                try:
                    self.audit.write(
                        operation="pair",
                        result=result,
                        device=outcome.client_id,
                        error_code=outcome.error_code,
                    )
                except OSError as exc:
                    log_event(
                        "warning",
                        "net.audit",
                        "audit.write_failed",
                        conn_id=record.conn_id,
                        op="pair",
                        exc=exc,
                    )
                log_event(
                    "info" if result == "ok" else "warning",
                    "net.server",
                    "pair.handshake",
                    conn_id=record.conn_id,
                    client_id=outcome.client_id,
                    result=result,
                    error_code=outcome.error_code,
                )
                return
            if alpn != ALPN_SESSION:
                return
            if not self._registry.set_alpn(record, pair=False):
                return
            self._registry.set_stage(record, "session")
            der = tls.getpeercert(binary_form=True)
            transport = MessageTransport(tls)
            if not isinstance(der, bytes) or not der:
                log_event(
                    "warning",
                    "net.server",
                    "auth.denied",
                    conn_id=record.conn_id,
                    error_code="unpaired",
                )
                self._send_error(transport, 0, "unpaired")
                try:
                    self.audit.write(
                        operation="session", result="denied", error_code="unpaired"
                    )
                except OSError as exc:
                    log_event(
                        "warning",
                        "net.audit",
                        "audit.write_failed",
                        conn_id=record.conn_id,
                        op="session",
                        exc=exc,
                    )
                return
            client_id = hashlib.sha256(der).hexdigest()
            if not self.trusted.is_trusted(client_id):
                log_event(
                    "warning",
                    "net.server",
                    "auth.denied",
                    conn_id=record.conn_id,
                    client_id=client_id,
                    error_code="unpaired",
                )
                self._send_error(transport, 0, "unpaired")
                try:
                    self.audit.write(
                        operation="session",
                        result="denied",
                        device=client_id,
                        error_code="unpaired",
                    )
                except OSError as exc:
                    log_event(
                        "warning",
                        "net.audit",
                        "audit.write_failed",
                        conn_id=record.conn_id,
                        client_id=client_id,
                        op="session",
                        exc=exc,
                    )
                return
            if not self._registry.set_client_id(record, client_id):
                return
            self._registry.set_transport(record, transport)
            self._registry.touch(record)
            log_event(
                "info",
                "net.server",
                "session.established",
                conn_id=record.conn_id,
                client_id=client_id,
            )
            self._serve_session(transport, client_id, record=record)
        except (OSError, ssl.SSLError, RemoteError, ProtocolError) as exc:
            log_event(
                "warning",
                "net.server",
                "connection.failed",
                conn_id=record.conn_id,
                exc=exc,
            )
        finally:
            log_event(
                "debug",
                "net.server",
                "connection.closed",
                conn_id=record.conn_id,
            )
            removed = self._registry.remove(record)
            if tls is not None:
                close_socket(tls)
            if raw is not tls:
                close_socket(raw)
            if removed is not None and removed is not tls and removed is not raw:
                close_socket(removed)

    def _serve_session(
        self,
        transport: MessageTransport,
        client_id: str,
        *,
        record: Connection | None = None,
    ) -> None:
        activity = (
            (lambda: self._registry.touch(record))
            if record is not None
            else None
        )
        while not self._stop.is_set():
            try:
                message = transport.recv_message(on_activity=activity)
            except RemoteError:
                return
            if record is not None:
                self._registry.touch(record)
            if message.ftype is FrameType.CANCEL:
                continue
            if message.ftype is FrameType.CONTROL:
                if (
                    record is not None
                    and CLIENT_HEARTBEAT_FEATURE in record.features
                    and _is_heartbeat_message(message)
                ):
                    continue
                self._send_error(transport, message.stream_id, "invalid_request")
                continue
            if message.ftype is not FrameType.REQUEST:
                self._send_error(transport, message.stream_id, "invalid_request")
                continue
            try:
                header, body = unpack_envelope(message.payload)
            except ProtocolError:
                self._send_error(
                    transport, message.stream_id, "invalid_request"
                )
                continue
            op = header.get("op")
            params = header.get("params")
            if not isinstance(op, str) or not isinstance(params, dict):
                self._send_error(
                    transport, message.stream_id, "invalid_request"
                )
                continue
            try:
                trust_now = self.trusted.snapshot()
            except RemoteError as exc:
                log_event(
                    "error",
                    "net.server",
                    "auth.trust_error",
                    conn_id=record.conn_id if record is not None else None,
                    client_id=client_id,
                    exc=exc,
                )
                self._send_error(
                    transport, message.stream_id, "trust_error"
                )
                return
            if not trust_now.allows(client_id):
                log_event(
                    "warning",
                    "net.server",
                    "auth.revoked",
                    conn_id=record.conn_id if record is not None else None,
                    client_id=client_id,
                    stream_id=message.stream_id,
                )
                self._send_error(transport, message.stream_id, "unpaired")
                return
            if op == "capabilities":
                if body:
                    self._send_error(
                        transport, message.stream_id, "invalid_request"
                    )
                    continue
                raw_features = params.get("client_features", [])
                if (
                    not isinstance(raw_features, list)
                    or len(raw_features) > 16
                    or not all(
                        isinstance(item, str) and len(item) <= 64
                        for item in raw_features
                    )
                ):
                    self._send_error(
                        transport, message.stream_id, "invalid_request"
                    )
                    continue
                if record is not None:
                    self._registry.set_features(
                        record,
                        [
                            item
                            for item in raw_features
                            if item in SUPPORTED_FEATURES
                        ],
                    )
                    log_event(
                        "debug",
                        "net.server",
                        "capabilities.negotiated",
                        conn_id=record.conn_id,
                        client_id=client_id,
                        features=sorted(record.features),
                    )
                try:
                    transport.send_message(
                        FrameType.RESPONSE,
                        message.stream_id,
                        pack_envelope(
                            {
                                "ok": True,
                                "protocol": 1,
                                "features": list(SUPPORTED_FEATURES),
                            }
                        ),
                    )
                except RemoteError:
                    return
                continue
            if op == "exec_begin":
                alias_hint, subpath_hint = _audit_target(params)
                try:
                    busy = (
                        self._registry.busy(record)
                        if record is not None
                        else nullcontext()
                    )
                    with busy:
                        execution = AgentExecution.begin(
                            self,
                            client_id=client_id,
                            params=params,
                            body=body,
                            cancel_event=(
                                record.cancel_event
                                if record is not None
                                else None
                            ),
                        )
                except RemoteError as exc:
                    code = exc.code or "internal_error"
                    log_event(
                        "warning",
                        "net.server",
                        "request.failed",
                        conn_id=record.conn_id if record is not None else None,
                        client_id=client_id,
                        op=op,
                        error_code=code,
                        exc=exc,
                    )
                    self._send_error(
                        transport,
                        message.stream_id,
                        code,
                        exc.args_data,
                    )
                    try:
                        self.audit.write(
                            operation=op,
                            result="denied"
                            if code == "permission_denied"
                            else "error",
                            device=client_id,
                            alias=alias_hint,
                            subpath=subpath_hint,
                            error_code=code,
                        )
                    except OSError as audit_exc:
                        log_event(
                            "warning",
                            "net.audit",
                            "audit.write_failed",
                            conn_id=record.conn_id
                            if record is not None
                            else None,
                            client_id=client_id,
                            op=op,
                            exc=audit_exc,
                        )
                    if code in ("unpaired", "trust_error"):
                        return
                    continue
                except Exception as exc:  # noqa: BLE001
                    log_event(
                        "error",
                        "net.server",
                        "request.internal_error",
                        conn_id=record.conn_id if record is not None else None,
                        client_id=client_id,
                        op=op,
                        exc=exc,
                    )
                    self._send_error(
                        transport, message.stream_id, "internal_error"
                    )
                    try:
                        self.audit.write(
                            operation=op,
                            result="error",
                            device=client_id,
                            alias=alias_hint,
                            subpath=subpath_hint,
                            error_code="internal_error",
                        )
                    except OSError as audit_exc:
                        log_event(
                            "warning",
                            "net.audit",
                            "audit.write_failed",
                            conn_id=record.conn_id
                            if record is not None
                            else None,
                            client_id=client_id,
                            op=op,
                            exc=audit_exc,
                        )
                    continue
                try:
                    ok_header = {"ok": True, **execution.safe_state()}
                    transport.send_message(
                        FrameType.RESPONSE,
                        message.stream_id,
                        pack_envelope(ok_header),
                    )
                except RemoteError:
                    execution.close()
                    return
                if record is not None:
                    self._registry.set_stage(record, "execution")
                serve_execution(self, transport, execution, record=record)
                return
            if body:
                self._send_error(
                    transport, message.stream_id, "invalid_request"
                )
                continue
            alias, subpath = _audit_target(params)
            try:
                busy = (
                    self._registry.busy(record)
                    if record is not None
                    else nullcontext()
                )
                with busy:
                    response_header, response_body = self._execute(
                        op,
                        params,
                        transport=transport,
                        stream_id=message.stream_id,
                    )
            except RemoteError as exc:
                code = exc.code or "internal_error"
                args = exc.args_data
                log_event(
                    "warning",
                    "net.server",
                    "request.failed",
                    conn_id=record.conn_id if record is not None else None,
                    client_id=client_id,
                    op=op,
                    error_code=code,
                    exc=exc,
                )
                self._send_error(transport, message.stream_id, code, args)
                try:
                    self.audit.write(
                        operation=op,
                        result="denied" if code == "permission_denied" else "error",
                        device=client_id,
                        alias=alias,
                        subpath=subpath,
                        error_code=code,
                    )
                except OSError as audit_exc:
                    log_event(
                        "warning",
                        "net.audit",
                        "audit.write_failed",
                        conn_id=record.conn_id if record is not None else None,
                        client_id=client_id,
                        op=op,
                        exc=audit_exc,
                    )
                continue
            except UsageError as exc:
                log_event(
                    "warning",
                    "net.server",
                    "request.failed",
                    conn_id=record.conn_id if record is not None else None,
                    client_id=client_id,
                    op=op,
                    error_code="invalid_path",
                    exc=exc,
                )
                self._send_error(
                    transport, message.stream_id, "invalid_path"
                )
                try:
                    self.audit.write(
                        operation=op,
                        result="error",
                        device=client_id,
                        alias=alias,
                        subpath=subpath,
                        error_code="invalid_path",
                    )
                except OSError as audit_exc:
                    log_event(
                        "warning",
                        "net.audit",
                        "audit.write_failed",
                        conn_id=record.conn_id if record is not None else None,
                        client_id=client_id,
                        op=op,
                        exc=audit_exc,
                    )
                continue
            except LockError as exc:
                log_event(
                    "warning",
                    "net.server",
                    "request.failed",
                    conn_id=record.conn_id if record is not None else None,
                    client_id=client_id,
                    op=op,
                    error_code="lock_busy",
                    exc=exc,
                )
                self._send_error(
                    transport,
                    message.stream_id,
                    "lock_busy",
                    {"root": alias or ""},
                )
                try:
                    self.audit.write(
                        operation=op,
                        result="error",
                        device=client_id,
                        alias=alias,
                        subpath=subpath,
                        error_code="lock_busy",
                    )
                except OSError as audit_exc:
                    log_event(
                        "warning",
                        "net.audit",
                        "audit.write_failed",
                        conn_id=record.conn_id if record is not None else None,
                        client_id=client_id,
                        op=op,
                        exc=audit_exc,
                    )
                continue
            except TableError as exc:
                log_event(
                    "warning",
                    "net.server",
                    "request.failed",
                    conn_id=record.conn_id if record is not None else None,
                    client_id=client_id,
                    op=op,
                    error_code="table_error",
                    exc=exc,
                )
                self._send_error(
                    transport, message.stream_id, "table_error"
                )
                try:
                    self.audit.write(
                        operation=op,
                        result="error",
                        device=client_id,
                        alias=alias,
                        subpath=subpath,
                        error_code="table_error",
                    )
                except OSError as audit_exc:
                    log_event(
                        "warning",
                        "net.audit",
                        "audit.write_failed",
                        conn_id=record.conn_id if record is not None else None,
                        client_id=client_id,
                        op=op,
                        exc=audit_exc,
                    )
                continue
            except (ScanError, RootError, PortableError, QfsError) as exc:
                code = "hash_failed" if op == "hash" else "internal_error"
                log_event(
                    "error",
                    "net.server",
                    "request.failed",
                    conn_id=record.conn_id if record is not None else None,
                    client_id=client_id,
                    op=op,
                    error_code=code,
                    exc=exc,
                )
                self._send_error(transport, message.stream_id, code)
                try:
                    self.audit.write(
                        operation=op,
                        result="error",
                        device=client_id,
                        alias=alias,
                        subpath=subpath,
                        error_code=code,
                    )
                except OSError as audit_exc:
                    log_event(
                        "warning",
                        "net.audit",
                        "audit.write_failed",
                        conn_id=record.conn_id if record is not None else None,
                        client_id=client_id,
                        op=op,
                        exc=audit_exc,
                    )
                continue
            except Exception as exc:  # noqa: BLE001
                log_event(
                    "error",
                    "net.server",
                    "request.internal_error",
                    conn_id=record.conn_id if record is not None else None,
                    client_id=client_id,
                    op=op,
                    exc=exc,
                )
                self._send_error(
                    transport, message.stream_id, "internal_error"
                )
                try:
                    self.audit.write(
                        operation=op,
                        result="error",
                        device=client_id,
                        alias=alias,
                        subpath=subpath,
                        error_code="internal_error",
                    )
                except OSError as audit_exc:
                    log_event(
                        "warning",
                        "net.audit",
                        "audit.write_failed",
                        conn_id=record.conn_id if record is not None else None,
                        client_id=client_id,
                        op=op,
                        exc=audit_exc,
                    )
                continue
            ok_header = dict(response_header)
            ok_header["ok"] = True
            try:
                busy = (
                    self._registry.busy(record)
                    if record is not None
                    else nullcontext()
                )
                with busy:
                    transport.send_message(
                        FrameType.RESPONSE,
                        message.stream_id,
                        pack_envelope(ok_header, response_body),
                    )
            except RemoteError:
                return
            if record is not None:
                self._registry.touch(record)
            try:
                self.audit.write(
                    operation=op,
                    result="ok",
                    device=client_id,
                    alias=alias,
                    subpath=subpath,
                    bytes_transferred=len(response_body),
                )
            except OSError:
                pass

    def _execute(
        self,
        op: str,
        params: dict[str, Any],
        *,
        transport: MessageTransport | None = None,
        stream_id: int = 0,
    ) -> tuple[dict[str, Any], bytes]:
        if op == "roots_list":
            roots = [
                {"alias": item.alias, "mode": item.mode.value}
                for item in self.config.roots
            ]
            return {"roots": roots}, b""
        if op == "dir_list":
            alias = _require_str(params, "alias", max_len=128)
            subpath = _optional_str(
                params, "subpath", max_len=MAX_REL_PATH_BYTES
            )
            limit, cursor = _validate_dir_params(params)
            _require_mode(self.config, alias, RootMode.RO)
            resolved = resolve_target(self.config, alias, subpath)
            try:
                entries, next_cursor, truncated = _scan_dir_page(
                    resolved.target_dir,
                    limit=limit,
                    cursor=cursor,
                )
            except OSError as exc:
                raise RemoteError(
                    tr("无法读取远端目录。"), code="invalid_target"
                ) from exc
            return (
                {
                    "entries": entries,
                    "next_cursor": next_cursor,
                    "truncated": truncated,
                },
                b"",
            )
        if op == "hash":
            values = _validate_hash_params(params)
            alias = values["alias"]
            _require_mode(self.config, alias, RootMode.RO)
            resolved = resolve_target(
                self.config, alias, values["subpath"]
            )
            rules = ExcludeRules(values["rules"])
            progress = (
                _HashRpcProgress(transport, stream_id)
                if transport is not None
                else None
            )
            try:
                with locked_roots([resolved.target_dir]):
                    if progress is not None:
                        progress.send_scanning()
                    build = hash_root(
                        resolved.target_dir,
                        values["role"],
                        rules,
                        rehash=values["rehash"],
                        jobs=values["jobs"],
                        progress=progress,
                        cancel_event=(
                            progress.cancel_event
                            if progress is not None
                            else None
                        ),
                    )
            except LockError as exc:
                raise RemoteError(
                    tr("远端目标正被其他操作占用：{root}").format(root=alias),
                    code="lock_busy",
                    args={"root": alias},
                ) from exc
            if progress is not None:
                progress.finish()
            return (
                {
                    "role": values["role"].value,
                    "entries": len(build.snapshot.entries),
                    "cache_hits": build.cache_hits,
                    "hashed_files": build.hashed_files,
                    "hashed_bytes": build.hashed_bytes,
                    "warnings": list(build.warnings[:20]),
                    "warning_total": len(build.warnings),
                    "created_ns": build.snapshot.created_ns,
                    "rules_sha256": build.snapshot.rules_sha256,
                },
                b"",
            )
        if op == "table_get":
            alias = _require_str(params, "alias", max_len=128)
            subpath = _optional_str(
                params, "subpath", max_len=MAX_REL_PATH_BYTES
            )
            role_text = _require_str(params, "role", max_len=8)
            if role_text not in ("src", "dst"):
                raise RemoteError(
                    tr("远端请求格式无效。"), code="invalid_request"
                )
            role = Role(role_text)
            _require_mode(self.config, alias, RootMode.RO)
            resolved = resolve_target(self.config, alias, subpath)
            if not table_exists(resolved.target_dir, role):
                raise RemoteError(
                    tr("远端缺少 {role} 角色哈希表。").format(
                        role=role.value
                    ),
                    code="missing_table",
                    args={"role": role.value},
                )
            try:
                with locked_roots([resolved.target_dir]):
                    snapshot = load_snapshot(resolved.target_dir, role)
            except LockError as exc:
                raise RemoteError(
                    tr("远端目标正被其他操作占用：{root}").format(root=alias),
                    code="lock_busy",
                    args={"root": alias},
                ) from exc
            except TableVersionError as exc:
                raise RemoteError(
                    tr("远端哈希表版本过旧，请先运行 qfs hash 重新建表。"),
                    code="table_rebuild_required",
                ) from exc
            try:
                if len(snapshot.entries) > DEFAULT_MAX_ENTRIES:
                    raise RemoteError(
                        tr("可移植快照超出大小限制。"),
                        code="snapshot_too_large",
                    )
                portable = from_hash_snapshot(snapshot)
                wire = encode_snapshot(portable, compress=True)
            except PortableError as exc:
                raise RemoteError(
                    tr("可移植快照超出大小限制。"),
                    code="snapshot_too_large",
                ) from exc
            return (
                {
                    "role": role.value,
                    "entries": len(portable.entries),
                    "created_ns": portable.created_ns,
                    "profile": portable.profile,
                    "content_digest": portable.content_digest.hex(),
                },
                wire,
            )
        raise RemoteError(
            tr("远端不支持的操作：{operation}").format(operation=op),
            code="unknown_operation",
            args={"operation": op},
        )
