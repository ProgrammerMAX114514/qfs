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

"""Agent connection registry, admission control, and idle watchdog support."""

from __future__ import annotations

import ipaddress
import socket
import threading
import time
from collections.abc import Callable, Iterable
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

from qfs.net.limits import NetLimits


def normalize_peer_ip(host: str) -> str:
    """Normalize IPv4-mapped IPv6 and textual addresses for quota keys."""
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return host
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        return str(address.ipv4_mapped)
    return str(address)


def close_socket(sock: socket.socket | None) -> None:
    if sock is None:
        return
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    try:
        sock.close()
    except OSError:
        pass


@dataclass(slots=True)
class Connection:
    """One accepted TCP connection, including its TLS-wrapped socket."""

    conn_id: int
    peer_ip: str
    sock: socket.socket
    created_at: float
    last_activity: float
    stage: str = "accepted"
    pair: bool = False
    client_id: str | None = None
    features: frozenset[str] = field(default_factory=frozenset)
    trust_token: str | None = None
    transport: Any = None
    last_heartbeat: float = 0.0
    busy: int = 0
    cancel_event: threading.Event = field(default_factory=threading.Event)
    closed: bool = False


class ConnectionRegistry:
    """Thread-safe registry with total/per-IP/pair admission limits."""

    def __init__(
        self,
        limits: NetLimits,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._limits = limits
        self._clock = clock
        self._lock = threading.Lock()
        self._connections: dict[int, Connection] = {}
        self._next_id = 1

    @property
    def limits(self) -> NetLimits:
        return self._limits

    def count(self) -> int:
        with self._lock:
            return len(self._connections)

    def snapshot(self) -> tuple[Connection, ...]:
        with self._lock:
            return tuple(self._connections.values())

    def admit(
        self, sock: socket.socket, peer_host: str
    ) -> Connection | None:
        peer_ip = normalize_peer_ip(peer_host)
        with self._lock:
            now = self._clock()
            total = len(self._connections)
            per_ip = sum(
                1
                for item in self._connections.values()
                if item.peer_ip == peer_ip
            )
            if (
                total >= self._limits.max_connections
                or per_ip >= self._limits.max_per_ip
            ):
                return None
            record = Connection(
                conn_id=self._next_id,
                peer_ip=peer_ip,
                sock=sock,
                created_at=now,
                last_activity=now,
            )
            self._next_id += 1
            self._connections[record.conn_id] = record
            return record

    def update_socket(
        self, record: Connection, sock: socket.socket
    ) -> bool:
        with self._lock:
            if record.closed or self._connections.get(record.conn_id) is not record:
                return False
            record.sock = sock
            record.last_activity = self._clock()
            return True

    def set_stage(self, record: Connection, stage: str) -> None:
        with self._lock:
            if self._connections.get(record.conn_id) is record:
                record.stage = stage
                record.last_activity = self._clock()

    def set_client_id(self, record: Connection, client_id: str) -> bool:
        with self._lock:
            if record.closed or self._connections.get(record.conn_id) is not record:
                return False
            record.client_id = client_id
            record.last_activity = self._clock()
            return True

    def set_alpn(
        self, record: Connection, *, pair: bool
    ) -> bool:
        with self._lock:
            if record.closed or self._connections.get(record.conn_id) is not record:
                return False
            if pair:
                pair_count = sum(
                    1 for item in self._connections.values() if item.pair
                )
                if pair_count >= self._limits.max_pair_connections:
                    return False
            record.pair = pair
            record.last_activity = self._clock()
            return True

    def touch(self, record: Connection) -> None:
        with self._lock:
            if self._connections.get(record.conn_id) is record:
                record.last_activity = self._clock()

    def set_features(
        self, record: Connection, features: Iterable[str]
    ) -> None:
        with self._lock:
            if self._connections.get(record.conn_id) is record:
                record.features = frozenset(features)
                record.last_heartbeat = self._clock()

    def set_transport(self, record: Connection, transport: Any) -> None:
        with self._lock:
            if self._connections.get(record.conn_id) is record:
                record.transport = transport

    def due_heartbeats(
        self,
        now: float,
        interval: float,
        *,
        required_feature: str,
    ) -> tuple[Connection, ...]:
        due: list[Connection] = []
        with self._lock:
            for record in self._connections.values():
                if (
                    record.closed
                    or record.transport is None
                    or required_feature not in record.features
                ):
                    continue
                if now - record.last_heartbeat >= interval:
                    record.last_heartbeat = now
                    due.append(record)
        return tuple(due)

    def close_connection(self, record: Connection) -> bool:
        with self._lock:
            current = self._connections.pop(record.conn_id, None)
            if current is None:
                return False
            record.closed = True
            record.cancel_event.set()
        close_socket(current.sock)
        return True

    @contextmanager
    def busy(self, record: Connection):
        with self._lock:
            if self._connections.get(record.conn_id) is record:
                record.busy += 1
        try:
            yield
        finally:
            with self._lock:
                if self._connections.get(record.conn_id) is record:
                    record.busy = max(0, record.busy - 1)
                    record.last_activity = self._clock()

    def remove(self, record: Connection) -> socket.socket | None:
        with self._lock:
            current = self._connections.pop(record.conn_id, None)
            if current is None:
                return None
            record.closed = True
            record.cancel_event.set()
            return current.sock

    def close_all(self) -> int:
        with self._lock:
            records = list(self._connections.values())
            self._connections.clear()
            for record in records:
                record.closed = True
                record.cancel_event.set()
        for record in records:
            close_socket(record.sock)
        return len(records)

    def close_untrusted(self, trusted_ids: frozenset[str] | None) -> int:
        """Close authenticated connections whose client is no longer trusted.

        ``trusted_ids=None`` means the trust state is unreadable and every
        authenticated connection must be closed (fail-closed).
        """
        to_close: list[Connection] = []
        with self._lock:
            for record in self._connections.values():
                if record.closed or record.client_id is None:
                    continue
                if trusted_ids is None or record.client_id not in trusted_ids:
                    to_close.append(record)
            for record in to_close:
                self._connections.pop(record.conn_id, None)
                record.closed = True
                record.cancel_event.set()
        for record in to_close:
            close_socket(record.sock)
        return len(to_close)

    def close_idle(
        self,
        *,
        session_idle: float,
        exec_idle: float,
        handshake: float,
        now: float | None = None,
    ) -> int:
        current = self._clock() if now is None else now
        to_close: list[Connection] = []
        with self._lock:
            for record in self._connections.values():
                if record.closed:
                    continue
                idle = current - record.last_activity
                if record.stage == "accepted" and current - record.created_at >= handshake:
                    to_close.append(record)
                elif (
                    record.stage == "session"
                    and record.busy == 0
                    and idle >= session_idle
                ):
                    to_close.append(record)
                elif (
                    record.stage == "execution"
                    and record.busy == 0
                    and idle >= exec_idle
                ):
                    to_close.append(record)
            for record in to_close:
                self._connections.pop(record.conn_id, None)
                record.closed = True
                record.cancel_event.set()
        for record in to_close:
            close_socket(record.sock)
        return len(to_close)
