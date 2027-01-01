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

"""Opt-in structured JSON logging with redaction and rotation.

Logging is disabled unless ``QFS_LOG_LEVEL`` is set or
:func:`configure_logging` is called explicitly. Log records go to the file
named by ``QFS_LOG_FILE`` (rotated to ``<file>.1``) or to stderr when no file
is configured. Logging failures never propagate to the main operation: the
logger warns once on stderr and disables itself.
"""

from __future__ import annotations

import contextvars
import datetime as _dt
import hashlib
import json
import os
import re
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from qfs.i18n import tr

DEFAULT_MAX_BYTES = 10 * 1024 * 1024
MAX_STRING_CHARS = 256
MAX_COLLECTION_ITEMS = 32
MAX_DEPTH = 4

_LEVELS: dict[str, int] = {
    "debug": 10,
    "info": 20,
    "warning": 30,
    "warn": 30,
    "error": 40,
    "critical": 50,
}
_LEVEL_NAMES = {
    10: "debug",
    20: "info",
    30: "warning",
    40: "error",
    50: "critical",
}

_SENSITIVE_KEYS = frozenset(
    {
        "key",
        "private_key",
        "key_pem",
        "cert_pem",
        "pem",
        "pairing_code",
        "code",
        "invite_code",
        "payload",
        "body",
        "secret",
        "password",
        "token",
        "passphrase",
        "shared_secret",
        "pake_message",
        "frame_payload",
        "raw",
    }
)
_SENSITIVE_MARKERS = (
    "secret",
    "password",
    "token",
    "passphrase",
    "private_key",
    "key_pem",
    "cert_pem",
    "pairing_code",
    "invite_code",
    "payload",
    "pake",
)
_PATH_KEYS = frozenset(
    {
        "path",
        "root",
        "src",
        "dst",
        "source",
        "target",
        "file",
        "file_path",
        "dir",
        "directory",
        "rel_path",
        "abs_path",
        "path_key",
        "subpath",
        "output",
        "backup_root",
    }
)

_WIN_PATH_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9])[A-Za-z]:\\[^\s\"'<>|，。；：（）()]+"
)
_UNC_PATH_RE = re.compile(r"\\\\[^\s\"'<>|，。；：（）()]+")
_POSIX_PATH_RE = re.compile(
    r"(?<![\w:/\\])/(?:[^\s/\"'<>|，。；：（）()]+/)*[^\s/\"'<>|，。；：（）()]+"
)

_CONFIG_LOCK = threading.Lock()
_WRITE_LOCK = threading.Lock()
_CONFIGURED = False
_EXPLICIT = False
_ENV_SIG: tuple[str, str, str] | None = None
_LEVEL_VALUE = 0
_LOG_FILE: Path | None = None
_MAX_BYTES = DEFAULT_MAX_BYTES
_DISABLED = False
_WARNED_FAILURE = False
_SECURED_PATHS: set[str] = set()
_CORRELATION: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "qfs_log_correlation", default=None
)


def _utc_timestamp() -> str:
    return (
        _dt.datetime.now(_dt.timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def _parse_level(value: Any, *, strict: bool) -> int:
    if isinstance(value, bool):
        if strict:
            raise ValueError("invalid log level")
        return 0
    if isinstance(value, int):
        return max(0, value)
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("", "off", "none", "disabled"):
            return 0
        if text in _LEVELS:
            return _LEVELS[text]
        try:
            return max(0, int(text, 10))
        except ValueError:
            pass
    if strict:
        raise ValueError(f"invalid log level: {value!r}")
    return 0


def _parse_max_bytes(value: Any) -> int:
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return DEFAULT_MAX_BYTES


def configure_logging(
    level: str | int,
    *,
    file: str | os.PathLike[str] | None = None,
    max_bytes: int | None = None,
) -> None:
    """Explicitly configure structured logging.

    ``level`` may be a level name, a numeric level, or ``off``. When ``file``
    is ``None`` records go to stderr.
    """
    global _CONFIGURED, _EXPLICIT, _ENV_SIG, _LEVEL_VALUE, _LOG_FILE
    global _MAX_BYTES, _DISABLED, _WARNED_FAILURE
    level_value = _parse_level(level, strict=True)
    target = (
        Path(os.path.abspath(os.path.expanduser(os.fspath(file))))
        if file is not None
        else None
    )
    with _CONFIG_LOCK:
        _CONFIGURED = True
        _EXPLICIT = True
        _ENV_SIG = None
        _LEVEL_VALUE = level_value
        _LOG_FILE = target
        _MAX_BYTES = (
            _parse_max_bytes(max_bytes)
            if max_bytes is not None
            else DEFAULT_MAX_BYTES
        )
        _DISABLED = False
        _WARNED_FAILURE = False
        _SECURED_PATHS.clear()


def reset_logging() -> None:
    """Forget explicit configuration so the next event re-reads the environment."""
    global _CONFIGURED, _EXPLICIT, _ENV_SIG, _LEVEL_VALUE, _LOG_FILE
    global _MAX_BYTES, _DISABLED, _WARNED_FAILURE
    with _CONFIG_LOCK:
        _CONFIGURED = False
        _EXPLICIT = False
        _ENV_SIG = None
        _LEVEL_VALUE = 0
        _LOG_FILE = None
        _MAX_BYTES = DEFAULT_MAX_BYTES
        _DISABLED = False
        _WARNED_FAILURE = False
        _SECURED_PATHS.clear()


def _env_max_bytes() -> int:
    raw = os.environ.get("QFS_LOG_MAX_BYTES", "").strip()
    if not raw:
        return DEFAULT_MAX_BYTES
    try:
        value = int(raw, 10)
    except ValueError:
        return DEFAULT_MAX_BYTES
    return value if value > 0 else DEFAULT_MAX_BYTES


def _ensure_config() -> None:
    global _CONFIGURED, _ENV_SIG, _LEVEL_VALUE, _LOG_FILE, _MAX_BYTES
    global _DISABLED, _WARNED_FAILURE
    with _CONFIG_LOCK:
        if _EXPLICIT:
            return
        sig = (
            os.environ.get("QFS_LOG_LEVEL", ""),
            os.environ.get("QFS_LOG_FILE", ""),
            os.environ.get("QFS_LOG_MAX_BYTES", ""),
        )
        if _CONFIGURED and _ENV_SIG == sig:
            return
        _ENV_SIG = sig
        _CONFIGURED = True
        _LEVEL_VALUE = _parse_level(sig[0], strict=False)
        raw_file = sig[1].strip()
        _LOG_FILE = (
            Path(os.path.abspath(os.path.expanduser(raw_file)))
            if raw_file
            else None
        )
        _MAX_BYTES = _env_max_bytes()
        _DISABLED = False
        _WARNED_FAILURE = False
        _SECURED_PATHS.clear()


def is_enabled(level: str | int = "debug") -> bool:
    """Return whether a record at ``level`` would currently be written."""
    _ensure_config()
    threshold = _parse_level(level, strict=False)
    return (
        not _DISABLED
        and _LEVEL_VALUE > 0
        and threshold >= _LEVEL_VALUE
    )


@contextmanager
def correlation_scope(correlation_id: str) -> Iterator[None]:
    """Bind a correlation ID for log events emitted in this context."""
    token = _CORRELATION.set(correlation_id)
    try:
        yield
    finally:
        _CORRELATION.reset(token)


def hash_path(value: Any) -> str:
    """Return an opaque stable token for a path value."""
    if isinstance(value, os.PathLike):
        text = os.fspath(value)
    elif isinstance(value, bytes):
        text = value.decode("utf-8", errors="replace")
    else:
        text = str(value)
    digest = hashlib.sha256(
        text.encode("utf-8", errors="surrogatepass")
    ).hexdigest()[:16]
    return f"sha256:{digest}"


def _is_sensitive_key(key: str) -> bool:
    lowered = key.lower()
    if lowered in _SENSITIVE_KEYS:
        return True
    return any(marker in lowered for marker in _SENSITIVE_MARKERS)


def _is_path_key(key: str) -> bool:
    lowered = key.lower()
    return lowered in _PATH_KEYS or lowered.endswith("_path")


def _scrub_text(value: str) -> str:
    if (
        "PRIVATE KEY" in value
        or "CERTIFICATE" in value
        or "-----BEGIN" in value
    ):
        return "[REDACTED]"
    text = _WIN_PATH_RE.sub(lambda m: hash_path(m.group(0)), value)
    text = _UNC_PATH_RE.sub(lambda m: hash_path(m.group(0)), text)
    text = _POSIX_PATH_RE.sub(lambda m: hash_path(m.group(0)), text)
    if len(text) > MAX_STRING_CHARS:
        text = text[: MAX_STRING_CHARS - 3] + "..."
    return text


def _sanitize_any(value: Any, depth: int = 0) -> Any:
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return _scrub_text(value)
    if isinstance(value, bytes):
        return f"[bytes:{len(value)}]"
    if isinstance(value, os.PathLike):
        return hash_path(value)
    if depth >= MAX_DEPTH:
        return "[truncated]"
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for index, (key, item) in enumerate(value.items()):
            if index >= MAX_COLLECTION_ITEMS:
                result["..."] = "[truncated]"
                break
            name = str(key)
            if _is_sensitive_key(name):
                result[name] = "[REDACTED]"
            elif _is_path_key(name):
                result[name] = "[REDACTED]" if item is None else hash_path(item)
            else:
                result[name] = _sanitize_any(item, depth + 1)
        return result
    if isinstance(value, (list, tuple, set, frozenset)):
        items = list(value)
        cleaned = [
            _sanitize_any(item, depth + 1)
            for item in items[:MAX_COLLECTION_ITEMS]
        ]
        if len(items) > MAX_COLLECTION_ITEMS:
            cleaned.append("[truncated]")
        return cleaned
    if isinstance(value, BaseException):
        return {
            "type": type(value).__name__,
            "message": _scrub_text(str(value)),
        }
    return _scrub_text(str(value))


def _sanitize_fields(fields: dict[str, Any]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for index, (key, value) in enumerate(fields.items()):
        if index >= MAX_COLLECTION_ITEMS:
            result["..."] = "[truncated]"
            break
        name = str(key)
        if _is_sensitive_key(name):
            result[name] = "[REDACTED]"
        elif _is_path_key(name):
            result[name] = "[REDACTED]" if value is None else hash_path(value)
        else:
            result[name] = _sanitize_any(value)
    return result


def _secure_log_file(path: Path) -> None:
    key = str(path)
    with _CONFIG_LOCK:
        if key in _SECURED_PATHS:
            return
    try:
        if os.name == "nt":
            from qfs.net.identity import restrict_private

            restrict_private(path, directory=False)
        else:
            os.chmod(path, 0o600)
    except Exception as exc:  # noqa: BLE001
        raise OSError(
            f"cannot restrict log file permissions: {type(exc).__name__}"
        ) from exc
    with _CONFIG_LOCK:
        _SECURED_PATHS.add(key)


def _rotate_if_needed(path: Path, line_length: int) -> bool:
    try:
        size = path.stat().st_size
    except FileNotFoundError:
        return False
    except OSError:
        return False
    if size <= 0 or size + line_length <= _MAX_BYTES:
        return False
    rotated = path.with_name(path.name + ".1")
    os.replace(path, rotated)
    return True


def _forget_secured_path(path: Path) -> None:
    """Drop the cached permission state after the active file was replaced."""
    with _CONFIG_LOCK:
        _SECURED_PATHS.discard(str(path))


def _handle_write_failure(exc: BaseException) -> None:
    global _DISABLED, _WARNED_FAILURE, _LEVEL_VALUE
    with _CONFIG_LOCK:
        _DISABLED = True
        _LEVEL_VALUE = 0
        warn = not _WARNED_FAILURE
        _WARNED_FAILURE = True
    if not warn:
        return
    try:
        print(
            tr("警告：qfs 结构化日志已禁用（{error}）。").format(
                error=type(exc).__name__
            ),
            file=sys.stderr,
            flush=True,
        )
    except Exception:  # noqa: BLE001
        pass


def _write_line(line: bytes) -> None:
    with _WRITE_LOCK:
        if _DISABLED:
            return
        try:
            if _LOG_FILE is None:
                sys.stderr.write(line.decode("utf-8") + "\n")
                sys.stderr.flush()
                return
            path = _LOG_FILE
            if _rotate_if_needed(path, len(line) + 1):
                # os.replace created a new active file at ``path``; restrict
                # its permissions again instead of reusing the cached state.
                _forget_secured_path(path)
            flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
            if hasattr(os, "O_BINARY"):
                flags |= os.O_BINARY
            fd = os.open(path, flags, 0o600)
            try:
                # Apply private permissions before any log content is written
                # so a newly created or rotated file is never left readable.
                _secure_log_file(path)
                view = memoryview(line + b"\n")
                offset = 0
                while offset < len(view):
                    written = os.write(fd, view[offset:])
                    if written <= 0:
                        raise OSError("log write did not progress")
                    offset += written
            finally:
                os.close(fd)
        except Exception as exc:  # noqa: BLE001
            _handle_write_failure(exc)


def log_event(
    level: str | int,
    component: str,
    event: str,
    *,
    exc: BaseException | None = None,
    correlation_id: str | None = None,
    **fields: Any,
) -> None:
    """Write one structured JSON log record if logging is enabled."""
    _ensure_config()
    level_value = _parse_level(level, strict=False)
    if (
        _DISABLED
        or _LEVEL_VALUE <= 0
        or level_value <= 0
        or level_value < _LEVEL_VALUE
    ):
        return
    try:
        sanitized = _sanitize_fields(fields)
        cid = correlation_id or _CORRELATION.get()
        if cid is None:
            if "exec_id" in sanitized:
                cid = f"exec:{sanitized['exec_id']}"
            elif "conn_id" in sanitized:
                cid = f"conn:{sanitized['conn_id']}"
            elif "stream_id" in sanitized:
                cid = f"stream:{sanitized['stream_id']}"
        record: dict[str, Any] = dict(sanitized)
        record.update(
            {
                "ts": _utc_timestamp(),
                "level": _LEVEL_NAMES.get(level_value, str(level_value)),
                "component": _scrub_text(str(component)),
                "event": _scrub_text(str(event)),
                "correlation_id": _scrub_text(str(cid)) if cid else None,
            }
        )
        if exc is not None:
            record["exception"] = {
                "type": type(exc).__name__,
                "message": _scrub_text(str(exc)),
            }
        line = json.dumps(
            record,
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
            default=str,
        ).encode("utf-8")
    except Exception as exc2:  # noqa: BLE001
        _handle_write_failure(exc2)
        return
    _write_line(line)
