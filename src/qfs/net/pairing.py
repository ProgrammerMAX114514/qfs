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

"""One-time-code SPAKE2 pairing bound to the TLS certificates."""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import ssl
import struct
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from spake2.spake2 import SPAKE2_A, SPAKE2_B, SPAKEError

from qfs.errors import ProtocolError, RemoteError, UsageError
from qfs.i18n import tr
from qfs.net.identity import (
    DeviceIdentity,
    Peer,
    PeerStore,
    TrustedClients,
    certificate_der,
    certificate_fingerprint,
    client_state_dir,
    ensure_private_dir,
    load_or_create_identity,
    validate_device_certificate,
)
from qfs.net.protocol import FrameType
from qfs.net.transport import (
    ALPN_PAIR,
    MessageTransport,
    create_pair_client_ssl_context,
    open_client_tls,
)

_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
_CODE_LENGTH = 10
DEFAULT_TTL_SECONDS = 300.0
DEFAULT_MAX_ATTEMPTS = 5
DEFAULT_PAIR_TIMEOUT = 15.0
PAIR_MAX_MESSAGE_BYTES = 1024 * 1024
PAIR_MAX_FRAME_PAYLOAD = 64 * 1024
PAIR_MAX_PARTIAL_STREAMS = 2


def _pair_transport(tls: ssl.SSLSocket) -> MessageTransport:
    return MessageTransport(
        tls,
        max_message_bytes=PAIR_MAX_MESSAGE_BYTES,
        max_frame_payload=PAIR_MAX_FRAME_PAYLOAD,
        max_partial_streams=PAIR_MAX_PARTIAL_STREAMS,
        max_partial_bytes=PAIR_MAX_MESSAGE_BYTES,
    )

_SPAKE_ID_A = b"qfs-client"
_SPAKE_ID_B = b"qfs-agent"
_CONFIRM_CLIENT_LABEL = b"qfs-pair-confirm-client-v1"
_CONFIRM_SERVER_LABEL = b"qfs-pair-confirm-server-v1"


def _normalize_code_text(code: str) -> str:
    return "".join(ch for ch in code.upper() if ch not in (" ", "-", "\t"))


def format_pairing_code(code: str) -> str:
    normalized = _normalize_code_text(code)
    if len(normalized) == _CODE_LENGTH:
        return f"{normalized[:5]}-{normalized[5:]}"
    return normalized


def normalize_pairing_code(code: str) -> str:
    normalized = _normalize_code_text(code)
    if len(normalized) != _CODE_LENGTH or any(
        ch not in _CODE_ALPHABET for ch in normalized
    ):
        raise UsageError(tr("配对码格式无效。"))
    return normalized


@dataclass(frozen=True, slots=True)
class PairingInvitation:
    invitation_id: str
    code: str
    expires_at: float


@dataclass(slots=True)
class _ActiveInvitation:
    invitation_id: str
    code: str
    expires_at: float
    attempts_left: int


class PairingManager:
    """In-memory one-time pairing codes with expiry and attempt limits."""

    def __init__(
        self,
        *,
        ttl_seconds: float = DEFAULT_TTL_SECONDS,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        clock: Callable[[], float] = time.monotonic,
        code_factory: Callable[[], str] | None = None,
        id_factory: Callable[[], str] | None = None,
    ) -> None:
        self._ttl = float(ttl_seconds)
        self._max_attempts = max(1, int(max_attempts))
        self._clock = clock
        self._code_factory = code_factory or self._random_code
        self._id_factory = id_factory or (lambda: secrets.token_hex(16))
        self._lock = threading.Lock()
        self._active: _ActiveInvitation | None = None
        self._used: dict[str, float] = {}

    @staticmethod
    def _random_code() -> str:
        return "".join(
            secrets.choice(_CODE_ALPHABET) for _ in range(_CODE_LENGTH)
        )

    def _prune_locked(self, now: float) -> None:
        cutoff = now - self._ttl * 2
        for invitation_id, used_at in list(self._used.items()):
            if used_at < cutoff:
                self._used.pop(invitation_id, None)
        if self._active is not None and now >= self._active.expires_at:
            self._active = None

    def create_invitation(self) -> PairingInvitation:
        with self._lock:
            now = self._clock()
            self._prune_locked(now)
            code = normalize_pairing_code(self._code_factory())
            invitation_id = self._id_factory()
            expires_at = now + self._ttl
            self._active = _ActiveInvitation(
                invitation_id=invitation_id,
                code=code,
                expires_at=expires_at,
                attempts_left=self._max_attempts,
            )
            return PairingInvitation(
                invitation_id=invitation_id,
                code=format_pairing_code(code),
                expires_at=expires_at,
            )

    def active_offer(self) -> tuple[str, str, float] | None:
        with self._lock:
            now = self._clock()
            self._prune_locked(now)
            active = self._active
            if active is None:
                return None
            return (
                active.invitation_id,
                active.code,
                max(0.0, active.expires_at - now),
            )

    def begin(self, invitation_id: str) -> tuple[str | None, str | None]:
        """Return (normalized_code, error_code) without consuming."""
        with self._lock:
            now = self._clock()
            self._prune_locked(now)
            if invitation_id in self._used:
                return None, "invitation_used"
            active = self._active
            if active is None or active.invitation_id != invitation_id:
                return None, "invitation_unavailable"
            return active.code, None

    def record_failure(self, invitation_id: str) -> None:
        with self._lock:
            now = self._clock()
            self._prune_locked(now)
            active = self._active
            if active is None or active.invitation_id != invitation_id:
                return
            active.attempts_left -= 1
            if active.attempts_left <= 0:
                self._active = None

    def consume(self, invitation_id: str) -> bool:
        with self._lock:
            now = self._clock()
            self._prune_locked(now)
            active = self._active
            if active is None or active.invitation_id != invitation_id:
                return False
            self._active = None
            self._used[invitation_id] = now
            return True


@dataclass(frozen=True, slots=True)
class PairingOutcome:
    success: bool
    client_id: str | None = None
    error_code: str | None = None


def _field(data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + data


def _pair_transcript(
    *,
    invitation_id: str,
    server_cert_fp: str,
    client_cert_fp: str,
    server_nonce: bytes,
    client_nonce: bytes,
    pake_server: bytes,
    pake_client: bytes,
) -> bytes:
    return b"".join(
        [
            b"qfs-pair-v1",
            _field(invitation_id.encode("ascii")),
            _field(server_cert_fp.encode("ascii")),
            _field(client_cert_fp.encode("ascii")),
            _field(server_nonce),
            _field(client_nonce),
            _field(pake_server),
            _field(pake_client),
        ]
    )


def _confirmation(key: bytes, label: bytes, transcript: bytes) -> bytes:
    return hmac.new(key, label + transcript, hashlib.sha256).digest()


def _send_control_json(
    transport: MessageTransport, payload: dict[str, object]
) -> None:
    data = json.dumps(
        payload, ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")
    transport.send_message(FrameType.CONTROL, 1, data)


def _recv_control_json(
    transport: MessageTransport,
    *,
    max_bytes: int = PAIR_MAX_MESSAGE_BYTES,
) -> dict[str, object]:
    message = transport.recv_message()
    if message.ftype is not FrameType.CONTROL:
        raise ProtocolError(tr("配对阶段收到意外的协议消息。"))
    if len(message.payload) > max_bytes:
        raise ProtocolError(tr("配对消息超过长度限制。"))
    try:
        value = json.loads(message.payload.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ProtocolError(tr("配对消息格式无效。")) from exc
    if not isinstance(value, dict):
        raise ProtocolError(tr("配对消息格式无效。"))
    return value


def _send_pair_error(transport: MessageTransport, code: str) -> None:
    try:
        _send_control_json(transport, {"type": "pair.error", "code": code})
    except RemoteError:
        pass


def _require_str(
    payload: dict[str, object], key: str, *, max_length: int = 4096
) -> str:
    value = payload.get(key)
    if not isinstance(value, str) or not value or len(value) > max_length:
        raise ProtocolError(tr("配对消息字段无效：{field}").format(field=key))
    return value


def _require_hex(
    payload: dict[str, object], key: str, *, exact_bytes: int | None = None
) -> bytes:
    text = _require_str(payload, key, max_length=exact_bytes * 2 + 64 if exact_bytes else 131072)
    try:
        raw = bytes.fromhex(text)
    except ValueError as exc:
        raise ProtocolError(
            tr("配对消息字段无效：{field}").format(field=key)
        ) from exc
    if exact_bytes is not None and len(raw) != exact_bytes:
        raise ProtocolError(
            tr("配对消息字段无效：{field}").format(field=key)
        )
    return raw


def server_pair_handshake(
    tls: ssl.SSLSocket,
    *,
    identity: DeviceIdentity,
    trusted_clients: TrustedClients,
    invitations: PairingManager,
    timeout: float = DEFAULT_PAIR_TIMEOUT,
) -> PairingOutcome:
    """Run the agent side of the pairing exchange on an ALPN pair socket."""
    transport = _pair_transport(tls)
    try:
        transport.setTimeout(timeout)
        offer = invitations.active_offer()
        if offer is None:
            _send_pair_error(transport, "no_invitation")
            return PairingOutcome(False, error_code="no_invitation")
        invitation_id, code, _remaining = offer
        server_nonce = secrets.token_bytes(16)
        server_fp = certificate_fingerprint(
            certificate_der(identity.certificate)
        )
        spake = SPAKE2_B(
            code.encode("ascii"), idA=_SPAKE_ID_A, idB=_SPAKE_ID_B
        )
        pake_server = spake.start()
        _send_control_json(
            transport,
            {
                "type": "pair.offer",
                "invitation_id": invitation_id,
                "server_cert_fp": server_fp,
                "server_nonce": server_nonce.hex(),
                "pake_message": pake_server.hex(),
            },
        )
        try:
            request = _recv_control_json(transport)
        except RemoteError:
            return PairingOutcome(False, error_code="pairing_failed")
        if request.get("type") != "pair.request":
            _send_pair_error(transport, "invalid_request")
            return PairingOutcome(False, error_code="invalid_request")
        try:
            req_invitation = _require_str(request, "invitation_id", max_length=128)
            active_code, error_code = invitations.begin(req_invitation)
            if error_code is not None or active_code is None:
                _send_pair_error(transport, error_code or "invitation_unavailable")
                return PairingOutcome(False, error_code=error_code)
            if req_invitation != invitation_id or active_code != code:
                _send_pair_error(transport, "invitation_unavailable")
                return PairingOutcome(
                    False, error_code="invitation_unavailable"
                )
            client_cert_text = _require_str(
                request, "client_cert", max_length=65536
            )
            client_cert_pem = client_cert_text.encode("ascii")
            client_nonce = _require_hex(request, "client_nonce", exact_bytes=16)
            pake_client = _require_hex(request, "pake_message", exact_bytes=None)
            confirm_client = _require_hex(request, "confirm", exact_bytes=32)
        except (ProtocolError, UnicodeEncodeError):
            _send_pair_error(transport, "invalid_request")
            invitations.record_failure(invitation_id)
            return PairingOutcome(False, error_code="invalid_request")
        try:
            from cryptography import x509

            client_cert = x509.load_pem_x509_certificate(client_cert_pem)
            validate_device_certificate(client_cert)
        except Exception:
            _send_pair_error(transport, "invalid_certificate")
            invitations.record_failure(invitation_id)
            return PairingOutcome(False, error_code="invalid_certificate")
        client_fp = certificate_fingerprint(certificate_der(client_cert))
        transcript = _pair_transcript(
            invitation_id=invitation_id,
            server_cert_fp=server_fp,
            client_cert_fp=client_fp,
            server_nonce=server_nonce,
            client_nonce=client_nonce,
            pake_server=pake_server,
            pake_client=pake_client,
        )
        try:
            key = spake.finish(pake_client)
        except (SPAKEError, Exception):
            invitations.record_failure(invitation_id)
            _send_pair_error(transport, "pairing_failed")
            return PairingOutcome(
                False, client_id=client_fp, error_code="pairing_failed"
            )
        expected_client = _confirmation(key, _CONFIRM_CLIENT_LABEL, transcript)
        if not hmac.compare_digest(expected_client, confirm_client):
            invitations.record_failure(invitation_id)
            _send_pair_error(transport, "pairing_failed")
            return PairingOutcome(
                False, client_id=client_fp, error_code="pairing_failed"
            )
        if not invitations.consume(invitation_id):
            _send_pair_error(transport, "invitation_used")
            return PairingOutcome(
                False, client_id=client_fp, error_code="invitation_used"
            )
        try:
            trusted_clients.add(client_cert_pem)
        except RemoteError:
            _send_pair_error(transport, "internal_error")
            return PairingOutcome(
                False, client_id=client_fp, error_code="internal_error"
            )
        confirm_server = _confirmation(key, _CONFIRM_SERVER_LABEL, transcript)
        _send_control_json(
            transport,
            {
                "type": "pair.accepted",
                "server_confirm": confirm_server.hex(),
                "client_id": client_fp,
            },
        )
        return PairingOutcome(True, client_id=client_fp)
    except RemoteError:
        return PairingOutcome(False, error_code="pairing_failed")
    finally:
        transport.close()


def pairing_error_text(code: str | None) -> str:
    mapping = {
        "no_invitation": tr("远端未提供可用的配对码。"),
        "invitation_unavailable": tr("配对请求不可用或已失效。"),
        "invitation_used": tr("该配对码已被使用，可能为重放请求。"),
        "invitation_expired": tr("配对码已过期或尝试次数过多。"),
        "pairing_failed": tr("配对码错误或配对认证失败。"),
        "invalid_certificate": tr("设备证书无效，配对被拒绝。"),
        "invalid_request": tr("配对请求格式无效。"),
        "internal_error": tr("远端无法保存配对信任信息。"),
    }
    return mapping.get(code or "", tr("配对失败：{code}").format(code=code or "unknown"))


def pair_with_agent(
    host: str,
    port: int,
    code: str,
    *,
    client_state_dir_path: Path | None = None,
    name: str | None = None,
    timeout: float = DEFAULT_PAIR_TIMEOUT,
) -> Peer:
    """Pair a client with an agent using a one-time code."""
    state_dir = (
        ensure_private_dir(client_state_dir_path)
        if client_state_dir_path is not None
        else client_state_dir()
    )
    normalized_code = normalize_pairing_code(code)
    identity = load_or_create_identity(state_dir)
    peers = PeerStore(state_dir)
    context = create_pair_client_ssl_context()
    tls = open_client_tls(
        context, host, port, expect_alpn=ALPN_PAIR, timeout=timeout
    )
    transport = _pair_transport(tls)
    try:
        transport.setTimeout(timeout)
        offer = _recv_control_json(transport)
        if offer.get("type") == "pair.error":
            raise RemoteError(
                pairing_error_text(str(offer.get("code", ""))),
                code=str(offer.get("code", "")),
            )
        if offer.get("type") != "pair.offer":
            raise ProtocolError(tr("配对响应格式无效。"))
        invitation_id = _require_str(offer, "invitation_id", max_length=128)
        server_fp = _require_str(offer, "server_cert_fp", max_length=128)
        server_nonce = _require_hex(offer, "server_nonce", exact_bytes=16)
        pake_server = _require_hex(offer, "pake_message", exact_bytes=None)
        peer_der = tls.getpeercert(binary_form=True)
        if not isinstance(peer_der, bytes) or not peer_der:
            raise RemoteError(tr("无法获取远端 TLS 证书。"))
        if hashlib.sha256(peer_der).hexdigest() != server_fp:
            raise RemoteError(
                tr("远端 TLS 证书与配对响应不一致，可能遭遇中间人攻击。")
            )
        server_cert_pem = ssl.DER_cert_to_PEM_cert(peer_der).encode("ascii")
        from cryptography import x509

        server_cert = x509.load_pem_x509_certificate(server_cert_pem)
        validate_device_certificate(server_cert)
        client_fp = certificate_fingerprint(
            certificate_der(identity.certificate)
        )
        client_nonce = secrets.token_bytes(16)
        spake = SPAKE2_A(
            normalized_code.encode("ascii"),
            idA=_SPAKE_ID_A,
            idB=_SPAKE_ID_B,
        )
        pake_client = spake.start()
        try:
            key = spake.finish(pake_server)
        except (SPAKEError, Exception) as exc:
            raise RemoteError(tr("配对握手校验失败。")) from exc
        transcript = _pair_transcript(
            invitation_id=invitation_id,
            server_cert_fp=server_fp,
            client_cert_fp=client_fp,
            server_nonce=server_nonce,
            client_nonce=client_nonce,
            pake_server=pake_server,
            pake_client=pake_client,
        )
        confirm_client = _confirmation(
            key, _CONFIRM_CLIENT_LABEL, transcript
        )
        _send_control_json(
            transport,
            {
                "type": "pair.request",
                "invitation_id": invitation_id,
                "client_cert": identity.cert_pem.decode("ascii"),
                "client_nonce": client_nonce.hex(),
                "pake_message": pake_client.hex(),
                "confirm": confirm_client.hex(),
            },
        )
        response = _recv_control_json(transport)
        if response.get("type") == "pair.error":
            code_text = str(response.get("code", ""))
            raise RemoteError(pairing_error_text(code_text), code=code_text)
        if response.get("type") != "pair.accepted":
            raise ProtocolError(tr("配对响应格式无效。"))
        server_confirm = _require_hex(response, "server_confirm", exact_bytes=32)
        expected_server = _confirmation(
            key, _CONFIRM_SERVER_LABEL, transcript
        )
        if not hmac.compare_digest(server_confirm, expected_server):
            raise RemoteError(
                tr("远端配对确认无效，可能遭遇中间人攻击。")
            )
        return peers.add(
            cert_pem=server_cert_pem,
            host=host,
            port=port,
            name=name or host,
        )
    finally:
        transport.close()
