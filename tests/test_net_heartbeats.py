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

import threading
import time

import pytest

from qfs import hashing
from qfs.errors import CancelledError, LockError, RemoteError
from qfs.exclude import ExcludeRules
from qfs.execution_store import unfinished_records
from qfs.fs import locked_roots, make_path_key
from qfs.models import Entry, EntryKind, Role, SyncPlan
from qfs.net.client import (
    RemoteSession,
    remote_hash,
    remote_table_snapshot,
)
from qfs.net.execution_client import RemoteExecution
from qfs.net.identity import load_or_create_identity
from qfs.net.limits import NetLimits
from qfs.net.protocol import (
    FrameType,
    encode_message_frames,
    pack_envelope,
    unpack_envelope,
)
from qfs.net.transport import (
    ALPN_SESSION,
    MessageTransport,
    create_session_client_ssl_context,
    open_client_tls,
)
from qfs.planner import build_plan, plan_fingerprint
from qfs.portable import from_hash_snapshot
from qfs.sync import SyncOptions, _delete_extras, _purge_tree
from tests.test_net_limits import _wait_until
from tests.test_remote_agent import AgentEnv
from tests.test_remote_sync import RemoteEnv


def _raw_session(env: AgentEnv):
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
    tls.settimeout(1.0)
    return tls, MessageTransport(tls)


def _wait_response(transport: MessageTransport, stream_id: int):
    while True:
        message = transport.recv_message()
        if message.stream_id != stream_id:
            continue
        if message.ftype is FrameType.RESPONSE:
            header, body = unpack_envelope(message.payload)
            return header, body


def _heartbeat_type(message) -> bool:
    if message.ftype is not FrameType.CONTROL or message.stream_id != 0:
        return False
    try:
        header, body = unpack_envelope(message.payload)
    except Exception:  # noqa: BLE001
        return False
    return not body and header.get("type") == "heartbeat"


def test_capabilities_negotiation_heartbeats_and_client_heartbeat(
    tmp_path, monkeypatch
) -> None:
    limits = NetLimits(
        handshake=2.0,
        session_idle=30.0,
        heartbeat=0.04,
        watchdog=0.01,
    )
    with AgentEnv(tmp_path, monkeypatch, limits=limits) as env:
        env.pair()
        tls, transport = _raw_session(env)
        try:
            transport.send_message(
                FrameType.REQUEST,
                1,
                pack_envelope(
                    {
                        "op": "capabilities",
                        "params": {
                            "client_features": [
                                "heartbeat_v1",
                                "client_heartbeat_v1",
                            ]
                        },
                    }
                ),
            )
            header, _body = _wait_response(transport, 1)
            assert header["ok"] is True
            assert "heartbeat_v1" in header["features"]
            assert "client_heartbeat_v1" in header["features"]

            heartbeat = None
            deadline = time.monotonic() + 1.0
            while time.monotonic() < deadline:
                message = transport.recv_message()
                if _heartbeat_type(message):
                    heartbeat = message
                    break
            assert heartbeat is not None

            transport.send_message(
                FrameType.CONTROL,
                0,
                pack_envelope({"type": "heartbeat"}),
            )
            transport.send_message(
                FrameType.REQUEST,
                3,
                pack_envelope({"op": "roots_list", "params": {}}),
            )
            response, _body = _wait_response(transport, 3)
            assert response["ok"] is True
            assert response["roots"][0]["alias"] == "backup"
        finally:
            transport.close()
            tls.close()


def test_old_client_without_capabilities_receives_no_heartbeats(
    tmp_path, monkeypatch
) -> None:
    limits = NetLimits(
        handshake=2.0,
        session_idle=30.0,
        heartbeat=0.03,
        watchdog=0.01,
    )
    with AgentEnv(tmp_path, monkeypatch, limits=limits) as env:
        env.pair()
        tls, transport = _raw_session(env)
        try:
            transport.send_message(
                FrameType.REQUEST,
                1,
                pack_envelope({"op": "roots_list", "params": {}}),
            )
            header, _body = _wait_response(transport, 1)
            assert header["ok"] is True
            transport.setTimeout(0.15)
            with pytest.raises(RemoteError):
                transport.recv_message()
        finally:
            transport.close()
            tls.close()


def test_server_sends_heartbeats_during_busy_rpc_and_protects_idle_timeout(
    tmp_path, monkeypatch
) -> None:
    limits = NetLimits(
        handshake=2.0,
        session_idle=0.15,
        heartbeat=0.03,
        watchdog=0.01,
    )
    with AgentEnv(tmp_path, monkeypatch, limits=limits) as env:
        env.pair()
        original = env.server._execute

        def slow_execute(op, params, **kwargs):
            if op == "roots_list":
                time.sleep(0.3)
            return original(op, params, **kwargs)

        monkeypatch.setattr(env.server, "_execute", slow_execute)
        tls, transport = _raw_session(env)
        try:
            transport.send_message(
                FrameType.REQUEST,
                1,
                pack_envelope(
                    {
                        "op": "capabilities",
                        "params": {"client_features": ["heartbeat_v1"]},
                    }
                ),
            )
            _wait_response(transport, 1)
            started = time.monotonic()
            transport.send_message(
                FrameType.REQUEST,
                3,
                pack_envelope({"op": "roots_list", "params": {}}),
            )
            heartbeats = 0
            response = None
            while response is None:
                message = transport.recv_message()
                if _heartbeat_type(message):
                    heartbeats += 1
                    continue
                if (
                    message.stream_id == 3
                    and message.ftype is FrameType.RESPONSE
                ):
                    response, _body = unpack_envelope(message.payload)
            elapsed = time.monotonic() - started
            assert response["ok"] is True
            assert elapsed >= 0.25
            assert heartbeats >= 2
        finally:
            transport.close()
            tls.close()


def _prepared_execution(env: RemoteEnv, *, negotiate: bool = True):
    rules = ExcludeRules(())
    src_snap = hashing.hash_root(env.src, Role.SRC, rules).snapshot
    with RemoteSession(
        env.target, client_state_dir_path=env.client_state
    ) as session:
        remote_hash(session, env.target, Role.DST, rules)
        dst_snap = remote_table_snapshot(session, env.target, Role.DST)
    plan = build_plan(src_snap, dst_snap, delete=False)
    session = RemoteSession(
        env.target,
        client_state_dir_path=env.client_state,
        negotiate=negotiate,
    )
    return session, rules, src_snap, dst_snap, plan


def test_idle_execution_times_out_releases_root_lock_and_keeps_record(
    tmp_path, monkeypatch
) -> None:
    limits = NetLimits(
        handshake=1.0,
        session_idle=10.0,
        exec_idle=0.25,
        heartbeat=0.05,
        watchdog=0.03,
        stop_join=0.5,
    )
    with RemoteEnv(tmp_path, monkeypatch, "full", limits=limits) as env:
        env.pair()
        (env.src / "a.txt").write_bytes(b"payload")
        # negotiate=False models a legacy client without heartbeats so the
        # server-side idle watchdog can fire.
        session, rules, src_snap, dst_snap, plan = _prepared_execution(
            env, negotiate=False
        )
        execution = RemoteExecution.begin(
            session,
            target=env.target,
            src_root=env.src,
            rules=rules,
            options=SyncOptions(),
            src_snapshot=src_snap,
            baseline_digest=from_hash_snapshot(dst_snap).content_digest.hex(),
            plan_digest=plan_fingerprint(plan, []),
            use_existing_tables=False,
        )
        try:
            assert _wait_until(lambda: unfinished_records(env.dst) == 1)
            assert _wait_until(
                lambda: env.server._registry.count() == 0, timeout=2.0
            )
            released = False
            deadline = time.monotonic() + 1.5
            while time.monotonic() < deadline:
                try:
                    with locked_roots([env.dst]):
                        pass
                    released = True
                    break
                except LockError:
                    time.sleep(0.02)
            assert released
            assert unfinished_records(env.dst) == 1
        finally:
            execution.close()
            session.close()


def test_client_heartbeats_keep_paused_execution_alive(
    tmp_path, monkeypatch
) -> None:
    limits = NetLimits(
        handshake=1.0,
        session_idle=10.0,
        exec_idle=0.25,
        heartbeat=0.04,
        watchdog=0.02,
        stop_join=0.5,
    )
    with RemoteEnv(tmp_path, monkeypatch, "full", limits=limits) as env:
        env.pair()
        monkeypatch.setenv(
            "QFS_NET_LIMITS",
            '{"heartbeat": 0.04, "rpc_idle": 10.0, "hash_idle": 10.0}',
        )
        session, rules, src_snap, dst_snap, plan = _prepared_execution(env)
        try:
            assert session.dispatcher.negotiated is True
            assert "client_heartbeat_v1" in session.dispatcher.features
            execution = RemoteExecution.begin(
                session,
                target=env.target,
                src_root=env.src,
                rules=rules,
                options=SyncOptions(),
                src_snapshot=src_snap,
                baseline_digest=from_hash_snapshot(dst_snap).content_digest.hex(),
                plan_digest=plan_fingerprint(plan, []),
                use_existing_tables=False,
            )
            # Idle for longer than exec_idle; the built-in client heartbeat
            # thread must keep the execution connection alive.
            time.sleep(0.6)
            assert env.server._registry.count() >= 1
            summary = execution.finish()
            assert summary.get("exit_code") == 0
        finally:
            try:
                execution.close()
            except NameError:
                pass
            session.close()
        assert _wait_until(lambda: unfinished_records(env.dst) == 0)


def test_delete_and_purge_check_cancellation_checkpoints(tmp_path) -> None:
    event = threading.Event()
    extra = tmp_path / "extra.txt"
    extra.write_bytes(b"extra")
    st = extra.stat()
    entry = Entry(
        rel_path="extra.txt",
        path_key=make_path_key("extra.txt"),
        kind=EntryKind.FILE,
        size=st.st_size,
        mtime_ns=st.st_mtime_ns,
    )
    plan = SyncPlan(deletions=[entry])
    event.set()
    with pytest.raises(CancelledError):
        _delete_extras(tmp_path, plan, cancel_event=event)
    assert extra.exists()

    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "nested").mkdir()
    (tree / "nested" / "f.txt").write_bytes(b"x")
    with pytest.raises(CancelledError):
        _purge_tree(tree, cancel_event=event)
    assert (tree / "nested" / "f.txt").exists()


def test_server_activity_during_long_message_receive(tmp_path, monkeypatch) -> None:
    limits = NetLimits(
        handshake=1.0,
        session_idle=0.2,
        watchdog=0.03,
        heartbeat=0.05,
        stop_join=0.5,
    )
    with AgentEnv(tmp_path, monkeypatch, limits=limits) as env:
        env.pair()
        tls, transport = _raw_session(env)
        transport.setTimeout(2.0)
        try:
            payload = pack_envelope(
                {"op": "roots_list", "params": {"pad": "x" * 400}}
            )
            data = b"".join(
                encode_message_frames(FrameType.REQUEST, 1, payload)
            )
            # Trickle the request over longer than session_idle; per-chunk
            # activity must keep the session alive until the message completes.
            for index in range(0, len(data), 16):
                sent = tls.send(data[index : index + 16])
                assert sent > 0
                time.sleep(0.02)
            started = time.monotonic()
            header, _body = _wait_response(transport, 1)
            assert header["ok"] is True
            assert time.monotonic() - started < 1.5
            assert env.server._registry.count() == 1
        finally:
            transport.close()
            tls.close()
