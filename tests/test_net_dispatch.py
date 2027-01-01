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

import socket
import threading
import time

import pytest

from qfs.concurrency import TaskPool
from qfs.errors import CancelledError, RemoteError
from qfs.net.dispatch import Dispatcher
from qfs.net.limits import NetLimits
from qfs.net.protocol import FrameType, pack_envelope, unpack_envelope
from qfs.net.transport import MessageTransport


class _FakePeer:
    """In-process frame peer over a plain socket pair (no TLS)."""

    def __init__(self, responder) -> None:
        self.client_sock, self.server_sock = socket.socketpair()
        self.transport = MessageTransport(self.server_sock)
        self._responder = responder
        self._stop = threading.Event()
        self.heartbeats_received = 0
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        try:
            while not self._stop.is_set():
                message = self.transport.recv_message()
                if message.ftype is FrameType.CONTROL and message.stream_id == 0:
                    self.heartbeats_received += 1
                    continue
                if message.ftype is not FrameType.REQUEST:
                    continue
                try:
                    header, body = unpack_envelope(message.payload)
                except Exception:  # noqa: BLE001
                    continue
                op = header.get("op")
                if isinstance(op, str):
                    try:
                        self._responder(self, message.stream_id, op, header, body)
                    except OSError:
                        return
        except (RemoteError, OSError):
            pass

    def send_response(
        self, stream_id: int, header: dict, body: bytes = b""
    ) -> None:
        self.transport.send_message(
            FrameType.RESPONSE, stream_id, pack_envelope(header, body)
        )

    def send_error(self, stream_id: int, code: str) -> None:
        self.send_response(
            stream_id, {"ok": False, "error": {"code": code, "args": {}}}
        )

    def send_heartbeat(self) -> None:
        self.transport.send_message(
            FrameType.CONTROL, 0, pack_envelope({"type": "heartbeat"})
        )

    def close(self) -> None:
        self._stop.set()
        self.transport.close()


def test_dispatcher_negotiates_and_heartbeats_keep_rpc_alive() -> None:
    def responder(peer, stream_id, op, header, body):
        if op == "capabilities":
            peer.send_response(
                stream_id,
                {
                    "ok": True,
                    "protocol": 1,
                    "features": ["heartbeat_v1", "client_heartbeat_v1"],
                },
            )
        elif op == "slow":
            time.sleep(0.45)
            peer.send_response(stream_id, {"ok": True, "slow": True})
        else:
            peer.send_error(stream_id, "unknown_operation")

    peer = _FakePeer(responder)
    limits = NetLimits(
        rpc_idle=0.2,
        heartbeat=0.05,
        send_stall=2.0,
        legacy_rpc_idle=3.0,
        legacy_long_op_idle=3.0,
    )
    dispatcher = Dispatcher(MessageTransport(peer.client_sock), limits=limits)
    stop = threading.Event()
    try:
        features = dispatcher.negotiate()
        assert dispatcher.negotiated is True
        assert set(features) == {"heartbeat_v1", "client_heartbeat_v1"}

        def ticker() -> None:
            while not stop.wait(0.05):
                try:
                    peer.send_heartbeat()
                except (RemoteError, OSError):
                    return

        ticker_thread = threading.Thread(target=ticker, daemon=True)
        ticker_thread.start()
        try:
            started = time.monotonic()
            header, _body = dispatcher.call("slow", {})
            elapsed = time.monotonic() - started
        finally:
            stop.set()
            ticker_thread.join(1.0)
        assert header["ok"] is True
        # The RPC lasted well past rpc_idle; server heartbeats kept it alive.
        assert elapsed >= 0.4
        assert dispatcher.fatal is None
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline and peer.heartbeats_received < 1:
            time.sleep(0.02)
        assert peer.heartbeats_received >= 1
    finally:
        dispatcher.close()
        peer.close()


def test_dispatcher_times_out_on_silent_negotiated_peer() -> None:
    def responder(peer, stream_id, op, header, body):
        if op == "capabilities":
            peer.send_response(
                stream_id,
                {
                    "ok": True,
                    "protocol": 1,
                    "features": ["heartbeat_v1", "client_heartbeat_v1"],
                },
            )
        # every other request is silently ignored

    peer = _FakePeer(responder)
    limits = NetLimits(rpc_idle=0.2, heartbeat=0.05, send_stall=2.0)
    dispatcher = Dispatcher(MessageTransport(peer.client_sock), limits=limits)
    try:
        dispatcher.negotiate()
        assert dispatcher.negotiated is True
        started = time.monotonic()
        with pytest.raises(RemoteError) as excinfo:
            dispatcher.call("roots_list", {})
        elapsed = time.monotonic() - started
        assert excinfo.value.code == "timeout"
        assert 0.15 <= elapsed < 2.0
        assert isinstance(dispatcher.fatal, RemoteError)
        # A failed connection rejects further calls immediately.
        with pytest.raises(RemoteError):
            dispatcher.call("roots_list", {})
    finally:
        dispatcher.close()
        peer.close()


def test_dispatcher_falls_back_to_legacy_timeouts_for_old_agents() -> None:
    def responder(peer, stream_id, op, header, body):
        if op == "capabilities":
            peer.send_error(stream_id, "unknown_operation")
        elif op == "roots_list":
            peer.send_response(
                stream_id,
                {"ok": True, "roots": [{"alias": "backup", "mode": "ro"}]},
            )
        # long operations hang (peer never responds)

    peer = _FakePeer(responder)
    limits = NetLimits(
        rpc_idle=0.2,
        heartbeat=0.05,
        send_stall=2.0,
        legacy_rpc_idle=3.0,
        legacy_long_op_idle=0.3,
    )
    dispatcher = Dispatcher(MessageTransport(peer.client_sock), limits=limits)
    try:
        assert dispatcher.negotiate() == frozenset()
        assert dispatcher.negotiated is False
        assert dispatcher.idle_limit("rpc") == 3.0
        assert dispatcher.idle_limit("long") == 0.3
        header, _body = dispatcher.call("roots_list", {})
        assert header["roots"][0]["alias"] == "backup"
        time.sleep(0.15)
        # Legacy peers never receive heartbeat frames.
        assert peer.heartbeats_received == 0
        started = time.monotonic()
        with pytest.raises(RemoteError) as excinfo:
            dispatcher.call("hash", {})
        elapsed = time.monotonic() - started
        assert excinfo.value.code == "timeout"
        assert 0.2 <= elapsed < 1.5
    finally:
        dispatcher.close()
        peer.close()


def test_dispatcher_call_cancel_event_wakes_waiter() -> None:
    def responder(peer, stream_id, op, header, body):
        if op == "capabilities":
            peer.send_error(stream_id, "unknown_operation")
        # roots_list is never answered

    peer = _FakePeer(responder)
    limits = NetLimits(
        rpc_idle=0.3,
        heartbeat=0.05,
        send_stall=2.0,
        legacy_rpc_idle=5.0,
        legacy_long_op_idle=5.0,
    )
    dispatcher = Dispatcher(MessageTransport(peer.client_sock), limits=limits)
    try:
        assert dispatcher.negotiate() == frozenset()
        cancel = threading.Event()
        errors: list[BaseException] = []

        def caller() -> None:
            try:
                dispatcher.call("roots_list", {}, cancel_event=cancel)
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        thread = threading.Thread(target=caller, daemon=True)
        started = time.monotonic()
        thread.start()
        time.sleep(0.05)
        cancel.set()
        thread.join(timeout=2.0)
        assert not thread.is_alive()
        assert time.monotonic() - started < 2.0
        assert errors and isinstance(errors[0], CancelledError)
        assert dispatcher.fatal is None
    finally:
        dispatcher.close()
        peer.close()


def test_send_stall_aborts_connection() -> None:
    client_sock, server_sock = socket.socketpair()
    transport = MessageTransport(client_sock)
    limits = NetLimits(send_stall=0.15, rpc_idle=0.2, heartbeat=0.05)
    dispatcher = Dispatcher(transport, limits=limits)
    errors: list[BaseException] = []

    def sender() -> None:
        try:
            dispatcher.send_message(
                FrameType.REQUEST, 1, b"x" * (8 * 1024 * 1024)
            )
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    thread = threading.Thread(target=sender, daemon=True)
    try:
        started = time.monotonic()
        thread.start()
        thread.join(timeout=4.0)
        assert not thread.is_alive()
        assert errors and isinstance(errors[0], RemoteError)
        assert errors[0].code == "timeout"
        assert 0.1 <= time.monotonic() - started < 3.0
        assert isinstance(dispatcher.fatal, RemoteError)
    finally:
        dispatcher.close()
        server_sock.close()


def test_transport_send_check_runs_between_chunks() -> None:
    client_sock, server_sock = socket.socketpair()
    transport = MessageTransport(client_sock)
    stop = threading.Event()

    def drain() -> None:
        server_sock.settimeout(0.2)
        while not stop.is_set():
            try:
                chunk = server_sock.recv(65536)
            except (socket.timeout, OSError):
                continue
            if not chunk:
                return

    reader = threading.Thread(target=drain, daemon=True)
    reader.start()
    calls: list[int] = []

    def check() -> None:
        calls.append(1)
        if len(calls) >= 2:
            raise CancelledError("stop")

    try:
        with pytest.raises(CancelledError):
            transport.send_message(
                FrameType.CONTROL, 1, b"y" * (2 * 1024 * 1024), check=check
            )
        assert len(calls) >= 2
        assert transport.sending_since() is None
    finally:
        stop.set()
        transport.close()
        server_sock.close()


def test_task_pool_cancel_aware_put_drain_and_bounded_stop() -> None:
    gate = threading.Event()
    started = threading.Event()

    def work(job):
        started.set()
        gate.wait(5.0)
        return job

    pool = TaskPool(work, maximum=1, initial=1)
    pool.start()
    try:
        assert pool.put("first") is True
        assert started.wait(1.0)
        assert pool.put("second") is True
        assert pool.put("third") is True
        cancel = threading.Event()
        cancel.set()
        assert pool.put("fourth", cancel_event=cancel) is False
        assert pool.drain(timeout=0.05) is False
        assert pool.stop_workers(timeout=0.05) is False
        gate.set()
        assert pool.drain(timeout=2.0) is True
        assert pool.stop_workers(timeout=2.0) is True
        assert len(pool.results()) == 3
    finally:
        gate.set()
        pool.abort()
        pool.stop_workers(timeout=2.0)


def test_task_pool_abort_discards_queued_jobs() -> None:
    gate = threading.Event()
    started = threading.Event()

    def work(job):
        started.set()
        gate.wait(5.0)
        return job

    pool = TaskPool(work, maximum=1, initial=1)
    pool.start()
    try:
        assert pool.put("first") is True
        assert started.wait(1.0)
        assert pool.put("second") is True
        assert pool.put("third") is True
        pool.abort()
        gate.set()
        assert pool.drain(timeout=2.0) is True
        assert pool.stop_workers(timeout=2.0) is True
        assert [outcome.item for outcome in pool.results()] == ["first"]
    finally:
        gate.set()
        pool.abort()
        pool.stop_workers(timeout=2.0)
