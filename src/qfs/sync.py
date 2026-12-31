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

"""End-to-end sync orchestration and safe deletion."""

from __future__ import annotations

import errno
import os
import stat
import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from qfs.concurrency import TaskPool, worker_limits
from qfs.control import TransferControl
from qfs.errors import (
    CancelledError,
    PlanError,
    QfsError,
    RootError,
    TransferError,
    UsageError,
)
from qfs.exclude import ExcludeRules
from qfs.fs import (
    _entry_is_reparse,
    _stat_is_reparse,
    api_path,
    ensure_roots_distinct,
    ensure_safe_parents,
    ensure_state_subdir,
    file_fingerprint,
    free_space,
    fs_join,
    locked_roots,
    make_path_key,
    validate_root,
)
from qfs.hashing import HashBuildResult, hash_root
from qfs.i18n import tr
from qfs.terminal import sanitize_terminal_text
from qfs.models import (
    Conflict,
    Entry,
    EntryKind,
    HashSnapshot,
    Role,
    SyncPlan,
    TransferItem,
)
from qfs.output import Console
from qfs.planner import (
    build_plan,
    deletion_inside_obstacle,
    format_conflict,
)
from qfs.tables import update_snapshot_entries
from qfs.transfer import (
    cleanup_orphan_partials,
    job_key_for,
    saved_progress_bytes,
    transfer_file,
)
from qfs.ui import HashProgressUI, TransferUI

if TYPE_CHECKING:
    from qfs.hashing import HashProgressSink


@dataclass(slots=True)
class QuarantineRecord:
    obstacle_key: str
    original_rel: str
    stored_path: Path


def _check_cancelled(cancel_event: threading.Event | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise CancelledError(tr("已取消。"))


@dataclass(slots=True)
class SyncResult:
    exit_code: int = 0
    transferred: int = 0
    failed: list[str] = field(default_factory=list)
    deleted: int = 0
    dry_run: bool = False


@dataclass(slots=True)
class SyncOptions:
    delete: bool = False
    force: bool = False
    no_quarantine: bool = False
    dry_run: bool = False
    yes: bool = False
    rehash: bool = False
    resume: bool = True
    jobs: int | None = None
    retries: int = 3


@dataclass(slots=True)
class PreparedSync:
    src: Path
    dst: Path
    rules: ExcludeRules
    options: SyncOptions
    src_build: HashBuildResult
    dst_build: HashBuildResult
    plan: SyncPlan
    obstacles: list[Conflict] = field(default_factory=list)
    validation_error: str | None = None


def _human_size(value: int) -> str:
    number = float(value)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if number < 1024 or unit == "TiB":
            if unit == "B":
                return f"{int(number)} {unit}"
            return f"{number:.1f} {unit}"
        number /= 1024
    return f"{value} B"


def _sample(items: list[str], limit: int = 8) -> list[str]:
    lines = [f"  - {item}" for item in items[:limit]]
    if len(items) > limit:
        lines.append(
            "  - " + tr("……另有 {count} 项").format(count=len(items) - limit)
        )
    return lines


def emit_plan(
    emit: Callable[[str], None],
    plan: SyncPlan,
    *,
    delete: bool,
    obstacles: list[Conflict],
    no_quarantine: bool = False,
) -> None:
    new_count = sum(1 for item in plan.transfers if not item.overwrite)
    replace_count = len(plan.transfers) - new_count
    lines = [
        tr("同步计划："),
        tr(
            "  传输文件：{count} 个（新增 {new}，覆盖 {replace}），共 {size}"
        ).format(
            count=len(plan.transfers),
            new=new_count,
            replace=replace_count,
            size=_human_size(plan.transfer_bytes),
        ),
        tr("  创建目录：{count} 个").format(count=len(plan.mkdirs)),
        tr("  内容相同：{count} 个文件").format(count=plan.noop_files),
    ]
    if plan.special_skips:
        lines.append(
            tr("  跳过特殊项：{count} 个").format(
                count=len(plan.special_skips)
            )
        )
    if obstacles:
        if no_quarantine:
            lines.append(
                tr(
                    "  直接删除冲突项：{count} 个（--no-quarantine，不保留隔离副本）"
                ).format(count=len(obstacles))
            )
        else:
            lines.append(
                tr(
                    "  隔离障碍：{count} 个（已由 --delete --force 授权）"
                ).format(count=len(obstacles))
            )
        lines.extend(_sample([format_conflict(c) for c in obstacles]))
    if plan.conflicts and not obstacles:
        lines.append(
            tr("  类型冲突：{count} 个").format(count=len(plan.conflicts))
        )
        lines.extend(_sample([format_conflict(c) for c in plan.conflicts]))
    if delete:
        lines.append(
            tr("  删除多余项：{files} 个文件、{dirs} 个目录").format(
                files=len(plan.delete_files),
                dirs=len(plan.delete_dirs),
            )
        )
        if plan.deletions:
            lines.extend(
                _sample(
                    [
                        tr("删除 {path}").format(
                            path=sanitize_terminal_text(e.rel_path)
                        )
                        for e in plan.deletions
                    ]
                )
            )
    else:
        lines.append(tr("  目标端多余项：保留（未启用 --delete）"))
    lines.extend(
        _sample(
            [
                tr("传输 {path}").format(
                    path=sanitize_terminal_text(item.entry.rel_path)
                )
                for item in plan.transfers
            ],
            6,
        )
    )
    emit("\n".join(lines))


def _confirm_message(
    plan: SyncPlan,
    obstacles: list[Conflict],
    *,
    no_quarantine: bool = False,
) -> str:
    lines = [tr("即将执行删除或清除障碍，操作不可撤销：")]
    if obstacles:
        if no_quarantine:
            lines.append(
                tr(
                    "  - 直接删除 {count} 个路径类型冲突项（不隔离，无法恢复）"
                ).format(count=len(obstacles))
            )
        else:
            lines.append(
                tr("  - 隔离 {count} 个路径类型障碍").format(
                    count=len(obstacles)
                )
            )
        lines.extend(_sample([format_conflict(c) for c in obstacles], 5))
    if no_quarantine and obstacles:
        lines.append(
            tr("警告：直接删除的冲突项不会保留隔离副本，删除后永远无法恢复。")
        )
    if plan.delete_files:
        lines.append(
            tr("  - 删除 {count} 个多余文件，{size}").format(
                count=len(plan.delete_files),
                size=_human_size(sum(e.size or 0 for e in plan.delete_files)),
            )
        )
    if plan.delete_dirs:
        lines.append(
            tr("  - 尝试移除 {count} 个空目录").format(
                count=len(plan.delete_dirs)
            )
        )
    lines.append(tr("输入 y 确认，其他输入取消："))
    return "\n".join(lines)


def _obstacle_dir_removable(
    dst_root: Path,
    dst_rel: str,
    rules: ExcludeRules,
    dst_snapshot: HashSnapshot,
    planned_delete_keys: set[str],
) -> bool:
    stack = [dst_rel]
    while stack:
        current_rel = stack.pop()
        raw = api_path(fs_join(dst_root, current_rel))
        try:
            st = os.lstat(raw)
        except OSError:
            return False
        if _stat_is_reparse(st) or not stat.S_ISDIR(st.st_mode):
            return False
        try:
            with os.scandir(raw) as iterator:
                children = list(iterator)
        except OSError:
            return False
        for child in children:
            child_rel = f"{current_rel}/{child.name}"
            try:
                cst = child.stat(follow_symlinks=False)
            except OSError:
                return False
            if _entry_is_reparse(child, cst) or not (
                stat.S_ISDIR(cst.st_mode) or stat.S_ISREG(cst.st_mode)
            ):
                return False
            is_dir = stat.S_ISDIR(cst.st_mode)
            if rules.is_excluded(child_rel, is_dir):
                return False
            key = make_path_key(child_rel)
            entry = dst_snapshot.entries.get(key)
            if entry is None or entry.kind is EntryKind.SPECIAL:
                return False
            expected = EntryKind.DIR if is_dir else EntryKind.FILE
            if entry.kind is not expected:
                return False
            if key not in planned_delete_keys:
                return False
            if is_dir:
                stack.append(child_rel)
    return True


def _validate_obstacles(
    dst_root: Path,
    rules: ExcludeRules,
    src_snapshot: HashSnapshot,
    dst_snapshot: HashSnapshot,
    delete: bool,
    force: bool,
    plan: SyncPlan,
) -> None:
    if not plan.conflicts:
        return
    if not (delete and force):
        lines = [
            tr(
                "发现 {count} 个路径类型冲突；未写入任何目标文件。"
            ).format(count=len(plan.conflicts))
        ]
        lines.extend(_sample([format_conflict(c) for c in plan.conflicts], 12))
        lines.append(tr("加 --delete --force 并确认后可隔离可移除的障碍。"))
        raise PlanError("\n".join(lines))

    planned_delete_keys = {entry.path_key for entry in plan.deletions}
    for conflict in plan.conflicts:
        if conflict.dst_kind is EntryKind.SPECIAL:
            raise PlanError(
                tr("冲突障碍是特殊项，不能自动移除：{path}").format(
                    path=conflict.rel_path
                )
            )
        dst_entry = dst_snapshot.entries.get(conflict.path_key)
        if dst_entry is None:
            raise PlanError(
                tr("冲突目标已不存在，请重新规划：{path}").format(
                    path=conflict.rel_path
                )
            )
        path = fs_join(dst_root, dst_entry.rel_path)
        try:
            st = os.lstat(api_path(path))
        except OSError as exc:
            raise PlanError(
                tr("无法读取冲突障碍：{path}：{exc}").format(
                    path=path, exc=exc
                )
            ) from exc
        if _stat_is_reparse(st):
            raise PlanError(
                tr("冲突障碍是链接或重解析点，不能移除：{path}").format(
                    path=path
                )
            )
        if conflict.dst_kind is EntryKind.FILE:
            if not stat.S_ISREG(st.st_mode):
                raise PlanError(
                    tr("冲突障碍已变化，请重新运行：{path}").format(path=path)
                )
        elif conflict.dst_kind is EntryKind.DIR:
            if not stat.S_ISDIR(st.st_mode):
                raise PlanError(
                    tr("冲突障碍已变化，请重新运行：{path}").format(path=path)
                )
            if not _obstacle_dir_removable(
                dst_root,
                dst_entry.rel_path,
                rules,
                dst_snapshot,
                planned_delete_keys,
            ):
                raise PlanError(
                    tr(
                        "冲突目录包含被排除、特殊、不可读或未列入删除计划的内容，"
                        "不能安全隔离：{path}"
                    ).format(path=dst_entry.rel_path)
                )
        else:
            raise PlanError(
                tr("未知冲突类型：{kind}").format(kind=conflict.dst_kind)
            )
        _ = src_snapshot


def _obstacle_keys(
    dst_snapshot: HashSnapshot,
    obstacles: list[Conflict],
) -> set[str]:
    roots = tuple(c.path_key for c in obstacles)
    if not roots:
        return set()
    return {
        key
        for key in dst_snapshot.entries
        if any(deletion_inside_obstacle(key, root) for root in roots)
    }


def _quarantine_obstacles(
    dst_root: Path,
    dst_snapshot: HashSnapshot,
    obstacles: list[Conflict],
    *,
    cancel_event: threading.Event | None = None,
) -> tuple[Path | None, list[QuarantineRecord]]:
    _check_cancelled(cancel_event)
    if not obstacles:
        return None, []
    base = ensure_state_subdir(dst_root, "quarantine")
    run_dir = base / uuid.uuid4().hex[:16]
    os.mkdir(api_path(run_dir))
    records: list[QuarantineRecord] = []
    ordered = sorted(obstacles, key=lambda c: c.rel_path)
    try:
        for index, conflict in enumerate(ordered):
            _check_cancelled(cancel_event)
            dst_entry = dst_snapshot.entries.get(conflict.path_key)
            if dst_entry is None:
                raise PlanError(
                    tr("冲突目标已不存在：{path}").format(
                        path=conflict.rel_path
                    )
                )
            source = fs_join(dst_root, dst_entry.rel_path)
            st = os.lstat(api_path(source))
            if _stat_is_reparse(st):
                raise PlanError(
                    tr("障碍是链接或重解析点：{path}").format(path=source)
                )
            if conflict.dst_kind is EntryKind.DIR and not stat.S_ISDIR(st.st_mode):
                raise PlanError(
                    tr("障碍类型已变化：{path}").format(path=source)
                )
            if conflict.dst_kind is EntryKind.FILE and not stat.S_ISREG(st.st_mode):
                raise PlanError(
                    tr("障碍类型已变化：{path}").format(path=source)
                )
            stored = run_dir / f"{index:04d}.obstacle"
            ensure_safe_parents(dst_root, dst_entry.rel_path)
            os.rename(api_path(source), api_path(stored))
            records.append(
                QuarantineRecord(
                    obstacle_key=conflict.path_key,
                    original_rel=dst_entry.rel_path,
                    stored_path=stored,
                )
            )
    except BaseException as exc:
        restore_failed: list[str] = []
        for record in reversed(records):
            original = fs_join(dst_root, record.original_rel)
            try:
                if not os.path.lexists(api_path(original)):
                    os.rename(api_path(record.stored_path), api_path(original))
            except OSError:
                restore_failed.append(record.original_rel)
        if not restore_failed:
            try:
                os.rmdir(api_path(run_dir))
            except OSError:
                pass
        if isinstance(exc, (KeyboardInterrupt, SystemExit, CancelledError)):
            raise
        message = tr("隔离冲突障碍失败：{exc}").format(exc=exc)
        if restore_failed:
            message += tr(
                "；以下路径未能恢复，保留在隔离区 {run_dir}：{paths}"
            ).format(run_dir=run_dir, paths="、".join(restore_failed))
        raise PlanError(message) from exc
    return run_dir, records


def _delete_obstacle_tree(
    dst_root: Path,
    rel_path: str,
    dst_snapshot: HashSnapshot,
    allowed_keys: set[str],
    *,
    cancel_event: threading.Event | None = None,
) -> None:
    _check_cancelled(cancel_event)
    raw = api_path(fs_join(dst_root, rel_path))
    try:
        ensure_safe_parents(dst_root, rel_path)
    except RootError as exc:
        raise PlanError(str(exc)) from exc
    try:
        st = os.lstat(raw)
    except FileNotFoundError:
        return
    key = make_path_key(rel_path)
    entry = dst_snapshot.entries.get(key)
    if (
        _stat_is_reparse(st)
        or key not in allowed_keys
        or entry is None
    ):
        raise PlanError(
            tr(
                "冲突项包含链接、特殊项、计划外内容或类型已变化，"
                "不能直接删除：{path}"
            ).format(path=rel_path)
        )
    if stat.S_ISDIR(st.st_mode):
        if entry.kind is not EntryKind.DIR:
            raise PlanError(
                tr(
                    "冲突项包含链接、特殊项、计划外内容或类型已变化，"
                    "不能直接删除：{path}"
                ).format(path=rel_path)
            )
        with os.scandir(raw) as iterator:
            names = [child.name for child in iterator]
        for name in names:
            _delete_obstacle_tree(
                dst_root,
                f"{rel_path}/{name}",
                dst_snapshot,
                allowed_keys,
                cancel_event=cancel_event,
            )
        try:
            os.rmdir(raw)
        except FileNotFoundError:
            return
    elif stat.S_ISREG(st.st_mode):
        if entry.kind is not EntryKind.FILE:
            raise PlanError(
                tr(
                    "冲突项包含链接、特殊项、计划外内容或类型已变化，"
                    "不能直接删除：{path}"
                ).format(path=rel_path)
            )
        try:
            os.unlink(raw)
        except FileNotFoundError:
            return
    else:
        raise PlanError(
            tr(
                "冲突项包含链接、特殊项、计划外内容或类型已变化，"
                "不能直接删除：{path}"
            ).format(path=rel_path)
        )


def _delete_obstacles(
    dst_root: Path,
    dst_snapshot: HashSnapshot,
    obstacles: list[Conflict],
    *,
    cancel_event: threading.Event | None = None,
) -> int:
    _check_cancelled(cancel_event)
    if not obstacles:
        return 0
    allowed_keys = _obstacle_keys(dst_snapshot, obstacles)
    ordered = sorted(obstacles, key=lambda conflict: conflict.rel_path)
    for conflict in ordered:
        _check_cancelled(cancel_event)
        dst_entry = dst_snapshot.entries.get(conflict.path_key)
        if dst_entry is None:
            raise PlanError(
                tr("冲突目标已不存在：{path}").format(
                    path=conflict.rel_path
                )
            )
        try:
            _delete_obstacle_tree(
                dst_root,
                dst_entry.rel_path,
                dst_snapshot,
                allowed_keys,
                cancel_event=cancel_event,
            )
        except OSError as exc:
            raise PlanError(
                tr("直接删除冲突项失败：{path}：{exc}").format(
                    path=dst_entry.rel_path, exc=exc
                )
            ) from exc
    return len(ordered)


def _create_directories(
    dst_root: Path,
    entries: list[Entry],
) -> list[Entry]:
    unique: dict[str, Entry] = {}
    for entry in entries:
        unique.setdefault(entry.path_key, entry)
    ordered = sorted(
        unique.values(),
        key=lambda e: (e.rel_path.count("/"), e.rel_path),
    )
    updates: list[Entry] = []
    for entry in ordered:
        path = fs_join(dst_root, entry.rel_path)
        raw = api_path(path)
        try:
            ensure_safe_parents(dst_root, entry.rel_path)
        except RootError as exc:
            raise PlanError(str(exc)) from exc
        if not os.path.lexists(raw):
            try:
                os.mkdir(raw)
            except OSError as exc:
                raise PlanError(
                    tr("无法创建目标目录 {path}：{exc}").format(
                        path=entry.rel_path, exc=exc
                    )
                ) from exc
        try:
            st = os.lstat(raw)
        except OSError as exc:
            raise PlanError(
                tr("无法读取目标目录 {path}：{exc}").format(
                    path=entry.rel_path, exc=exc
                )
            ) from exc
        if _stat_is_reparse(st) or not stat.S_ISDIR(st.st_mode):
            raise PlanError(
                tr("目标目录路径不是真实目录：{path}").format(
                    path=entry.rel_path
                )
            )
        try:
            ensure_safe_parents(dst_root, entry.rel_path)
        except RootError as exc:
            raise PlanError(str(exc)) from exc
        ctime_ns, file_id = file_fingerprint(st)
        updates.append(
            Entry(
                rel_path=entry.rel_path,
                path_key=entry.path_key,
                kind=EntryKind.DIR,
                mtime_ns=st.st_mtime_ns,
                ctime_ns=ctime_ns,
                file_id=file_id,
            )
        )
    return updates


def _is_not_empty_error(exc: OSError) -> bool:
    return exc.errno in (errno.ENOTEMPTY, errno.EEXIST) or getattr(
        exc, "winerror", None
    ) in (145, 183)


def _delete_extras(
    dst_root: Path,
    plan: SyncPlan,
    *,
    cancel_event: threading.Event | None = None,
) -> tuple[list[str], list[str], int, list[str]]:
    removed_keys: list[str] = []
    failures: list[str] = []
    notes: list[str] = []
    deleted_actual = 0
    _check_cancelled(cancel_event)

    for entry in sorted(plan.delete_files, key=lambda e: e.rel_path):
        _check_cancelled(cancel_event)
        raw = api_path(fs_join(dst_root, entry.rel_path))
        try:
            ensure_safe_parents(dst_root, entry.rel_path)
        except RootError as exc:
            failures.append(f"{entry.rel_path}: {exc}")
            continue
        try:
            st = os.lstat(raw)
        except FileNotFoundError:
            removed_keys.append(entry.path_key)
            continue
        except OSError as exc:
            failures.append(
                tr("{path}: 无法读取待删文件：{exc}").format(
                    path=entry.rel_path, exc=exc
                )
            )
            continue
        if _stat_is_reparse(st) or not stat.S_ISREG(st.st_mode):
            failures.append(
                tr("{path}: 已变为其他类型，未删除").format(path=entry.rel_path)
            )
            continue
        if st.st_size != entry.size or st.st_mtime_ns != entry.mtime_ns:
            failures.append(
                tr("{path}: 规划后已变化，未删除").format(path=entry.rel_path)
            )
            continue
        try:
            os.unlink(raw)
        except FileNotFoundError:
            removed_keys.append(entry.path_key)
            continue
        except OSError as exc:
            failures.append(
                tr("{path}: 删除失败：{exc}").format(
                    path=entry.rel_path, exc=exc
                )
            )
            continue
        removed_keys.append(entry.path_key)
        deleted_actual += 1

    dirs = sorted(
        plan.delete_dirs,
        key=lambda e: (e.rel_path.count("/"), e.rel_path),
        reverse=True,
    )
    for entry in dirs:
        _check_cancelled(cancel_event)
        raw = api_path(fs_join(dst_root, entry.rel_path))
        try:
            ensure_safe_parents(dst_root, entry.rel_path)
        except RootError as exc:
            failures.append(f"{entry.rel_path}: {exc}")
            continue
        try:
            st = os.lstat(raw)
        except FileNotFoundError:
            removed_keys.append(entry.path_key)
            continue
        except OSError as exc:
            failures.append(
                tr("{path}: 无法读取待删目录：{exc}").format(
                    path=entry.rel_path, exc=exc
                )
            )
            continue
        if _stat_is_reparse(st) or not stat.S_ISDIR(st.st_mode):
            failures.append(
                tr("{path}: 已变为其他类型，未删除").format(path=entry.rel_path)
            )
            continue
        try:
            os.rmdir(raw)
        except FileNotFoundError:
            removed_keys.append(entry.path_key)
            continue
        except OSError as exc:
            if _is_not_empty_error(exc):
                notes.append(
                    tr(
                        "保留目录（非空，可能含被排除项、特殊项或新内容）：{path}"
                    ).format(path=entry.rel_path)
                )
                continue
            failures.append(
                tr("{path}: 删除目录失败：{exc}").format(
                    path=entry.rel_path, exc=exc
                )
            )
            continue
        removed_keys.append(entry.path_key)
        deleted_actual += 1
    return removed_keys, failures, deleted_actual, notes


def _purge_tree(
    path: Path, *, cancel_event: threading.Event | None = None
) -> None:
    _check_cancelled(cancel_event)
    raw = api_path(path)
    st = os.lstat(raw)
    if _stat_is_reparse(st):
        raise OSError(
            tr("隔离区内出现链接或重解析点，停止清除：{path}").format(
                path=path
            )
        )
    if stat.S_ISDIR(st.st_mode):
        with os.scandir(raw) as iterator:
            names = [entry.name for entry in iterator]
        for name in names:
            _purge_tree(path / name, cancel_event=cancel_event)
        os.rmdir(raw)
    else:
        os.unlink(raw)


def merge_mkdir_lists(plan: SyncPlan, src_snapshot: HashSnapshot, obstacles: list[Conflict]) -> list[Entry]:
    entries = list(plan.mkdirs)
    for conflict in obstacles:
        if conflict.src_kind is EntryKind.DIR:
            src_entry = src_snapshot.entries.get(conflict.path_key)
            if src_entry is not None:
                entries.append(src_entry)
    return entries


def validate_sync_options(options: SyncOptions) -> None:
    if options.force and not options.delete:
        raise UsageError(tr("--force 只能与 --delete 一起使用。"))
    if options.no_quarantine and not (options.delete and options.force):
        raise UsageError(tr("--no-quarantine 需要与 --delete --force 一起使用。"))
    if options.retries < 0:
        raise UsageError(tr("--retries 不能为负数。"))


def prepare_sync_locked(
    src: Path,
    dst: Path,
    rules: ExcludeRules,
    options: SyncOptions,
    *,
    emit: Callable[[str], None] = print,
    hash_progress_factory: Callable[[str, Role], "HashProgressSink | None"]
    | None = None,
    cancel_event: threading.Event | None = None,
) -> PreparedSync:
    """Hash both roots and compare tables while both root locks are held."""
    emit(tr("[1/4] 扫描并计算源端哈希表……"))
    src_progress = (
        hash_progress_factory(
            tr("哈希表·{role}").format(role=Role.SRC.value), Role.SRC
        )
        if hash_progress_factory is not None
        else None
    )
    src_build = hash_root(
        src,
        Role.SRC,
        rules,
        rehash=options.rehash,
        jobs=options.jobs,
        progress=src_progress,
        cancel_event=cancel_event,
    )
    emit(
        tr(
            "  源端：{entries} 个条目，复用 {hits}，重算 {hashed}，读取 {size}"
        ).format(
            entries=len(src_build.snapshot.entries),
            hits=src_build.cache_hits,
            hashed=src_build.hashed_files,
            size=_human_size(src_build.hashed_bytes),
        )
    )
    for warning in src_build.warnings[:20]:
        emit(
            tr("  警告：{message}").format(
                message=sanitize_terminal_text(warning, max_chars=1024)
            )
        )
    if len(src_build.warnings) > 20:
        emit(
            tr("  警告：另有 {count} 条特殊项跳过记录").format(
                count=len(src_build.warnings) - 20
            )
        )

    emit(tr("[2/4] 扫描并计算目标端哈希表……"))
    dst_progress = (
        hash_progress_factory(
            tr("哈希表·{role}").format(role=Role.DST.value), Role.DST
        )
        if hash_progress_factory is not None
        else None
    )
    dst_build = hash_root(
        dst,
        Role.DST,
        rules,
        rehash=options.rehash,
        jobs=options.jobs,
        progress=dst_progress,
        cancel_event=cancel_event,
    )
    emit(
        tr(
            "  目标端：{entries} 个条目，复用 {hits}，重算 {hashed}，读取 {size}"
        ).format(
            entries=len(dst_build.snapshot.entries),
            hits=dst_build.cache_hits,
            hashed=dst_build.hashed_files,
            size=_human_size(dst_build.hashed_bytes),
        )
    )
    for warning in dst_build.warnings[:20]:
        emit(
            tr("  警告：{message}").format(
                message=sanitize_terminal_text(warning, max_chars=1024)
            )
        )
    if len(dst_build.warnings) > 20:
        emit(
            tr("  警告：另有 {count} 条特殊项跳过记录").format(
                count=len(dst_build.warnings) - 20
            )
        )

    src_snapshot = src_build.snapshot
    dst_snapshot = dst_build.snapshot
    emit(tr("[3/4] 对比哈希表……"))
    plan, obstacles, validation_error = finalize_plan(
        dst,
        rules,
        src_build.snapshot,
        dst_build.snapshot,
        options,
    )
    return PreparedSync(
        src=src,
        dst=dst,
        rules=rules,
        options=options,
        src_build=src_build,
        dst_build=dst_build,
        plan=plan,
        obstacles=obstacles,
        validation_error=validation_error,
    )


def finalize_plan(
    dst: Path,
    rules: ExcludeRules,
    src_snapshot: HashSnapshot,
    dst_snapshot: HashSnapshot,
    options: SyncOptions,
    *,
    target_profile: object | None = None,
) -> tuple[SyncPlan, list[Conflict], str | None]:
    """Build the plan and resolve obstacle handling for both local and remote runs."""
    plan = build_plan(
        src_snapshot,
        dst_snapshot,
        delete=options.delete,
        target_profile=target_profile,  # type: ignore[arg-type]
    )
    obstacles: list[Conflict] = []
    validation_error: str | None = None
    if plan.conflicts:
        try:
            _validate_obstacles(
                dst,
                rules,
                src_snapshot,
                dst_snapshot,
                options.delete,
                options.force,
                plan,
            )
        except PlanError as exc:
            validation_error = str(exc)
        else:
            obstacles = list(plan.conflicts)
            apply_obstacles_plan(plan, src_snapshot, obstacles)
    return plan, obstacles, validation_error


def apply_obstacles_plan(
    plan: SyncPlan,
    src_snapshot: HashSnapshot,
    obstacles: list[Conflict],
) -> None:
    """Adjust a plan for authorized obstacle handling (shared by client/agent)."""
    obstacle_keys = [c.path_key for c in obstacles]
    plan.deletions = [
        entry
        for entry in plan.deletions
        if not any(
            deletion_inside_obstacle(entry.path_key, obstacle)
            for obstacle in obstacle_keys
        )
    ]
    planned_transfer_keys = {
        item.target_path_key or item.entry.path_key for item in plan.transfers
    }
    by_rel = {entry.rel_path: entry for entry in src_snapshot.entries.values()}
    for conflict in obstacles:
        if conflict.src_kind is not EntryKind.FILE:
            continue
        if conflict.path_key in planned_transfer_keys:
            continue
        src_entry = by_rel.get(conflict.rel_path)
        if src_entry is None or src_entry.kind is not EntryKind.FILE:
            raise PlanError(
                tr("冲突源条目已缺失：{path}").format(path=conflict.rel_path)
            )
        plan.transfers.append(
            TransferItem(
                entry=src_entry,
                overwrite=False,
                target_rel_path=src_entry.rel_path,
                target_path_key=conflict.path_key,
            )
        )
        planned_transfer_keys.add(conflict.path_key)
    plan.transfers.sort(key=lambda item: item.entry.rel_path)


def prepare_sync(
    src_root: Path,
    dst_root: Path,
    rules: ExcludeRules,
    options: SyncOptions,
    *,
    emit: Callable[[str], None] = print,
    hash_progress_factory: Callable[[str, Role], "HashProgressSink | None"]
    | None = None,
    cancel_event: threading.Event | None = None,
) -> PreparedSync:
    """Validate roots, acquire locks, hash and plan, then release locks."""
    validate_sync_options(options)
    src = validate_root(src_root)
    dst = validate_root(dst_root)
    ensure_roots_distinct(src, dst)
    with locked_roots([src, dst]):
        return prepare_sync_locked(
            src,
            dst,
            rules,
            options,
            emit=emit,
            hash_progress_factory=hash_progress_factory,
            cancel_event=cancel_event,
        )


def execute_prepared(
    prepared: PreparedSync,
    *,
    emit: Callable[[str], None] = print,
    console: Console | None = None,
    transfer_observer: Callable[[TransferControl, SyncPlan], None] | None = None,
) -> SyncResult:
    """Execute a prepared plan under fresh root locks."""
    if prepared.validation_error is not None:
        raise PlanError(prepared.validation_error)
    if prepared.options.dry_run:
        emit(tr("干跑结束：未写入目标文件，未执行删除或隔离。"))
        return SyncResult(exit_code=0, dry_run=True)
    src = validate_root(prepared.src)
    dst = validate_root(prepared.dst)
    ensure_roots_distinct(src, dst)
    with locked_roots([src, dst]):
        return execute_prepared_locked(
            prepared,
            emit=emit,
            console=console,
            transfer_observer=transfer_observer,
        )


def sync_roots(
    src_root: Path,
    dst_root: Path,
    rules: ExcludeRules,
    *,
    delete: bool = False,
    force: bool = False,
    no_quarantine: bool = False,
    dry_run: bool = False,
    yes: bool = False,
    rehash: bool = False,
    jobs: int | None = None,
    retries: int = 3,
    resume: bool = True,
    confirm: Callable[[str], bool] | None = None,
    emit: Callable[[str], None] = print,
    console: Console | None = None,
) -> SyncResult:
    """Execute or preview a one-way sync from src_root to dst_root."""
    options = SyncOptions(
        delete=delete,
        force=force,
        no_quarantine=no_quarantine,
        dry_run=dry_run,
        yes=yes,
        rehash=rehash,
        resume=resume,
        jobs=jobs,
        retries=retries,
    )
    validate_sync_options(options)
    if console is None:
        console = Console()
    src = validate_root(src_root)
    dst = validate_root(dst_root)
    ensure_roots_distinct(src, dst)
    with locked_roots([src, dst]):
        prepared = prepare_sync_locked(
            src,
            dst,
            rules,
            options,
            emit=emit,
            hash_progress_factory=lambda label, _role: HashProgressUI(
                label, console
            ),
        )
        if prepared.validation_error is not None:
            raise PlanError(prepared.validation_error)
        emit_plan(
            emit,
            prepared.plan,
            delete=options.delete,
            obstacles=prepared.obstacles,
            no_quarantine=options.no_quarantine,
        )
        if options.dry_run:
            emit(tr("干跑结束：未写入目标文件，未执行删除或隔离。"))
            return SyncResult(exit_code=0, dry_run=True)
        needs_delete = bool(prepared.plan.deletions or prepared.obstacles)
        if needs_delete and not options.yes:
            if confirm is None:
                raise PlanError(
                    tr("此操作需要删除确认；非交互环境请显式加 --yes。")
                )
            if not confirm(
                _confirm_message(
                    prepared.plan,
                    prepared.obstacles,
                    no_quarantine=options.no_quarantine,
                )
            ):
                raise CancelledError(tr("已取消删除；未修改目标。"))
        return execute_prepared_locked(prepared, emit=emit, console=console)


def execute_prepared_locked(
    prepared: PreparedSync,
    *,
    emit: Callable[[str], None],
    console: Console | None = None,
    transfer_observer: Callable[[TransferControl, SyncPlan], None] | None = None,
) -> SyncResult:
    if prepared.validation_error is not None:
        raise PlanError(prepared.validation_error)
    options = prepared.options
    if options.dry_run:
        emit(tr("干跑结束：未写入目标文件，未执行删除或隔离。"))
        return SyncResult(exit_code=0, dry_run=True)
    src = prepared.src
    dst = prepared.dst
    plan = prepared.plan
    obstacles = prepared.obstacles
    src_snapshot = prepared.src_build.snapshot
    dst_snapshot = prepared.dst_build.snapshot
    delete = options.delete
    jobs = options.jobs
    retries = options.retries
    resume = options.resume

    saved = 0
    resume_progress: dict[str, int] = {}
    if resume:
        for item in plan.transfers:
            key = job_key_for(item.entry)
            progress = saved_progress_bytes(dst, item.entry)
            resume_progress[key] = progress
            saved += progress
    needed = max(0, plan.transfer_bytes - saved)
    if needed > 0 and needed > free_space(dst):
        raise PlanError(
            tr("目标可用空间不足：至少还需 {size}。").format(
                size=_human_size(needed)
            )
        )

    run_dir: Path | None = None
    records: list[QuarantineRecord] = []
    quarantine_remove_keys: set[str] = set()
    if obstacles:
        if options.no_quarantine:
            deleted_obstacles = _delete_obstacles(
                dst, dst_snapshot, obstacles
            )
            quarantine_remove_keys = _obstacle_keys(dst_snapshot, obstacles)
            emit(
                tr("  已直接删除 {count} 个冲突项（未隔离）").format(
                    count=deleted_obstacles
                )
            )
        else:
            run_dir, records = _quarantine_obstacles(
                dst, dst_snapshot, obstacles
            )
            quarantine_remove_keys = _obstacle_keys(dst_snapshot, obstacles)
            emit(
                tr("  已隔离 {count} 个障碍到：{run_dir}").format(
                    count=len(records), run_dir=run_dir
                )
            )

    active_keys = {job_key_for(item.entry) for item in plan.transfers}
    cleanup_orphan_partials(dst, active_keys)

    created_dir_entries = merge_mkdir_lists(plan, src_snapshot, obstacles)
    try:
        created_updates = _create_directories(dst, created_dir_entries)
    except QfsError as exc:
        if run_dir is not None:
            raise PlanError(
                tr("{message}\n已隔离的障碍保留在：{run_dir}").format(
                    message=exc, run_dir=run_dir
                )
            ) from exc
        raise

    emit(tr("[4/4] 并行传输文件……"))
    failures: list[str] = []
    upserts: list[Entry] = list(created_updates)
    transferred = 0
    table_error: str | None = None
    deleted_count = 0
    emit(
        tr("  传输 {count} 个文件，共 {size}").format(
            count=len(plan.transfers),
            size=_human_size(plan.transfer_bytes),
        )
    )
    if plan.transfers:
        limits = worker_limits("transfer", jobs=jobs)
        control = TransferControl(
            plan.transfers,
            resume_progress,
            maximum=limits.maximum,
            initial=limits.initial,
        )
        dashboard: TransferUI | None = None
        if transfer_observer is None:
            if console is None:
                console = Console()
            dashboard = TransferUI(control, console)

        def do_transfer(item) -> Entry:
            token = control.begin_file(item)
            try:
                return transfer_file(
                    src,
                    dst,
                    item,
                    resume=resume,
                    retries=retries,
                    control=control,
                    token=token,
                )
            finally:
                control.end_file(token)

        def weight(item) -> int:
            return max(1, item.entry.size or 1)

        pool = TaskPool(
            do_transfer,
            maximum=limits.maximum,
            initial=limits.initial,
            weight=weight,
        )
        control.attach_pool(pool)
        if transfer_observer is not None:
            transfer_observer(control, plan)
        pool.start()
        control.start_monitor()
        if dashboard is not None:
            dashboard.start()
        interrupted = False
        try:
            for item in plan.transfers:
                if control.cancelled:
                    break
                pool.put(item)
        except KeyboardInterrupt:
            interrupted = True
            control.request_cancel()
        finally:
            pool.finish_submission()
        try:
            pool.drain()
        except KeyboardInterrupt:
            interrupted = True
            control.request_cancel()
            try:
                pool.drain()
            except KeyboardInterrupt:
                pass
        control.stop_monitor()
        if dashboard is not None:
            dashboard.stop()
        pool.stop_workers()
        outcomes = pool.results()
        cancelled_run = interrupted or control.cancelled

        for outcome in outcomes:
            item = outcome.item
            if outcome.error is not None:
                if isinstance(outcome.error, CancelledError):
                    cancelled_run = True
                    continue
                failures.append(f"{item.entry.rel_path}: {outcome.error}")
                continue
            result_entry = outcome.value
            if not isinstance(result_entry, Entry):
                failures.append(
                    tr("{path}: 传输结果异常").format(
                        path=item.entry.rel_path
                    )
                )
                continue
            upserts.append(result_entry)
            transferred += 1

        if cancelled_run:
            if upserts or quarantine_remove_keys:
                try:
                    update_snapshot_entries(
                        dst,
                        Role.DST,
                        upserts=upserts,
                        delete_path_keys=quarantine_remove_keys,
                    )
                except QfsError as exc:
                    table_error = str(exc)
            message = tr(
                "已取消；已完成文件保留，续传进度已保存，未执行镜像删除。"
            )
            if table_error:
                message += tr(" 目标哈希表更新失败：{error}").format(
                    error=table_error
                )
            if run_dir is not None:
                message += tr(" 隔离区保留在：{run_dir}").format(
                    run_dir=run_dir
                )
            raise CancelledError(message)

    if upserts or quarantine_remove_keys:
        try:
            update_snapshot_entries(
                dst,
                Role.DST,
                upserts=upserts,
                delete_path_keys=quarantine_remove_keys,
            )
        except QfsError as exc:
            table_error = str(exc)

    for failure in failures:
        emit(tr("警告：{message}").format(message=failure))
    if failures:
        emit(
            tr("  已完成传输 {done}/{total} 个文件，失败 {count} 个").format(
                done=transferred,
                total=len(plan.transfers),
                count=len(failures),
            )
        )
    else:
        emit(
            tr("  已完成传输 {done}/{total} 个文件").format(
                done=transferred, total=len(plan.transfers)
            )
        )

    if failures or table_error:
        if table_error:
            emit(
                tr("警告：更新目标哈希表失败：{error}").format(
                    error=table_error
                )
            )
        if delete and plan.deletions:
            emit(tr("因存在失败，本次跳过镜像删除。"))
        if run_dir is not None:
            emit(tr("隔离区保留在：{run_dir}").format(run_dir=run_dir))
        emit(
            tr(
                "同步未完全成功；可修正问题后重新运行，续传进度已保留。"
            )
        )
        return SyncResult(
            exit_code=1,
            transferred=transferred,
            failed=failures
            + (
                [tr("哈希表更新：{error}").format(error=table_error)]
                if table_error
                else []
            ),
            deleted=0,
        )

    if delete and plan.deletions:
        removed_keys, delete_failures, deleted_count, notes = _delete_extras(dst, plan)
        for note in notes:
            emit(tr("说明：{message}").format(message=note))
        for failure in delete_failures:
            emit(tr("警告：{message}").format(message=failure))
        failures.extend(delete_failures)
        if removed_keys:
            try:
                update_snapshot_entries(
                    dst,
                    Role.DST,
                    delete_path_keys=removed_keys,
                )
            except QfsError as exc:
                table_error = str(exc)
                failures.append(tr("哈希表更新：{error}").format(error=exc))
                emit(
                    tr("警告：更新目标哈希表失败：{error}").format(
                        error=exc
                    )
                )

    if not failures and table_error is None and run_dir is not None:
        try:
            _purge_tree(run_dir)
        except OSError as exc:
            failures.append(
                tr("清除隔离区失败：{exc}").format(exc=exc)
            )
            emit(tr("警告：清除隔离区失败：{exc}").format(exc=exc))
            emit(tr("隔离区保留在：{run_dir}").format(run_dir=run_dir))
    elif run_dir is not None:
        emit(tr("隔离区保留在：{run_dir}").format(run_dir=run_dir))

    if failures:
        emit(
            tr(
                "同步结束：传输 {transferred} 个，删除 {deleted} 个，存在 {count} 个问题。"
            ).format(
                transferred=transferred,
                deleted=deleted_count,
                count=len(failures),
            )
        )
        return SyncResult(
            exit_code=1,
            transferred=transferred,
            failed=failures,
            deleted=deleted_count,
        )
    emit(
        tr(
            "同步完成：传输 {transferred} 个文件，删除 {deleted} 个项目，无变化 {noop} 个文件。"
        ).format(
            transferred=transferred,
            deleted=deleted_count,
            noop=plan.noop_files,
        )
    )
    return SyncResult(
        exit_code=0,
        transferred=transferred,
        deleted=deleted_count,
    )
