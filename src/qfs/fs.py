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

"""Filesystem safety, scanning, locking, and Windows long-path helpers."""

from __future__ import annotations

import errno
import os
import shutil
import stat
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from qfs.errors import LockError, RootError
from qfs.exclude import ExcludeRules
from qfs.i18n import tr
from qfs.models import Entry, EntryKind
from qfs.pathprofiles import (
    PathProfile,
    compute_path_key,
    path_rule_violation,
)

_FILE_ATTRIBUTE_REPARSE_POINT = 0x400


def api_path(path: str | os.PathLike[str]) -> str:
    """Return a path usable for long-path filesystem calls."""
    raw = os.fspath(path)
    if os.name != "nt":
        return raw
    absolute = os.path.abspath(raw)
    if absolute.startswith("\\\\?\\"):
        return absolute
    if absolute.startswith("\\\\"):
        return "\\\\?\\UNC\\" + absolute.lstrip("\\")
    return "\\\\?\\" + absolute


def make_path_key(rel_path: str, profile: PathProfile | None = None) -> str:
    """Return the identity key for a root-relative POSIX path."""
    return compute_path_key(rel_path, profile)


def validate_rel_path(
    rel_path: str, profile: PathProfile | None = None
) -> None:
    """Reject paths that violate the shared and profile-specific rules."""
    reason = path_rule_violation(rel_path, profile)
    if reason is None:
        return
    if reason == "empty":
        raise RootError(tr("无效的相对路径：路径为空。"))
    if reason in ("windows_chars", "windows_trailing", "windows_reserved"):
        raise RootError(
            tr("Windows 不支持的相对路径：{path}").format(
                path=repr(rel_path)
            )
        )
    raise RootError(tr("无效的相对路径：{path}").format(path=repr(rel_path)))


def fs_join(root: Path, rel_path: str) -> Path:
    validate_rel_path(rel_path)
    return root.joinpath(*rel_path.split("/"))


def _stat_is_reparse(st: os.stat_result) -> bool:
    if stat.S_ISLNK(st.st_mode):
        return True
    attrs = getattr(st, "st_file_attributes", 0)
    return bool(attrs & _FILE_ATTRIBUTE_REPARSE_POINT)


def file_fingerprint(
    st: os.stat_result,
) -> tuple[int | None, str | None]:
    """Return the ``(ctime_ns, file_id)`` cache fingerprint for a stat result.

    ``file_id`` combines device and inode (volume serial and file index on
    Windows) and is ``None`` when the filesystem does not report an inode.
    """
    ctime_ns = getattr(st, "st_ctime_ns", None)
    if not isinstance(ctime_ns, int) or isinstance(ctime_ns, bool):
        ctime_ns = None
    inode = int(getattr(st, "st_ino", 0) or 0)
    if inode == 0:
        return ctime_ns, None
    device = int(getattr(st, "st_dev", 0) or 0)
    return ctime_ns, f"{device:x}:{inode:x}"


def _entry_is_reparse(entry: os.DirEntry[str], st: os.stat_result) -> bool:
    try:
        if entry.is_symlink():
            return True
        if os.name == "nt" and hasattr(entry, "is_junction") and entry.is_junction():
            return True
    except OSError:
        return True
    return _stat_is_reparse(st)


def validate_root(raw: str | os.PathLike[str]) -> Path:
    """Validate and normalize an existing real directory root."""
    p = Path(os.path.abspath(os.path.expanduser(os.fspath(raw))))
    raw_api = api_path(p)
    if not os.path.lexists(raw_api):
        raise RootError(tr("根目录不存在：{path}").format(path=p))
    st = os.lstat(raw_api)
    if _stat_is_reparse(st):
        raise RootError(
            tr("根目录不能是符号链接、联接或重解析点：{path}").format(path=p)
        )
    if not stat.S_ISDIR(st.st_mode):
        raise RootError(tr("根目录不是目录：{path}").format(path=p))
    return Path(os.path.realpath(p))


def _canonical_compare(path: Path) -> str:
    value = os.path.realpath(api_path(path))
    return os.path.normcase(value)


def paths_overlap(first: Path, second: Path) -> bool:
    a = _canonical_compare(first)
    b = _canonical_compare(second)
    if a == b:
        return True
    try:
        common = os.path.commonpath([a, b])
    except ValueError:
        return False
    return os.path.normcase(common) in (a, b)


def ensure_roots_distinct(first: Path, second: Path) -> None:
    if paths_overlap(first, second):
        raise RootError(
            tr("源目录和目标目录不能相同、互为父子目录或重叠挂载。")
        )


def state_dir(root: Path, *, create: bool = False) -> Path:
    """Return `<root>/.qfs`, refusing links or non-directory objects."""
    path = root / ".qfs"
    raw = api_path(path)
    if os.path.lexists(raw):
        st = os.lstat(raw)
        if _stat_is_reparse(st) or not stat.S_ISDIR(st.st_mode):
            raise RootError(tr("保留路径不是真实目录：{path}").format(path=path))
        return path
    if not create:
        raise RootError(tr("缺少状态目录：{path}").format(path=path))
    try:
        os.makedirs(raw, exist_ok=False)
    except FileExistsError:
        pass
    st = os.lstat(raw)
    if _stat_is_reparse(st) or not stat.S_ISDIR(st.st_mode):
        raise RootError(tr("保留路径不是真实目录：{path}").format(path=path))
    return path


def ensure_state_subdir(root: Path, name: str) -> Path:
    base = state_dir(root, create=True)
    child = base / name
    raw = api_path(child)
    if os.path.lexists(raw):
        st = os.lstat(raw)
        if _stat_is_reparse(st) or not stat.S_ISDIR(st.st_mode):
            raise RootError(tr("状态子路径不是真实目录：{path}").format(path=child))
        return child
    os.makedirs(raw, exist_ok=False)
    st = os.lstat(raw)
    if _stat_is_reparse(st) or not stat.S_ISDIR(st.st_mode):
        raise RootError(tr("状态子路径不是真实目录：{path}").format(path=child))
    return child


def atomic_replace(source: Path, target: Path) -> None:
    """Atomically replace target on the same volume, using long-path calls."""
    os.replace(api_path(source), api_path(target))


def fsync_path(path: Path) -> None:
    """Flush a qfs-owned file that is about to back a durability checkpoint."""
    flags = os.O_RDWR
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    fd = os.open(api_path(path), flags)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def free_space(root: Path) -> int:
    return shutil.disk_usage(api_path(root)).free


@dataclass(slots=True)
class RootLock:
    root: Path
    _fd: int | None = field(default=None, init=False, repr=False)

    def acquire(self) -> None:
        base = state_dir(self.root, create=True)
        lock_path = base / "lock"
        fd = os.open(
            api_path(lock_path),
            os.O_RDWR | os.O_CREAT,
            0o600,
        )
        try:
            if os.name == "nt":
                import msvcrt

                if os.fstat(fd).st_size < 1:
                    os.write(fd, b"\0")
                os.lseek(fd, 0, os.SEEK_SET)
                try:
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                except OSError as exc:
                    if exc.errno in (errno.EACCES, errno.EDEADLK, errno.EAGAIN):
                        raise LockError(
                            tr("目录正被其他 qfs 进程使用：{root}").format(
                                root=self.root
                            )
                        ) from exc
                    raise
            else:
                import fcntl

                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError as exc:
                    if exc.errno in (errno.EACCES, errno.EAGAIN):
                        raise LockError(
                            tr("目录正被其他 qfs 进程使用：{root}").format(
                                root=self.root
                            )
                        ) from exc
                    raise
        except BaseException:
            os.close(fd)
            raise
        self._fd = fd

    def release(self) -> None:
        fd = self._fd
        if fd is None:
            return
        self._fd = None
        try:
            if os.name == "nt":
                import msvcrt

                os.lseek(fd, 0, os.SEEK_SET)
                try:
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
            else:
                import fcntl

                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass
        finally:
            os.close(fd)


@contextmanager
def locked_roots(roots: Iterable[Path]) -> Iterator[None]:
    """Acquire exclusive non-blocking locks in stable path order."""
    ordered = sorted(roots, key=_canonical_compare)
    acquired: list[RootLock] = []
    try:
        for root in ordered:
            lock = RootLock(root)
            lock.acquire()
            acquired.append(lock)
        yield
    finally:
        for lock in reversed(acquired):
            lock.release()


def _add_entry(entries: dict[str, Entry], entry: Entry, errors: list[str]) -> None:
    existing = entries.get(entry.path_key)
    if existing is not None:
        errors.append(
            tr(
                "路径键冲突：{first} 与 {second} 在当前文件系统上指向同一路径。"
            ).format(
                first=repr(existing.rel_path),
                second=repr(entry.rel_path),
            )
        )
        return
    entries[entry.path_key] = entry


def _ensure_parent_dirs(
    root: Path,
    rel_path: str,
    entries: dict[str, Entry],
    errors: list[str],
) -> bool:
    parts = rel_path.split("/")[:-1]
    ok = True
    for depth in range(1, len(parts) + 1):
        parent_rel = "/".join(parts[:depth])
        key = make_path_key(parent_rel)
        if key in entries:
            if entries[key].kind is not EntryKind.DIR:
                ok = False
                errors.append(
                    tr("包含项需要目录但已记录为非目录：{path}").format(
                        path=parent_rel
                    )
                )
                break
            continue
        try:
            st = os.lstat(api_path(fs_join(root, parent_rel)))
        except OSError as exc:
            errors.append(
                tr("{path}: 无法读取父目录：{exc}").format(
                    path=parent_rel, exc=exc
                )
            )
            return False
        if _stat_is_reparse(st) or not stat.S_ISDIR(st.st_mode):
            errors.append(
                tr("{path}: 父路径不是真实目录").format(path=parent_rel)
            )
            return False
        ctime_ns, file_id = file_fingerprint(st)
        entries[key] = Entry(
            rel_path=parent_rel,
            path_key=key,
            kind=EntryKind.DIR,
            mtime_ns=st.st_mtime_ns,
            ctime_ns=ctime_ns,
            file_id=file_id,
        )
    return ok


@dataclass(slots=True)
class ScanResult:
    entries: dict[str, Entry] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def scan_tree(root: Path, rules: ExcludeRules) -> ScanResult:
    """Scan a root without following any links or reparse points."""
    result = ScanResult()
    stack: list[tuple[str, str]] = [(api_path(root), "")]
    while stack:
        directory_api, directory_rel = stack.pop()
        try:
            with os.scandir(directory_api) as iterator:
                children = sorted(iterator, key=lambda item: item.name)
                for child in children:
                    rel = (
                        f"{directory_rel}/{child.name}"
                        if directory_rel
                        else child.name
                    )
                    if rules.is_reserved_root(rel):
                        continue
                    reason = path_rule_violation(rel)
                    if reason is not None:
                        if reason == "reserved":
                            result.warnings.append(
                                tr(
                                    "跳过保留名称路径（不进入/不复制）：{path}"
                                ).format(path=rel)
                            )
                            continue
                        try:
                            validate_rel_path(rel)
                        except RootError as exc:
                            result.errors.append(str(exc))
                        continue
                    try:
                        # os.lstat reports inode/file-id on Windows, whereas
                        # DirEntry.stat leaves st_ino at 0 there.
                        st = os.lstat(child.path)
                    except OSError as exc:
                        result.errors.append(
                            tr("{path}: 无法读取元数据：{exc}").format(
                                path=rel, exc=exc
                            )
                        )
                        continue
                    special = _entry_is_reparse(child, st)
                    raw_is_dir = stat.S_ISDIR(st.st_mode)
                    if special or not (
                        raw_is_dir or stat.S_ISREG(st.st_mode)
                    ):
                        if rules.is_excluded(rel, raw_is_dir):
                            continue
                        key = make_path_key(rel)
                        ctime_ns, file_id = file_fingerprint(st)
                        _add_entry(
                            result.entries,
                            Entry(
                                rel_path=rel,
                                path_key=key,
                                kind=EntryKind.SPECIAL,
                                mtime_ns=st.st_mtime_ns,
                                ctime_ns=ctime_ns,
                                file_id=file_id,
                            ),
                            result.errors,
                        )
                        result.warnings.append(
                            tr(
                                "跳过符号链接/联接/特殊项（不跟随）：{path}"
                            ).format(path=rel)
                        )
                        continue
                    excluded = rules.is_excluded(rel, raw_is_dir)
                    if raw_is_dir:
                        if not excluded:
                            key = make_path_key(rel)
                            ctime_ns, file_id = file_fingerprint(st)
                            _add_entry(
                                result.entries,
                                Entry(
                                    rel_path=rel,
                                    path_key=key,
                                    kind=EntryKind.DIR,
                                    mtime_ns=st.st_mtime_ns,
                                    ctime_ns=ctime_ns,
                                    file_id=file_id,
                                ),
                                result.errors,
                            )
                            if not _ensure_parent_dirs(
                                root, rel, result.entries, result.errors
                            ):
                                continue
                        if not excluded or rules.has_negation:
                            stack.append(
                                (child.path, rel)
                            )
                        continue
                    # Regular file.
                    if excluded:
                        continue
                    key = make_path_key(rel)
                    if not _ensure_parent_dirs(
                        root, rel, result.entries, result.errors
                    ):
                        continue
                    ctime_ns, file_id = file_fingerprint(st)
                    _add_entry(
                        result.entries,
                        Entry(
                            rel_path=rel,
                            path_key=key,
                            kind=EntryKind.FILE,
                            size=st.st_size,
                            mtime_ns=st.st_mtime_ns,
                            ctime_ns=ctime_ns,
                            file_id=file_id,
                        ),
                        result.errors,
                    )
        except OSError as exc:
            label = directory_rel or "."
            result.errors.append(
                tr("{label}: 无法枚举目录：{exc}").format(
                    label=label, exc=exc
                )
            )
    return result


def ensure_safe_parents(
    root: Path,
    rel_path: str,
    *,
    expected_parent: os.stat_result | None = None,
) -> None:
    """Verify that no existing parent component is a link or reparse point."""
    validate_rel_path(rel_path)
    parts = rel_path.split("/")[:-1]
    current = root
    if expected_parent is not None and not parts:
        _check_expected_parent(current, expected_parent)
    for index, part in enumerate(parts):
        current = current / part
        raw = api_path(current)
        if not os.path.lexists(raw):
            return
        st = os.lstat(raw)
        if _stat_is_reparse(st) or not stat.S_ISDIR(st.st_mode):
            raise RootError(
                tr("目标父路径不是真实目录：{path}").format(path=current)
            )
        if expected_parent is not None and index == len(parts) - 1:
            _check_expected_parent(current, expected_parent)


def _check_expected_parent(
    parent: Path, expected: os.stat_result
) -> None:
    st = os.lstat(api_path(parent))
    if _stat_is_reparse(st) or not stat.S_ISDIR(st.st_mode):
        raise RootError(
            tr("目标父路径不是真实目录：{path}").format(path=parent)
        )
    if (
        expected.st_ino
        and st.st_ino
        and (
            st.st_dev != expected.st_dev
            or st.st_ino != expected.st_ino
        )
    ):
        raise RootError(
            tr("目标父目录已变化：{path}").format(path=parent)
        )


def lstat_entry(root: Path, rel_path: str) -> os.stat_result | None:
    raw = api_path(fs_join(root, rel_path))
    try:
        return os.lstat(raw)
    except FileNotFoundError:
        return None
