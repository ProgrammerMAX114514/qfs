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

"""Remote hash, plan, and reusable prepare/execute sync workflow."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from qfs.concurrency import TaskPool, memory_info, worker_limits
from qfs.control import TransferControl, _CpuSampler
from qfs.errors import (
    CancelledError,
    PlanError,
    RemoteError,
    UsageError,
)
from qfs.exclude import ExcludeRules
from qfs.fs import validate_root
from qfs.hashing import hash_root
from qfs.i18n import tr
from qfs.log import log_event
from qfs.terminal import sanitize_terminal_text
from qfs.models import Entry, EntryKind, HashSnapshot, Role
from qfs.net.client import (
    RemoteSession,
    remote_check_permission,
    remote_hash,
    remote_table_snapshot,
)
from qfs.net.execution_client import RemoteExecution
from qfs.net.permissions import RootMode
from qfs.net.uri import RemoteTarget, is_remote_uri, parse_remote_target
from qfs.output import Console
from qfs.pager import show_pager
from qfs.pathprofiles import default_profile_name, resolve_profile
from qfs.planner import (
    build_plan,
    format_conflict,
    plan_fingerprint,
)
from qfs.portable import from_hash_snapshot
from qfs.snapshot_store import load_plan_input, snapshot_warning_messages
from qfs.sync import (
    SyncOptions,
    SyncResult,
    _confirm_message,
    _human_size,
    _sample,
    apply_obstacles_plan,
    emit_plan,
    validate_sync_options,
)
from qfs.tables import load_snapshot
from qfs.ui import (
    BoardHashSink,
    HashProgressBoard,
    HashProgressBoardUI,
    TransferUI,
)


class _CancelBridge:
    """Event-like wrapper combining caller cancellation and an internal flag."""

    def __init__(self, external: threading.Event | None) -> None:
        self._external = external
        self._internal = threading.Event()

    def is_set(self) -> bool:
        if self._internal.is_set():
            return True
        return self._external is not None and self._external.is_set()

    def set(self) -> None:
        self._internal.set()


def _emit_remote_warnings(console: Console, header: dict[str, object]) -> None:
    warnings = header.get("warnings", [])
    if isinstance(warnings, list):
        for warning in warnings[:20]:
            console.message(
                tr("  警告：{message}").format(
                    message=sanitize_terminal_text(
                        str(warning), max_chars=1024
                    )
                )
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
    label = tr("哈希表·{role}").format(role=role.value)
    board = HashProgressBoard([role.value])
    board_ui = HashProgressBoardUI(board, console)
    sink = BoardHashSink(board, role.value, label)
    with RemoteSession(target) as session:
        remote_check_permission(session, target.alias, RootMode.RO)
        console.message(
            tr("正在远端计算 {role} 哈希表：{root}").format(
                role=role.value, root=str(target)
            )
        )
        board_ui.start()
        try:
            header = remote_hash(
                session,
                target,
                role,
                rules,
                rehash=rehash,
                jobs=jobs,
                progress=sink.apply_remote_progress,
            )
        finally:
            board_ui.stop()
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
    require_trusted_snapshot: bool = False,
    reject_expired_snapshot: bool = False,
) -> int:
    if is_remote_uri(src_arg):
        raise UsageError(tr("目前仅目标端支持远端 URI。"))
    src_loaded = load_plan_input(
        src_arg,
        Role.SRC,
        require_trusted=require_trusted_snapshot,
        reject_expired=reject_expired_snapshot,
    )
    prefix_lines: list[str] = []
    if src_loaded is not None:
        src_snapshot, _signed, src_record = src_loaded
        prefix_lines.extend(snapshot_warning_messages(src_record))
        prefix_lines.append(
            tr(
                "提示：使用导入快照进行离线规划；结果仅基于快照元数据，"
                "真正执行仍需连接目标端并核对基线。"
            )
        )
    else:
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
    plan_lines: list[str] = []
    emit_plan(plan_lines.append, plan, delete=delete, obstacles=[])
    if plan.conflicts:
        plan_lines.append(tr("存在路径类型冲突；完整同步会在写入前中止。"))
    lines = prefix_lines + plan_lines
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
                    ).format(
                        path=sanitize_terminal_text(conflict.rel_path)
                    )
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
    console: Console,
    plan: Any,
    obstacles: list[Any],
    *,
    delete: bool,
    no_quarantine: bool,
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
            id=sanitize_terminal_text(qid, max_chars=128)
        )
    return None


def _failure_texts(summary: dict[str, Any]) -> list[str]:
    failures = summary.get("failures")
    if not isinstance(failures, list):
        return []
    texts: list[str] = []
    for item in failures:
        code = item.get("code") if isinstance(item, dict) else str(item)
        detail = item.get("detail") if isinstance(item, dict) else ""
        code_text = sanitize_terminal_text(str(code), max_chars=128)
        if code_text == "delete_note":
            continue
        if code_text == "delete_failed":
            texts.append(
                tr("删除失败：{detail}").format(
                    detail=sanitize_terminal_text(str(detail), max_chars=512)
                )
            )
        elif code_text == "table_update_failed":
            texts.append(tr("远端更新目标哈希表失败。"))
        elif code_text == "quarantine_purge_failed":
            texts.append(tr("清理远端隔离区失败。"))
        else:
            texts.append(tr("远端错误：{code}").format(code=code_text))
    return texts


def _note_texts(summary: dict[str, Any]) -> list[str]:
    notes = summary.get("notes")
    if not isinstance(notes, list):
        return []
    texts: list[str] = []
    for note in notes:
        detail = note.get("detail") if isinstance(note, dict) else note
        if isinstance(detail, str) and detail:
            texts.append(sanitize_terminal_text(detail, max_chars=1024))
    return texts


@dataclass(slots=True)
class RemotePrepared:
    src: Path
    dst: str
    target: RemoteTarget
    rules: ExcludeRules
    options: SyncOptions
    src_snapshot: HashSnapshot
    dst_snapshot: HashSnapshot
    plan: Any
    obstacles: list[Any]
    validation_error: str | None
    baseline_digest: str
    plan_digest: str
    use_existing_tables: bool = False


def prepare_remote_sync(
    src_arg: str,
    dst_uri: str,
    rules: ExcludeRules,
    options: SyncOptions,
    *,
    use_existing_tables: bool = False,
    emit: Callable[[str], None] = print,
    hash_progress_factory: Callable[[str, Role], Any] | None = None,
    cancel_event: threading.Event | None = None,
) -> RemotePrepared:
    """Hash both sides locally and build the remote sync plan without writing."""
    if is_remote_uri(src_arg):
        raise UsageError(tr("目前仅目标端支持远端 URI。"))
    if options.rehash and use_existing_tables:
        raise UsageError(
            tr("--use-existing-tables 与 --rehash 不能同时使用。")
        )
    validate_sync_options(options)
    src = validate_root(src_arg)
    target = parse_remote_target(dst_uri)
    if options.dry_run:
        required = (
            RootMode.FULL
            if (options.delete or options.force or options.no_quarantine)
            else RootMode.RO
        )
    else:
        required = (
            RootMode.FULL
            if (options.delete or options.force or options.no_quarantine)
            else RootMode.RW
        )
    with RemoteSession(target) as session:
        remote_check_permission(session, target.alias, required)
        if use_existing_tables:
            emit(tr("使用已有哈希表（不重新扫描）；表可能已过期。"))
            src_snapshot = load_snapshot(
                src,
                Role.SRC,
                hint=tr("请先运行：qfs hash {root} --role {role}").format(
                    root=src, role=Role.SRC.value
                ),
            )
            dst_snapshot = remote_table_snapshot(session, target, Role.DST)
        else:
            emit(tr("[1/4] 扫描并计算源端哈希表……"))
            emit(tr("[2/4] 在远端计算目标端哈希表……"))
            src_progress = (
                hash_progress_factory(
                    tr("哈希表·{role}").format(role=Role.SRC.value),
                    Role.SRC,
                )
                if hash_progress_factory is not None
                else None
            )
            dst_progress = (
                hash_progress_factory(
                    tr("哈希表·{role}").format(role=Role.DST.value),
                    Role.DST,
                )
                if hash_progress_factory is not None
                else None
            )
            remote_header: dict[str, Any] | None = None
            remote_error: BaseException | None = None
            remote_done = threading.Event()
            cancel_bridge = _CancelBridge(cancel_event)

            def on_remote_progress(header: dict[str, Any]) -> None:
                handler = getattr(
                    dst_progress, "apply_remote_progress", None
                )
                if handler is not None:
                    try:
                        handler(header)
                    except Exception as exc:  # noqa: BLE001
                        log_event(
                            "warning",
                            "remote_sync",
                            "progress.callback_failed",
                            exc=exc,
                        )

            def run_remote_hash() -> None:
                nonlocal remote_header, remote_error
                try:
                    remote_header = remote_hash(
                        session,
                        target,
                        Role.DST,
                        rules,
                        rehash=options.rehash,
                        jobs=options.jobs,
                        progress=on_remote_progress,
                    )
                except Exception as exc:  # noqa: BLE001
                    remote_error = exc
                    cancel_bridge.set()
                finally:
                    remote_done.set()

            remote_thread = threading.Thread(
                target=run_remote_hash,
                name="qfs-remote-hash",
                daemon=True,
            )
            remote_thread.start()
            src_build: Any = None
            local_error: Exception | None = None
            try:
                src_build = hash_root(
                    src,
                    Role.SRC,
                    rules,
                    rehash=options.rehash,
                    jobs=options.jobs,
                    progress=src_progress,
                    cancel_event=cancel_bridge,  # type: ignore[arg-type]
                )
            except Exception as exc:  # noqa: BLE001
                local_error = exc

            if local_error is not None:
                if not remote_done.is_set():
                    try:
                        session.close()
                    except Exception as close_exc:  # noqa: BLE001
                        log_event(
                            "debug",
                            "remote_sync",
                            "session.close_failed",
                            exc=close_exc,
                        )
                    remote_thread.join(timeout=5.0)
                if isinstance(local_error, CancelledError):
                    externally_cancelled = (
                        cancel_event is not None
                        and cancel_event.is_set()
                    )
                    if remote_error is not None and not externally_cancelled:
                        raise remote_error
                raise local_error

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
                        message=sanitize_terminal_text(
                            warning, max_chars=1024
                        )
                    )
                )
            if len(src_build.warnings) > 20:
                emit(
                    tr("  警告：另有 {count} 条特殊项跳过记录").format(
                        count=len(src_build.warnings) - 20
                    )
                )

            while not remote_done.wait(0.1):
                if cancel_event is not None and cancel_event.is_set():
                    try:
                        session.close()
                    except Exception as close_exc:  # noqa: BLE001
                        log_event(
                            "debug",
                            "remote_sync",
                            "session.close_failed",
                            exc=close_exc,
                        )
                    remote_thread.join(timeout=5.0)
                    raise CancelledError(tr("已取消。"))
            if cancel_event is not None and cancel_event.is_set():
                raise CancelledError(tr("已取消。"))
            if remote_error is not None:
                raise remote_error
            if remote_header is None:
                raise RemoteError(tr("远端响应格式无效。"))
            header = remote_header
            emit(
                tr(
                    "  目标端：{entries} 个条目，复用 {hits}，重算 {hashed}，读取 {size}"
                ).format(
                    entries=header.get("entries", 0),
                    hits=header.get("cache_hits", 0),
                    hashed=header.get("hashed_files", 0),
                    size=_human_size(int(header.get("hashed_bytes", 0))),
                )
            )
            if header.get("warnings"):
                fake_console = _ListConsole(emit)
                _emit_remote_warnings(fake_console, header)
            src_snapshot = src_build.snapshot
            dst_snapshot = remote_table_snapshot(session, target, Role.DST)

    emit(tr("[3/4] 对比哈希表……"))
    profile = resolve_profile(dst_snapshot.profile or default_profile_name())
    plan, obstacles, validation_error = _client_plan(
        src_snapshot,
        dst_snapshot,
        delete=options.delete,
        force=options.force,
        profile=profile,
    )
    baseline_digest = from_hash_snapshot(dst_snapshot).content_digest.hex()
    fingerprint = plan_fingerprint(plan, obstacles)
    return RemotePrepared(
        src=src,
        dst=str(target),
        target=target,
        rules=rules,
        options=options,
        src_snapshot=src_snapshot,
        dst_snapshot=dst_snapshot,
        plan=plan,
        obstacles=obstacles,
        validation_error=validation_error,
        baseline_digest=baseline_digest,
        plan_digest=fingerprint,
        use_existing_tables=use_existing_tables,
    )


class _ListConsole:
    """Minimal console.message adapter for reusing warning output."""

    def __init__(self, emit: Callable[[str], None]) -> None:
        self._emit = emit

    def message(self, line: str) -> None:
        self._emit(line)


class _CancelFlag:
    """Event-like adaptor exposing TransferControl cancellation to TaskPool."""

    def __init__(self, control: TransferControl) -> None:
        self._control = control

    def is_set(self) -> bool:
        return self._control.cancelled


def execute_remote_prepared(
    prepared: RemotePrepared,
    *,
    emit: Callable[[str], None] = print,
    console: Console | None = None,
    transfer_observer: Callable[[TransferControl, Any], None] | None = None,
) -> SyncResult:
    """Open a fresh authenticated session and push a previously confirmed plan."""
    options = prepared.options
    plan = prepared.plan
    if prepared.validation_error is not None:
        raise PlanError(prepared.validation_error)
    if options.dry_run:
        emit(tr("干跑结束：未写入目标文件，未执行删除或隔离。"))
        return SyncResult(exit_code=0, dry_run=True)
    with RemoteSession(prepared.target) as session:
        execution = RemoteExecution.begin(
            session,
            target=prepared.target,
            src_root=prepared.src,
            rules=prepared.rules,
            options=SyncOptions(
                delete=options.delete,
                force=options.force,
                no_quarantine=options.no_quarantine,
                resume=options.resume,
            ),
            src_snapshot=prepared.src_snapshot,
            baseline_digest=prepared.baseline_digest,
            plan_digest=prepared.plan_digest,
            use_existing_tables=prepared.use_existing_tables,
        )
        try:
            return _run_remote_transfer(
                execution,
                plan,
                options=options,
                emit=emit,
                console=console,
                transfer_observer=transfer_observer,
            )
        finally:
            execution.close()


def _run_remote_transfer(
    execution: RemoteExecution,
    plan: Any,
    *,
    options: SyncOptions,
    emit: Callable[[str], None],
    console: Console | None,
    transfer_observer: Callable[[TransferControl, Any], None] | None,
) -> SyncResult:
    emit(tr("[4/4] 并行传输文件……"))
    emit(
        tr("  传输 {count} 个文件，共 {size}").format(
            count=len(plan.transfers),
            size=_human_size(plan.transfer_bytes),
        )
    )
    emit(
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
        dashboard: TransferUI | None = None
        if transfer_observer is None:
            if console is None:
                console = Console()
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
        if transfer_observer is not None:
            transfer_observer(control, plan)
        pool.start()
        control.start_monitor()
        if dashboard is not None:
            dashboard.start()
        stop_join = float(execution.dispatcher.limits.stop_join)
        cancel_flag = _CancelFlag(control)
        interrupted = False
        try:
            for item in plan.transfers:
                if control.cancelled:
                    break
                if not pool.put(item, cancel_event=cancel_flag):  # type: ignore[arg-type]
                    break
        except KeyboardInterrupt:
            interrupted = True
            control.request_cancel()
        finally:
            pool.finish_submission()
        grace_deadline: float | None = None
        while True:
            try:
                if pool.drain(timeout=0.05):
                    break
            except KeyboardInterrupt:
                interrupted = True
                control.request_cancel()
                # Interrupting again while waiting forces an immediate close.
                if grace_deadline is not None:
                    execution.cancel()
                    pool.abort()
                    pool.drain(timeout=stop_join)
                    break
            if not (interrupted or control.cancelled):
                grace_deadline = None
                continue
            if grace_deadline is None:
                grace_deadline = time.monotonic() + stop_join
            elif time.monotonic() >= grace_deadline:
                # Workers failed to unblock through cooperative checkpoints:
                # tear the connection down so stuck sends/waits wake up.
                execution.cancel()
                pool.abort()
                pool.drain(timeout=stop_join)
                break
        control.stop_monitor()
        if dashboard is not None:
            dashboard.stop()
        cancelled_now = interrupted or control.cancelled
        joined = pool.stop_workers(timeout=stop_join if cancelled_now else None)
        if not joined:
            pool.abort()
            execution.cancel()
            pool.stop_workers(timeout=stop_join)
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
        log_event(
            "warning",
            "remote_sync",
            "remote.sync.cancelled",
            alias=execution.alias if hasattr(execution, "alias") else None,
            transferred=transferred,
        )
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
            emit(tr("警告：{message}").format(message=failure))
        done = int(summary.get("transferred", transferred))
        emit(
            tr("  已完成传输 {done}/{total} 个文件，失败 {count} 个").format(
                done=done,
                total=len(plan.transfers),
                count=len(failures),
            )
        )
        for note in _note_texts(summary):
            emit(tr("说明：{message}").format(message=note))
        for text in _failure_texts(summary):
            emit(tr("警告：{message}").format(message=text))
        failures.extend(_failure_texts(summary))
        if options.delete and plan.deletions:
            emit(tr("因存在失败，本次跳过镜像删除。"))
        quarantine = _quarantine_message(summary)
        if quarantine:
            emit(quarantine)
        emit(
            tr("同步未完全成功；可修正问题后重新运行，续传进度已保留。")
        )
        return SyncResult(
            exit_code=1,
            transferred=done,
            failed=failures,
            deleted=0,
        )

    summary = execution.finish()
    for note in _note_texts(summary):
        emit(tr("说明：{message}").format(message=note))
    failure_texts = _failure_texts(summary)
    for text in failure_texts:
        emit(tr("警告：{message}").format(message=text))
    deleted = int(summary.get("deleted", 0))
    total_transferred = int(summary.get("transferred", transferred))
    if failure_texts or int(summary.get("exit_code", 0)) != 0:
        if options.delete and plan.deletions:
            emit(tr("因存在失败，本次跳过镜像删除。"))
        quarantine = _quarantine_message(summary)
        if quarantine:
            emit(quarantine)
        emit(
            tr(
                "同步结束：传输 {transferred} 个，删除 {deleted} 个，存在 {count} 个问题。"
            ).format(
                transferred=total_transferred,
                deleted=deleted,
                count=len(failure_texts) or 1,
            )
        )
        return SyncResult(
            exit_code=1,
            transferred=total_transferred,
            failed=failure_texts,
            deleted=deleted,
        )
    emit(
        tr(
            "同步完成：传输 {transferred} 个文件，删除 {deleted} 个项目，无变化 {noop} 个文件。"
        ).format(
            transferred=total_transferred,
            deleted=deleted,
            noop=plan.noop_files,
        )
    )
    return SyncResult(
        exit_code=0,
        transferred=total_transferred,
        deleted=deleted,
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
    board = HashProgressBoard(["src", "dst"])
    board_ui = HashProgressBoardUI(board, console)
    buffered: list[str] = []

    def emit(line: str) -> None:
        if board_ui.active:
            buffered.append(line)
        else:
            console.message(line)

    def flush_buffered() -> None:
        while buffered:
            console.message(buffered.pop(0))

    def progress_factory(label: str, role: Role) -> BoardHashSink:
        board_ui.start()
        return BoardHashSink(board, role.value, label)

    try:
        prepared = prepare_remote_sync(
            src_arg,
            dst_uri,
            rules,
            options,
            use_existing_tables=use_existing_tables,
            emit=emit,
            hash_progress_factory=progress_factory,
        )
    finally:
        board_ui.stop()
        flush_buffered()
    _emit_plan_lines(
        console,
        prepared.plan,
        prepared.obstacles,
        delete=delete,
        no_quarantine=no_quarantine,
    )
    if prepared.validation_error is not None:
        console.error(prepared.validation_error)
        return 2
    if dry_run:
        if delete and prepared.plan.deletions:
            console.message(tr("预期删除确认信息："))
            console.message(
                _confirm_message(
                    prepared.plan,
                    prepared.obstacles,
                    no_quarantine=no_quarantine,
                )
            )
        console.message(tr("干跑结束：未写入目标文件，未执行删除或隔离。"))
        return 0
    needs_delete = bool(prepared.plan.deletions or prepared.obstacles)
    if needs_delete and not yes:
        if confirm is None:
            raise PlanError(
                tr("此操作需要删除确认；非交互环境请显式加 --yes。")
            )
        if not confirm(
            _confirm_message(
                prepared.plan,
                prepared.obstacles,
                no_quarantine=no_quarantine,
            )
        ):
            log_event(
                "info",
                "remote_sync",
                "remote.delete.cancelled",
            )
            raise CancelledError(tr("已取消删除；未修改目标。"))
    result = execute_remote_prepared(
        prepared,
        emit=console.message,
        console=console,
    )
    log_event(
        "info",
        "remote_sync",
        "remote.sync.finished",
        exit_code=result.exit_code,
        transferred=result.transferred,
        deleted=result.deleted,
    )
    return result.exit_code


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
