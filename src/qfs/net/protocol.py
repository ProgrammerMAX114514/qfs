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

"""Framed, multiplexing-ready message codec for the qfs agent protocol."""

from __future__ import annotations

import json
import struct
from collections.abc import Mapping
from dataclasses import dataclass
from enum import IntEnum
from typing import Any

from qfs.errors import ProtocolError
from qfs.i18n import tr

PROTOCOL_VERSION = 1
MAX_FRAME_PAYLOAD = 1024 * 1024
MAX_MESSAGE_BYTES = 300 * 1024 * 1024
MAX_HEADER_BYTES = 1024 * 1024
DEFAULT_MAX_PARTIAL_STREAMS = 16
FLAG_MORE = 0x0001
_ALLOWED_FLAGS = FLAG_MORE

_HEADER = struct.Struct(">BBHII")


class FrameType(IntEnum):
    CONTROL = 1
    REQUEST = 2
    RESPONSE = 3
    ERROR = 4
    DATA = 5
    CANCEL = 6
    WINDOW = 7


_MESSAGE_TYPES = {
    FrameType.CONTROL,
    FrameType.REQUEST,
    FrameType.RESPONSE,
    FrameType.ERROR,
}


@dataclass(frozen=True, slots=True)
class Frame:
    ftype: FrameType
    stream_id: int
    payload: bytes = b""
    flags: int = 0


@dataclass(frozen=True, slots=True)
class Message:
    ftype: FrameType
    stream_id: int
    payload: bytes


def encode_frame(frame: Frame) -> bytes:
    if not isinstance(frame.ftype, FrameType):
        raise ProtocolError(tr("协议帧类型无效。"))
    if not 0 <= frame.stream_id <= 0xFFFFFFFF:
        raise ProtocolError(tr("协议流标识无效。"))
    if not 0 <= frame.flags <= 0xFFFF:
        raise ProtocolError(tr("协议帧标志无效。"))
    if len(frame.payload) > MAX_FRAME_PAYLOAD:
        raise ProtocolError(tr("协议帧载荷超过长度限制。"))
    return (
        _HEADER.pack(
            PROTOCOL_VERSION,
            int(frame.ftype),
            frame.flags,
            frame.stream_id,
            len(frame.payload),
        )
        + frame.payload
    )


class FrameDecoder:
    """Incrementally decode frames from a TCP byte stream."""

    def __init__(self) -> None:
        self._buffer = bytearray()

    @property
    def buffered_bytes(self) -> int:
        return len(self._buffer)

    def feed(self, data: bytes) -> list[Frame]:
        if data:
            self._buffer.extend(data)
        frames: list[Frame] = []
        while len(self._buffer) >= _HEADER.size:
            version, raw_type, flags, stream_id, length = _HEADER.unpack_from(
                self._buffer, 0
            )
            if version != PROTOCOL_VERSION:
                raise ProtocolError(
                    tr("不支持的协议版本：{version}").format(version=version)
                )
            try:
                ftype = FrameType(raw_type)
            except ValueError as exc:
                raise ProtocolError(
                    tr("未知的协议帧类型：{ftype}").format(ftype=raw_type)
                ) from exc
            if length > MAX_FRAME_PAYLOAD:
                raise ProtocolError(tr("协议帧载荷超过长度限制。"))
            total = _HEADER.size + length
            if len(self._buffer) < total:
                break
            payload = bytes(self._buffer[_HEADER.size : total])
            del self._buffer[:total]
            frames.append(
                Frame(
                    ftype=ftype,
                    stream_id=stream_id,
                    payload=payload,
                    flags=flags,
                )
            )
        return frames


class MessageDecoder:
    """Reassemble multi-frame messages while supporting interleaved streams."""

    def __init__(
        self,
        *,
        max_message_bytes: int = MAX_MESSAGE_BYTES,
        max_partial_streams: int = DEFAULT_MAX_PARTIAL_STREAMS,
        max_partial_bytes: int | None = None,
    ) -> None:
        self._frames = FrameDecoder()
        self._max_message_bytes = max(1, int(max_message_bytes))
        self._max_partial_streams = max(1, int(max_partial_streams))
        self._max_partial_bytes = max(
            1,
            int(
                max_partial_bytes
                if max_partial_bytes is not None
                else self._max_message_bytes
            ),
        )
        self._partial: dict[int, tuple[FrameType, bytearray]] = {}
        self._partial_bytes = 0

    @property
    def partial_streams(self) -> int:
        return len(self._partial)

    @property
    def total_partial_bytes(self) -> int:
        return self._partial_bytes

    def _reset_partial(self) -> None:
        self._partial.clear()
        self._partial_bytes = 0

    def feed(self, data: bytes) -> list[Message]:
        messages: list[Message] = []
        try:
            for frame in self._frames.feed(data):
                if frame.flags & ~_ALLOWED_FLAGS:
                    raise ProtocolError(tr("协议帧包含不支持的标志。"))
                if frame.ftype not in _MESSAGE_TYPES:
                    if frame.flags:
                        raise ProtocolError(tr("协议帧包含不支持的标志。"))
                    messages.append(
                        Message(frame.ftype, frame.stream_id, frame.payload)
                    )
                    continue
                state = self._partial.get(frame.stream_id)
                if state is not None and state[0] is not frame.ftype:
                    raise ProtocolError(tr("同一协议流上的消息类型不一致。"))
                if state is None and not (frame.flags & FLAG_MORE):
                    if len(frame.payload) > self._max_message_bytes:
                        raise ProtocolError(tr("协议消息超过长度限制。"))
                    messages.append(
                        Message(
                            frame.ftype,
                            frame.stream_id,
                            frame.payload,
                        )
                    )
                    continue
                if state is None:
                    if len(self._partial) >= self._max_partial_streams:
                        raise ProtocolError(
                            tr("协议未完成消息流数量超过限制。")
                        )
                    old_len = 0
                else:
                    old_len = len(state[1])
                new_len = old_len + len(frame.payload)
                if new_len > self._max_message_bytes:
                    raise ProtocolError(tr("协议消息超过长度限制。"))
                if (
                    self._partial_bytes - old_len + new_len
                    > self._max_partial_bytes
                ):
                    raise ProtocolError(tr("协议未完成消息总缓冲超过限制。"))
                if state is None:
                    base_type = frame.ftype
                    buffer = bytearray()
                    self._partial_bytes += new_len
                    self._partial[frame.stream_id] = (base_type, buffer)
                else:
                    base_type, buffer = state
                    self._partial_bytes += len(frame.payload)
                # Check limits above before extending so hostile input never
                # forces an oversized allocation.
                buffer.extend(frame.payload)
                if frame.flags & FLAG_MORE:
                    continue
                popped = self._partial.pop(frame.stream_id)
                self._partial_bytes -= len(popped[1])
                messages.append(
                    Message(base_type, frame.stream_id, bytes(buffer))
                )
        except ProtocolError:
            self._reset_partial()
            raise
        return messages


def encode_message_frames(
    ftype: FrameType,
    stream_id: int,
    payload: bytes,
    *,
    max_frame_payload: int = MAX_FRAME_PAYLOAD,
    max_message_bytes: int = MAX_MESSAGE_BYTES,
) -> list[bytes]:
    if ftype not in _MESSAGE_TYPES:
        raise ProtocolError(tr("该协议帧类型不支持消息分片。"))
    if len(payload) > max_message_bytes:
        raise ProtocolError(tr("协议消息超过长度限制。"))
    if max_frame_payload <= 0 or max_frame_payload > MAX_FRAME_PAYLOAD:
        raise ProtocolError(tr("协议帧分片大小无效。"))
    if not payload:
        return [
            encode_frame(Frame(ftype=ftype, stream_id=stream_id, payload=b""))
        ]
    chunks = []
    offset = 0
    while offset < len(payload):
        chunk = payload[offset : offset + max_frame_payload]
        offset += len(chunk)
        flags = FLAG_MORE if offset < len(payload) else 0
        chunks.append(
            encode_frame(
                Frame(
                    ftype=ftype,
                    stream_id=stream_id,
                    payload=chunk,
                    flags=flags,
                )
            )
        )
    return chunks


def pack_envelope(
    header: Mapping[str, Any],
    body: bytes = b"",
    *,
    max_body_bytes: int = MAX_MESSAGE_BYTES,
) -> bytes:
    if len(body) > max_body_bytes:
        raise ProtocolError(tr("协议消息超过长度限制。"))
    try:
        header_bytes = json.dumps(
            dict(header), ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise ProtocolError(tr("协议消息头无法编码。")) from exc
    if len(header_bytes) > MAX_HEADER_BYTES:
        raise ProtocolError(tr("协议消息头超过长度限制。"))
    return struct.pack(">I", len(header_bytes)) + header_bytes + body


def unpack_envelope(
    payload: bytes,
    *,
    max_body_bytes: int = MAX_MESSAGE_BYTES,
) -> tuple[dict[str, Any], bytes]:
    if len(payload) < 4:
        raise ProtocolError(tr("协议消息头被截断。"))
    (header_len,) = struct.unpack_from(">I", payload, 0)
    if header_len > MAX_HEADER_BYTES:
        raise ProtocolError(tr("协议消息头超过长度限制。"))
    if 4 + header_len > len(payload):
        raise ProtocolError(tr("协议消息头被截断。"))
    try:
        header = json.loads(
            payload[4 : 4 + header_len].decode("utf-8")
        )
    except (UnicodeDecodeError, ValueError) as exc:
        raise ProtocolError(tr("协议消息头格式无效。")) from exc
    if not isinstance(header, dict):
        raise ProtocolError(tr("协议消息头格式无效。"))
    body = payload[4 + header_len :]
    if len(body) > max_body_bytes:
        raise ProtocolError(tr("协议消息超过长度限制。"))
    return header, body
