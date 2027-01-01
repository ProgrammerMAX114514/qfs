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

from __future__ import annotations

import json
import socket
import ssl
import time

import pytest

from qfs.net.client import RemoteSession, remote_roots
from qfs.net.identity import load_or_create_identity
from qfs.net.limits import NET_LIMITS_ENV, NetLimits
from qfs.net.registry import ConnectionRegistry, normalize_peer_ip
from qfs.net.transport import (
    ALPN_SESSION,
    create_session_client_ssl_context,
    open_client_tls,
)
from qfs.net.uri import parse_remote_target
from tests.test_remote_agent import AgentEnv


def _wait_until(predicate, *, timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


def test_net_limits_defaults_env_and_validation() -> None:
    defaults = NetLimits()
    assert defaults.max_connections == 64
    assert defaults.max_per_ip == 8
    assert defaults.handshake == 10.0
    assert defaults.session_idle == 300.0

    merged = NetLimits.from_env(
        {
            NET_LIMITS_ENV: json.dumps(
                {
                    "max_connections": 12,
                    "handshake": 2.5,
                    "legacy_long_op_idle": 1800,
                }
            )
        }
    )
    assert merged.max_connections == 12
    assert merged.handshake == 2.5
    assert merged.legacy_long_op_idle == 1800.0
    assert merged.connect == defaults.connect

    base = NetLimits(max_connections=5)
    assert NetLimits.from_env({}, base=base) is base
    assert NetLimits.from_env({NET_LIMITS_ENV: "  "}, base=base) is base
    assert NetLimits.from_env({NET_LIMITS_ENV: '{"max_connections": 7}'}).max_connections == 7

    for bad in (
        "{",
        "[]",
        '{"unknown": 1}',
        '{"max_connections": true}',
        '{"max_connections": 0}',
        '{"handshake": -1}',
        '{"handshake": "5"}',
    ):
        with pytest.raises(ValueError):
            NetLimits.from_env({NET_LIMITS_ENV: bad})

    with pytest.raises(ValueError):
        NetLimits(max_per_ip=0)
    with pytest.raises(ValueError):
        NetLimits(handshake=float("nan"))


def test_registry_normalizes_mapped_ipv6_and_counts() -> None:
    assert normalize_peer_ip("::ffff:127.0.0.1") == "127.0.0.1"
    assert normalize_peer_ip("::1") == "::1"
    assert normalize_peer_ip("not-an-ip") == "not-an-ip"

    limits = NetLimits(max_connections=2, max_per_ip=1)
    registry = ConnectionRegistry(limits)
    first = registry.admit(object(), "::ffff:10.0.0.1")
    assert first is not None
    assert first.peer_ip == "10.0.0.1"
    assert registry.admit(object(), "10.0.0.1") is None
    second = registry.admit(object(), "10.0.0.2")
    assert second is not None
    assert registry.admit(object(), "10.0.0.3") is None
    assert registry.set_client_id(first, "device-1") is True
    assert first.client_id == "device-1"
    registry.remove(first)
    assert registry.set_client_id(first, "device-2") is False
    assert first.client_id == "device-1"
    registry.remove(second)
    assert registry.count() == 0


def test_server_rejects_connections_over_total_limit_and_keeps_session(
    tmp_path, monkeypatch
) -> None:
    limits = NetLimits(
        max_connections=2,
        max_per_ip=4,
        handshake=2.0,
        session_idle=30.0,
        watchdog=0.05,
    )
    with AgentEnv(tmp_path, monkeypatch, limits=limits) as env:
        env.pair()
        target = parse_remote_target(env.uri)
        stalled: list[socket.socket] = []
        rejected: socket.socket | None = None
        try:
            with RemoteSession(target) as session:
                assert remote_roots(session)
                stalled.append(
                    socket.create_connection(("127.0.0.1", env.port), timeout=2.0)
                )
                assert _wait_until(lambda: env.server._registry.count() == 2)
                rejected = socket.create_connection(
                    ("127.0.0.1", env.port), timeout=2.0
                )
                rejected.settimeout(2.0)
                assert rejected.recv(1) == b""
                assert remote_roots(session)
        finally:
            if rejected is not None:
                rejected.close()
            for sock in stalled:
                sock.close()


def test_server_rejects_connections_over_per_ip_limit(tmp_path, monkeypatch) -> None:
    limits = NetLimits(
        max_connections=10,
        max_per_ip=1,
        handshake=2.0,
        session_idle=30.0,
        watchdog=0.05,
    )
    with AgentEnv(tmp_path, monkeypatch, limits=limits) as env:
        env.pair()
        target = parse_remote_target(env.uri)
        extra: socket.socket | None = None
        try:
            with RemoteSession(target) as session:
                assert remote_roots(session)
                extra = socket.create_connection(
                    ("127.0.0.1", env.port), timeout=2.0
                )
                extra.settimeout(2.0)
                assert extra.recv(1) == b""
                assert remote_roots(session)
        finally:
            if extra is not None:
                extra.close()


def test_server_ssl_context_is_reused_for_same_trust_set(
    tmp_path, monkeypatch
) -> None:
    import qfs.net.server as server_module

    calls: list[object] = []
    original = server_module.create_server_ssl_context

    def counting(*args, **kwargs):
        calls.append(object())
        return original(*args, **kwargs)

    monkeypatch.setattr(server_module, "create_server_ssl_context", counting)
    limits = NetLimits(
        handshake=2.0, session_idle=30.0, watchdog=0.05
    )
    with AgentEnv(tmp_path, monkeypatch, limits=limits) as env:
        env.pair()
        calls_after_pair = len(calls)
        with RemoteSession(parse_remote_target(env.uri)) as session:
            assert remote_roots(session)
        calls_after_first_session = len(calls)
        assert calls_after_first_session - calls_after_pair <= 1
        with RemoteSession(parse_remote_target(env.uri)) as session:
            assert remote_roots(session)
        assert len(calls) == calls_after_first_session


def test_incomplete_tls_handshake_is_closed_promptly(tmp_path, monkeypatch) -> None:
    limits = NetLimits(
        handshake=0.2,
        watchdog=0.05,
        stop_join=0.5,
        session_idle=30.0,
    )
    with AgentEnv(tmp_path, monkeypatch, limits=limits) as env:
        stalled = socket.create_connection(("127.0.0.1", env.port), timeout=2.0)
        try:
            stalled.settimeout(2.0)
            started = time.monotonic()
            try:
                data = stalled.recv(1)
            except (ConnectionResetError, OSError):
                data = b""
            assert data == b""
            assert time.monotonic() - started < 1.5
            assert _wait_until(lambda: env.server._registry.count() == 0)
        finally:
            stalled.close()
        env.pair()
        with RemoteSession(parse_remote_target(env.uri)) as session:
            assert remote_roots(session)


def test_idle_session_is_closed_by_watchdog(tmp_path, monkeypatch) -> None:
    limits = NetLimits(
        handshake=1.0,
        session_idle=0.25,
        watchdog=0.05,
        stop_join=0.5,
    )
    with AgentEnv(tmp_path, monkeypatch, limits=limits) as env:
        env.pair()
        identity = load_or_create_identity(env.client_state)
        context = create_session_client_ssl_context(
            identity, [env.server.identity.cert_pem]
        )
        tls = open_client_tls(
            context,
            "127.0.0.1",
            env.port,
            expect_alpn=ALPN_SESSION,
            timeout=3.0,
        )
        try:
            tls.settimeout(2.0)
            started = time.monotonic()
            try:
                data = tls.recv(1)
            except (OSError, ssl.SSLError):
                data = b""
            assert data == b""
            assert time.monotonic() - started < 1.5
        finally:
            tls.close()
        assert _wait_until(lambda: env.server._registry.count() == 0)


def test_stop_is_bounded_with_stalled_handshakes(tmp_path, monkeypatch) -> None:
    limits = NetLimits(
        handshake=10.0,
        watchdog=0.05,
        stop_join=0.3,
    )
    env = AgentEnv(tmp_path, monkeypatch, limits=limits)
    sockets: list[socket.socket] = []
    try:
        for _ in range(3):
            sockets.append(
                socket.create_connection(("127.0.0.1", env.port), timeout=2.0)
            )
        assert _wait_until(lambda: env.server._registry.count() == 3)
        started = time.monotonic()
        env.server.stop()
        elapsed = time.monotonic() - started
        assert elapsed < 2.0
        for sock in sockets:
            sock.settimeout(1.0)
            try:
                assert sock.recv(1) == b""
            except (ConnectionResetError, OSError):
                pass
    finally:
        for sock in sockets:
            sock.close()
        env.server.stop()
