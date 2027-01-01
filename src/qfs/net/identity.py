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

"""Device identities, private state directories, and trust stores."""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import math
import os
import secrets
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from qfs import safeio
from qfs.errors import RemoteError, UsageError
from qfs.i18n import tr

_IDENTITY_DIR = "identity"
DEFAULT_IDENTITY_VALIDITY_DAYS = 730
MAX_IDENTITY_VALIDITY_DAYS = 3650
IDENTITY_EXPIRY_WARNING_DAYS = 30
IDENTITY_VALIDITY_ENV = "QFS_IDENTITY_VALIDITY_DAYS"


def _default_state_root(env_name: str, leaf: str) -> Path:
    override = os.environ.get(env_name)
    if override:
        return Path(os.path.abspath(os.path.expanduser(override)))
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA")
        root = Path(base) if base else Path.home() / "AppData" / "Local"
        return root / "qfs" / leaf
    xdg = os.environ.get("XDG_STATE_HOME")
    root = Path(xdg) if xdg else Path.home() / ".local" / "state"
    return root / "qfs" / leaf


def agent_state_dir() -> Path:
    return _default_state_root("QFS_AGENT_STATE_DIR", "agent")


def client_state_dir() -> Path:
    return _default_state_root("QFS_CLIENT_STATE_DIR", "client")


def _restrict_windows(path: Path, *, directory: bool) -> None:
    backend = safeio.get_permission_backend()
    if not backend.volume_supports_acls(path):
        raise RemoteError(
            tr(
                "卷不支持持久 ACL：{path}；请将状态目录"
                "（QFS_AGENT_STATE_DIR / QFS_CLIENT_STATE_DIR）指向 NTFS 等支持持久 ACL 的卷。"
            ).format(path=path)
        )
    try:
        backend.restrict(path, directory=directory)
    except (OSError, ValueError) as exc:
        if directory:
            raise RemoteError(
                tr("无法设置状态目录私有权限：{error}").format(error=exc)
            ) from exc
        raise RemoteError(
            tr("无法设置状态文件私有权限：{error}").format(error=exc)
        ) from exc


def restrict_private(path: Path, *, directory: bool) -> None:
    if os.name == "nt":
        try:
            os.chmod(path, 0o700 if directory else 0o600)
        except OSError:
            pass
        _restrict_windows(path, directory=directory)
        return
    try:
        os.chmod(path, 0o700 if directory else 0o600)
    except OSError as exc:
        if directory:
            raise RemoteError(
                tr("无法设置状态目录私有权限：{error}").format(error=exc)
            ) from exc
        raise RemoteError(
            tr("无法设置状态文件私有权限：{error}").format(error=exc)
        ) from exc


def ensure_private_dir(path: Path) -> Path:
    raw = Path(os.path.abspath(path))
    if os.name == "nt":
        offender = safeio.windows_reparse_component(raw)
        if offender is not None:
            raise RemoteError(
                tr("状态目录不是真实目录：{path}").format(path=offender)
            )
    existed = os.path.lexists(raw)
    if existed:
        try:
            st = os.lstat(raw)
        except OSError as exc:
            raise RemoteError(
                tr("无法检查状态目录：{error}").format(error=exc)
            ) from exc
        if safeio.stat_is_reparse(st) or not stat.S_ISDIR(st.st_mode):
            raise RemoteError(
                tr("状态目录不是真实目录：{path}").format(path=raw)
            )
        restrict_private(raw, directory=True)
        return raw
    try:
        raw.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise RemoteError(
            tr("无法创建状态目录：{error}").format(error=exc)
        ) from exc
    try:
        st = os.lstat(raw)
        if safeio.stat_is_reparse(st) or not stat.S_ISDIR(st.st_mode):
            raise RemoteError(
                tr("状态目录不是真实目录：{path}").format(path=raw)
            )
        restrict_private(raw, directory=True)
    except BaseException:
        try:
            raw.rmdir()
        except OSError:
            pass
        raise
    return raw


def _reject_unsafe_target(path: Path) -> None:
    if not os.path.lexists(path):
        return
    try:
        st = os.lstat(path)
    except OSError as exc:
        raise RemoteError(
            tr("无法读取状态文件：{error}").format(error=exc)
        ) from exc
    if safeio.stat_is_reparse(st) or not stat.S_ISREG(st.st_mode):
        raise RemoteError(
            tr("状态文件不是真实普通文件：{path}").format(path=path)
        )


def write_private_file(path: Path, data: bytes) -> None:
    target = Path(os.path.abspath(path))
    ensure_private_dir(target.parent)
    _reject_unsafe_target(target)
    tmp = target.parent / f".{target.name}.{secrets.token_hex(6)}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    fd = os.open(
        tmp,
        flags,
        0o600,
    )
    try:
        view = memoryview(data)
        offset = 0
        while offset < len(view):
            written = os.write(fd, view[offset:])
            if written <= 0:
                raise OSError("write did not progress")
            offset += written
        os.fsync(fd)
    except BaseException:
        os.close(fd)
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    else:
        os.close(fd)
    os.replace(tmp, target)
    restrict_private(target, directory=False)


def read_private_file(path: Path) -> bytes:
    target = Path(os.path.abspath(path))
    try:
        st = os.lstat(target)
    except OSError as exc:
        raise RemoteError(
            tr("无法读取状态文件：{error}").format(error=exc)
        ) from exc
    if safeio.stat_is_reparse(st) or not stat.S_ISREG(st.st_mode):
        raise RemoteError(
            tr("状态文件不是真实普通文件：{path}").format(path=target)
        )
    try:
        fd = safeio.open_regular_readonly(target, expected=st)
    except OSError as exc:
        raise RemoteError(
            tr("无法读取状态文件：{error}").format(error=exc)
        ) from exc
    try:
        return safeio.read_all_fd(fd)
    except OSError as exc:
        raise RemoteError(
            tr("无法读取状态文件：{error}").format(error=exc)
        ) from exc
    finally:
        os.close(fd)


def read_private_json(path: Path, default: dict[str, Any]) -> dict[str, Any]:
    if not os.path.lexists(path):
        return default
    try:
        value = json.loads(read_private_file(path).decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise RemoteError(
            tr("状态文件格式无效：{path}").format(path=path)
        ) from exc
    if not isinstance(value, dict):
        raise RemoteError(
            tr("状态文件格式无效：{path}").format(path=path)
        )
    return value


def write_private_json(path: Path, value: dict[str, Any]) -> None:
    payload = json.dumps(
        value, ensure_ascii=False, indent=2, sort_keys=True
    ).encode("utf-8")
    write_private_file(path, payload + b"\n")


def _now_utc() -> _dt.datetime:
    return _dt.datetime.now(_dt.timezone.utc)


def iso_now() -> str:
    return _now_utc().isoformat(timespec="seconds")


def certificate_der(cert: x509.Certificate) -> bytes:
    return cert.public_bytes(serialization.Encoding.DER)


def certificate_fingerprint(der: bytes) -> str:
    return hashlib.sha256(der).hexdigest()


def cert_pem_to_der(pem: bytes) -> bytes:
    cert = x509.load_pem_x509_certificate(pem)
    return certificate_der(cert)


def cert_pem_fingerprint(pem: bytes) -> str:
    return certificate_fingerprint(cert_pem_to_der(pem))


def _cert_validity_bounds(
    cert: x509.Certificate,
) -> tuple[_dt.datetime, _dt.datetime]:
    try:
        not_before = cert.not_valid_before_utc
        not_after = cert.not_valid_after_utc
    except AttributeError:  # pragma: no cover - older cryptography fallback
        not_before = cert.not_valid_before.replace(tzinfo=_dt.timezone.utc)
        not_after = cert.not_valid_after.replace(tzinfo=_dt.timezone.utc)
    return not_before, not_after


def identity_validity_days(validity_days: int | None = None) -> int:
    """Return and validate the validity period for newly generated identities."""
    if validity_days is None:
        raw = os.environ.get(IDENTITY_VALIDITY_ENV, "").strip()
        if raw:
            try:
                value = int(raw, 10)
            except ValueError as exc:
                raise RemoteError(
                    tr(
                        "设备证书有效期必须是 1 到 3650 之间的整数"
                        "（QFS_IDENTITY_VALIDITY_DAYS）。"
                    )
                ) from exc
        else:
            value = DEFAULT_IDENTITY_VALIDITY_DAYS
    else:
        value = validity_days
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or value < 1
        or value > MAX_IDENTITY_VALIDITY_DAYS
    ):
        raise RemoteError(
            tr(
                "设备证书有效期必须是 1 到 3650 之间的整数"
                "（QFS_IDENTITY_VALIDITY_DAYS）。"
            )
        )
    return value


def validate_device_certificate(
    cert: x509.Certificate, *, now: _dt.datetime | None = None
) -> None:
    if not isinstance(cert.public_key(), ed25519.Ed25519PublicKey):
        raise RemoteError(tr("设备证书必须使用 Ed25519 公钥。"))
    current = _now_utc() if now is None else now
    not_before, not_after = _cert_validity_bounds(cert)
    if current < not_before or current > not_after:
        raise RemoteError(tr("设备证书不在有效期内。"))
    try:
        cert.verify_directly_issued_by(cert)
    except (InvalidSignature, ValueError, TypeError) as exc:
        raise RemoteError(tr("设备证书自签名校验失败。")) from exc


def certificate_expiry_warning(
    cert: x509.Certificate,
    *,
    device_id: str = "",
    now: _dt.datetime | None = None,
    warn_days: int = IDENTITY_EXPIRY_WARNING_DAYS,
) -> str | None:
    """Return a localized warning when a certificate is expired or near expiry."""
    current = _now_utc() if now is None else now
    _not_before, not_after = _cert_validity_bounds(cert)
    remaining = not_after - current
    date_text = not_after.astimezone(_dt.timezone.utc).strftime(
        "%Y-%m-%d %H:%M UTC"
    )
    device_text = device_id or certificate_fingerprint(
        certificate_der(cert)
    )
    if remaining <= _dt.timedelta(0):
        return tr(
            "警告：设备证书已过期（设备 {device_id}，到期时间 {date}）；"
            "请重新配对或更换身份。"
        ).format(device_id=device_text, date=date_text)
    if remaining > _dt.timedelta(days=warn_days):
        return None
    days = max(1, math.ceil(remaining.total_seconds() / 86400))
    return tr(
        "警告：设备证书即将到期（设备 {device_id}，剩余 {days} 天，"
        "到期时间 {date}）；qfs 不会自动轮换，请重新配对或更换身份。"
    ).format(device_id=device_text, days=days, date=date_text)


def cert_pem_expiry_warning(
    cert_pem: bytes,
    *,
    device_id: str = "",
    now: _dt.datetime | None = None,
) -> str | None:
    try:
        cert = x509.load_pem_x509_certificate(cert_pem)
    except ValueError:
        return None
    return certificate_expiry_warning(
        cert, device_id=device_id, now=now
    )


def _load_cert_and_key(
    cert_pem: bytes,
    key_pem: bytes,
    *,
    now: _dt.datetime | None = None,
) -> tuple[x509.Certificate, ed25519.Ed25519PrivateKey]:
    try:
        cert = x509.load_pem_x509_certificate(cert_pem)
        key = serialization.load_pem_private_key(key_pem, password=None)
    except (ValueError, TypeError) as exc:
        raise RemoteError(tr("设备身份文件格式无效。")) from exc
    if not isinstance(key, ed25519.Ed25519PrivateKey):
        raise RemoteError(tr("设备私钥必须使用 Ed25519。"))
    validate_device_certificate(cert, now=now)
    cert_public = cert.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )
    key_public = key.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )
    if cert_public != key_public:
        raise RemoteError(tr("设备证书与私钥不匹配。"))
    return cert, key


def _generate_identity_material(
    validity_days: int | None = None,
    *,
    now: _dt.datetime | None = None,
) -> tuple[bytes, bytes]:
    key = ed25519.Ed25519PrivateKey.generate()
    public_raw = key.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )
    short_fp = hashlib.sha256(public_raw).hexdigest()[:16]
    subject = x509.Name(
        [x509.NameAttribute(NameOID.COMMON_NAME, f"qfs-device-{short_fp}")]
    )
    current = _now_utc() if now is None else now
    days = identity_validity_days(validity_days)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(current - _dt.timedelta(days=1))
        .not_valid_after(current + _dt.timedelta(days=days))
        .add_extension(
            x509.BasicConstraints(ca=True, path_length=0), critical=True
        )
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=False,
                crl_sign=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(
            x509.ExtendedKeyUsage(
                [
                    ExtendedKeyUsageOID.SERVER_AUTH,
                    ExtendedKeyUsageOID.CLIENT_AUTH,
                ]
            ),
            critical=False,
        )
        .sign(key, None)
    )
    cert_pem = cert.public_bytes(serialization.Encoding.PEM)
    key_pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    return cert_pem, key_pem


@dataclass(frozen=True, slots=True)
class DeviceIdentity:
    device_id: str
    cert_pem: bytes
    cert_path: Path
    key_path: Path
    certificate: x509.Certificate

    @property
    def short_id(self) -> str:
        return self.device_id[:16]


def _identity_paths(state_dir: Path) -> tuple[Path, Path, Path]:
    base_root = ensure_private_dir(state_dir)
    base = ensure_private_dir(base_root / _IDENTITY_DIR)
    return base, base / "cert.pem", base / "key.pem"


def _build_identity(
    state_dir: Path,
    cert_pem: bytes,
    key_pem: bytes,
    cert_path: Path,
    key_path: Path,
    *,
    now: _dt.datetime | None = None,
) -> DeviceIdentity:
    cert, _key = _load_cert_and_key(cert_pem, key_pem, now=now)
    device_id = certificate_fingerprint(certificate_der(cert))
    return DeviceIdentity(
        device_id=device_id,
        cert_pem=cert_pem,
        cert_path=cert_path,
        key_path=key_path,
        certificate=cert,
    )


def load_identity(
    state_dir: Path, *, now: _dt.datetime | None = None
) -> DeviceIdentity:
    _base, cert_path, key_path = _identity_paths(state_dir)
    if not cert_path.exists() or not key_path.exists():
        raise RemoteError(tr("缺少设备身份，请先初始化或完成配对。"))
    return _build_identity(
        state_dir,
        read_private_file(cert_path),
        read_private_file(key_path),
        cert_path,
        key_path,
        now=now,
    )


def load_or_create_identity(
    state_dir: Path,
    *,
    validity_days: int | None = None,
    now: _dt.datetime | None = None,
) -> DeviceIdentity:
    _base, cert_path, key_path = _identity_paths(state_dir)
    cert_exists = cert_path.exists()
    key_exists = key_path.exists()
    if cert_exists != key_exists:
        raise RemoteError(
            tr("设备身份文件不完整：证书或私钥缺失。")
        )
    if not cert_exists:
        cert_pem, key_pem = _generate_identity_material(
            validity_days, now=now
        )
        write_private_file(cert_path, cert_pem)
        write_private_file(key_path, key_pem)
    else:
        cert_pem = read_private_file(cert_path)
        key_pem = read_private_file(key_path)
    return _build_identity(
        state_dir, cert_pem, key_pem, cert_path, key_path, now=now
    )


def _device_selector_matches(device_id: str, selector: str) -> bool:
    selector = selector.strip().lower()
    return bool(selector) and device_id.lower().startswith(selector)


@dataclass(frozen=True, slots=True)
class TrustedClient:
    device_id: str
    cert_pem: bytes
    paired_at: str


@dataclass(frozen=True, slots=True)
class TrustSnapshot:
    """Immutable view of the trusted client set and its SHA-256 digest."""

    digest: str
    device_ids: frozenset[str]

    def allows(self, device_id: str | None) -> bool:
        return device_id is not None and device_id in self.device_ids


class TrustedClients:
    def __init__(self, state_dir: Path) -> None:
        self.state_dir = ensure_private_dir(state_dir)
        self.path = self.state_dir / "trusted_clients.json"

    def _load_raw(self) -> dict[str, dict[str, Any]]:
        data = read_private_json(self.path, {"clients": {}})
        clients = data.get("clients", {})
        if not isinstance(clients, dict):
            raise RemoteError(
                tr("状态文件格式无效：{path}").format(path=self.path)
            )
        return clients

    def _save_raw(self, clients: dict[str, dict[str, Any]]) -> None:
        write_private_json(self.path, {"clients": clients})

    def list(self) -> list[TrustedClient]:
        result = []
        for device_id, record in self._load_raw().items():
            if not isinstance(record, dict):
                continue
            try:
                cert_pem = str(record["cert_pem"]).encode("ascii")
                paired_at = str(record.get("paired_at", ""))
            except (KeyError, UnicodeEncodeError):
                continue
            result.append(
                TrustedClient(
                    device_id=str(device_id),
                    cert_pem=cert_pem,
                    paired_at=paired_at,
                )
            )
        result.sort(key=lambda item: (item.paired_at, item.device_id))
        return result

    def get(self, device_id: str) -> TrustedClient | None:
        for item in self.list():
            if item.device_id == device_id:
                return item
        return None

    def snapshot_with_certs(self) -> tuple[TrustSnapshot, tuple[bytes, ...]]:
        """Read the trust store once and return its snapshot and certificates.

        Any unreadable or malformed store fails closed by raising
        RemoteError rather than silently trusting a partial view.
        """
        clients = self._load_raw()
        entries: list[tuple[str, str]] = []
        for device_id, record in clients.items():
            if not isinstance(record, dict):
                raise RemoteError(
                    tr("状态文件格式无效：{path}").format(path=self.path)
                )
            cert_pem = record.get("cert_pem")
            if not isinstance(cert_pem, str) or not cert_pem:
                raise RemoteError(
                    tr("状态文件格式无效：{path}").format(path=self.path)
                )
            entries.append((str(device_id), cert_pem))
        entries.sort()
        digest = hashlib.sha256()
        for device_id, cert_pem in entries:
            digest.update(device_id.encode("utf-8"))
            digest.update(b"\x00")
            try:
                digest.update(cert_pem.encode("ascii"))
            except UnicodeEncodeError as exc:
                raise RemoteError(
                    tr("状态文件格式无效：{path}").format(path=self.path)
                ) from exc
            digest.update(b"\n")
        snapshot = TrustSnapshot(
            digest=digest.hexdigest(),
            device_ids=frozenset(device_id for device_id, _ in entries),
        )
        pems = tuple(cert_pem.encode("ascii") for _id, cert_pem in entries)
        return snapshot, pems

    def snapshot(self) -> TrustSnapshot:
        """Read the trust store and return a strict SHA-256 snapshot.

        Any unreadable or malformed store fails closed by raising
        RemoteError rather than silently trusting a partial view.
        """
        return self.snapshot_with_certs()[0]

    def verify(self, device_id: str) -> None:
        """Raise RemoteError unless device_id is currently trusted.

        A corrupt or unreadable trust store raises a fail-closed
        ``trust_error`` instead of allowing the session to continue.
        """
        try:
            snapshot = self.snapshot()
        except RemoteError as exc:
            raise RemoteError(
                tr("信任状态不可读，已拒绝访问。"), code="trust_error"
            ) from exc
        if not snapshot.allows(device_id):
            raise RemoteError(tr("尚未与该远端设备配对。"), code="unpaired")

    def is_trusted(self, device_id: str) -> bool:
        return self.snapshot().allows(device_id)

    def cert_pems(self) -> list[bytes]:
        return [item.cert_pem for item in self.list()]

    def add(
        self,
        cert_pem: bytes,
        *,
        now: _dt.datetime | None = None,
    ) -> TrustedClient:
        try:
            cert = x509.load_pem_x509_certificate(cert_pem)
        except ValueError as exc:
            raise RemoteError(tr("设备证书格式无效。")) from exc
        validate_device_certificate(cert, now=now)
        device_id = certificate_fingerprint(certificate_der(cert))
        record = {
            "cert_pem": cert_pem.decode("ascii"),
            "paired_at": iso_now(),
        }
        clients = self._load_raw()
        clients[device_id] = record
        self._save_raw(clients)
        return TrustedClient(
            device_id=device_id,
            cert_pem=cert_pem,
            paired_at=record["paired_at"],
        )

    def revoke(self, selector: str) -> TrustedClient:
        target = self._resolve(selector)
        clients = self._load_raw()
        clients.pop(target.device_id, None)
        self._save_raw(clients)
        return target

    def _resolve(self, selector: str) -> TrustedClient:
        clients = self.list()
        for item in clients:
            if item.device_id == selector:
                return item
        matches = [
            item for item in clients if _device_selector_matches(item.device_id, selector)
        ]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise UsageError(
                tr("设备标识不唯一：{selector}，请使用更长的标识").format(
                    selector=selector
                )
            )
        raise UsageError(
            tr("找不到受信任的设备：{selector}").format(selector=selector)
        )


@dataclass(frozen=True, slots=True)
class Peer:
    id: str
    name: str
    host: str
    port: int
    cert_pem: bytes
    paired_at: str

    @property
    def endpoint_label(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"{host}:{self.port}"


class PeerStore:
    def __init__(self, state_dir: Path) -> None:
        self.state_dir = ensure_private_dir(state_dir)
        self.path = self.state_dir / "peers.json"

    def _load_raw(self) -> dict[str, dict[str, Any]]:
        data = read_private_json(self.path, {"peers": {}})
        peers = data.get("peers", {})
        if not isinstance(peers, dict):
            raise RemoteError(
                tr("状态文件格式无效：{path}").format(path=self.path)
            )
        return peers

    def _save_raw(self, peers: dict[str, dict[str, Any]]) -> None:
        write_private_json(self.path, {"peers": peers})

    def list(self) -> list[Peer]:
        result: list[Peer] = []
        for peer_id, record in self._load_raw().items():
            if not isinstance(record, dict):
                continue
            try:
                cert_pem = str(record["cert_pem"]).encode("ascii")
                result.append(
                    Peer(
                        id=str(peer_id),
                        name=str(record.get("name") or peer_id[:16]),
                        host=str(record["host"]).lower(),
                        port=int(record["port"]),
                        cert_pem=cert_pem,
                        paired_at=str(record.get("paired_at", "")),
                    )
                )
            except (KeyError, ValueError, TypeError, UnicodeEncodeError):
                continue
        result.sort(key=lambda item: (item.name.casefold(), item.id))
        return result

    def add(
        self,
        *,
        cert_pem: bytes,
        host: str,
        port: int,
        name: str,
        now: _dt.datetime | None = None,
    ) -> Peer:
        try:
            cert = x509.load_pem_x509_certificate(cert_pem)
        except ValueError as exc:
            raise RemoteError(tr("设备证书格式无效。")) from exc
        validate_device_certificate(cert, now=now)
        peer_id = certificate_fingerprint(certificate_der(cert))
        clean_name = name.strip()
        if not clean_name:
            raise UsageError(tr("设备名称不能为空。"))
        if any(ord(char) < 0x20 for char in clean_name):
            raise UsageError(tr("设备名称包含无效字符。"))
        peers = self._load_raw()
        for other_id, record in peers.items():
            if other_id == peer_id:
                continue
            if isinstance(record, dict) and str(record.get("name", "")).casefold() == clean_name.casefold():
                raise UsageError(
                    tr("已存在同名设备：{name}").format(name=clean_name)
                )
        record = {
            "name": clean_name,
            "host": host.lower(),
            "port": int(port),
            "cert_pem": cert_pem.decode("ascii"),
            "paired_at": iso_now(),
        }
        peers[peer_id] = record
        self._save_raw(peers)
        return Peer(
            id=peer_id,
            name=clean_name,
            host=host.lower(),
            port=int(port),
            cert_pem=cert_pem,
            paired_at=record["paired_at"],
        )

    def find_for_endpoint(self, host: str, port: int) -> list[Peer]:
        normalized_host = host.lower()
        return [
            peer
            for peer in self.list()
            if peer.host == normalized_host and peer.port == int(port)
        ]

    def get(self, peer_id: str) -> Peer | None:
        for peer in self.list():
            if peer.id == peer_id:
                return peer
        return None

    def resolve(self, selector: str) -> Peer:
        peers = self.list()
        text = selector.strip()
        if not text:
            raise UsageError(tr("请指定设备标识或名称。"))
        for peer in peers:
            if peer.id == text:
                return peer
        by_prefix = [
            peer
            for peer in peers
            if _device_selector_matches(peer.id, text)
            and len(text) >= 6
        ]
        if len(by_prefix) == 1:
            return by_prefix[0]
        by_name = [
            peer for peer in peers if peer.name.casefold() == text.casefold()
        ]
        if len(by_name) == 1:
            return by_name[0]
        if len(by_prefix) > 1 or len(by_name) > 1:
            raise UsageError(
                tr("设备标识不唯一：{selector}，请使用更长的标识").format(
                    selector=selector
                )
            )
        raise UsageError(
            tr("找不到已配对设备：{selector}").format(selector=selector)
        )

    def remove(self, selector: str) -> Peer:
        peer = self.resolve(selector)
        peers = self._load_raw()
        peers.pop(peer.id, None)
        self._save_raw(peers)
        return peer
