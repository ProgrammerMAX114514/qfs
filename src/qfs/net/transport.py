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

"""TLS 1.3 contexts and framed message transport for qfs agents."""

from __future__ import annotations

import socket
import ssl
import threading
from collections import deque

from qfs.errors import ProtocolError, RemoteError
from qfs.i18n import tr
from qfs.net.identity import DeviceIdentity
from qfs.net.protocol import (
    FrameType,
    MAX_FRAME_PAYLOAD,
    MAX_MESSAGE_BYTES,
    Message,
    MessageDecoder,
    encode_frame,
    encode_message_frames,
    Frame,
    DEFAULT_MAX_PARTIAL_STREAMS,
)

ALPN_SESSION = "qfs-session/1"
ALPN_PAIR = "qfs-pair/1"

DEFAULT_CONNECT_TIMEOUT = 10.0
DEFAULT_HANDSHAKE_TIMEOUT = 10.0


def _base_context(protocol: ssl._SSLMethod) -> ssl.SSLContext:
    context = ssl.SSLContext(protocol)
    context.minimum_version = ssl.TLSVersion.TLSv1_3
    context.maximum_version = ssl.TLSVersion.TLSv1_3
    return context


def create_server_ssl_context(
    identity: DeviceIdentity,
    trusted_client_pems: list[bytes],
) -> ssl.SSLContext:
    context = _base_context(ssl.PROTOCOL_TLS_SERVER)
    try:
        context.load_cert_chain(
            certfile=str(identity.cert_path),
            keyfile=str(identity.key_path),
        )
        # Pairing clients have no certificate yet; session handlers enforce
        # that a trusted client certificate was actually presented.
        context.verify_mode = ssl.CERT_OPTIONAL
        if trusted_client_pems:
            cadata = b"".join(trusted_client_pems).decode("ascii")
            context.load_verify_locations(cadata=cadata)
        context.set_alpn_protocols([ALPN_SESSION, ALPN_PAIR])
    except (OSError, ssl.SSLError, ValueError, UnicodeDecodeError) as exc:
        raise RemoteError(
            tr("无法初始化 TLS 服务端配置：{error}").format(error=exc)
        ) from exc
    return context


def create_pair_client_ssl_context() -> ssl.SSLContext:
    context = _base_context(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    context.set_alpn_protocols([ALPN_PAIR])
    return context


def create_session_client_ssl_context(
    identity: DeviceIdentity,
    trusted_server_pems: list[bytes],
) -> ssl.SSLContext:
    if not trusted_server_pems:
        raise RemoteError(tr("尚未与该远端设备配对。"))
    context = _base_context(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_REQUIRED
    try:
        context.load_cert_chain(
            certfile=str(identity.cert_path),
            keyfile=str(identity.key_path),
        )
        cadata = b"".join(trusted_server_pems).decode("ascii")
        context.load_verify_locations(cadata=cadata)
        context.set_alpn_protocols([ALPN_SESSION])
    except (OSError, ssl.SSLError, ValueError, UnicodeDecodeError) as exc:
        raise RemoteError(
            tr("无法初始化 TLS 客户端配置：{error}").format(error=exc)
        ) from exc
    return context


def open_client_tls(
    context: ssl.SSLContext,
    host: str,
    port: int,
    *,
    expect_alpn: str,
    timeout: float | None = DEFAULT_CONNECT_TIMEOUT,
) -> ssl.SSLSocket:
    try:
        raw = socket.create_connection((host, port), timeout=timeout)
    except OSError as exc:
        raise RemoteError(
            tr("无法连接到远端 {address}：{error}").format(
                address=f"{host}:{port}", error=exc.strerror or exc
            )
        ) from exc
    try:
        tls = context.wrap_socket(raw, server_hostname="qfs-peer")
    except ssl.SSLError as exc:
        raw.close()
        raise RemoteError(
            tr(
                "与远端建立加密连接失败（可能未配对或证书不受信任）：{error}"
            ).format(error=exc.reason or exc)
        ) from exc
    except OSError as exc:
        raw.close()
        raise RemoteError(
            tr("与远端建立加密连接失败：{error}").format(error=exc)
        ) from exc
    selected = tls.selected_alpn_protocol()
    if selected != expect_alpn:
        tls.close()
        raise RemoteError(
            tr("远端协议协商失败（期望 {expected}，实际 {actual}）。").format(
                expected=expect_alpn, actual=selected or "none"
            )
        )
    return tls


def accept_server_tls(
    raw: socket.socket,
    context: ssl.SSLContext,
    *,
    timeout: float = DEFAULT_HANDSHAKE_TIMEOUT,
) -> ssl.SSLSocket:
    try:
        raw.settimeout(timeout)
    except OSError:
        pass
    tls = context.wrap_socket(raw, server_side=True)
    selected = tls.selected_alpn_protocol()
    if selected not in (ALPN_SESSION, ALPN_PAIR):
        tls.close()
        raise ProtocolError(tr("不支持的 ALPN 协商结果。"))
    tls.settimeout(None)
    return tls


class MessageTransport:
    """Blocking framed message transport over a connected TLS socket."""

    def __init__(
        self,
        sock: socket.socket | ssl.SSLSocket,
        *,
        max_message_bytes: int = MAX_MESSAGE_BYTES,
        max_frame_payload: int = MAX_FRAME_PAYLOAD,
        max_partial_streams: int = DEFAULT_MAX_PARTIAL_STREAMS,
        max_partial_bytes: int | None = None,
    ) -> None:
        self.sock = sock
        self._decoder = MessageDecoder(
            max_message_bytes=max_message_bytes,
            max_partial_streams=max_partial_streams,
            max_partial_bytes=max_partial_bytes,
        )
        self._max_message_bytes = max_message_bytes
        self._max_frame_payload = max_frame_payload
        self._send_lock = threading.Lock()
        self._pending: deque[Message] = deque()

    def send_message(
        self, ftype: FrameType, stream_id: int, payload: bytes
    ) -> None:
        frames = encode_message_frames(
            ftype,
            stream_id,
            payload,
            max_frame_payload=self._max_frame_payload,
            max_message_bytes=self._max_message_bytes,
        )
        data = b"".join(frames)
        with self._send_lock:
            try:
                self.sock.sendall(data)
            except (OSError, ssl.SSLError) as exc:
                raise RemoteError(
                    tr("向远端发送数据失败：{error}").format(error=exc)
                ) from exc

    def send_frame(self, frame: Frame) -> None:
        data = encode_frame(frame)
        with self._send_lock:
            try:
                self.sock.sendall(data)
            except (OSError, ssl.SSLError) as exc:
                raise RemoteError(
                    tr("向远端发送数据失败：{error}").format(error=exc)
                ) from exc

    def recv_message(self) -> Message:
        while not self._pending:
            try:
                chunk = self.sock.recv(65536)
            except socket.timeout as exc:
                raise RemoteError(tr("等待远端响应超时。")) from exc
            except (OSError, ssl.SSLError) as exc:
                raise RemoteError(
                    tr("从远端接收数据失败：{error}").format(error=exc)
                ) from exc
            if not chunk:
                raise RemoteError(tr("远端连接已关闭。"))
            for message in self._decoder.feed(chunk):
                self._pending.append(message)
        return self._pending.popleft()

    def setTimeout(self, timeout: float | None) -> None:
        try:
            self.sock.settimeout(timeout)
        except OSError:
            pass

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass
