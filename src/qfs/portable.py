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

"""Portable, canonical hash snapshot encoding for cross-device exchange."""

from __future__ import annotations

import hashlib
import json
import struct
from compression import zstd
from dataclasses import dataclass

import blake3

from qfs.errors import PortableError, RootError
from qfs.fs import validate_rel_path
from qfs.i18n import tr
from qfs.models import Entry, EntryKind, HashSnapshot, Role
from qfs.pathprofiles import (
    MAX_REL_PATH_BYTES,
    PathProfile,
    default_profile,
    resolve_profile,
)

_FORMAT_VERSION = 1
_MAGIC = b"QFSNAP01"
_HEADER = struct.Struct(">8sB3s32sQQ")
_FLAG_COMPRESSED = 0x01

DEFAULT_MAX_SNAPSHOT_BYTES = 256 * 1024 * 1024
DEFAULT_MAX_ENTRIES = 1_000_000
DEFAULT_MAX_PATH_BYTES = MAX_REL_PATH_BYTES

_KIND_TO_BYTE = {EntryKind.FILE: 0, EntryKind.DIR: 1, EntryKind.SPECIAL: 2}
_BYTE_TO_KIND = {value: key for key, value in _KIND_TO_BYTE.items()}


@dataclass(frozen=True, slots=True)
class PortableEntry:
    rel_path: str
    kind: EntryKind
    size: int | None = None
    mtime_ns: int | None = None
    digest: bytes | None = None


@dataclass(frozen=True, slots=True)
class PortableSnapshot:
    role: Role
    profile: str
    rules: tuple[str, ...]
    rules_json: str
    rules_sha256: str
    created_ns: int
    entries: tuple[PortableEntry, ...]
    content_digest: bytes


def _pack_bytes(value: bytes) -> bytes:
    if len(value) > 0xFFFFFFFF:
        raise PortableError(tr("可移植快照字段过长。"))
    return struct.pack(">I", len(value)) + value


def _pack_str(value: str) -> bytes:
    return _pack_bytes(value.encode("utf-8"))


def _pack_optional_uint(value: int | None) -> bytes:
    if value is None:
        return b"\x00"
    if value < 0:
        raise PortableError(tr("可移植快照条目包含负数大小。"))
    return b"\x01" + struct.pack(">Q", value)


def _pack_optional_int(value: int | None) -> bytes:
    if value is None:
        return b"\x00"
    return b"\x01" + struct.pack(">q", value)


def _pack_optional_digest(value: bytes | None) -> bytes:
    if value is None:
        return b"\x00"
    if len(value) != 32:
        raise PortableError(tr("可移植快照文件摘要长度无效。"))
    return b"\x01" + value


def _validate_portable_entry(
    entry: PortableEntry, profile: PathProfile | None = None
) -> None:
    if isinstance(entry.rel_path, str) and any(
        part.lower() == ".qfs" for part in entry.rel_path.split("/")
    ):
        raise PortableError(
            tr("可移植快照不得包含保留路径：{path}").format(
                path=entry.rel_path
            )
        )
    try:
        validate_rel_path(entry.rel_path, profile)
    except RootError as exc:
        raise PortableError(str(exc)) from exc
    if entry.kind is EntryKind.FILE:
        if (
            entry.size is None
            or entry.size < 0
            or entry.mtime_ns is None
            or entry.digest is None
            or len(entry.digest) != 32
        ):
            raise PortableError(
                tr("可移植快照文件条目不完整：{path}").format(
                    path=entry.rel_path
                )
            )
    elif entry.kind in (EntryKind.DIR, EntryKind.SPECIAL):
        if entry.digest is not None:
            raise PortableError(
                tr("可移植快照非文件条目不应带有摘要：{path}").format(
                    path=entry.rel_path
                )
            )
    else:
        raise PortableError(
            tr("可移植快照条目类型无效：{kind}").format(kind=entry.kind)
        )


def _encode_body(
    *,
    role: Role,
    profile: str,
    rules_json: str,
    rules_sha256: str,
    created_ns: int,
    entries: tuple[PortableEntry, ...],
) -> bytes:
    if role not in (Role.SRC, Role.DST):
        raise PortableError(tr("可移植快照角色无效：{role}").format(role=role))
    if created_ns < 0:
        raise PortableError(tr("可移植快照创建时间无效。"))
    try:
        resolved_profile = resolve_profile(profile)
    except ValueError as exc:
        raise PortableError(
            tr("不支持的路径规则：{profile}").format(profile=profile)
        ) from exc
    parts = [
        struct.pack(">BB", _FORMAT_VERSION, 0 if role is Role.SRC else 1),
        _pack_str(profile),
        _pack_str(rules_json),
        _pack_str(rules_sha256),
        struct.pack(">Q", created_ns),
        struct.pack(">Q", len(entries)),
    ]
    previous_path: str | None = None
    for entry in entries:
        _validate_portable_entry(entry, resolved_profile)
        if previous_path is not None and entry.rel_path <= previous_path:
            raise PortableError(tr("可移植快照条目未按规定顺序排列。"))
        previous_path = entry.rel_path
        parts.append(_pack_str(entry.rel_path))
        parts.append(bytes((_KIND_TO_BYTE[entry.kind],)))
        parts.append(_pack_optional_uint(entry.size))
        parts.append(_pack_optional_int(entry.mtime_ns))
        parts.append(_pack_optional_digest(entry.digest))
    return b"".join(parts)


def _validate_rules(rules_json: str, rules_sha256: str) -> tuple[str, ...]:
    try:
        parsed = json.loads(rules_json)
    except (ValueError, TypeError) as exc:
        raise PortableError(tr("可移植快照排除规则格式无效。")) from exc
    if not isinstance(parsed, list) or not all(
        isinstance(item, str) for item in parsed
    ):
        raise PortableError(tr("可移植快照排除规则格式无效。"))
    rules = tuple(parsed)
    canonical = json.dumps(
        list(rules), ensure_ascii=False, separators=(",", ":")
    )
    if canonical != rules_json:
        raise PortableError(tr("可移植快照排除规则不是规范格式。"))
    digest = hashlib.sha256(rules_json.encode("utf-8")).hexdigest()
    if digest != rules_sha256:
        raise PortableError(tr("可移植快照排除规则校验和不匹配。"))
    return rules


def from_hash_snapshot(
    snapshot: HashSnapshot,
    *,
    profile: str | None = None,
) -> PortableSnapshot:
    """Convert an in-memory snapshot into its canonical portable model."""
    profile_name = (
        profile
        or snapshot.profile
        or default_profile().name
    )
    try:
        resolve_profile(profile_name)
    except ValueError as exc:
        raise PortableError(
            tr("不支持的路径规则：{profile}").format(profile=profile_name)
        ) from exc
    rules = tuple(snapshot.rules)
    canonical_rules = json.dumps(
        list(rules), ensure_ascii=False, separators=(",", ":")
    )
    if canonical_rules != snapshot.rules_json:
        raise PortableError(tr("快照排除规则与规范格式不一致。"))
    expected_rules_hash = hashlib.sha256(
        snapshot.rules_json.encode("utf-8")
    ).hexdigest()
    if expected_rules_hash != snapshot.rules_sha256:
        raise PortableError(tr("快照排除规则校验和不匹配。"))
    entries = tuple(
        sorted(
            (
                PortableEntry(
                    rel_path=entry.rel_path,
                    kind=entry.kind,
                    size=entry.size,
                    mtime_ns=entry.mtime_ns,
                    digest=entry.digest,
                )
                for entry in snapshot.entries.values()
            ),
            key=lambda item: item.rel_path,
        )
    )
    body = _encode_body(
        role=snapshot.role,
        profile=profile_name,
        rules_json=snapshot.rules_json,
        rules_sha256=snapshot.rules_sha256,
        created_ns=snapshot.created_ns,
        entries=entries,
    )
    return PortableSnapshot(
        role=snapshot.role,
        profile=profile_name,
        rules=rules,
        rules_json=snapshot.rules_json,
        rules_sha256=snapshot.rules_sha256,
        created_ns=snapshot.created_ns,
        entries=entries,
        content_digest=blake3.blake3(body).digest(),
    )


def encode_snapshot(
    snapshot: PortableSnapshot,
    *,
    compress: bool = True,
    max_bytes: int = DEFAULT_MAX_SNAPSHOT_BYTES,
) -> bytes:
    """Encode a portable snapshot into the versioned wire representation."""
    body = _encode_body(
        role=snapshot.role,
        profile=snapshot.profile,
        rules_json=snapshot.rules_json,
        rules_sha256=snapshot.rules_sha256,
        created_ns=snapshot.created_ns,
        entries=snapshot.entries,
    )
    if len(body) > max_bytes:
        raise PortableError(tr("可移植快照超出大小限制。"))
    digest = blake3.blake3(body).digest()
    if digest != snapshot.content_digest:
        raise PortableError(tr("可移植快照内容摘要不一致。"))
    flags = _FLAG_COMPRESSED if compress else 0
    payload = zstd.compress(body) if compress else body
    header = _HEADER.pack(
        _MAGIC, flags, b"\x00" * 3, digest, len(body), len(payload)
    )
    return header + payload


class _Reader:
    __slots__ = ("data", "offset")

    def __init__(self, data: bytes) -> None:
        self.data = data
        self.offset = 0

    def take(self, count: int) -> bytes:
        if count < 0 or self.offset + count > len(self.data):
            raise PortableError(tr("可移植快照数据被截断。"))
        chunk = self.data[self.offset : self.offset + count]
        self.offset += count
        return chunk

    def byte(self) -> int:
        return self.take(1)[0]

    def string(self) -> str:
        (length,) = struct.unpack(">I", self.take(4))
        raw = self.take(length)
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise PortableError(tr("可移植快照文本编码无效。")) from exc

    def optional_uint(self) -> int | None:
        flag = self.byte()
        if flag == 0:
            return None
        if flag != 1:
            raise PortableError(tr("可移植快照字段标志无效。"))
        return struct.unpack(">Q", self.take(8))[0]

    def optional_int(self) -> int | None:
        flag = self.byte()
        if flag == 0:
            return None
        if flag != 1:
            raise PortableError(tr("可移植快照字段标志无效。"))
        return struct.unpack(">q", self.take(8))[0]

    def optional_digest(self) -> bytes | None:
        flag = self.byte()
        if flag == 0:
            return None
        if flag != 1:
            raise PortableError(tr("可移植快照字段标志无效。"))
        return self.take(32)


def decode_snapshot(
    data: bytes,
    *,
    max_bytes: int = DEFAULT_MAX_SNAPSHOT_BYTES,
    max_entries: int = DEFAULT_MAX_ENTRIES,
    max_path_bytes: int = DEFAULT_MAX_PATH_BYTES,
) -> PortableSnapshot:
    """Decode and strictly validate a portable snapshot payload."""
    if len(data) < _HEADER.size:
        raise PortableError(tr("可移植快照数据不完整。"))
    magic, flags, reserved, digest, raw_len, payload_len = _HEADER.unpack_from(
        data, 0
    )
    if magic != _MAGIC:
        raise PortableError(tr("可移植快照标识或版本无效。"))
    if reserved != b"\x00\x00\x00" or flags & ~_FLAG_COMPRESSED:
        raise PortableError(tr("可移植快照选项无效。"))
    if raw_len > max_bytes:
        raise PortableError(tr("可移植快照超出大小限制。"))
    if payload_len > max_bytes + 1024 * 1024:
        raise PortableError(tr("可移植快照超出大小限制。"))
    if len(data) != _HEADER.size + payload_len:
        raise PortableError(tr("可移植快照长度字段不一致。"))
    payload = data[_HEADER.size :]
    if flags & _FLAG_COMPRESSED:
        try:
            body = zstd.ZstdDecompressor().decompress(
                payload, max_length=max_bytes
            )
        except Exception as exc:
            raise PortableError(tr("可移植快照解压失败。")) from exc
    else:
        body = payload
    if len(body) != raw_len:
        raise PortableError(tr("可移植快照长度字段不一致。"))
    if blake3.blake3(body).digest() != digest:
        raise PortableError(tr("可移植快照内容摘要不匹配。"))

    reader = _Reader(body)
    version = reader.byte()
    if version != _FORMAT_VERSION:
        raise PortableError(
            tr("不支持的可移植快照版本：{version}").format(version=version)
        )
    role_byte = reader.byte()
    if role_byte == 0:
        role = Role.SRC
    elif role_byte == 1:
        role = Role.DST
    else:
        raise PortableError(tr("可移植快照角色无效：{role}").format(role=role_byte))
    profile = reader.string()
    try:
        declared_profile = resolve_profile(profile)
    except ValueError as exc:
        raise PortableError(
            tr("不支持的路径规则：{profile}").format(profile=profile)
        ) from exc
    rules_json = reader.string()
    rules_sha256 = reader.string()
    rules = _validate_rules(rules_json, rules_sha256)
    created_ns = struct.unpack(">Q", reader.take(8))[0]
    (entry_count,) = struct.unpack(">Q", reader.take(8))
    if entry_count > max_entries:
        raise PortableError(tr("可移植快照条目数量超出限制。"))
    entries: list[PortableEntry] = []
    previous_path: str | None = None
    for _ in range(entry_count):
        rel_path = reader.string()
        if len(rel_path.encode("utf-8")) > max_path_bytes:
            raise PortableError(tr("可移植快照路径过长。"))
        kind_byte = reader.byte()
        if kind_byte not in _BYTE_TO_KIND:
            raise PortableError(tr("可移植快照条目类型无效：{kind}").format(kind=kind_byte))
        kind = _BYTE_TO_KIND[kind_byte]
        size = reader.optional_uint()
        mtime_ns = reader.optional_int()
        entry_digest = reader.optional_digest()
        entry = PortableEntry(
            rel_path=rel_path,
            kind=kind,
            size=size,
            mtime_ns=mtime_ns,
            digest=entry_digest,
        )
        _validate_portable_entry(entry, declared_profile)
        if previous_path is not None and rel_path <= previous_path:
            raise PortableError(tr("可移植快照条目未按规定顺序排列。"))
        previous_path = rel_path
        entries.append(entry)
    if reader.offset != len(body):
        raise PortableError(tr("可移植快照包含多余的尾部数据。"))
    return PortableSnapshot(
        role=role,
        profile=profile,
        rules=rules,
        rules_json=rules_json,
        rules_sha256=rules_sha256,
        created_ns=created_ns,
        entries=tuple(entries),
        content_digest=digest,
    )


def to_hash_snapshot(
    snapshot: PortableSnapshot,
    *,
    target_profile: PathProfile | None = None,
) -> HashSnapshot:
    """Rebuild an indexed snapshot using the target filesystem's rules."""
    profile = target_profile
    if profile is None:
        profile = resolve_profile(snapshot.profile)
    entries: dict[str, Entry] = {}
    for item in snapshot.entries:
        _validate_portable_entry(item, profile)
        key = profile.key(item.rel_path)
        existing = entries.get(key)
        if existing is not None and existing.rel_path != item.rel_path:
            raise PortableError(
                tr(
                    "目标端路径规则下存在重复路径：{first} 与 {second}"
                ).format(first=existing.rel_path, second=item.rel_path)
            )
        entries[key] = Entry(
            rel_path=item.rel_path,
            path_key=key,
            kind=item.kind,
            size=item.size,
            mtime_ns=item.mtime_ns,
            digest=item.digest,
        )
    return HashSnapshot(
        role=snapshot.role,
        rules=snapshot.rules,
        rules_json=snapshot.rules_json,
        rules_sha256=snapshot.rules_sha256,
        created_ns=snapshot.created_ns,
        entries=entries,
        profile=profile.name,
    )
