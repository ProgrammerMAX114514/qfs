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

import time

import pytest

from qfs.errors import LockError, RemoteError
from qfs.exclude import ExcludeRules
from qfs.execution_store import unfinished_records
from qfs.fs import locked_roots
from qfs.net.client import RemoteSession, remote_roots
from qfs.net.execution import AgentExecution
from qfs.net.execution_client import RemoteExecution
from qfs.net.identity import TrustedClients, load_or_create_identity
from qfs.net.limits import NetLimits
from qfs.net.pairing import pair_with_agent
from qfs.net.uri import parse_remote_target
from qfs.planner import build_plan, plan_fingerprint
from qfs.portable import from_hash_snapshot
from qfs.remote_sync import execute_remote_prepared, prepare_remote_sync
from qfs.sync import SyncOptions
from tests.test_remote_agent import AgentEnv
from tests.test_remote_sync import RemoteEnv, _snapshots


def _wait_until(predicate, *, timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


def _root_lock_free(root) -> bool:
    try:
        with locked_roots([root]):
            return True
    except LockError:
        return False


def test_trust_snapshot_digest_changes_and_fails_closed(tmp_path) -> None:
    agent_state = tmp_path / "agent"
    client_a = load_or_create_identity(tmp_path / "a")
    client_b = load_or_create_identity(tmp_path / "b")
    trusted = TrustedClients(agent_state)
    empty = trusted.snapshot()
    assert empty.device_ids == frozenset()
    assert empty.allows(None) is False
    empty_snapshot, empty_pems = trusted.snapshot_with_certs()
    assert empty_snapshot.digest == empty.digest
    assert empty_pems == ()
    trusted.add(client_a.cert_pem)
    first = trusted.snapshot()
    assert first.allows(client_a.device_id)
    assert first.digest != empty.digest
    first_snapshot, first_pems = trusted.snapshot_with_certs()
    assert first_snapshot.digest == trusted.snapshot().digest
    assert set(first_pems) == {client_a.cert_pem}
    trusted.add(client_b.cert_pem)
    second = trusted.snapshot()
    assert second.digest != first.digest
    assert second.allows(client_b.device_id)
    _second, second_pems = trusted.snapshot_with_certs()
    assert set(second_pems) == {client_a.cert_pem, client_b.cert_pem}
    # Another instance sharing the state dir sees the updated snapshot.
    other = TrustedClients(agent_state)
    assert other.snapshot().digest == second.digest
    other.revoke(client_a.device_id[:16])
    third = trusted.snapshot()
    assert third.digest != second.digest
    assert not third.allows(client_a.device_id)
    with pytest.raises(RemoteError) as excinfo:
        trusted.verify(client_a.device_id)
    assert excinfo.value.code == "unpaired"
    trusted.verify(client_b.device_id)
    # Corrupt trust state fails closed for both checks and snapshots.
    trusted.path.write_text("{corrupt", encoding="utf-8")
    with pytest.raises(RemoteError) as excinfo:
        trusted.verify(client_b.device_id)
    assert excinfo.value.code == "trust_error"
    with pytest.raises(RemoteError):
        trusted.snapshot()
    with pytest.raises(RemoteError):
        trusted.snapshot_with_certs()


def test_revoke_closes_active_session_but_keeps_other_clients(
    tmp_path, monkeypatch
) -> None:
    limits = NetLimits(
        handshake=2.0,
        session_idle=30.0,
        exec_idle=30.0,
        heartbeat=0.05,
        watchdog=0.05,
        stop_join=0.5,
    )
    with AgentEnv(tmp_path, monkeypatch, "full", limits=limits) as env:
        env.pair("first")
        first_client_id = load_or_create_identity(env.client_state).device_id
        second_state = tmp_path / "client-two"
        invite = env.server.invitations.create_invitation()
        pair_with_agent(
            "127.0.0.1",
            env.port,
            invite.code,
            client_state_dir_path=second_state,
            name="second",
        )
        second_client_id = load_or_create_identity(second_state).device_id
        target = parse_remote_target(env.uri)
        with RemoteSession(
            target, client_state_dir_path=env.client_state
        ) as first:
            with RemoteSession(
                target, client_state_dir_path=second_state
            ) as second:
                assert remote_roots(first)
                assert remote_roots(second)
                # Revoke through a separate TrustedClients instance so the
                # watchdog must observe the on-disk change.
                TrustedClients(env.agent_state).revoke(first_client_id[:16])
                assert _wait_until(
                    lambda: {
                        record.client_id
                        for record in env.server._registry.snapshot()
                        if record.client_id
                    }
                    == {second_client_id},
                    timeout=2.0,
                )
                with pytest.raises(RemoteError):
                    remote_roots(first)
                assert remote_roots(second)
                assert second_client_id == load_or_create_identity(
                    second_state
                ).device_id


def test_revoked_session_request_is_denied_before_watchdog(
    tmp_path, monkeypatch
) -> None:
    limits = NetLimits(
        handshake=2.0,
        session_idle=30.0,
        exec_idle=30.0,
        heartbeat=0.05,
        watchdog=30.0,
        stop_join=0.5,
    )
    with AgentEnv(tmp_path, monkeypatch, "full", limits=limits) as env:
        env.pair()
        client_id = load_or_create_identity(env.client_state).device_id
        target = parse_remote_target(env.uri)
        with RemoteSession(
            target, client_state_dir_path=env.client_state
        ) as session:
            assert remote_roots(session)
            TrustedClients(env.agent_state).revoke(client_id[:16])
            with pytest.raises(RemoteError) as excinfo:
                remote_roots(session)
            assert excinfo.value.code == "unpaired"


def test_revoked_trust_blocks_finish_deletion_and_keeps_records(
    tmp_path, monkeypatch
) -> None:
    limits = NetLimits(
        handshake=2.0,
        session_idle=30.0,
        exec_idle=30.0,
        heartbeat=0.05,
        watchdog=30.0,
        stop_join=0.5,
    )
    with RemoteEnv(tmp_path, monkeypatch, "full", limits=limits) as env:
        env.pair()
        (env.src / "a.txt").write_bytes(b"new content")
        (env.dst / "extra.txt").write_bytes(b"extra")
        src_snap, dst_snap, rules = _snapshots(env)
        plan = build_plan(src_snap, dst_snap, delete=True)
        client_id = load_or_create_identity(env.client_state).device_id
        session = RemoteSession(
            env.target, client_state_dir_path=env.client_state
        )
        try:
            execution = RemoteExecution.begin(
                session,
                target=env.target,
                src_root=env.src,
                rules=rules,
                options=SyncOptions(delete=True, force=True, yes=True),
                src_snapshot=src_snap,
                baseline_digest=from_hash_snapshot(
                    dst_snap
                ).content_digest.hex(),
                plan_digest=plan_fingerprint(plan, []),
                use_existing_tables=False,
            )
            execution.upload(plan.transfers[0], control=None, token=None)
            TrustedClients(env.agent_state).revoke(client_id[:16])
            with pytest.raises(RemoteError) as excinfo:
                execution.finish()
            assert excinfo.value.code == "unpaired"
            assert (env.dst / "extra.txt").read_bytes() == b"extra"
            assert _wait_until(
                lambda: unfinished_records(env.dst) == 1, timeout=2.0
            )
            assert _wait_until(
                lambda: _root_lock_free(env.dst), timeout=2.0
            )
            execution.close()
        finally:
            session.close()


def test_revoked_trust_blocks_file_replace(tmp_path, monkeypatch) -> None:
    limits = NetLimits(
        handshake=2.0,
        session_idle=30.0,
        exec_idle=30.0,
        heartbeat=0.05,
        watchdog=30.0,
        stop_join=0.5,
    )
    with RemoteEnv(tmp_path, monkeypatch, "full", limits=limits) as env:
        env.pair()
        (env.src / "a.txt").write_bytes(b"payload")
        client_id = load_or_create_identity(env.client_state).device_id
        prepared = prepare_remote_sync(
            str(env.src),
            env.uri,
            ExcludeRules(()),
            SyncOptions(retries=0),
            emit=lambda _line: None,
        )
        original_end = AgentExecution.end_stream

        def end_with_revoke(self, stream_id, params):
            TrustedClients(env.agent_state).revoke(client_id[:16])
            return original_end(self, stream_id, params)

        monkeypatch.setattr(AgentExecution, "end_stream", end_with_revoke)
        result = execute_remote_prepared(
            prepared,
            emit=lambda _line: None,
            transfer_observer=lambda _control, _plan: None,
        )
        assert result.exit_code == 1
        assert not (env.dst / "a.txt").exists()
        assert _wait_until(
            lambda: unfinished_records(env.dst) == 1, timeout=2.0
        )
        assert _wait_until(lambda: _root_lock_free(env.dst), timeout=2.0)


def test_corrupt_trust_store_closes_active_sessions(tmp_path, monkeypatch) -> None:
    limits = NetLimits(
        handshake=2.0,
        session_idle=30.0,
        exec_idle=30.0,
        heartbeat=0.05,
        watchdog=0.05,
        stop_join=0.5,
    )
    with AgentEnv(tmp_path, monkeypatch, "full", limits=limits) as env:
        env.pair()
        target = parse_remote_target(env.uri)
        with RemoteSession(
            target, client_state_dir_path=env.client_state
        ) as session:
            assert remote_roots(session)
            env.server.trusted.path.write_text("{corrupt", encoding="utf-8")
            assert _wait_until(
                lambda: env.server._registry.count() == 0, timeout=2.0
            )
            with pytest.raises(RemoteError):
                remote_roots(session)
        with pytest.raises(RemoteError):
            RemoteSession(target, client_state_dir_path=env.client_state)
