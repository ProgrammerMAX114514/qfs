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

"""CLI-facing remote hash, plan, and sync flows."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from qfs.concurrency import TaskPool, memory_info, worker_limits
from qfs.control import TransferControl, _CpuSampler
from qfs.errors import (
    CancelledError,
    PlanError,
    QfsError,
    RemoteError,
    UsageError,
)
from qfs.exclude import ExcludeRules
from qfs.fs import validate_root
from qfs.hashing import hash_root
from qfs.i18n import tr
from qfs.models import Entry, EntryKind, HashSnapshot, Role
from qfs.net.client import (
    RemoteSession,
    remote_check_permission,
    remote_hash,
    remote_table_snapshot,
)
from qfs.net.execution_client import RemoteExecution
from qfs.net.permissions import RootMode
from qfs.net.uri import is_remote_uri, parse_remote_target
from qfs.output import Console
from qfs.pager import show_pager
from qfs.pathprofiles import default_profile_name, resolve_profile
from qfs.planner import (
    build_plan,
    format_conflict,
    plan_fingerprint,
)
from qfs.portable import from_hash_snapshot
from qfs.sync import (
    _confirm_message,
    _human_size,
    _sample,
    apply_obstacles_plan,
    emit_plan,
    validate_sync_options,
    SyncOptions,
)
from qfs.tables import load_snapshot
from qfs.ui import HashProgressUI, TransferUI

_REQUIRED_MODE_NOTE = "conflict"


def _emit_remote_warnings(console: Console, header: dict[str, object]) -> None:
    warnings = header.get("warnings", [])
    if isinstance(warnings, list):
        for warning in warnings[:20]:
            console.message(
                tr("  警告：{message}").format(message=warning)
            )
    (total,) = (header.get("warning_total", 0),)
    if isinstance(total, int) and total > 20:
        console.message(
            tr("  警告：另有 {count} 条特殊项跳过记录").format(
                count=total - 20
            )
        )


def hash_remote(
    uri: str,
    role: Role,
    rules: ExcludeRules,
    *,
    rehash: bool,
    jobs: int | None,
    console: Console,
) -> int:
    target = parse_remote_target(uri)
    with RemoteSession(target) as session:
        remote_check_permission(session, target.alias, RootMode.RO)
        console.message(
            tr("正在远端计算 {role} 哈希表：{root}").format(
                role=role.value, root=str(target)
            )
        )
        header = remote_hash(
            session,
            target,
            role,
            rules,
            rehash=rehash,
            jobs=jobs,
        )
    console.message(
        tr(
            "完成：{count} 个条目，复用 {hits}，重算 {hashed} 个文件。"
        ).format(
            count=header.get("entries", 0),
            hits=header.get("cache_hits", 0),
            hashed=header.get("hashed_files", 0),
        )
    )
    _emit_remote_warnings(console, header)
    return 0


def plan_remote(
    src_arg: str,
    dst_uri: str,
    *,
    delete: bool,
    no_pager: bool,
    console: Console,
) -> int:
    if is_remote_uri(src_arg):
        raise UsageError(tr("目前仅目标端支持远端 URI。"))
    src = validate_root(src_arg)
    src_snapshot = load_snapshot(
        src,
        Role.SRC,
        hint=tr("请先运行：qfs hash {root} --role {role}").format(
            root=src, role=Role.SRC.value
        ),
    )
    target = parse_remote_target(dst_uri)
    with RemoteSession(target) as session:
        remote_check_permission(session, target.alias, RootMode.RO)
        dst_snapshot = remote_table_snapshot(session, target, Role.DST)
    profile = resolve_profile(dst_snapshot.profile or default_profile_name())
    plan = build_plan(
        src_snapshot,
        dst_snapshot,
        delete=delete,
        target_profile=profile,
    )
    lines: list[str] = []
    emit_plan(lines.append, plan, delete=delete, obstacles=[])
    if plan.conflicts:
        lines.append(tr("存在路径类型冲突；完整同步会在写入前中止。"))
    if no_pager:
        for line in lines:
            console.message(line)
    else:
        show_pager(lines, console)
    if plan.conflicts:
        return 2
    return 0


def _client_plan(
    src_snapshot: HashSnapshot,
    dst_snapshot: HashSnapshot,
    *,
    delete: bool,
    force: bool,
    profile: Any,
) -> tuple[Any, list[Any], str | None]:
    plan = build_plan(
        src_snapshot,
        dst_snapshot,
        delete=delete,
        target_profile=profile,
    )
    obstacles: list[Any] = []
    validation_error: str | None = None
    if plan.conflicts:
        if not (delete and force):
            lines = [
                tr("发现 {count} 个路径类型冲突；未写入任何目标文件。").format(
                    count=len(plan.conflicts)
                )
            ]
            lines.extend(
                _sample(
                    [format_conflict(c) for c in plan.conflicts], 12
                )
            )
            lines.append(
                tr("加 --delete --force 并确认后可隔离可移除的障碍。")
            )
            validation_error = "\n".join(lines)
        else:
            for conflict in plan.conflicts:
                if conflict.dst_kind is EntryKind.SPECIAL:
                    validation_error = tr(
                        "冲突障碍是特殊项，不能自动移除：{path}"
                    ).format(path=conflict.rel_path)
                    break
            if validation_error is None:
                obstacles = list(plan.conflicts)
                try:
                    apply_obstacles_plan(plan, src_snapshot, obstacles)
                except PlanError as exc:
                    validation_error = str(exc)
                    obstacles = []
    return plan, obstacles, validation_error


def _emit_plan_lines(
    console: Console, plan: Any, obstacles: list[Any], *, delete: bool, no_quarantine: bool
) -> None:
    lines: list[str] = []
    emit_plan(
        lines.append,
        plan,
        delete=delete,
        obstacles=obstacles,
        no_quarantine=no_quarantine,
    )
    for line in lines:
        console.message(line)


def _remote_load_provider():
    sampler = _CpuSampler()

    def provider() -> tuple[float | None, float | None, float | None]:
        cpu = sampler.sample()
        total, available = memory_info()
        mem_ratio = (
            float(available) / float(total)
            if total and available is not None and total > 0
            else None
        )
        return cpu, mem_ratio, None

    return provider


def _quarantine_message(summary: dict[str, Any]) -> str | None:
    qid = summary.get("quarantine_id")
    if isinstance(qid, str) and qid:
        return tr("远端隔离区保留在目标根的 .qfs/quarantine/{id}").format(
            id=qid
        )
    return None


def _emit_summary_items(console: Console, summary: dict[str, Any]) -> None:
    notes = summary.get("notes")
    if isinstance(notes, list):
        for note in notes:
            detail = note.get("detail") if isinstance(note, dict) else note
            if isinstance(detail, str):
                console.message(tr("说明：{message}").format(message=detail))
    failures = summary.get("failures")
    if isinstance(failures, list):
        for item in failures:
            code = item.get("code") if isinstance(item, dict) else str(item)
            detail = item.get("detail") if isinstance(item, dict) else ""
            if code == "delete_note":
                continue
            if code == "delete_failed":
                console.message(
                    tr("警告：{message}").format(
                        message=tr("删除失败：{detail}").format(detail=detail)
                    )
                )
            elif code == "table_update_failed":
                console.message(
                    tr("警告：{message}").format(
                        message=tr("远端更新目标哈希表失败。")
                    )
                )
            elif code == "quarantine_purge_failed":
                console.message(
                    tr("警告：{message}").format(
                        message=tr("清理远端隔离区失败。")
                    )
                )
            else:
                console.message(
                    tr("警告：{message}").format(
                        message=tr("远端错误：{code}").format(code=code)
                    )
                )


def sync_remote(
    src_arg: str,
    dst_uri: str,
    rules: ExcludeRules,
    *,
    delete: bool,
    force: bool,
    no_quarantine: bool,
    dry_run: bool,
    yes: bool,
    rehash: bool,
    use_existing_tables: bool,
    jobs: int | None,
    retries: int,
    resume: bool,
    confirm: Callable[[str], bool] | None,
    console: Console,
) -> int:
    if is_remote_uri(src_arg):
        raise UsageError(tr("目前仅目标端支持远端 URI。"))
    if rehash and use_existing_tables:
        raise UsageError(
            tr("--use-existing-tables 与 --rehash 不能同时使用。")
        )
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
    src = validate_root(src_arg)
    target = parse_remote_target(dst_uri)
    required = (
        RootMode.FULL
        if (delete or force or no_quarantine)
        else (RootMode.RO if dry_run else RootMode.RW)
    )
    with RemoteSession(target) as session:
        remote_check_permission(session, target.alias, required)
        if use_existing_tables:
            console.message(
                tr("使用已有哈希表（不重新扫描）；表可能已过期。")
            )
            src_snapshot = load_snapshot(
                src,
                Role.SRC,
                hint=tr("请先运行：qfs hash {root} --role {role}").format(
                    root=src, role=Role.SRC.value
                ),
            )
            dst_snapshot = remote_table_snapshot(session, target, Role.DST)
        else:
            console.message(tr("[1/4] 扫描并计算源端哈希表……"))
            src_build = hash_root(
                src,
                Role.SRC,
                rules,
                rehash=rehash,
                jobs=jobs,
                progress=HashProgressUI(
                    tr("哈希表·{role}").format(role=Role.SRC.value),
                    console,
                ),
            )
            console.message(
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
                console.message(
                    tr("  警告：{message}").format(message=warning)
                )
            if len(src_build.warnings) > 20:
                console.message(
                    tr("  警告：另有 {count} 条特殊项跳过记录").format(
                        count=len(src_build.warnings) - 20
                    )
                )
            console.message(tr("[2/4] 在远端计算目标端哈希表……"))
            header = remote_hash(
                session,
                target,
                Role.DST,
                rules,
                rehash=rehash,
                jobs=jobs,
            )
            console.message(
                tr(
                    "  目标端：{entries} 个条目，复用 {hits}，重算 {hashed}，读取 {size}"
                ).format(
                    entries=header.get("entries", 0),
                    hits=header.get("cache_hits", 0),
                    hashed=header.get("hashed_files", 0),
                    size=_human_size(int(header.get("hashed_bytes", 0))),
                )
            )
            _emit_remote_warnings(console, header)
            src_snapshot = src_build.snapshot
            dst_snapshot = remote_table_snapshot(session, target, Role.DST)

        console.message(tr("[3/4] 对比哈希表……"))
        profile = resolve_profile(dst_snapshot.profile or default_profile_name())
        plan, obstacles, validation_error = _client_plan(
            src_snapshot,
            dst_snapshot,
            delete=delete,
            force=force,
            profile=profile,
        )
        _emit_plan_lines(
            console,
            plan,
            obstacles,
            delete=delete,
            no_quarantine=no_quarantine,
        )
        if validation_error is not None:
            console.error(validation_error)
            return 2
        if dry_run:
            if delete and plan.deletions:
                console.message(tr("预期删除确认信息："))
                console.message(
                    _confirm_message(
                        plan, obstacles, no_quarantine=no_quarantine
                    )
                )
            console.message(
                tr("干跑结束：未写入目标文件，未执行删除或隔离。")
            )
            return 0

        needs_delete = bool(plan.deletions or obstacles)
        if needs_delete and not yes:
            if confirm is None:
                raise PlanError(
                    tr("此操作需要删除确认；非交互环境请显式加 --yes。")
                )
            if not confirm(
                _confirm_message(
                    plan, obstacles, no_quarantine=no_quarantine
                )
            ):
                raise CancelledError(tr("已取消删除；未修改目标。"))

        baseline_digest = from_hash_snapshot(dst_snapshot).content_digest.hex()
        fingerprint = plan_fingerprint(plan, obstacles)
        execution = RemoteExecution.begin(
            session,
            target=target,
            src_root=src,
            rules=rules,
            options=SyncOptions(
                delete=delete,
                force=force,
                no_quarantine=no_quarantine,
                resume=resume,
            ),
            src_snapshot=src_snapshot,
            baseline_digest=baseline_digest,
            plan_digest=fingerprint,
            use_existing_tables=use_existing_tables,
        )
        try:
            return _run_remote_transfer(
                execution,
                plan,
                obstacles,
                options=options,
                console=console,
            )
        finally:
            execution.close()


def _run_remote_transfer(
    execution: RemoteExecution,
    plan: Any,
    obstacles: list[Any],
    *,
    options: SyncOptions,
    console: Console,
) -> int:
    console.message(tr("[4/4] 并行传输文件……"))
    console.message(
        tr("  传输 {count} 个文件，共 {size}").format(
            count=len(plan.transfers),
            size=_human_size(plan.transfer_bytes),
        )
    )
    console.message(
        tr(
            "远端模式：自动档仅监控本机 CPU、内存与发送吞吐，"
            "不包含远端磁盘活动保护。"
        )
    )
    failures: list[str] = []
    transferred = 0
    cancelled_run = False
    if plan.transfers:
        limits = worker_limits("transfer", jobs=options.jobs)
        control = TransferControl(
            plan.transfers,
            {},
            maximum=limits.maximum,
            initial=limits.initial,
            load_provider=_remote_load_provider(),
        )
        dashboard = TransferUI(control, console)

        def do_transfer(item) -> Entry:
            token = control.begin_file(item)
            try:
                return execution.upload(
                    item,
                    control=control,
                    token=token,
                    retries=options.retries,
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
        pool.start()
        control.start_monitor()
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
            transferred += 1

    if cancelled_run:
        summary = execution.abort() or {}
        message = tr(
            "已取消；已完成文件保留，续传进度已保存，未执行镜像删除。"
        )
        quarantine = _quarantine_message(summary)
        if quarantine:
            message += " " + quarantine
        raise CancelledError(message)

    if failures:
        summary = execution.abort() or {}
        for failure in failures:
            console.message(tr("警告：{message}").format(message=failure))
        done = int(summary.get("transferred", transferred))
        console.message(
            tr("  已完成传输 {done}/{total} 个文件，失败 {count} 个").format(
                done=done,
                total=len(plan.transfers),
                count=len(failures),
            )
        )
        _emit_summary_items(console, summary)
        if options.delete and plan.deletions:
            console.message(tr("因存在失败，本次跳过镜像删除。"))
        quarantine = _quarantine_message(summary)
        if quarantine:
            console.message(quarantine)
        console.message(
            tr("同步未完全成功；可修正问题后重新运行，续传进度已保留。")
        )
        return 1

    summary = execution.finish()
    _emit_summary_items(console, summary)
    failed_items = summary.get("failures")
    failed_count = len(failed_items) if isinstance(failed_items, list) else 0
    deleted = int(summary.get("deleted", 0))
    if failed_count > 0 or int(summary.get("exit_code", 0)) != 0:
        if options.delete and plan.deletions:
            console.message(tr("因存在失败，本次跳过镜像删除。"))
        quarantine = _quarantine_message(summary)
        if quarantine:
            console.message(quarantine)
        console.message(
            tr(
                "同步结束：传输 {transferred} 个，删除 {deleted} 个，存在 {count} 个问题。"
            ).format(
                transferred=int(summary.get("transferred", transferred)),
                deleted=deleted,
                count=failed_count,
            )
        )
        return 1
    console.message(
        tr(
            "同步完成：传输 {transferred} 个文件，删除 {deleted} 个项目，无变化 {noop} 个文件。"
        ).format(
            transferred=int(summary.get("transferred", transferred)),
            deleted=deleted,
            noop=plan.noop_files,
        )
    )
    return 0


def sync_remote_dry_run(
    src_arg: str,
    dst_uri: str,
    rules: ExcludeRules,
    *,
    delete: bool,
    force: bool,
    no_quarantine: bool,
    rehash: bool,
    use_existing_tables: bool,
    jobs: int | None,
    console: Console,
) -> int:
    return sync_remote(
        src_arg,
        dst_uri,
        rules,
        delete=delete,
        force=force,
        no_quarantine=no_quarantine,
        dry_run=True,
        yes=False,
        rehash=rehash,
        use_existing_tables=use_existing_tables,
        jobs=jobs,
        retries=3,
        resume=True,
        confirm=None,
        console=console,
    )
