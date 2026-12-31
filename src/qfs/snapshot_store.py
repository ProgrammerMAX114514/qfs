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

"""Signed offline snapshot export, verification, and local import store."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import struct
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519

from qfs.errors import (
    PortableError,
    QfsError,
    SnapshotError,
)
from qfs.fs import validate_root
from qfs.i18n import tr
from qfs.models import HashSnapshot, Role
from qfs.net.identity import (
    PeerStore,
    client_state_dir,
    ensure_private_dir,
    iso_now,
    load_identity,
    load_or_create_identity,
    read_private_file,
    read_private_json,
    validate_device_certificate,
    write_private_file,
    write_private_json,
)
from qfs.portable import (
    PortableSnapshot,
    decode_snapshot,
    encode_snapshot,
    from_hash_snapshot,
    to_hash_snapshot,
)
from qfs.tables import load_snapshot, table_exists

MAGIC = b"QFSNAP1\x00"
FORMAT_VERSION = 1
_HEADER_FIELD = struct.Struct(">HH")
_MAX_HEADER_BYTES = 16 * 1024
_SIGNATURE_BYTES = 64
_MAX_FILE_BYTES = 512 * 1024 * 1024
_SIGN_PREFIX = b"qfs-snapshot-signature-v1\x00"
_REF_RE = re.compile(r"^snap-[0-9a-f]{16,64}$")
_REF_PREFIXES = ("snapshot:", "snap:")
_STORE_ENV = "QFS_SNAPSHOT_STORE_DIR"


def current_time_ns() -> int:
    return time.time_ns()


def format_time_ns(value: int | None) -> str:
    if value is None:
        return tr("不过期")
    try:
        return (
            datetime.fromtimestamp(int(value) / 1_000_000_000)
            .astimezone()
            .strftime("%Y-%m-%d %H:%M:%S")
        )
    except (OSError, OverflowError, ValueError):
        return str(value)


def snapshot_expired(expires_at_ns: int | None, *, now_ns: int | None = None) -> bool:
    if expires_at_ns is None:
        return False
    now = current_time_ns() if now_ns is None else now_ns
    return now >= int(expires_at_ns)


def snapshot_warning_messages(record: "ImportedSnapshot") -> list[str]:
    messages: list[str] = []
    if record.expired:
        messages.append(
            tr("警告：导入快照已过期（{time}），仅供参考：{ref}").format(
                time=format_time_ns(record.expires_at_ns), ref=record.ref
            )
        )
    if not record.trusted:
        messages.append(
            tr(
                "警告：导入快照的签名设备不在本机已知设备中，"
                "请人工核对设备指纹：{device_id}"
            ).format(device_id=record.device_id)
        )
    return messages


@dataclass(frozen=True, slots=True)
class SignedSnapshot:
    header: dict[str, Any]
    header_bytes: bytes
    signature: bytes
    envelope_bytes: bytes
    role: Role
    device_id: str
    cert_pem: bytes
    created_at_ns: int
    expires_at_ns: int | None
    portable: PortableSnapshot
    content_digest: bytes

    @property
    def entries_count(self) -> int:
        return len(self.portable.entries)

    @property
    def expired(self) -> bool:
        return snapshot_expired(self.expires_at_ns)


@dataclass(frozen=True, slots=True)
class ExportResult:
    output: Path
    role: Role
    entries: int
    device_id: str
    created_at_ns: int
    expires_at_ns: int | None
    content_digest: str
    envelope_size: int


@dataclass(frozen=True, slots=True)
class ImportedSnapshot:
    ref: str
    role: Role
    device_id: str
    device_name: str
    trusted: bool
    local: bool
    created_at_ns: int
    expires_at_ns: int | None
    imported_at: str
    content_digest: str
    entries: int
    file_sha256: str
    envelope_size: int
    profile: str
    rules_sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "ref": self.ref,
            "role": self.role.value,
            "device_id": self.device_id,
            "device_name": self.device_name,
            "trusted": self.trusted,
            "local": self.local,
            "created_at_ns": self.created_at_ns,
            "expires_at_ns": self.expires_at_ns,
            "imported_at": self.imported_at,
            "content_digest": self.content_digest,
            "entries": self.entries,
            "file_sha256": self.file_sha256,
            "envelope_size": self.envelope_size,
            "profile": self.profile,
            "rules_sha256": self.rules_sha256,
        }

    @classmethod
    def from_dict(cls, data: Any) -> "ImportedSnapshot | None":
        if not isinstance(data, dict):
            return None
        try:
            ref = str(data["ref"])
            role = Role(str(data["role"]))
            device_id = str(data["device_id"])
            device_name = str(data.get("device_name") or "")
            trusted = bool(data.get("trusted", False))
            local = bool(data.get("local", False))
            created = data["created_at_ns"]
            expires = data.get("expires_at_ns")
            imported = str(data["imported_at"])
            digest = str(data["content_digest"])
            entries = data["entries"]
            file_sha = str(data["file_sha256"])
            size = data["envelope_size"]
            profile = str(data["profile"])
            rules_sha = str(data["rules_sha256"])
        except (KeyError, TypeError, ValueError):
            return None
        if (
            not isinstance(created, int)
            or isinstance(created, bool)
            or created <= 0
        ):
            return None
        if expires is not None and (
            not isinstance(expires, int)
            or isinstance(expires, bool)
            or expires <= 0
        ):
            return None
        if (
            not isinstance(entries, int)
            or isinstance(entries, bool)
            or entries < 0
            or not isinstance(size, int)
            or isinstance(size, bool)
            or size <= 0
        ):
            return None
        if not _REF_RE.fullmatch(ref):
            return None
        return cls(
            ref=ref,
            role=role,
            device_id=device_id,
            device_name=device_name,
            trusted=trusted,
            local=local,
            created_at_ns=created,
            expires_at_ns=expires,
            imported_at=imported,
            content_digest=digest,
            entries=entries,
            file_sha256=file_sha,
            envelope_size=size,
            profile=profile,
            rules_sha256=rules_sha,
        )

    @property
    def expired(self) -> bool:
        return snapshot_expired(self.expires_at_ns)


def snapshot_store_dir() -> Path:
    override = os.environ.get(_STORE_ENV)
    if override and override.strip():
        return Path(os.path.expanduser(override.strip()))
    return client_state_dir() / "snapshots"


def parse_snapshot_ref(value: str) -> str | None:
    """Return the imported snapshot ref when value uses a snapshot prefix."""
    text = value.strip()
    lowered = text.lower()
    for prefix in _REF_PREFIXES:
        if lowered.startswith(prefix):
            ref = text[len(prefix) :].strip()
            if not _REF_RE.fullmatch(ref):
                raise SnapshotError(
                    tr("无效的导入快照引用：{value}").format(value=value)
                )
            return ref
    return None


def _canonical_header(header: dict[str, Any]) -> bytes:
    return json.dumps(
        header,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def _signing_input(header_bytes: bytes, snapshot_wire: bytes) -> bytes:
    return (
        _SIGN_PREFIX
        + struct.pack(">H", len(header_bytes))
        + header_bytes
        + snapshot_wire
    )


def _load_private_key(identity: Any) -> ed25519.Ed25519PrivateKey:
    try:
        key = serialization.load_pem_private_key(
            read_private_file(identity.key_path), password=None
        )
    except (OSError, ValueError, TypeError) as exc:
        raise SnapshotError(
            tr("无法读取本机设备签名密钥：{error}").format(error=exc)
        ) from exc
    if not isinstance(key, ed25519.Ed25519PrivateKey):
        raise SnapshotError(tr("本机设备签名密钥不是 Ed25519。"))
    return key


def _write_atomic_output(output: Path, data: bytes) -> None:
    if output.exists() and output.is_dir():
        raise SnapshotError(
            tr("快照输出路径是目录：{path}").format(path=output)
        )
    try:
        output.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise SnapshotError(
            tr("无法创建快照输出目录：{error}").format(error=exc)
        ) from exc
    tmp = output.with_name(
        f".{output.name}.{os.getpid()}.{time.time_ns()}.tmp"
    )
    try:
        with open(tmp, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, output)
    except OSError as exc:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise SnapshotError(
            tr("无法写入快照文件：{path}：{error}").format(
                path=output, error=exc
            )
        ) from exc


def export_snapshot(
    root: str | os.PathLike[str],
    role: Role,
    output: str | os.PathLike[str],
    *,
    valid_for_hours: int | None = None,
    now_ns: int | None = None,
    identity: Any | None = None,
) -> ExportResult:
    """Read an existing role table and write an Ed25519-signed .qfsnap file."""
    resolved = validate_root(root)
    if not table_exists(resolved, role):
        table_file = resolved / ".qfs" / f"hashes-{role.value}.sqlite3"
        raise SnapshotError(
            tr("缺少 {role} 角色哈希表：{path}；{hint}").format(
                role=role.value,
                path=table_file,
                hint=tr("请先运行：qfs hash {root} --role {role}").format(
                    root=resolved, role=role.value
                ),
            )
        )
    snapshot = load_snapshot(resolved, role)
    portable = from_hash_snapshot(snapshot)
    wire = encode_snapshot(portable, compress=True)
    if valid_for_hours is not None and (
        not isinstance(valid_for_hours, int)
        or isinstance(valid_for_hours, bool)
        or valid_for_hours <= 0
    ):
        raise SnapshotError(tr("有效小时数必须是正整数。"))
    created = current_time_ns() if now_ns is None else int(now_ns)
    expires = (
        created + int(valid_for_hours) * 3600 * 1_000_000_000
        if valid_for_hours is not None
        else None
    )
    identity = identity if identity is not None else load_or_create_identity(
        client_state_dir()
    )
    private_key = _load_private_key(identity)
    header = {
        "version": FORMAT_VERSION,
        "role": role.value,
        "device_id": identity.device_id,
        "cert_pem": identity.cert_pem.decode("ascii"),
        "created_at_ns": created,
        "expires_at_ns": expires,
    }
    header_bytes = _canonical_header(header)
    if len(header_bytes) > _MAX_HEADER_BYTES:
        raise SnapshotError(tr("快照签名头超过长度限制。"))
    signature = private_key.sign(_signing_input(header_bytes, wire))
    envelope = (
        MAGIC
        + _HEADER_FIELD.pack(len(header_bytes), len(signature))
        + header_bytes
        + signature
        + wire
    )
    target = Path(os.path.abspath(os.path.expanduser(os.fspath(output))))
    _write_atomic_output(target, envelope)
    return ExportResult(
        output=target,
        role=role,
        entries=len(portable.entries),
        device_id=identity.device_id,
        created_at_ns=created,
        expires_at_ns=expires,
        content_digest=portable.content_digest.hex(),
        envelope_size=len(envelope),
    )


def verify_snapshot(data: bytes) -> SignedSnapshot:
    """Strictly parse, verify the Ed25519 signature, and decode a snapshot."""
    if not isinstance(data, (bytes, bytearray)):
        raise SnapshotError(tr("快照数据格式无效。"))
    raw = bytes(data)
    prefix_len = len(MAGIC) + _HEADER_FIELD.size
    if len(raw) < prefix_len or raw[: len(MAGIC)] != MAGIC:
        raise SnapshotError(tr("快照文件标识或版本无效。"))
    header_len, sig_len = _HEADER_FIELD.unpack_from(raw, len(MAGIC))
    if header_len <= 0 or header_len > _MAX_HEADER_BYTES:
        raise SnapshotError(tr("快照签名头超过长度限制。"))
    if sig_len != _SIGNATURE_BYTES:
        raise SnapshotError(tr("快照签名数据格式无效。"))
    header_start = prefix_len
    sig_start = header_start + header_len
    wire_start = sig_start + sig_len
    if wire_start > len(raw):
        raise SnapshotError(tr("快照文件被截断。"))
    header_bytes = raw[header_start:sig_start]
    signature = raw[sig_start:wire_start]
    wire = raw[wire_start:]
    if not wire:
        raise SnapshotError(tr("快照文件缺少快照数据。"))
    try:
        header = json.loads(header_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise SnapshotError(tr("快照签名头格式无效。")) from exc
    if not isinstance(header, dict):
        raise SnapshotError(tr("快照签名头格式无效。"))
    if header.get("version") != FORMAT_VERSION:
        raise SnapshotError(
            tr("不支持的快照文件版本：{version}").format(
                version=header.get("version")
            )
        )
    role_text = header.get("role")
    if role_text not in (Role.SRC.value, Role.DST.value):
        raise SnapshotError(tr("快照角色无效：{role}").format(role=role_text))
    role = Role(role_text)
    device_id = header.get("device_id")
    if (
        not isinstance(device_id, str)
        or not re.fullmatch(r"[0-9a-f]{64}", device_id)
    ):
        raise SnapshotError(tr("快照设备标识无效。"))
    cert_text = header.get("cert_pem")
    if not isinstance(cert_text, str) or not cert_text:
        raise SnapshotError(tr("快照签名证书缺失。"))
    created = header.get("created_at_ns")
    expires = header.get("expires_at_ns")
    if (
        not isinstance(created, int)
        or isinstance(created, bool)
        or created <= 0
    ):
        raise SnapshotError(tr("快照创建时间无效。"))
    if expires is not None and (
        not isinstance(expires, int)
        or isinstance(expires, bool)
        or expires <= created
    ):
        raise SnapshotError(tr("快照过期时间无效。"))
    if _canonical_header(header) != header_bytes:
        raise SnapshotError(tr("快照签名头不是规范格式。"))
    try:
        cert_pem = cert_text.encode("ascii")
        cert = x509.load_pem_x509_certificate(cert_pem)
        validate_device_certificate(cert)
    except QfsError as exc:
        raise SnapshotError(
            tr("快照签名设备证书无效：{error}").format(error=exc)
        ) from exc
    except (UnicodeEncodeError, ValueError) as exc:
        raise SnapshotError(tr("快照签名设备证书无效。")) from exc
    der = cert.public_bytes(serialization.Encoding.DER)
    fingerprint = hashlib.sha256(der).hexdigest()
    if not hmac.compare_digest(fingerprint, device_id):
        raise SnapshotError(tr("快照设备标识与签名证书不匹配。"))
    public_key = cert.public_key()
    if not isinstance(public_key, ed25519.Ed25519PublicKey):
        raise SnapshotError(tr("快照签名证书公钥不是 Ed25519。"))
    try:
        public_key.verify(
            signature, _signing_input(header_bytes, wire)
        )
    except InvalidSignature as exc:
        raise SnapshotError(
            tr("快照签名无效：文件可能已被篡改或签名设备不匹配。")
        ) from exc
    try:
        portable = decode_snapshot(wire)
    except PortableError as exc:
        raise SnapshotError(
            tr("快照数据无效：{error}").format(error=exc)
        ) from exc
    if portable.role is not role:
        raise SnapshotError(tr("快照角色与签名头不一致。"))
    return SignedSnapshot(
        header=header,
        header_bytes=header_bytes,
        signature=signature,
        envelope_bytes=raw,
        role=role,
        device_id=device_id,
        cert_pem=cert_pem,
        created_at_ns=created,
        expires_at_ns=expires,
        portable=portable,
        content_digest=portable.content_digest,
    )


def load_snapshot_file(path: str | os.PathLike[str]) -> SignedSnapshot:
    file_path = Path(os.path.abspath(os.path.expanduser(os.fspath(path))))
    try:
        if not file_path.is_file():
            raise SnapshotError(
                tr("快照文件不存在或不是普通文件：{path}").format(
                    path=file_path
                )
            )
        size = file_path.stat().st_size
        if size > _MAX_FILE_BYTES:
            raise SnapshotError(tr("快照文件超过大小限制。"))
        data = file_path.read_bytes()
    except OSError as exc:
        raise SnapshotError(
            tr("无法读取快照文件：{path}：{error}").format(
                path=file_path, error=exc
            )
        ) from exc
    return verify_snapshot(data)


def _known_devices() -> dict[str, str]:
    """Return known device ids mapped to display names (local/paired peers)."""
    known: dict[str, str] = {}
    state = client_state_dir()
    try:
        local = load_identity(state)
    except (QfsError, OSError):
        local = None
    if local is not None:
        known[local.device_id] = ""
    try:
        for peer in PeerStore(state).list():
            known.setdefault(peer.id, peer.name)
    except (QfsError, OSError, ValueError):
        pass
    return known


def _strict_known_devices() -> dict[str, str]:
    """Recompute currently trusted devices, failing closed on unreadable state."""
    state = client_state_dir()
    try:
        base = ensure_private_dir(state)
        identity_dir = base / "identity"
        cert_path = identity_dir / "cert.pem"
        key_path = identity_dir / "key.pem"
        cert_exists = os.path.lexists(cert_path)
        key_exists = os.path.lexists(key_path)
        known: dict[str, str] = {}
        if cert_exists and key_exists:
            local = load_identity(state)
            known[local.device_id] = ""
        elif cert_exists or key_exists:
            raise SnapshotError(
                tr("设备身份文件不完整：证书或私钥缺失。")
            )
        for peer in PeerStore(state).list():
            known.setdefault(peer.id, peer.name)
    except SnapshotError:
        raise
    except (QfsError, OSError, ValueError) as exc:
        raise SnapshotError(
            tr("无法读取本机信任状态：{error}").format(error=exc)
        ) from exc
    return known


def _enforce_snapshot_policy(
    signed: SignedSnapshot,
    *,
    require_trusted: bool,
    reject_expired: bool,
    now_ns: int | None = None,
) -> None:
    if reject_expired:
        now = current_time_ns() if now_ns is None else int(now_ns)
        if snapshot_expired(signed.expires_at_ns, now_ns=now):
            raise SnapshotError(
                tr("快照已过期（{time}），已拒绝使用。").format(
                    time=format_time_ns(signed.expires_at_ns)
                )
            )
    if require_trusted:
        known = _strict_known_devices()
        if signed.device_id not in known:
            raise SnapshotError(
                tr("快照签名设备不在本机可信设备中：{device_id}").format(
                    device_id=signed.device_id
                )
            )


def load_plan_input(
    arg: str,
    role: Role,
    *,
    require_trusted: bool = False,
    reject_expired: bool = False,
    now_ns: int | None = None,
) -> tuple[HashSnapshot, SignedSnapshot, ImportedSnapshot] | None:
    """Load an imported snapshot reference as a plan input, else None."""
    ref = parse_snapshot_ref(arg)
    if ref is None:
        return None
    store = SnapshotStore()
    signed, record = store.load_verified(
        ref,
        expected_role=role,
        require_trusted=require_trusted,
        reject_expired=reject_expired,
        now_ns=now_ns,
    )
    return to_hash_snapshot(signed.portable), signed, record


class SnapshotStore:
    """Local imported snapshot area; never overwrites role SQLite tables."""

    def __init__(self, base_dir: Path | None = None) -> None:
        self.base_dir = ensure_private_dir(
            base_dir if base_dir is not None else snapshot_store_dir()
        )
        self.index_path = self.base_dir / "index.json"

    def _load_index(self) -> dict[str, dict[str, Any]]:
        data = read_private_json(
            self.index_path, {"version": 1, "snapshots": {}}
        )
        if not isinstance(data, dict):
            raise SnapshotError(tr("导入快照索引格式无效。"))
        version = data.get("version", 1)
        if version != 1:
            raise SnapshotError(tr("不支持的导入快照索引版本。"))
        snapshots = data.get("snapshots", {})
        if not isinstance(snapshots, dict):
            raise SnapshotError(tr("导入快照索引格式无效。"))
        return snapshots

    def _save_index(self, snapshots: dict[str, dict[str, Any]]) -> None:
        try:
            write_private_json(
                self.index_path,
                {"version": 1, "snapshots": snapshots},
            )
        except (QfsError, OSError) as exc:
            raise SnapshotError(
                tr("无法保存导入快照索引：{error}").format(error=exc)
            ) from exc

    def list_records(self) -> list[ImportedSnapshot]:
        records: list[ImportedSnapshot] = []
        for raw in self._load_index().values():
            record = ImportedSnapshot.from_dict(raw)
            if record is not None:
                records.append(record)
        records.sort(key=lambda item: (item.imported_at, item.ref), reverse=True)
        return records

    def get(self, ref: str) -> ImportedSnapshot:
        raw = self._load_index().get(ref)
        record = ImportedSnapshot.from_dict(raw) if raw is not None else None
        if record is None:
            raise SnapshotError(
                tr("找不到导入快照：{ref}").format(ref=ref)
            )
        return record

    def snapshot_path(self, ref: str) -> Path:
        if not _REF_RE.fullmatch(ref):
            raise SnapshotError(
                tr("无效的导入快照引用：{value}").format(value=ref)
            )
        return self.base_dir / f"{ref}.qfsnap"

    def import_file(
        self,
        path: str | os.PathLike[str],
        *,
        require_trusted: bool = False,
        reject_expired: bool = False,
        now_ns: int | None = None,
    ) -> ImportedSnapshot:
        file_path = Path(os.path.abspath(os.path.expanduser(os.fspath(path))))
        signed = load_snapshot_file(file_path)
        _enforce_snapshot_policy(
            signed,
            require_trusted=require_trusted,
            reject_expired=reject_expired,
            now_ns=now_ns,
        )
        raw = signed.envelope_bytes
        file_hash = hashlib.sha256(raw).hexdigest()
        snapshots = self._load_index()
        existing_records: list[ImportedSnapshot] = []
        for item in snapshots.values():
            loaded = ImportedSnapshot.from_dict(item)
            if loaded is not None:
                existing_records.append(loaded)
        for existing in existing_records:
            if existing.file_sha256 == file_hash:
                raise SnapshotError(
                    tr("该快照已导入：{ref}").format(ref=existing.ref)
                )
        ref = "snap-" + file_hash[:16]
        length = 16
        while ref in snapshots and length < 64:
            length += 8
            ref = "snap-" + file_hash[:length]
        known = _known_devices()
        local_id = ""
        try:
            local_identity = load_identity(client_state_dir())
            local_id = local_identity.device_id
        except (QfsError, OSError):
            pass
        is_local = signed.device_id == local_id
        trusted = signed.device_id in known
        device_name = known.get(signed.device_id, "")
        record = ImportedSnapshot(
            ref=ref,
            role=signed.role,
            device_id=signed.device_id,
            device_name=device_name,
            trusted=trusted,
            local=is_local,
            created_at_ns=signed.created_at_ns,
            expires_at_ns=signed.expires_at_ns,
            imported_at=iso_now(),
            content_digest=signed.content_digest.hex(),
            entries=signed.entries_count,
            file_sha256=file_hash,
            envelope_size=len(raw),
            profile=signed.portable.profile,
            rules_sha256=signed.portable.rules_sha256,
        )
        target = self.snapshot_path(ref)
        try:
            write_private_file(target, raw)
        except (QfsError, OSError) as exc:
            raise SnapshotError(
                tr("无法写入导入快照：{error}").format(error=exc)
            ) from exc
        snapshots[ref] = record.to_dict()
        try:
            self._save_index(snapshots)
        except BaseException:
            try:
                target.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        return record

    def load_verified(
        self,
        ref: str,
        *,
        expected_role: Role | None = None,
        require_trusted: bool = False,
        reject_expired: bool = False,
        now_ns: int | None = None,
    ) -> tuple[SignedSnapshot, ImportedSnapshot]:
        record = self.get(ref)
        path = self.snapshot_path(ref)
        try:
            data = path.read_bytes()
        except OSError as exc:
            raise SnapshotError(
                tr("无法读取导入快照文件：{ref}：{error}").format(
                    ref=ref, error=exc
                )
            ) from exc
        if hashlib.sha256(data).hexdigest() != record.file_sha256:
            raise SnapshotError(
                tr("导入快照文件与索引不一致：{ref}").format(ref=ref)
            )
        signed = verify_snapshot(data)
        if (
            signed.role is not record.role
            or signed.device_id != record.device_id
            or signed.content_digest.hex() != record.content_digest
        ):
            raise SnapshotError(
                tr("导入快照文件与索引不一致：{ref}").format(ref=ref)
            )
        if expected_role is not None and signed.role is not expected_role:
            raise SnapshotError(
                tr(
                    "导入快照角色为 {actual}，但此处需要 {expected} 角色。"
                ).format(actual=signed.role.value, expected=expected_role.value)
            )
        _enforce_snapshot_policy(
            signed,
            require_trusted=require_trusted,
            reject_expired=reject_expired,
            now_ns=now_ns,
        )
        return signed, record

    def remove(self, ref: str) -> ImportedSnapshot:
        snapshots = self._load_index()
        raw = snapshots.pop(ref, None)
        record = ImportedSnapshot.from_dict(raw) if raw is not None else None
        if record is None:
            raise SnapshotError(
                tr("找不到导入快照：{ref}").format(ref=ref)
            )
        path = self.snapshot_path(ref)
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            raise SnapshotError(
                tr("无法移除导入快照文件：{ref}：{error}").format(
                    ref=ref, error=exc
                )
            ) from exc
        self._save_index(snapshots)
        return record
