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

import random
import struct

import pytest

from qfs.errors import ProtocolError
from qfs.net.protocol import (
    FLAG_MORE,
    MAX_FRAME_PAYLOAD,
    MAX_HEADER_BYTES,
    Frame,
    FrameType,
    MessageDecoder,
    encode_frame,
    unpack_envelope,
)

_HEADER = struct.Struct(">BBHII")
_SEED = 20270101
_ROUNDS = 200


def _bytes(rng: random.Random, maximum: int) -> bytes:
    return bytes(rng.randrange(256) for _ in range(rng.randrange(0, maximum + 1)))


def _fragment_frames(rng: random.Random, max_message_bytes: int) -> bytes:
    chunks: list[bytes] = []
    for stream_id in range(rng.randrange(1, 7)):
        ftype = rng.choice(
            [FrameType.REQUEST, FrameType.CONTROL, FrameType.DATA]
        )
        count = rng.randrange(1, 5)
        for index in range(count):
            size = rng.randrange(0, 160)
            payload = _bytes(rng, size)
            more = index < count - 1 or rng.random() < 0.3
            flags = FLAG_MORE if more else 0
            if len(payload) <= max_message_bytes:
                chunks.append(
                    encode_frame(
                        Frame(
                            ftype=ftype,
                            stream_id=stream_id,
                            payload=payload,
                            flags=flags,
                        )
                    )
                )
    rng.shuffle(chunks)
    return b"".join(chunks)


def _raw_header_mix(rng: random.Random) -> bytes:
    parts: list[bytes] = []
    for _ in range(rng.randrange(1, 5)):
        parts.append(
            _HEADER.pack(
                rng.choice([0, 1, 1, 1, 2, 255]),
                rng.choice([0, 1, 2, 5, 6, 7, 8, 255]),
                rng.choice([0, FLAG_MORE, 2, 0xFFFF]),
                rng.randrange(0, 8),
                rng.choice(
                    [
                        0,
                        1,
                        16,
                        512,
                        MAX_FRAME_PAYLOAD,
                        MAX_FRAME_PAYLOAD + 1,
                        0xFFFFFFFF,
                    ]
                ),
            )
        )
        if rng.random() < 0.5:
            parts.append(_bytes(rng, 64))
    return b"".join(parts)


def test_protocol_decoder_fuzz_bounds_and_limits() -> None:
    rng = random.Random(_SEED)
    max_message_bytes = 512
    max_partial_streams = 4
    max_partial_bytes = 1024
    accepted_messages = 0
    protocol_errors = 0

    for round_index in range(_ROUNDS):
        decoder = MessageDecoder(
            max_message_bytes=max_message_bytes,
            max_partial_streams=max_partial_streams,
            max_partial_bytes=max_partial_bytes,
        )
        mode = round_index % 4
        if mode == 0:
            data = _bytes(rng, 320)
        elif mode == 1:
            data = _raw_header_mix(rng)
        elif mode == 2:
            data = _fragment_frames(rng, max_message_bytes)
        else:
            ftype = rng.choice(
                [FrameType.REQUEST, FrameType.CONTROL, FrameType.DATA]
            )
            encoded = encode_frame(
                Frame(
                    ftype=ftype,
                    stream_id=rng.randrange(0, 32),
                    payload=_bytes(rng, 200),
                    flags=rng.choice([0, FLAG_MORE]),
                )
            )
            cut = rng.randrange(0, len(encoded) + 1)
            data = encoded[:cut] * rng.randrange(1, 4)

        fed = 0
        offset = 0
        error: ProtocolError | None = None
        while offset < len(data):
            chunk = data[offset : offset + rng.randrange(1, 64)]
            offset += len(chunk)
            fed += len(chunk)
            try:
                messages = decoder.feed(chunk)
            except ProtocolError as exc:
                error = exc
                break
            for message in messages:
                accepted_messages += 1
                assert len(message.payload) <= max_message_bytes
                assert message.ftype in frame_types
            assert 0 <= decoder.partial_streams <= max_partial_streams
            assert 0 <= decoder.total_partial_bytes <= max_partial_bytes
            assert decoder._frames.buffered_bytes <= fed
        if error is not None:
            protocol_errors += 1
            assert decoder.partial_streams == 0
            assert decoder.total_partial_bytes == 0
            assert decoder._frames.buffered_bytes <= fed

    assert accepted_messages > 0
    assert protocol_errors > 0


frame_types = frozenset(FrameType)


def test_protocol_oversized_frame_header_does_not_allocate() -> None:
    decoder = MessageDecoder(max_message_bytes=64)
    header = _HEADER.pack(
        1, int(FrameType.DATA), 0, 0, MAX_FRAME_PAYLOAD + 1
    )
    with pytest.raises(ProtocolError):
        decoder.feed(header)
    assert decoder._frames.buffered_bytes == len(header)
    assert decoder.partial_streams == 0
    assert decoder.total_partial_bytes == 0


def test_protocol_envelope_fuzz_bounds() -> None:
    rng = random.Random(_SEED + 1)
    max_body = 256
    for _ in range(_ROUNDS):
        if rng.random() < 0.5:
            payload = _bytes(rng, 400)
        else:
            header_len = rng.choice([0, 1, 10, MAX_HEADER_BYTES + 1, 0xFFFFFFFF])
            payload = (
                struct.pack(">I", header_len)
                + _bytes(rng, 80)
                + _bytes(rng, 300)
            )
        try:
            header, body = unpack_envelope(payload, max_body_bytes=max_body)
        except ProtocolError:
            continue
        assert isinstance(header, dict)
        assert len(body) <= max_body
