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

"""Low-level filesystem safety primitives for private state and transfers."""

from __future__ import annotations

import ctypes
import os
import stat
import subprocess
from ctypes import wintypes
from pathlib import Path

_FILE_ATTRIBUTE_REPARSE_POINT = 0x400
_FILE_PERSISTENT_ACLS = 0x00000008


def stat_is_reparse(st: os.stat_result) -> bool:
    """Return whether lstat metadata represents a link or reparse point."""
    if stat.S_ISLNK(st.st_mode):
        return True
    attrs = getattr(st, "st_file_attributes", 0)
    return bool(attrs & _FILE_ATTRIBUTE_REPARSE_POINT)


def windows_reparse_component(path: Path) -> Path | None:
    """Return the first existing Windows path component that is a reparse point.

    Every existing component from the drive root to the final path is checked
    with lstat; the walk stops at the first missing component.
    """
    if os.name != "nt":
        return None
    absolute = Path(os.path.abspath(os.fspath(path)))
    parts = absolute.parts
    if not parts:
        return None
    current = Path(parts[0])
    candidates = [current]
    for part in parts[1:]:
        current = current / part
        candidates.append(current)
    for candidate in candidates:
        try:
            st = os.lstat(candidate)
        except FileNotFoundError:
            break
        except OSError:
            raise
        if stat_is_reparse(st):
            return candidate
    return None


def _kernel32() -> ctypes.WinDLL:
    return ctypes.WinDLL("kernel32", use_last_error=True)


def windows_volume_supports_acls(path: Path) -> bool:
    """Return whether the volume containing path supports persistent ACLs."""
    if os.name != "nt":
        return True
    probe = Path(os.path.abspath(os.fspath(path)))
    while not os.path.lexists(probe) and probe.parent != probe:
        probe = probe.parent
    try:
        kernel32 = _kernel32()
        volume_root = ctypes.create_unicode_buffer(32768)
        if not kernel32.GetVolumePathNameW(
            ctypes.c_wchar_p(str(probe)),
            volume_root,
            len(volume_root),
        ):
            return False
        flags = wintypes.DWORD()
        if not kernel32.GetVolumeInformationW(
            ctypes.c_wchar_p(volume_root.value),
            None,
            0,
            None,
            None,
            ctypes.byref(flags),
            None,
            0,
        ):
            return False
    except (AttributeError, OSError, ValueError):
        return False
    return bool(flags.value & _FILE_PERSISTENT_ACLS)


def _decode_command_output(data: bytes | None) -> str:
    if not data:
        return ""
    return data.decode("utf-8", errors="replace").strip()


def _windows_restrict_private(path: Path, *, directory: bool) -> None:
    user = os.environ.get("USERNAME") or ""
    if not user:
        raise PermissionError("USERNAME is not set")
    grant = f"{user}:(OI)(CI)F" if directory else f"{user}:F"
    try:
        completed = subprocess.run(
            [
                "icacls",
                str(path),
                "/inheritance:r",
                "/grant:r",
                grant,
            ],
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=15,
        )
    except FileNotFoundError as exc:
        raise PermissionError("icacls was not found") from exc
    except (OSError, subprocess.SubprocessError) as exc:
        raise PermissionError(f"icacls failed: {exc}") from exc
    if completed.returncode != 0:
        detail = _decode_command_output(
            completed.stderr or completed.stdout
        )
        raise PermissionError(
            f"icacls exited with code {completed.returncode}"
            + (f": {detail}" if detail else "")
        )


class WindowsPermissionBackend:
    """Injectable permission backend used by identity state hardening.

    The pytest session fixture replaces this backend in-process only when the
    test volume does not support persistent ACLs; production code has no
    fallback or environment override.
    """

    def volume_supports_acls(self, path: Path) -> bool:
        return windows_volume_supports_acls(path)

    def restrict(self, path: Path, *, directory: bool) -> None:
        _windows_restrict_private(path, directory=directory)


_PERMISSION_BACKEND: WindowsPermissionBackend = WindowsPermissionBackend()


def get_permission_backend() -> WindowsPermissionBackend:
    return _PERMISSION_BACKEND


def set_permission_backend(backend: WindowsPermissionBackend) -> None:
    global _PERMISSION_BACKEND
    _PERMISSION_BACKEND = backend


class _ByHandleFileInformation(ctypes.Structure):
    _fields_ = [
        ("dwFileAttributes", wintypes.DWORD),
        ("ftCreationTime", wintypes.FILETIME),
        ("ftLastAccessTime", wintypes.FILETIME),
        ("ftLastWriteTime", wintypes.FILETIME),
        ("dwVolumeSerialNumber", wintypes.DWORD),
        ("nFileSizeHigh", wintypes.DWORD),
        ("nFileSizeLow", wintypes.DWORD),
        ("nNumberOfLinks", wintypes.DWORD),
        ("nFileIndexHigh", wintypes.DWORD),
        ("nFileIndexLow", wintypes.DWORD),
    ]


def windows_handle_path(fd: int) -> str:
    """Return the normalized final filesystem path for an open Windows fd."""
    import msvcrt

    handle = msvcrt.get_osfhandle(fd)
    kernel32 = _kernel32()
    buffer = ctypes.create_unicode_buffer(32768)
    length = kernel32.GetFinalPathNameByHandleW(
        wintypes.HANDLE(handle),
        buffer,
        len(buffer),
        0,
    )
    if length == 0 or length >= len(buffer):
        raise OSError("GetFinalPathNameByHandleW failed")
    value = buffer.value
    if value.startswith("\\\\?\\UNC\\"):
        value = "\\\\" + value[8:]
    elif value.startswith("\\\\?\\"):
        value = value[4:]
    return os.path.normcase(os.path.normpath(value))


def windows_long_path(path: Path) -> str:
    """Normalize a Windows path to its long-name form without resolving links.

    ``GetLongPathNameW`` expands 8.3 short-name components (for example
    ``PROGRA~1``) to their long names but leaves junctions and other reparse
    points in place, so a path that traverses a reparse point still differs
    from the opened handle's final path. The path must exist: a missing path
    raises :class:`FileNotFoundError`, and other normalization failures raise
    :class:`OSError`.
    """
    raw = os.path.abspath(os.fspath(path))
    if raw.startswith("\\\\?\\UNC\\"):
        raw = "\\\\" + raw[8:]
    elif raw.startswith("\\\\?\\"):
        raw = raw[4:]
    kernel32 = _kernel32()
    buffer = ctypes.create_unicode_buffer(32768)
    length = kernel32.GetLongPathNameW(
        ctypes.c_wchar_p(raw), buffer, len(buffer)
    )
    if length == 0 or length >= len(buffer):
        error = ctypes.get_last_error()
        if length == 0 and error in (2, 3):  # ERROR_FILE/PATH_NOT_FOUND
            raise FileNotFoundError(error, "expected path does not exist", raw)
        raise OSError(error, f"expected path could not be normalized: {raw}")
    return os.path.normcase(os.path.normpath(buffer.value))


def windows_handle_reparse(fd: int) -> bool:
    """Return whether an open Windows fd refers to a reparse point."""
    import msvcrt

    handle = msvcrt.get_osfhandle(fd)
    info = _ByHandleFileInformation()
    kernel32 = _kernel32()
    if not kernel32.GetFileInformationByHandle(
        wintypes.HANDLE(handle), ctypes.byref(info)
    ):
        raise OSError("GetFileInformationByHandle failed")
    return bool(info.dwFileAttributes & _FILE_ATTRIBUTE_REPARSE_POINT)


def _validate_windows_handle(fd: int, expected_path: Path) -> None:
    expected = windows_long_path(expected_path)
    actual = windows_handle_path(fd)
    if actual != expected:
        raise PermissionError(
            "file handle resolved to a different path: "
            f"expected {expected}, got {actual}"
        )
    if windows_handle_reparse(fd):
        raise PermissionError("file handle refers to a reparse point")


def _same_file_identity(
    expected: os.stat_result, actual: os.stat_result
) -> bool:
    if not expected.st_ino or not actual.st_ino:
        return True
    return (
        actual.st_dev == expected.st_dev
        and actual.st_ino == expected.st_ino
    )


def _validate_opened_fd(
    fd: int, expected_path: Path, expected: os.stat_result | None
) -> os.stat_result:
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode) or stat_is_reparse(st):
        raise PermissionError("not a regular file")
    if expected is not None and not _same_file_identity(expected, st):
        raise PermissionError("file identity changed")
    if os.name == "nt":
        _validate_windows_handle(fd, expected_path)
    return st


def _long_path(path: Path) -> str:
    raw = os.fspath(path)
    if os.name != "nt":
        return raw
    absolute = os.path.abspath(raw)
    if absolute.startswith("\\\\?\\"):
        return absolute
    if absolute.startswith("\\\\"):
        return "\\\\?\\UNC\\" + absolute.lstrip("\\")
    # The \\?\ prefix allows long paths but does not expand 8.3 short names;
    # handle-path validation normalizes the expected path separately.
    return "\\\\?\\" + absolute


def open_regular_readonly(
    path: Path, *, expected: os.stat_result | None = None
) -> int:
    """Open a regular file without following a final symlink and validate it.

    Returns an owned file descriptor. On POSIX the final component is opened
    with O_NOFOLLOW; on Windows the opened handle's final path and attributes
    are validated. When ``expected`` is supplied, the opened fd must match its
    device/inode identity.
    """
    raw = Path(os.path.abspath(os.fspath(path)))
    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    fd = os.open(_long_path(raw), flags)
    try:
        _validate_opened_fd(fd, raw, expected)
        return fd
    except BaseException:
        os.close(fd)
        raise


def open_regular_update(
    path: Path, *, expected: os.stat_result | None = None
) -> int:
    """Open an existing regular file read/write without following a symlink."""
    raw = Path(os.path.abspath(os.fspath(path)))
    flags = os.O_RDWR
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    fd = os.open(_long_path(raw), flags)
    try:
        _validate_opened_fd(fd, raw, expected)
        return fd
    except BaseException:
        os.close(fd)
        raise


def open_beneath(
    root: Path,
    rel_path: str,
    *,
    expected: os.stat_result | None = None,
) -> int:
    """Open a root-relative regular file and validate its identity.

    On POSIX every relative component is walked with openat/O_DIRECTORY and
    O_NOFOLLOW, so a parent directory swapped for a symlink is rejected at
    open time; the final file is checked with fstat against ``expected``.
    On Windows the opened handle's final path must equal the requested path
    and must not carry the reparse-point attribute.
    """
    parts = rel_path.split("/")
    if (
        not rel_path
        or not parts
        or any(part in ("", ".", "..") for part in parts)
        or os.path.isabs(rel_path)
    ):
        raise PermissionError("invalid relative path")
    root_path = Path(os.path.abspath(os.fspath(root)))
    target = root_path.joinpath(*parts)
    if (
        os.name != "nt"
        and hasattr(os, "O_DIRECTORY")
        and hasattr(os, "O_NOFOLLOW")
    ):
        parent_fd = os.open(
            os.fspath(root_path), os.O_RDONLY | os.O_DIRECTORY
        )
        try:
            for part in parts[:-1]:
                child_fd = os.open(
                    part,
                    os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                    dir_fd=parent_fd,
                )
                os.close(parent_fd)
                parent_fd = child_fd
            fd = os.open(
                parts[-1],
                os.O_RDONLY | os.O_NOFOLLOW,
                dir_fd=parent_fd,
            )
        finally:
            os.close(parent_fd)
    else:
        flags = os.O_RDONLY
        if hasattr(os, "O_BINARY"):
            flags |= os.O_BINARY
        fd = os.open(_long_path(target), flags)
    try:
        _validate_opened_fd(fd, target, expected)
        return fd
    except BaseException:
        os.close(fd)
        raise


def read_all_fd(fd: int, *, chunk_size: int = 65536) -> bytes:
    chunks: list[bytes] = []
    while True:
        chunk = os.read(fd, chunk_size)
        if not chunk:
            break
        chunks.append(chunk)
    return b"".join(chunks)
