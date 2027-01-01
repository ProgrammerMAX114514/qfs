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

"""Agent JSONL audit log with HMAC chaining and cross-process locking."""

from __future__ import annotations

import errno
import hashlib
import hmac
import json
import os
import secrets
import stat
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

from qfs import safeio
from qfs.errors import QfsError
from qfs.i18n import tr
from qfs.log import log_event
from qfs.net.identity import ensure_private_dir, iso_now, restrict_private

_MAX_AUDIT_BYTES = 10 * 1024 * 1024
_LOCK_TIMEOUT = 2.0
_LOCK_POLL = 0.02
_KEY_BYTES = 32
_ZERO_MAC = "0" * 64
_HEAD_KEYS = frozenset(
    {
        "seq",
        "last_mac",
        "current_size",
        "rotated_seq",
        "rotated_mac",
        "rotated_size",
        "mac",
    }
)
_FIELD_LIMITS = {
    "device": 128,
    "root": 128,
    "subpath": 32_768,
    "operation": 64,
    "result": 32,
    "error_code": 64,
    "plan_digest": 128,
    "quarantine_id": 128,
}


class AuditError(OSError):
    """Audit log is unwritable, locked, or fails integrity validation."""


@dataclass(frozen=True, slots=True)
class AuditVerification:
    current_records: int
    rotated_records: int
    recovered_bytes: int
    last_seq: int


@dataclass(frozen=True, slots=True)
class _Head:
    seq: int
    last_mac: str
    current_size: int
    rotated_seq: int
    rotated_mac: str
    rotated_size: int

    @property
    def payload(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "last_mac": self.last_mac,
            "current_size": self.current_size,
            "rotated_seq": self.rotated_seq,
            "rotated_mac": self.rotated_mac,
            "rotated_size": self.rotated_size,
        }


@dataclass(frozen=True, slots=True)
class _Verified:
    head: _Head
    current_records: int
    rotated_records: int
    recovered_bytes: int

    @property
    def last_seq(self) -> int:
        return self.head.seq

    def report(self) -> AuditVerification:
        return AuditVerification(
            current_records=self.current_records,
            rotated_records=self.rotated_records,
            recovered_bytes=self.recovered_bytes,
            last_seq=self.last_seq,
        )


def _is_hex64(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(char in "0123456789abcdef" for char in value)
    )


def _canonical(payload: dict[str, Any]) -> bytes:
    # MACs are computed over this sorted-key canonical form. On-disk lines and
    # offset accounting deliberately use _encode_record_line (unsorted keys);
    # never swap the two, or existing chains stop verifying.
    return json.dumps(
        payload,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")


def _encode_record_line(record: dict[str, Any]) -> bytes:
    """Serialize one audit record for disk and offset accounting.

    Appends and ``_verify_records_chain`` offset calculation must both use
    this exact non-sorted encoding (``sort_keys`` is only for MACs).
    """
    return (
        json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
    ).encode("utf-8")


def _sign_record(key: bytes, body: dict[str, Any]) -> str:
    return hmac.new(key, _canonical(body), hashlib.sha256).hexdigest()


def _bounded_str(value: object, limit: int, *, default: str = "") -> str:
    if value is None:
        return default
    text = str(value)
    return text[:limit]


def _bounded_optional(value: object, limit: int) -> str | None:
    if value is None:
        return None
    return str(value)[:limit]


def _normalize_bytes(value: object) -> int:
    try:
        return max(0, int(value))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0


def _build_body(
    *,
    seq: int,
    prev: str,
    operation: object,
    result: object,
    device: object = None,
    alias: object = None,
    subpath: object = "",
    error_code: object = None,
    bytes_transferred: object = 0,
    plan_digest: object = None,
    quarantine_id: object = None,
    legacy: dict[str, Any] | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "seq": int(seq),
        "prev": prev,
        "time": iso_now(),
        "device": _bounded_optional(device, _FIELD_LIMITS["device"]),
        "root": _bounded_optional(alias, _FIELD_LIMITS["root"]),
        "subpath": _bounded_str(subpath, _FIELD_LIMITS["subpath"]),
        "operation": _bounded_str(operation, _FIELD_LIMITS["operation"]),
        "result": _bounded_str(result, _FIELD_LIMITS["result"]),
        "error_code": _bounded_optional(
            error_code, _FIELD_LIMITS["error_code"]
        ),
        "bytes": _normalize_bytes(bytes_transferred),
        "plan_digest": _bounded_optional(
            plan_digest, _FIELD_LIMITS["plan_digest"]
        ),
        "quarantine_id": _bounded_optional(
            quarantine_id, _FIELD_LIMITS["quarantine_id"]
        ),
    }
    if legacy is not None:
        body["legacy"] = legacy
    return body


class AuditLog:
    def __init__(
        self,
        state_dir: Path,
        *,
        max_bytes: int = _MAX_AUDIT_BYTES,
        lock_timeout: float = _LOCK_TIMEOUT,
    ) -> None:
        self.state_dir = ensure_private_dir(state_dir)
        self.path = self.state_dir / "audit.jsonl"
        self.rotated_path = self.state_dir / "audit.jsonl.1"
        self.head_path = self.state_dir / "audit.head.json"
        self.key_path = self.state_dir / "audit.key"
        self.lock_path = self.state_dir / "audit.lock"
        self.max_bytes = max(1, int(max_bytes))
        self.lock_timeout = max(0.01, float(lock_timeout))
        self._lock = threading.Lock()
        with self._file_lock():
            self._key = self._load_or_create_key_locked()
            self._initialize_locked()

    # ---- filesystem helpers --------------------------------------------

    @contextmanager
    def _file_lock(self) -> Iterator[None]:
        flags = os.O_RDWR | os.O_CREAT
        if hasattr(os, "O_BINARY"):
            flags |= os.O_BINARY
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        deadline = time.monotonic() + self.lock_timeout
        fd: int | None = None
        locked = False
        try:
            while True:
                try:
                    if fd is None:
                        fd = os.open(self.lock_path, flags, 0o600)
                    try:
                        if os.fstat(fd).st_size < 1:
                            os.write(fd, b"\0")
                    except OSError:
                        pass
                    if os.name == "nt":
                        import msvcrt

                        os.lseek(fd, 0, os.SEEK_SET)
                        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    locked = True
                    break
                except OSError as exc:
                    winerror = getattr(exc, "winerror", None)
                    retryable = (
                        exc.errno
                        in (errno.EACCES, errno.EAGAIN, errno.EDEADLK)
                        or winerror in (5, 32, 33, 36)
                    )
                    if not retryable or time.monotonic() >= deadline:
                        if fd is not None:
                            try:
                                os.close(fd)
                            except OSError:
                                pass
                            fd = None
                        raise AuditError(
                            tr("无法获取审计日志锁：{error}").format(
                                error=exc
                            )
                        ) from exc
                    time.sleep(_LOCK_POLL)
            yield
        finally:
            if fd is not None:
                if locked:
                    try:
                        if os.name == "nt":
                            import msvcrt

                            os.lseek(fd, 0, os.SEEK_SET)
                            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                        else:
                            import fcntl

                            fcntl.flock(fd, fcntl.LOCK_UN)
                    except OSError:
                        pass
                os.close(fd)

    def _read_regular_bytes(self, path: Path) -> bytes:
        try:
            st = os.lstat(path)
        except FileNotFoundError as exc:
            raise AuditError(tr("审计日志头缺失或损坏。")) from exc
        if safeio.stat_is_reparse(st) or not stat.S_ISREG(st.st_mode):
            raise AuditError(tr("审计日志头缺失或损坏。"))
        try:
            fd = safeio.open_regular_readonly(path, expected=st)
            try:
                return safeio.read_all_fd(fd)
            finally:
                os.close(fd)
        except OSError as exc:
            raise AuditError(
                tr("审计日志链已损坏：{error}").format(error=exc)
            ) from exc

    def _atomic_write_private(self, path: Path, data: bytes) -> None:
        if os.path.lexists(path):
            try:
                st = os.lstat(path)
            except OSError as exc:
                raise AuditError(
                    tr("写入审计日志失败：{error}").format(error=exc)
                ) from exc
            if safeio.stat_is_reparse(st) or not stat.S_ISREG(st.st_mode):
                raise AuditError(
                    tr("写入审计日志失败：{error}").format(
                        error=tr("状态文件不是真实普通文件：{path}").format(
                            path=path
                        )
                    )
                )
        tmp = path.parent / f".{path.name}.{secrets.token_hex(6)}.tmp"
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        if hasattr(os, "O_BINARY"):
            flags |= os.O_BINARY
        try:
            fd = os.open(tmp, flags, 0o600)
            try:
                view = memoryview(data)
                offset = 0
                while offset < len(view):
                    written = os.write(fd, view[offset:])
                    if written <= 0:
                        raise OSError("write did not progress")
                    offset += written
                os.fsync(fd)
            finally:
                os.close(fd)
            os.replace(tmp, path)
            restrict_private(path, directory=False)
        except BaseException as exc:
            try:
                tmp.unlink(missing_ok=True)
            except OSError as cleanup_exc:
                log_event(
                    "debug",
                    "net.audit",
                    "temp_cleanup_failed",
                    exc=cleanup_exc,
                )
            if isinstance(exc, AuditError):
                raise
            if not isinstance(exc, Exception):
                raise
            raise AuditError(
                tr("写入审计日志失败：{error}").format(error=exc)
            ) from exc

    # ---- key and head ---------------------------------------------------

    def _log_looks_like_new_format(self) -> bool:
        for path in (self.path, self.rotated_path):
            if not os.path.lexists(path):
                continue
            try:
                st = os.lstat(path)
                if safeio.stat_is_reparse(st) or not stat.S_ISREG(st.st_mode):
                    return True
                fd = safeio.open_regular_readonly(path, expected=st)
                try:
                    raw = safeio.read_all_fd(fd)
                finally:
                    os.close(fd)
            except OSError:
                return True
            for line in raw.splitlines():
                if not line.strip():
                    continue
                try:
                    value = json.loads(line.decode("utf-8"))
                except (UnicodeDecodeError, ValueError):
                    return True
                if not isinstance(value, dict):
                    return True
                return any(key in value for key in ("seq", "prev", "mac"))
            return False
        return False

    def _load_or_create_key_locked(self) -> bytes:
        if os.path.lexists(self.key_path):
            key = self._read_key_locked()
            try:
                restrict_private(self.key_path, directory=False)
            except (OSError, ValueError, QfsError) as exc:
                log_event(
                    "warning",
                    "net.audit",
                    "audit.key_permission_failed",
                    exc=exc,
                )
                raise AuditError(
                    tr("审计密钥无效：{path}").format(path=self.key_path)
                ) from exc
            return key
        if self._log_looks_like_new_format():
            raise AuditError(tr("审计日志未初始化或缺少密钥。"))
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        if hasattr(os, "O_BINARY"):
            flags |= os.O_BINARY
        key = secrets.token_bytes(_KEY_BYTES)
        try:
            fd = os.open(self.key_path, flags, 0o600)
        except FileExistsError:
            return self._read_key_locked()
        except OSError as exc:
            raise AuditError(
                tr("审计密钥无效：{path}").format(path=self.key_path)
            ) from exc
        try:
            offset = 0
            while offset < len(key):
                written = os.write(fd, key[offset:])
                if written <= 0:
                    raise OSError("write did not progress")
                offset += written
            os.fsync(fd)
        except OSError as exc:
            raise AuditError(
                tr("审计密钥无效：{path}").format(path=self.key_path)
            ) from exc
        finally:
            os.close(fd)
        try:
            restrict_private(self.key_path, directory=False)
        except (OSError, ValueError, QfsError) as exc:
            log_event(
                "warning",
                "net.audit",
                "audit.key_permission_failed",
                exc=exc,
            )
            raise AuditError(
                tr("审计密钥无效：{path}").format(path=self.key_path)
            ) from exc
        return key

    def _read_key_locked(self) -> bytes:
        try:
            data = self._read_regular_bytes(self.key_path)
        except AuditError as exc:
            raise AuditError(
                tr("审计密钥无效：{path}").format(path=self.key_path)
            ) from exc
        if len(data) != _KEY_BYTES:
            raise AuditError(
                tr("审计密钥无效：{path}").format(path=self.key_path)
            )
        return data

    def _sign_head(self, head: _Head) -> dict[str, Any]:
        payload = head.payload
        payload["mac"] = hmac.new(
            self._key, _canonical(head.payload), hashlib.sha256
        ).hexdigest()
        return payload

    def _write_head_locked(self, head: _Head) -> None:
        payload = self._sign_head(head)
        data = (
            json.dumps(
                payload,
                ensure_ascii=False,
                separators=(",", ":"),
                sort_keys=True,
            )
            + "\n"
        ).encode("utf-8")
        self._atomic_write_private(self.head_path, data)

    def _read_head_locked(self) -> _Head:
        data = self._read_regular_bytes(self.head_path)
        try:
            payload = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise AuditError(tr("审计日志头缺失或损坏。")) from exc
        if not isinstance(payload, dict) or set(payload) != _HEAD_KEYS:
            raise AuditError(tr("审计日志头缺失或损坏。"))
        mac = payload.get("mac")
        body = {key: value for key, value in payload.items() if key != "mac"}
        expected = hmac.new(
            self._key, _canonical(body), hashlib.sha256
        ).hexdigest()
        if not isinstance(mac, str) or not hmac.compare_digest(mac, expected):
            raise AuditError(tr("审计日志头缺失或损坏。"))
        seq = payload["seq"]
        current_size = payload["current_size"]
        rotated_seq = payload["rotated_seq"]
        rotated_size = payload["rotated_size"]
        for number in (seq, current_size, rotated_seq, rotated_size):
            if (
                not isinstance(number, int)
                or isinstance(number, bool)
                or number < 0
            ):
                raise AuditError(tr("审计日志头缺失或损坏。"))
        if not _is_hex64(payload["last_mac"]) or not _is_hex64(
            payload["rotated_mac"]
        ):
            raise AuditError(tr("审计日志头缺失或损坏。"))
        if rotated_seq > seq:
            raise AuditError(tr("审计日志头缺失或损坏。"))
        return _Head(
            seq=seq,
            last_mac=payload["last_mac"],
            current_size=current_size,
            rotated_seq=rotated_seq,
            rotated_mac=payload["rotated_mac"],
            rotated_size=rotated_size,
        )

    def _initialize_locked(self) -> None:
        if os.path.lexists(self.head_path):
            self._read_head_locked()
            return
        if os.path.lexists(self.path):
            try:
                current_size = os.lstat(self.path).st_size
            except OSError as exc:
                raise AuditError(tr("审计日志头缺失或损坏。")) from exc
            if current_size > 0:
                if self._log_looks_like_new_format():
                    raise AuditError(tr("审计日志头缺失或损坏。"))
                self._upgrade_legacy_locked()
                return
        if os.path.lexists(self.rotated_path):
            try:
                rotated_size = os.lstat(self.rotated_path).st_size
            except OSError:
                rotated_size = 0
            if rotated_size > 0:
                raise AuditError(tr("审计日志头缺失或损坏。"))
        self._write_head_locked(_Head(0, _ZERO_MAC, 0, 0, _ZERO_MAC, 0))

    def _upgrade_legacy_locked(self) -> None:
        try:
            old_data = self._read_regular_bytes(self.path)
        except AuditError:
            raise
        if os.path.lexists(self.rotated_path):
            try:
                st = os.lstat(self.rotated_path)
            except OSError as exc:
                raise AuditError(
                    tr("写入审计日志失败：{error}").format(error=exc)
                ) from exc
            if safeio.stat_is_reparse(st) or not stat.S_ISREG(st.st_mode):
                raise AuditError(tr("审计日志头缺失或损坏。"))
        try:
            os.replace(self.path, self.rotated_path)
            restrict_private(self.rotated_path, directory=False)
        except (OSError, ValueError, QfsError) as exc:
            raise AuditError(
                tr("写入审计日志失败：{error}").format(error=exc)
            ) from exc
        legacy = {
            "size": len(old_data),
            "sha256": hashlib.sha256(old_data).hexdigest(),
            "seq_start": 1,
        }
        body = _build_body(
            seq=1,
            prev=_ZERO_MAC,
            operation="legacy",
            result="anchor",
            legacy=legacy,
        )
        mac = _sign_record(self._key, body)
        record = {**body, "mac": mac}
        line = _encode_record_line(record)
        self._append_line_locked(line)
        self._write_head_locked(
            _Head(
                seq=1,
                last_mac=mac,
                current_size=len(line),
                rotated_seq=0,
                rotated_mac=_ZERO_MAC,
                rotated_size=len(old_data),
            )
        )

    # ---- segment parsing ------------------------------------------------

    @staticmethod
    def _parse_segment(data: bytes, *, label: str) -> list[dict[str, Any]]:
        if not data.endswith(b"\n"):
            raise AuditError(
                tr("审计日志链已损坏：{error}").format(
                    error=f"{label}: incomplete line"
                )
            )
        records: list[dict[str, Any]] = []
        for raw_line in data.split(b"\n")[:-1]:
            if not raw_line:
                raise AuditError(
                    tr("审计日志链已损坏：{error}").format(
                        error=f"{label}: empty line"
                    )
                )
            try:
                value = json.loads(raw_line.decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                raise AuditError(
                    tr("审计日志链已损坏：{error}").format(
                        error=f"{label}: invalid JSON"
                    )
                ) from exc
            if not isinstance(value, dict):
                raise AuditError(
                    tr("审计日志链已损坏：{error}").format(
                        error=f"{label}: invalid record"
                    )
                )
            records.append(value)
        return records

    def _verify_records_chain(
        self,
        records: list[dict[str, Any]],
        *,
        first_seq: int | None,
        first_prev: str | None,
        label: str,
    ) -> tuple[int, str, list[tuple[dict[str, Any], int]]]:
        if records and first_seq is None:
            head_record = records[0]
            seq_value = head_record.get("seq")
            prev_value = head_record.get("prev")
            if (
                not isinstance(seq_value, int)
                or isinstance(seq_value, bool)
                or seq_value < 1
                or not _is_hex64(prev_value)
            ):
                raise AuditError(
                    tr("审计日志链已损坏：{error}").format(
                        error=f"{label}: invalid first record"
                    )
                )
            first_seq = seq_value
            first_prev = prev_value
        expected_seq = first_seq if first_seq is not None else 1
        expected_prev = first_prev if first_prev is not None else _ZERO_MAC
        ends: list[tuple[dict[str, Any], int]] = []
        offset = 0
        for record in records:
            seq = record.get("seq")
            prev = record.get("prev")
            mac = record.get("mac")
            if (
                not isinstance(seq, int)
                or isinstance(seq, bool)
                or seq != expected_seq
                or prev != expected_prev
                or not _is_hex64(mac)
            ):
                raise AuditError(
                    tr("审计日志链已损坏：{error}").format(
                        error=f"{label}: sequence mismatch at {expected_seq}"
                    )
                )
            body = {
                key: value for key, value in record.items() if key != "mac"
            }
            expected_mac = _sign_record(self._key, body)
            if not hmac.compare_digest(str(mac), expected_mac):
                raise AuditError(
                    tr("审计日志链已损坏：{error}").format(
                        error=f"{label}: HMAC mismatch at seq {seq}"
                    )
                )
            encoded_len = len(_encode_record_line(record))
            offset += encoded_len
            ends.append((record, offset))
            expected_seq += 1
            expected_prev = mac
        last_seq = expected_seq - 1 if records else 0
        last_mac = expected_prev if records else _ZERO_MAC
        return last_seq, last_mac, ends

    def _verify_locked(self, *, recover: bool) -> _Verified:
        head = self._read_head_locked()
        rotated_bytes = b""
        if os.path.lexists(self.rotated_path):
            rotated_bytes = self._read_regular_bytes(self.rotated_path)
        rotated_records = 0
        rotated_last_seq = 0
        rotated_last_mac = _ZERO_MAC
        rotated_legacy_count: int | None = None
        if head.rotated_size == 0:
            if rotated_bytes:
                raise AuditError(
                    tr("审计日志链已损坏：{error}").format(
                        error="unexpected rotated segment"
                    )
                )
            if head.rotated_seq != 0 or head.rotated_mac != _ZERO_MAC:
                raise AuditError(tr("审计日志头缺失或损坏。"))
        else:
            if len(rotated_bytes) != head.rotated_size:
                raise AuditError(
                    tr("审计日志链已损坏：{error}").format(
                        error="rotated segment size mismatch"
                    )
                )
            if head.rotated_seq == 0:
                rotated_legacy_count = sum(
                    1 for line in rotated_bytes.splitlines() if line.strip()
                )
                rotated_records = rotated_legacy_count
                if head.rotated_mac != _ZERO_MAC:
                    raise AuditError(tr("审计日志头缺失或损坏。"))
            else:
                rotated_list = self._parse_segment(
                    rotated_bytes, label="rotated"
                )
                last_seq, last_mac, _ends = self._verify_records_chain(
                    rotated_list,
                    first_seq=None,
                    first_prev=None,
                    label="rotated",
                )
                if (
                    last_seq != head.rotated_seq
                    or last_mac != head.rotated_mac
                ):
                    raise AuditError(
                        tr("审计日志链已损坏：{error}").format(
                            error="rotated segment head mismatch"
                        )
                    )
                rotated_records = len(rotated_list)
                rotated_last_seq = last_seq
                rotated_last_mac = last_mac

        current_bytes = b""
        if os.path.lexists(self.path):
            current_bytes = self._read_regular_bytes(self.path)
        if len(current_bytes) < head.current_size:
            raise AuditError(
                tr("审计日志链已损坏：{error}").format(
                    error="current segment truncated"
                )
            )
        last_newline = current_bytes.rfind(b"\n")
        if last_newline >= 0:
            complete_bytes = current_bytes[: last_newline + 1]
            partial_tail = current_bytes[last_newline + 1 :]
        else:
            complete_bytes = b""
            partial_tail = current_bytes
        if len(complete_bytes) < head.current_size:
            raise AuditError(
                tr("审计日志链已损坏：{error}").format(
                    error="current segment truncated"
                )
            )
        records = (
            self._parse_segment(complete_bytes, label="current")
            if complete_bytes
            else []
        )
        last_seq, last_mac, ends = self._verify_records_chain(
            records,
            first_seq=rotated_last_seq + 1,
            first_prev=rotated_last_mac,
            label="current",
        )
        # Legacy anchor binds the old un-chained rotated segment.
        if head.rotated_size > 0 and head.rotated_seq == 0:
            anchor = records[0] if records else None
            legacy = anchor.get("legacy") if isinstance(anchor, dict) else None
            if not isinstance(legacy, dict):
                raise AuditError(
                    tr("审计日志链已损坏：{error}").format(
                        error="missing legacy anchor"
                    )
                )
            expected_legacy = {
                "size": len(rotated_bytes),
                "sha256": hashlib.sha256(rotated_bytes).hexdigest(),
            }
            if (
                legacy.get("size") != expected_legacy["size"]
                or legacy.get("sha256") != expected_legacy["sha256"]
            ):
                raise AuditError(
                    tr("审计日志链已损坏：{error}").format(
                        error="legacy anchor mismatch"
                    )
                )
        recovered = 0
        if records:
            final_seq = last_seq
            final_mac = last_mac
            complete_size = len(complete_bytes)
        else:
            final_seq = rotated_last_seq
            final_mac = rotated_last_mac
            complete_size = 0
        if complete_size == head.current_size:
            if (
                head.seq != final_seq
                or head.last_mac != final_mac
            ):
                raise AuditError(
                    tr("审计日志链已损坏：{error}").format(
                        error="current segment head mismatch"
                    )
                )
        elif complete_size > head.current_size:
            if head.current_size == 0:
                boundary_seq = rotated_last_seq
                boundary_mac = rotated_last_mac
            else:
                matched = [
                    rec
                    for rec, end_offset in ends
                    if end_offset == head.current_size
                ]
                if not matched:
                    raise AuditError(
                        tr("审计日志链已损坏：{error}").format(
                            error="head boundary mismatch"
                        )
                    )
                boundary = matched[-1]
                boundary_seq = boundary.get("seq")
                boundary_mac = boundary.get("mac")
            if boundary_seq != head.seq or boundary_mac != head.last_mac:
                raise AuditError(
                    tr("审计日志链已损坏：{error}").format(
                        error="head record mismatch"
                    )
                )
        else:
            raise AuditError(
                tr("审计日志链已损坏：{error}").format(
                    error="current segment size mismatch"
                )
            )
        if partial_tail and len(complete_bytes) < head.current_size:
            raise AuditError(tr("审计日志头缺失或损坏。"))
        needs_adopt = complete_size > head.current_size
        needs_truncate = bool(partial_tail)
        if not recover and (needs_adopt or needs_truncate):
            raise AuditError(
                tr("审计日志链已损坏：{error}").format(
                    error="unrecovered tail"
                )
            )
        if needs_adopt and recover:
            recovered += complete_size - head.current_size
            if partial_tail:
                try:
                    st = os.lstat(self.path)
                except OSError as exc:
                    raise AuditError(
                        tr("写入审计日志失败：{error}").format(error=exc)
                    ) from exc
                try:
                    fd = safeio.open_regular_update(self.path, expected=st)
                    try:
                        os.ftruncate(fd, complete_size)
                        os.fsync(fd)
                    finally:
                        os.close(fd)
                except OSError as exc:
                    raise AuditError(
                        tr("写入审计日志失败：{error}").format(error=exc)
                    ) from exc
                recovered += len(partial_tail)
            head = _Head(
                seq=final_seq,
                last_mac=final_mac,
                current_size=complete_size,
                rotated_seq=head.rotated_seq,
                rotated_mac=head.rotated_mac,
                rotated_size=head.rotated_size,
            )
            self._write_head_locked(head)
        elif needs_truncate and recover:
            try:
                st = os.lstat(self.path)
                fd = safeio.open_regular_update(self.path, expected=st)
                try:
                    os.ftruncate(fd, complete_size)
                    os.fsync(fd)
                finally:
                    os.close(fd)
            except OSError as exc:
                raise AuditError(
                    tr("写入审计日志失败：{error}").format(error=exc)
                ) from exc
            recovered += len(partial_tail)
        return _Verified(
            head=head,
            current_records=len(records),
            rotated_records=rotated_records,
            recovered_bytes=recovered,
        )

    # ---- writing --------------------------------------------------------

    def _append_line_locked(self, line: bytes) -> None:
        if os.path.lexists(self.path):
            try:
                st = os.lstat(self.path)
            except OSError as exc:
                raise AuditError(
                    tr("写入审计日志失败：{error}").format(error=exc)
                ) from exc
            if safeio.stat_is_reparse(st) or not stat.S_ISREG(st.st_mode):
                raise AuditError(tr("审计日志链已损坏：{error}").format(
                    error="audit log is not a regular file"
                ))
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
        if hasattr(os, "O_BINARY"):
            flags |= os.O_BINARY
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        try:
            fd = os.open(self.path, flags, 0o600)
            try:
                view = memoryview(line)
                offset = 0
                while offset < len(view):
                    written = os.write(fd, view[offset:])
                    if written <= 0:
                        raise OSError("write did not progress")
                    offset += written
                os.fsync(fd)
            finally:
                os.close(fd)
            restrict_private(self.path, directory=False)
        except (OSError, ValueError, QfsError) as exc:
            if isinstance(exc, AuditError):
                raise
            raise AuditError(
                tr("写入审计日志失败：{error}").format(error=exc)
            ) from exc

    def _rotate_locked(self) -> None:
        if os.path.lexists(self.rotated_path):
            try:
                st = os.lstat(self.rotated_path)
            except OSError as exc:
                raise AuditError(
                    tr("写入审计日志失败：{error}").format(error=exc)
                ) from exc
            if safeio.stat_is_reparse(st) or not stat.S_ISREG(st.st_mode):
                raise AuditError(
                    tr("写入审计日志失败：{error}").format(
                        error=tr("状态文件不是真实普通文件：{path}").format(
                            path=self.rotated_path
                        )
                    )
                )
        try:
            os.replace(self.path, self.rotated_path)
            restrict_private(self.rotated_path, directory=False)
        except (OSError, ValueError, QfsError) as exc:
            raise AuditError(
                tr("写入审计日志失败：{error}").format(error=exc)
            ) from exc

    def write(
        self,
        *,
        operation: str,
        result: str,
        device: str | None = None,
        alias: str | None = None,
        subpath: str = "",
        error_code: str | None = None,
        bytes_transferred: int = 0,
        plan_digest: str | None = None,
        quarantine_id: str | None = None,
    ) -> None:
        with self._lock:
            with self._file_lock():
                verified = self._verify_locked(recover=True)
                head = verified.head
                if (
                    verified.current_records > 0
                    and head.current_size >= self.max_bytes
                ):
                    self._rotate_locked()
                    rotated_seq = head.seq
                    rotated_mac = head.last_mac
                    rotated_size = head.current_size
                    prev_seq = rotated_seq
                    prev_mac = rotated_mac
                    base_size = 0
                else:
                    rotated_seq = head.rotated_seq
                    rotated_mac = head.rotated_mac
                    rotated_size = head.rotated_size
                    prev_seq = head.seq
                    prev_mac = head.last_mac
                    base_size = head.current_size
                body = _build_body(
                    seq=prev_seq + 1,
                    prev=prev_mac,
                    operation=operation,
                    result=result,
                    device=device,
                    alias=alias,
                    subpath=subpath,
                    error_code=error_code,
                    bytes_transferred=bytes_transferred,
                    plan_digest=plan_digest,
                    quarantine_id=quarantine_id,
                )
                mac = _sign_record(self._key, body)
                record = {**body, "mac": mac}
                line = _encode_record_line(record)
                self._append_line_locked(line)
                new_head = _Head(
                    seq=prev_seq + 1,
                    last_mac=mac,
                    current_size=base_size + len(line),
                    rotated_seq=rotated_seq,
                    rotated_mac=rotated_mac,
                    rotated_size=rotated_size,
                )
                self._write_head_locked(new_head)
                log_event(
                    "debug",
                    "net.audit",
                    "audit.recorded",
                    operation=operation,
                    result=result,
                    device=device,
                    alias=alias,
                    subpath=subpath,
                    error_code=error_code,
                    bytes_transferred=bytes_transferred,
                )

    # ---- verification ---------------------------------------------------

    def verify(self, *, recover: bool = True) -> AuditVerification:
        with self._lock:
            with self._file_lock():
                return self._verify_locked(recover=recover).report()

    @classmethod
    def verify_existing(
        cls,
        state_dir: Path,
        *,
        lock_timeout: float = _LOCK_TIMEOUT,
        recover: bool = True,
    ) -> AuditVerification:
        root = Path(os.path.abspath(state_dir))
        key_path = root / "audit.key"
        head_path = root / "audit.head.json"
        if not os.path.lexists(key_path) or not os.path.lexists(head_path):
            raise AuditError(tr("审计日志未初始化或缺少密钥。"))
        audit = cls(root, lock_timeout=lock_timeout)
        return audit.verify(recover=recover)
