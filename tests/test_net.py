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
import threading

import pytest

from qfs.errors import ProtocolError, RemoteError, UsageError
from qfs.net.identity import (
    PeerStore,
    TrustedClients,
    certificate_der,
    certificate_fingerprint,
    load_or_create_identity,
)
from qfs.net.pairing import (
    PairingManager,
    format_pairing_code,
    pair_with_agent,
    server_pair_handshake,
)
from qfs.net.protocol import (
    FLAG_MORE,
    Frame,
    FrameDecoder,
    FrameType,
    MessageDecoder,
    encode_frame,
    encode_message_frames,
    pack_envelope,
    unpack_envelope,
)
from qfs.net.transport import (
    ALPN_PAIR,
    ALPN_SESSION,
    MessageTransport,
    accept_server_tls,
    create_pair_client_ssl_context,
    create_server_ssl_context,
)
from qfs.net.uri import (
    DEFAULT_PORT,
    format_endpoint,
    is_remote_uri,
    parse_host_port,
    parse_remote_endpoint,
    parse_remote_target,
)


def test_remote_uri_parsing_and_validation() -> None:
    target = parse_remote_target("qfs://Host:7555/backup/photos/2026")
    assert target.host == "host"
    assert target.port == 7555
    assert target.alias == "backup"
    assert target.subpath == "photos/2026"
    assert str(target) == "qfs://host:7555/backup/photos/2026"
    assert target.endpoint == ("host", 7555)

    default = parse_remote_target("qfs://example.com/alias")
    assert default.port == DEFAULT_PORT
    ipv6 = parse_remote_target("qfs://[::1]/root")
    assert ipv6.host == "::1"
    assert ipv6.address == "[::1]:7443"
    assert format_endpoint("127.0.0.1", 7443) == "127.0.0.1:7443"
    assert is_remote_uri("QFS://host/a")
    assert not is_remote_uri("C:/tmp")

    for bad in (
        "http://host/a",
        "qfs:///alias",
        "qfs://host/",
        "qfs://host",
        "qfs://user@host/a",
        "qfs://host/a?x=1",
        "qfs://host/a#frag",
        "qfs://host/a//b",
        "qfs://host/a/../b",
        "qfs://host/a/%2e%2e/b",
        "qfs://host/a/.qfs/b",
        "qfs://host/a/CON",
        "qfs://host/a/trailing.",
        "qfs://host/a\\b",
        "qfs://host/.qfs",
        "qfs://host/bad:alias",
        "qfs://host/alias:1",
        "qfs://host:99999/alias",
    ):
        with pytest.raises(UsageError):
            parse_remote_target(bad)

    assert parse_remote_endpoint("qfs://host") == ("host", DEFAULT_PORT)
    assert parse_remote_endpoint("qfs://host:7443/") == ("host", 7443)
    with pytest.raises(UsageError):
        parse_remote_endpoint("qfs://host/alias")
    assert parse_host_port("127.0.0.1:7443") == ("127.0.0.1", 7443)
    assert parse_host_port("[::1]:7443") == ("::1", 7443)
    assert parse_host_port("127.0.0.1", default_port=7443) == (
        "127.0.0.1",
        7443,
    )
    with pytest.raises(UsageError):
        parse_host_port("")


def test_frame_and_message_decoding_boundaries() -> None:
    frame = Frame(FrameType.REQUEST, 7, b"hello", 0)
    wire = encode_frame(frame)
    decoder = FrameDecoder()
    assert decoder.feed(wire[:3]) == []
    assert decoder.feed(wire[3:7]) == []
    frames = decoder.feed(wire[7:])
    assert frames == [frame]
    assert decoder.buffered_bytes == 0

    with pytest.raises(ProtocolError):
        encode_frame(Frame(FrameType.REQUEST, 1, b"x" * (1024 * 1024 + 1)))
    with pytest.raises(ProtocolError):
        FrameDecoder().feed(b"\x02" + wire[1:])
    bad_type = bytearray(wire)
    bad_type[1] = 99
    with pytest.raises(ProtocolError):
        FrameDecoder().feed(bytes(bad_type))
    bad_flags = bytearray(wire)
    bad_flags[2:4] = b"\x00\x02"
    with pytest.raises(ProtocolError):
        MessageDecoder().feed(bytes(bad_flags))

    payload = b"ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    frames = encode_message_frames(
        FrameType.RESPONSE, 9, payload, max_frame_payload=10
    )
    assert len(frames) == 3
    decoder = MessageDecoder()
    messages = []
    for chunk in frames:
        messages.extend(decoder.feed(chunk))
    assert len(messages) == 1
    assert messages[0].stream_id == 9
    assert messages[0].payload == payload

    # Interleaved streams reassemble independently.
    one = encode_message_frames(
        FrameType.REQUEST, 1, b"A" * 15, max_frame_payload=10
    )
    two = encode_message_frames(
        FrameType.REQUEST, 2, b"B" * 25, max_frame_payload=10
    )
    combined = MessageDecoder()
    out = []
    for index in range(max(len(one), len(two))):
        chunk = b""
        if index < len(one):
            chunk += one[index]
        if index < len(two):
            chunk += two[index]
        out.extend(combined.feed(chunk))
    by_stream = {message.stream_id: message.payload for message in out}
    assert by_stream == {1: b"A" * 15, 2: b"B" * 25}

    small = MessageDecoder(max_message_bytes=20)
    with pytest.raises(ProtocolError):
        small.feed(b"".join(two))
    with pytest.raises(ProtocolError):
        encode_message_frames(
            FrameType.RESPONSE, 1, b"x" * 21, max_message_bytes=20
        )


def test_envelope_pack_unpack_limits() -> None:
    raw = pack_envelope({"ok": True, "code": "x"}, b"body")
    header, body = unpack_envelope(raw)
    assert header == {"ok": True, "code": "x"}
    assert body == b"body"
    with pytest.raises(ProtocolError):
        unpack_envelope(b"\x00\x00")
    with pytest.raises(ProtocolError):
        unpack_envelope(raw[:6])
    with pytest.raises(ProtocolError):
        unpack_envelope(raw, max_body_bytes=2)
    with pytest.raises(ProtocolError):
        pack_envelope({"x": object()})
    with pytest.raises(ProtocolError):
        pack_envelope({"ok": True}, b"xxxx", max_body_bytes=2)


def test_identity_and_trust_store_persistence(tmp_path) -> None:
    state = tmp_path / "agent-state"
    first = load_or_create_identity(state)
    second = load_or_create_identity(state)
    assert first.device_id == second.device_id
    assert first.cert_path.is_file()
    assert first.key_path.is_file()
    assert first.device_id == certificate_fingerprint(
        certificate_der(first.certificate)
    )

    client_state = tmp_path / "client-state"
    client = load_or_create_identity(client_state)
    trusted = TrustedClients(state)
    assert trusted.cert_pems() == []
    added = trusted.add(client.cert_pem)
    assert added.device_id == client.device_id
    assert trusted.is_trusted(client.device_id)
    assert [c.device_id for c in trusted.list()] == [client.device_id]
    revoked = trusted.revoke(client.device_id[:12])
    assert revoked.device_id == client.device_id
    assert trusted.list() == []

    peers = PeerStore(client_state)
    with pytest.raises(UsageError):
        peers.add(
            cert_pem=first.cert_pem,
            host="127.0.0.1",
            port=7443,
            name="  ",
        )
    peer = peers.add(
        cert_pem=first.cert_pem,
        host="127.0.0.1",
        port=7443,
        name="home",
    )
    assert peer.id == first.device_id
    assert [p.id for p in peers.find_for_endpoint("127.0.0.1", 7443)] == [
        first.device_id
    ]
    assert peers.resolve("home").id == first.device_id
    assert peers.resolve(first.device_id[:10]).id == first.device_id
    other = load_or_create_identity(tmp_path / "other-state")
    with pytest.raises(UsageError):
        peers.add(
            cert_pem=other.cert_pem,
            host="127.0.0.1",
            port=7444,
            name="HOME",
        )
    peers.remove("home")
    assert peers.list() == []


def _run_pairing_server(
    *,
    agent_state,
    trusted: TrustedClients,
    manager: PairingManager,
    outcome: dict,
    ready: threading.Event,
) -> tuple[threading.Thread, int]:
    identity = load_or_create_identity(agent_state)
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", 0))
    server.listen(2)
    port = server.getsockname()[1]

    def serve() -> None:
        ready.set()
        try:
            try:
                conn, _addr = server.accept()
            except OSError:
                return
            try:
                context = create_server_ssl_context(
                    identity, trusted.cert_pems()
                )
                tls = accept_server_tls(conn, context)
                if tls.selected_alpn_protocol() == ALPN_PAIR:
                    outcome.setdefault("pair", []).append(
                        server_pair_handshake(
                            tls,
                            identity=identity,
                            trusted_clients=trusted,
                            invitations=manager,
                            timeout=3.0,
                        )
                    )
                tls.close()
            except Exception as exc:
                outcome.setdefault("errors", []).append(repr(exc))
        finally:
            server.close()

    thread = threading.Thread(target=serve, daemon=True)
    return thread, port


def test_pairing_loopback_success_wrong_code_and_replay(tmp_path) -> None:
    agent_state = tmp_path / "agent"
    client_state = tmp_path / "client"
    load_or_create_identity(agent_state)
    client_identity = load_or_create_identity(client_state)
    trusted = TrustedClients(agent_state)
    manager = PairingManager(max_attempts=2)

    # Wrong code fails and does not create trust.
    wrong_invite = manager.create_invitation()
    outcome: dict = {}
    ready = threading.Event()
    thread, port = _run_pairing_server(
        agent_state=agent_state,
        trusted=trusted,
        manager=manager,
        outcome=outcome,
        ready=ready,
    )
    thread.start()
    ready.wait(5)
    wrong_code = "AAAAA-AAAAA"
    if wrong_code == wrong_invite.code:
        wrong_code = "BBBBB-BBBBB"
    with pytest.raises(RemoteError):
        pair_with_agent(
            "127.0.0.1",
            port,
            wrong_code,
            client_state_dir_path=client_state,
            timeout=3.0,
        )
    thread.join(3)
    assert trusted.list() == []
    assert manager.active_offer() is not None

    # Correct code succeeds once.
    invite = manager.create_invitation()
    outcome = {}
    ready = threading.Event()
    thread, port = _run_pairing_server(
        agent_state=agent_state,
        trusted=trusted,
        manager=manager,
        outcome=outcome,
        ready=ready,
    )
    thread.start()
    ready.wait(5)
    peer = pair_with_agent(
        "127.0.0.1",
        port,
        invite.code,
        client_state_dir_path=client_state,
        name="loop-agent",
        timeout=3.0,
    )
    thread.join(3)
    assert peer.name == "loop-agent"
    assert peer.id == load_or_create_identity(agent_state).device_id
    assert trusted.is_trusted(client_identity.device_id)
    assert [p.id for p in PeerStore(client_state).list()] == [peer.id]

    # Replaying the consumed invitation is rejected as a used invitation.
    outcome = {}
    ready = threading.Event()
    thread, port = _run_pairing_server(
        agent_state=agent_state,
        trusted=trusted,
        manager=manager,
        outcome=outcome,
        ready=ready,
    )
    thread.start()
    ready.wait(5)
    with pytest.raises(RemoteError):
        pair_with_agent(
            "127.0.0.1",
            port,
            invite.code,
            client_state_dir_path=client_state,
            timeout=3.0,
        )
    thread.join(3)
    assert outcome.get("pair") and not outcome["pair"][-1].success
    assert outcome["pair"][-1].error_code in (
        "no_invitation",
        "invitation_used",
        "invitation_expired",
    )


def test_pairing_invitation_expiry_attempts_and_cert_mismatch(tmp_path) -> None:
    clock = [0.0]
    manager = PairingManager(
        ttl_seconds=10.0,
        max_attempts=2,
        clock=lambda: clock[0],
        code_factory=lambda: "ABCDE" + "FGHJK",
        id_factory=lambda: "inv-1",
    )
    invite = manager.create_invitation()
    assert invite.code == format_pairing_code("ABCDEFGHJK")
    assert manager.begin("inv-1") == ("ABCDEFGHJK", None)
    clock[0] = 11.0
    assert manager.begin("inv-1") == (None, "invitation_unavailable")
    assert manager.active_offer() is None

    manager2 = PairingManager(
        max_attempts=2,
        code_factory=lambda: "ABCDE" + "FGHJK",
        id_factory=lambda: "inv-2",
    )
    manager2.create_invitation()
    manager2.record_failure("inv-2")
    assert manager2.begin("inv-2") == ("ABCDEFGHJK", None)
    manager2.record_failure("inv-2")
    assert manager2.begin("inv-2") == (None, "invitation_expired")
    # Failures only block the source that made them; other sources keep
    # their own budget and the invitation stays active.
    assert manager2.begin("inv-2", source="10.0.0.9") == (
        "ABCDEFGHJK",
        None,
    )
    assert manager2.active_offer() is not None
    assert manager2.consume("inv-2") is True

    # A server presenting a certificate fingerprint that differs from the
    # actual TLS certificate must be rejected before any client cert is sent.
    agent_state = tmp_path / "agent"
    fake_state = tmp_path / "fake"
    load_or_create_identity(agent_state)
    fake = load_or_create_identity(fake_state)
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    port = server.getsockname()[1]
    server_errors: list[str] = []

    def serve_fake() -> None:
        conn, _addr = server.accept()
        try:
            context = create_pair_client_ssl_context()
            # Reuse client context for server side with the fake cert/key.
            server_ctx = __import__("ssl").SSLContext(
                __import__("ssl").PROTOCOL_TLS_SERVER
            )
            server_ctx.minimum_version = __import__("ssl").TLSVersion.TLSv1_3
            server_ctx.maximum_version = __import__("ssl").TLSVersion.TLSv1_3
            server_ctx.load_cert_chain(
                str(fake.cert_path), str(fake.key_path)
            )
            server_ctx.set_alpn_protocols([ALPN_PAIR])
            tls = server_ctx.wrap_socket(conn, server_side=True)
            transport = MessageTransport(tls)
            payload = json.dumps(
                {
                    "type": "pair.offer",
                    "invitation_id": "inv-x",
                    "server_cert_fp": "00" * 32,
                    "server_nonce": "11" * 16,
                    "pake_message": "22" * 40,
                }
            ).encode("utf-8")
            transport.send_message(FrameType.CONTROL, 1, payload)
            # The client should abort before replying; wait briefly.
            transport.setTimeout(1.0)
            try:
                transport.recv_message()
            except RemoteError:
                pass
            transport.close()
        except Exception as exc:
            server_errors.append(repr(exc))
        finally:
            server.close()

    thread = threading.Thread(target=serve_fake, daemon=True)
    thread.start()
    with pytest.raises(RemoteError):
        pair_with_agent(
            "127.0.0.1",
            port,
            "ABCDE-FGHJK",
            client_state_dir_path=tmp_path / "client2",
            timeout=3.0,
        )
    thread.join(3)
    assert PeerStore(tmp_path / "client2").list() == []


def test_message_decoder_partial_stream_and_byte_limits() -> None:
    decoder = MessageDecoder(
        max_message_bytes=2000,
        max_partial_streams=2,
        max_partial_bytes=700,
    )
    first = encode_frame(
        Frame(FrameType.CONTROL, 1, b"a" * 400, flags=FLAG_MORE)
    )
    second = encode_frame(
        Frame(FrameType.CONTROL, 1, b"b" * 400, flags=FLAG_MORE)
    )
    assert decoder.feed(first) == []
    assert decoder.partial_streams == 1
    assert decoder.total_partial_bytes == 400
    with pytest.raises(ProtocolError):
        decoder.feed(second)
    assert decoder.partial_streams == 0
    assert decoder.total_partial_bytes == 0

    streams = MessageDecoder(
        max_message_bytes=100,
        max_partial_streams=2,
        max_partial_bytes=100,
    )
    for stream_id in (1, 2):
        assert streams.feed(
            encode_frame(
                Frame(FrameType.CONTROL, stream_id, b"x", flags=FLAG_MORE)
            )
        ) == []
    assert streams.partial_streams == 2
    with pytest.raises(ProtocolError):
        streams.feed(
            encode_frame(
                Frame(FrameType.CONTROL, 3, b"x", flags=FLAG_MORE)
            )
        )
    assert streams.partial_streams == 0
    assert streams.total_partial_bytes == 0

    complete = MessageDecoder(max_message_bytes=16)
    with pytest.raises(ProtocolError):
        complete.feed(
            encode_frame(Frame(FrameType.CONTROL, 1, b"x" * 17))
        )
    assert complete.partial_streams == 0
    assert complete.total_partial_bytes == 0


def test_message_transport_propagates_partial_limits() -> None:
    left, right = socket.socketpair()
    transport = MessageTransport(
        left,
        max_message_bytes=2048,
        max_frame_payload=512,
        max_partial_streams=2,
        max_partial_bytes=700,
    )
    try:
        right.sendall(
            encode_frame(
                Frame(FrameType.CONTROL, 1, b"a" * 400, flags=FLAG_MORE)
            )
        )
        right.sendall(
            encode_frame(
                Frame(FrameType.CONTROL, 1, b"b" * 400, flags=FLAG_MORE)
            )
        )
        with pytest.raises(ProtocolError):
            transport.recv_message()
        assert transport._decoder.partial_streams == 0
        assert transport._decoder.total_partial_bytes == 0
    finally:
        transport.close()
        right.close()

    left2, right2 = socket.socketpair()
    transport2 = MessageTransport(
        left2, max_message_bytes=100, max_partial_streams=2
    )
    try:
        for stream_id in (1, 2, 3):
            right2.sendall(
                encode_frame(
                    Frame(
                        FrameType.CONTROL,
                        stream_id,
                        b"x" * 10,
                        flags=FLAG_MORE,
                    )
                )
            )
        with pytest.raises(ProtocolError):
            transport2.recv_message()
        assert transport2._decoder.partial_streams == 0
    finally:
        transport2.close()
        right2.close()


def test_pairing_transport_uses_restricted_message_limits() -> None:
    from qfs.net.pairing import (
        PAIR_MAX_FRAME_PAYLOAD,
        PAIR_MAX_MESSAGE_BYTES,
        PAIR_MAX_PARTIAL_STREAMS,
        _pair_transport,
    )

    left, right = socket.socketpair()
    transport = _pair_transport(left)
    try:
        assert transport._max_message_bytes == PAIR_MAX_MESSAGE_BYTES
        assert transport._max_frame_payload == PAIR_MAX_FRAME_PAYLOAD
        assert (
            transport._decoder._max_partial_streams
            == PAIR_MAX_PARTIAL_STREAMS
        )
        frames = encode_message_frames(
            FrameType.CONTROL,
            1,
            b"x" * (PAIR_MAX_MESSAGE_BYTES + 1),
            max_frame_payload=PAIR_MAX_FRAME_PAYLOAD,
            max_message_bytes=PAIR_MAX_MESSAGE_BYTES + PAIR_MAX_FRAME_PAYLOAD,
        )
        with pytest.raises(ProtocolError):
            for frame in frames:
                transport._decoder.feed(frame)
        assert transport._decoder.partial_streams == 0
        assert transport._decoder.total_partial_bytes == 0
    finally:
        transport.close()
        right.close()
