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
import threading

from qfs.net.limits import NetLimits
from qfs.net.pairing import PairingManager, pair_with_agent
from qfs.net.protocol import FrameType
from qfs.net.transport import (
    ALPN_PAIR,
    MessageTransport,
    create_pair_client_ssl_context,
    open_client_tls,
)
from tests.test_remote_agent import AgentEnv


def _manager(
    *,
    clock=None,
    ids: list[str] | None = None,
    **kwargs,
) -> PairingManager:
    if ids is not None:
        iterator = iter(ids)
        id_factory = lambda: next(iterator)  # noqa: E731
    else:
        id_factory = None
    if clock is None:
        return PairingManager(
            code_factory=lambda: "ABCDEFGHJK",
            id_factory=id_factory,
            **kwargs,
        )
    return PairingManager(
        clock=lambda: clock[0],
        code_factory=lambda: "ABCDEFGHJK",
        id_factory=id_factory,
        **kwargs,
    )


def test_pairing_failures_are_isolated_per_exhausted_source() -> None:
    clock = [0.0]
    manager = _manager(clock=clock, ids=["inv-1"], max_attempts=2)
    invite = manager.create_invitation()
    # IPv4-mapped IPv6 addresses normalize to the same IPv4 source budget.
    assert manager.reserve_attempt(invite.invitation_id, source="::ffff:10.0.0.1") is None
    manager.release_attempt(
        invite.invitation_id, source="::ffff:10.0.0.1", failed=True
    )
    assert manager.reserve_attempt(invite.invitation_id, source="10.0.0.1") is None
    manager.release_attempt(
        invite.invitation_id, source="10.0.0.1", failed=True
    )
    assert manager.begin(invite.invitation_id, source="10.0.0.1") == (
        None,
        "invitation_expired",
    )
    assert (
        manager.reserve_attempt(invite.invitation_id, source="10.0.0.1")
        == "invitation_expired"
    )
    # Another source retains its full budget and the invitation stays active.
    assert manager.begin(invite.invitation_id, source="10.0.0.2") == (
        "ABCDEFGHJK",
        None,
    )
    assert manager.active_offer() is not None
    assert manager.consume(invite.invitation_id) is True


def test_pairing_attempt_reservation_refunds_malformed_and_keeps_mismatch() -> None:
    clock = [0.0]
    manager = _manager(clock=clock, ids=["inv-1"], max_attempts=2)
    invite = manager.create_invitation()
    assert manager.reserve_attempt(invite.invitation_id, source="10.0.0.3") is None
    assert manager.reserve_attempt(invite.invitation_id, source="10.0.0.3") is None
    assert (
        manager.reserve_attempt(invite.invitation_id, source="10.0.0.3")
        == "invitation_expired"
    )
    # Malformed/encoding failures refund the reserved slot.
    manager.release_attempt(
        invite.invitation_id, source="10.0.0.3", failed=False
    )
    assert manager.reserve_attempt(invite.invitation_id, source="10.0.0.3") is None
    # Confirmation mismatches consume the budget.
    manager.release_attempt(
        invite.invitation_id, source="10.0.0.3", failed=True
    )
    manager.release_attempt(
        invite.invitation_id, source="10.0.0.3", failed=True
    )
    assert (
        manager.reserve_attempt(invite.invitation_id, source="10.0.0.3")
        == "invitation_expired"
    )
    assert manager.active_offer() is not None


def test_pairing_attempt_reservation_is_atomic_under_concurrency() -> None:
    manager = _manager(ids=["inv-1"], max_attempts=3)
    invite = manager.create_invitation()
    results: list[str | None] = []
    barrier = threading.Barrier(12)

    def worker() -> None:
        barrier.wait()
        results.append(
            manager.reserve_attempt(invite.invitation_id, source="10.0.0.7")
        )

    threads = [threading.Thread(target=worker) for _ in range(12)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(5.0)
    assert len(results) == 12
    assert results.count(None) == 3
    assert all(
        item == "invitation_expired" for item in results if item is not None
    )


def test_pairing_malformed_token_bucket_refill_and_ttl() -> None:
    clock = [0.0]
    manager = _manager(
        clock=clock,
        malformed_burst=2,
        malformed_refill_per_minute=2.0,
        malformed_ttl_seconds=120.0,
    )
    for _ in range(2):
        assert manager.allow_malformed("10.0.0.1") is True
    assert manager.allow_malformed("10.0.0.1") is False
    assert manager.allow_malformed("10.0.0.2") is True
    # 2 tokens/minute: after 30.5 seconds one token is available again.
    clock[0] = 30.5
    assert manager.allow_malformed("10.0.0.1") is True
    assert manager.allow_malformed("10.0.0.1") is False
    clock[0] = 1000.0
    assert manager.malformed_sources() == 0


def test_pairing_malformed_source_table_evicts_oldest() -> None:
    clock = [0.0]
    manager = _manager(
        clock=clock,
        malformed_burst=1,
        malformed_refill_per_minute=1.0,
        max_sources=2,
        malformed_ttl_seconds=600.0,
    )
    assert manager.allow_malformed("10.0.0.1") is True  # own bucket at t=0
    clock[0] = 1.0
    assert manager.allow_malformed("10.0.0.2") is True
    assert manager.malformed_sources() == 2
    clock[0] = 2.0
    assert manager.allow_malformed("10.0.0.3") is True  # evicts oldest 10.0.0.1
    assert manager.malformed_sources() == 2
    clock[0] = 2.1
    # The evicted source starts with a fresh bucket and is denied afterwards.
    assert manager.allow_malformed("10.0.0.1") is True
    assert manager.allow_malformed("10.0.0.1") is False
    assert manager.malformed_sources() == 2


def _malformed_pair(port: int, payload: bytes) -> str:
    context = create_pair_client_ssl_context()
    tls = open_client_tls(
        context,
        "127.0.0.1",
        port,
        expect_alpn=ALPN_PAIR,
        timeout=3.0,
    )
    transport = MessageTransport(tls)
    transport.setTimeout(2.0)
    try:
        offer = transport.recv_message()
        assert offer.ftype is FrameType.CONTROL
        transport.send_message(FrameType.CONTROL, 1, payload)
        reply = transport.recv_message()
        data = json.loads(reply.payload.decode("utf-8"))
        return str(data.get("code", ""))
    finally:
        transport.close()


def test_malformed_pairing_requests_rate_limited_without_voiding_invitation(
    tmp_path, monkeypatch
) -> None:
    limits = NetLimits(
        handshake=5.0,
        max_connections=128,
        max_per_ip=64,
        max_pair_connections=32,
        session_idle=30.0,
    )
    with AgentEnv(tmp_path, monkeypatch, limits=limits) as env:
        invite = env.server.invitations.create_invitation()
        codes = [
            _malformed_pair(env.port, b"{not-json") for _ in range(6)
        ]
        assert codes[:5] == ["invalid_request"] * 5
        assert codes[5] == "rate_limited"
        active = env.server.invitations.active_offer()
        assert active is not None
        assert active[0] == invite.invitation_id
        peer = pair_with_agent(
            "127.0.0.1",
            env.port,
            invite.code,
            client_state_dir_path=env.client_state,
            name="malformed-test",
        )
        assert peer.name == "malformed-test"
