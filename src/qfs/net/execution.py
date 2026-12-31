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

"""Agent-side execution session: receive, verify, commit, and delete."""

from __future__ import annotations

import os
import threading
import time
import uuid
from contextlib import nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from qfs.agent_config import AgentConfig, ResolvedTarget, resolve_target
from qfs.errors import (
    CancelledError,
    LockError,
    PlanError,
    PortableError,
    ProtocolError,
    QfsError,
    RemoteError,
    RootError,
    TableError,
    TableVersionError,
    TransferError,
    UsageError,
)
from qfs.execution_store import (
    ExecutionRecord,
    clear_unfinished_records,
    unfinished_records,
)
from qfs.exclude import ExcludeRules
from qfs.fs import (
    _stat_is_reparse,
    api_path,
    free_space,
    locked_roots,
)
from qfs.i18n import tr
from qfs.log import log_event
from qfs.models import Entry, EntryKind, HashSnapshot, Role, TransferItem
from qfs.net.permissions import RootMode, mode_allows
from qfs.net.protocol import FrameType, pack_envelope, unpack_envelope
from qfs.net.transport import MessageTransport
from qfs.pathprofiles import MAX_REL_PATH_BYTES, default_profile
from qfs.planner import plan_fingerprint
from qfs.portable import decode_snapshot, from_hash_snapshot, to_hash_snapshot
from qfs.sink import (
    CHECKPOINT_BYTES,
    CHECKPOINT_SECONDS,
    COPY_CHUNK,
    DigestMismatchError,
    LocalFileSink,
    PrefixValidationError,
    cleanup_orphan_partials,
    job_key_for,
    saved_bytes_for_item,
)
from qfs.sync import (
    _confirm_message,  # noqa: F401  (re-exported for client message parity)
    _create_directories,
    _delete_extras,
    _delete_obstacles,
    _human_size,
    _obstacle_keys,
    _purge_tree,
    _quarantine_obstacles,
    finalize_plan,
    merge_mkdir_lists,
    validate_sync_options,
)
from qfs.sync import SyncOptions
from qfs.tables import load_snapshot, table_exists, update_snapshot_entries

_INITIAL_CREDIT = CHECKPOINT_BYTES
_MAX_STREAMS = 64


def _require_mode(
    config: AgentConfig, alias: str, required: RootMode
) -> RootMode:
    root = config.root(alias)
    if root is None:
        raise RemoteError(
            tr("远端不存在根别名：{alias}").format(alias=alias),
            code="root_not_found",
            args={"alias": alias},
        )
    if not mode_allows(root.mode, required):
        raise RemoteError(
            tr("远端根“{root}”权限不足：需要 {required} 权限。").format(
                root=alias, required=required.value
            ),
            code="permission_denied",
            args={"root": alias, "required": required.value},
        )
    return root.mode


def _entry_to_wire(entry: Entry) -> dict[str, Any]:
    return {
        "rel_path": entry.rel_path,
        "path_key": entry.path_key,
        "kind": entry.kind.value,
        "size": entry.size,
        "mtime_ns": entry.mtime_ns,
        "digest": entry.digest.hex() if entry.digest is not None else "",
        "ctime_ns": entry.ctime_ns,
        "file_id": entry.file_id,
    }


def _require_str(params: dict[str, Any], key: str, *, max_len: int = 4096) -> str:
    value = params.get(key)
    if not isinstance(value, str) or len(value) > max_len:
        raise RemoteError(tr("远端请求格式无效。"), code="invalid_request")
    return value


def _optional_str(
    params: dict[str, Any], key: str, *, default: str = "", max_len: int = 4096
) -> str:
    if key not in params or params[key] is None:
        return default
    return _require_str(params, key, max_len=max_len)


def _require_bool(params: dict[str, Any], key: str, *, default: bool) -> bool:
    if key not in params:
        return default
    value = params.get(key)
    if not isinstance(value, bool):
        raise RemoteError(tr("远端请求格式无效。"), code="invalid_request")
    return value


def _normalize_entry(entry: Entry, profile: object) -> Entry:
    return Entry(
        rel_path=entry.rel_path,
        path_key=profile.key(entry.rel_path),  # type: ignore[attr-defined]
        kind=entry.kind,
        size=entry.size,
        mtime_ns=entry.mtime_ns,
        digest=entry.digest,
        ctime_ns=entry.ctime_ns,
        file_id=entry.file_id,
    )


@dataclass(slots=True)
class _Upload:
    stream_id: int
    job_key: str
    item: TransferItem
    sink: LocalFileSink
    sent: int
    ungranted: int = 0
    started_ns: int = field(default_factory=time.time_ns)


class AgentExecution:
    """Holds the root lock and state for one remote sync execution."""

    def __init__(
        self,
        server: Any,
        *,
        client_id: str,
        alias: str,
        subpath: str,
        resolved: ResolvedTarget,
        rules: ExcludeRules,
        options: SyncOptions,
        use_existing_tables: bool,
        src_snapshot: HashSnapshot,
        dst_snapshot: HashSnapshot,
        plan: Any,
        obstacles: list[Any],
        fingerprint: str,
        exec_id: str,
        record: ExecutionRecord,
        cancel_event: threading.Event | None = None,
    ) -> None:
        self.server = server
        self.client_id = client_id
        self.alias = alias
        self.subpath = subpath
        self.resolved = resolved
        self.root = resolved.target_dir
        self.rules = rules
        self.options = options
        self.use_existing_tables = use_existing_tables
        self.src_snapshot = src_snapshot
        self.dst_snapshot = dst_snapshot
        self.plan = plan
        self.obstacles = obstacles
        self.fingerprint = fingerprint
        self.exec_id = exec_id
        self.record = record
        self.cancel_event = cancel_event
        self.profile = default_profile()
        self.transport: MessageTransport | None = None
        self.lock_context: Any = None
        self._closed = False
        self._finished = False
        self._active: dict[int, _Upload] = {}
        self._by_job: dict[str, TransferItem] = {}
        self._finished_jobs: set[str] = set()
        self.upserts: list[Entry] = []
        self.quarantine_remove_keys: set[str] = set()
        self.run_dir: Path | None = None
        self.quarantine_id: str | None = None
        self.transferred = 0
        self.deleted = 0
        self.bytes_received = 0
        self.failures: list[dict[str, str]] = []
        self.notes: list[dict[str, str]] = []
        self.created_ns = time.time_ns()
        self.checkpoint_bytes = max(
            1,
            int(server.checkpoint_bytes or CHECKPOINT_BYTES),
        )
        self.checkpoint_seconds = float(
            server.checkpoint_seconds
            if server.checkpoint_seconds is not None
            else CHECKPOINT_SECONDS
        )
        self.initial_credit = self.checkpoint_bytes
        self.max_streams = max(1, int(getattr(server, "max_streams", _MAX_STREAMS)))

    # ---- begin ---------------------------------------------------------

    @classmethod
    def begin(
        cls,
        server: Any,
        *,
        client_id: str,
        params: dict[str, Any],
        body: bytes,
        cancel_event: threading.Event | None = None,
    ) -> "AgentExecution":
        server.trusted.verify(client_id)
        alias = _require_str(params, "alias", max_len=128)
        subpath = _optional_str(params, "subpath", max_len=MAX_REL_PATH_BYTES)
        raw_options = params.get("options")
        if not isinstance(raw_options, dict):
            raise RemoteError(tr("远端请求格式无效。"), code="invalid_request")
        options = SyncOptions(
            delete=_require_bool(raw_options, "delete", default=False),
            force=_require_bool(raw_options, "force", default=False),
            no_quarantine=_require_bool(raw_options, "no_quarantine", default=False),
            resume=_require_bool(raw_options, "resume", default=True),
        )
        use_existing = _require_bool(params, "use_existing_tables", default=False)
        baseline_digest = _require_str(params, "baseline_digest", max_len=128)
        expected_fingerprint = _require_str(params, "plan_digest", max_len=128)
        try:
            validate_sync_options(options)
        except UsageError as exc:
            raise RemoteError(str(exc), code="invalid_request") from exc

        required = (
            RootMode.FULL
            if (options.delete or options.force or options.no_quarantine)
            else RootMode.RW
        )
        _require_mode(server.config, alias, required)
        resolved = resolve_target(server.config, alias, subpath)
        if not body:
            raise RemoteError(tr("远端请求格式无效。"), code="invalid_request")
        try:
            portable_src = decode_snapshot(body)
            if portable_src.role is not Role.SRC:
                raise RemoteError(tr("远端请求格式无效。"), code="invalid_request")
            src_snapshot = to_hash_snapshot(portable_src)
        except PortableError as exc:
            raise RemoteError(tr("远端请求格式无效。"), code="invalid_request") from exc
        rules = ExcludeRules(src_snapshot.rules)

        try:
            lock_context = locked_roots([resolved.target_dir])
            lock_context.__enter__()
        except LockError as exc:
            raise RemoteError(
                tr("远端目标正被其他操作占用：{root}").format(root=alias),
                code="lock_busy",
                args={"root": alias},
            ) from exc
        try:
            if not table_exists(resolved.target_dir, Role.DST):
                raise RemoteError(
                    tr("远端缺少 {role} 角色哈希表。").format(role=Role.DST.value),
                    code="missing_table",
                    args={"role": Role.DST.value},
                )
            try:
                dst_snapshot = load_snapshot(resolved.target_dir, Role.DST)
            except TableVersionError as exc:
                raise RemoteError(
                    tr("远端哈希表版本过旧，请先运行 qfs hash 重新建表。"),
                    code="table_rebuild_required",
                ) from exc
            except TableError as exc:
                raise RemoteError(
                    tr("远端哈希表读取失败。"), code="table_error"
                ) from exc
            portable_dst = from_hash_snapshot(dst_snapshot)
            if portable_dst.content_digest.hex() != baseline_digest:
                raise RemoteError(
                    tr("目标端哈希表在规划后发生变化，请重新运行。"),
                    code="stale_plan",
                )
            if use_existing and unfinished_records(resolved.target_dir) > 0:
                raise RemoteError(
                    tr(
                        "目标端存在未完成或失败的历史执行记录；"
                        "请重新哈希后再执行，不能复用旧表。"
                    ),
                    code="unfinished_execution",
                )
            try:
                plan, obstacles, validation_error = finalize_plan(
                    resolved.target_dir,
                    rules,
                    src_snapshot,
                    dst_snapshot,
                    options,
                )
            except PlanError as exc:
                raise RemoteError(
                    str(exc), code="invalid_path"
                ) from exc
            if validation_error is not None:
                raise RemoteError(
                    tr("远端拒绝执行计划：存在未解决的路径类型冲突或无法安全移除的障碍。"),
                    code="plan_invalid",
                )
            fingerprint = plan_fingerprint(plan, obstacles)
            if fingerprint != expected_fingerprint:
                raise RemoteError(
                    tr("远端重新生成的计划与发送端计划不一致，请重新运行。"),
                    code="plan_mismatch",
                )
            saved = 0
            if options.resume:
                for item in plan.transfers:
                    saved += saved_bytes_for_item(resolved.target_dir, item)
            needed = max(0, plan.transfer_bytes - saved)
            if needed > 0 and needed > free_space(resolved.target_dir):
                raise RemoteError(
                    tr("远端目标可用空间不足：至少还需 {size}。").format(
                        size=_human_size(needed)
                    ),
                    code="insufficient_space",
                    args={"size": _human_size(needed)},
                )

            try:
                server.audit.write(
                    operation="exec_begin",
                    result="started",
                    device=client_id,
                    alias=alias,
                    subpath=subpath,
                    plan_digest=fingerprint,
                )
            except OSError as exc:
                log_event(
                    "error",
                    "net.execution",
                    "audit.write_failed",
                    client_id=client_id,
                    alias=alias,
                    op="exec_begin",
                    exc=exc,
                )
                raise RemoteError(
                    tr("无法写入审计日志，已拒绝执行。"), code="audit_failed"
                ) from exc

            if not use_existing:
                clear_unfinished_records(resolved.target_dir)
            exec_id = uuid.uuid4().hex[:16]
            record = ExecutionRecord(
                resolved.target_dir,
                exec_id,
                plan_digest=fingerprint,
                baseline_digest=baseline_digest,
            )
            execution = cls(
                server,
                client_id=client_id,
                alias=alias,
                subpath=subpath,
                resolved=resolved,
                rules=rules,
                options=options,
                use_existing_tables=use_existing,
                src_snapshot=src_snapshot,
                dst_snapshot=dst_snapshot,
                plan=plan,
                obstacles=obstacles,
                fingerprint=fingerprint,
                exec_id=exec_id,
                record=record,
                cancel_event=cancel_event,
            )
            execution.lock_context = lock_context
            try:
                execution._prepare()
            except BaseException as exc:
                log_event(
                    "warning",
                    "net.execution",
                    "exec.prepare_failed",
                    exec_id=exec_id,
                    client_id=client_id,
                    alias=alias,
                    exc=exc,
                )
                execution.abort_silent()
                execution.close()
                raise
            log_event(
                "info",
                "net.execution",
                "exec.started",
                exec_id=exec_id,
                client_id=client_id,
                alias=alias,
                subpath=subpath,
                transfers=len(plan.transfers),
                deletions=len(plan.deletions),
                obstacles=len(obstacles),
            )
            return execution
        except BaseException:
            if not locals().get("execution", None):
                try:
                    lock_context.__exit__(None, None, None)
                except (OSError, QfsError, RuntimeError) as lock_exc:
                    log_event(
                        "debug",
                        "net.execution",
                        "lock.release_failed",
                        exc=lock_exc,
                    )
            raise

    def _prepare(self) -> None:
        self._check_cancelled()
        for item in self.plan.transfers:
            self._by_job[job_key_for(item.entry)] = item
        active_keys = set(self._by_job)
        cleanup_orphan_partials(
            self.root, active_keys, cancel_event=self.cancel_event
        )

        if self.obstacles:
            if self.options.no_quarantine:
                _delete_obstacles(
                    self.root,
                    self.dst_snapshot,
                    self.obstacles,
                    cancel_event=self.cancel_event,
                )
            else:
                self.run_dir, _records = _quarantine_obstacles(
                    self.root,
                    self.dst_snapshot,
                    self.obstacles,
                    cancel_event=self.cancel_event,
                )
                self.quarantine_id = (
                    self.run_dir.name if self.run_dir is not None else None
                )
            self.quarantine_remove_keys = _obstacle_keys(
                self.dst_snapshot, self.obstacles
            )

        entries = merge_mkdir_lists(
            self.plan, self.src_snapshot, self.obstacles
        )
        normalized = [
            _normalize_entry(entry, self.profile) for entry in entries
        ]
        try:
            created = _create_directories(self.root, normalized)
        except QfsError as exc:
            self._record_result("failed")
            raise RemoteError(
                tr("远端无法创建目标目录。"), code="create_dir_failed"
            ) from exc
        self.upserts = list(created)
        self.record.set_meta(
            {
                "transfers": str(len(self.plan.transfers)),
                "quarantine_id": self.quarantine_id or "",
            }
        )

    def _cancelled(self) -> bool:
        event = self.cancel_event
        return event is not None and event.is_set()

    def _check_cancelled(self) -> None:
        if self._cancelled():
            raise RemoteError(tr("已取消。"), code="cancelled")

    def _require_trusted(self) -> None:
        """Refuse sensitive execution checkpoints after revocation."""
        self.server.trusted.verify(self.client_id)

    # ---- per-stream protocol -------------------------------------------

    def send_response(
        self, stream_id: int, header: dict[str, Any], body: bytes = b""
    ) -> None:
        if self.transport is None:
            raise RemoteError(tr("远端连接已关闭。"))
        self.transport.send_message(
            FrameType.RESPONSE, stream_id, pack_envelope(header, body)
        )

    def send_error(
        self, stream_id: int, code: str, args: dict[str, Any] | None = None
    ) -> None:
        try:
            self.send_response(
                stream_id,
                {"ok": False, "error": {"code": code, "args": args or {}}},
            )
        except RemoteError:
            pass

    def send_credit(self, stream_id: int, committed: int, amount: int) -> None:
        if self.transport is None:
            return
        self.transport.send_message(
            FrameType.CONTROL,
            stream_id,
            pack_envelope(
                {
                    "type": "credit",
                    "committed": int(committed),
                    "bytes": int(amount),
                }
            ),
        )

    def begin_stream(self, stream_id: int, params: dict[str, Any]) -> dict[str, Any]:
        self._check_cancelled()
        if stream_id in self._active:
            raise RemoteError(tr("远端请求格式无效。"), code="invalid_request")
        if len(self._active) >= self.max_streams:
            raise RemoteError(
                tr("远端并发上传流过多，请稍后重试。"),
                code="too_many_streams",
            )
        job_key = _require_str(params, "job_key", max_len=128)
        item = self._by_job.get(job_key)
        if item is None:
            raise RemoteError(
                tr("远端计划中不存在该传输项。"), code="invalid_job"
            )
        if job_key in self._finished_jobs:
            raise RemoteError(
                tr("远端该文件已完成，不能重复上传。"), code="invalid_job"
            )
        if any(state.job_key == job_key for state in self._active.values()):
            raise RemoteError(
                tr("远端该文件正在上传。"), code="invalid_job"
            )
        entry = item.entry
        expected = {
            "rel_path": entry.rel_path,
            "digest": entry.digest.hex() if entry.digest is not None else "",
            "size": entry.size,
            "mtime_ns": entry.mtime_ns,
            "overwrite": bool(item.overwrite),
            "target_rel_path": item.target_rel_path or entry.rel_path,
        }
        for name, value in expected.items():
            if params.get(name) != value:
                raise RemoteError(
                    tr("传输项与已确认的计划不一致。"), code="invalid_job"
                )
        try:
            sink = LocalFileSink(
                self.root,
                item,
                resume=self.options.resume,
                checkpoint_bytes=self.checkpoint_bytes,
                checkpoint_seconds=self.checkpoint_seconds,
            )
            try:
                committed = sink.prepare()
            except PrefixValidationError:
                sink.discard()
                sink = LocalFileSink(
                    self.root,
                    item,
                    resume=False,
                    checkpoint_bytes=self.checkpoint_bytes,
                    checkpoint_seconds=self.checkpoint_seconds,
                )
                committed = sink.prepare()
        except (TransferError, OSError, RootError) as exc:
            raise RemoteError(
                tr("远端无法准备接收文件。"), code="receive_prepare_failed"
            ) from exc
        self._active[stream_id] = _Upload(
            stream_id=stream_id,
            job_key=job_key,
            item=item,
            sink=sink,
            sent=committed,
        )
        return {
            "offset": committed,
            "credit": self.initial_credit,
            "size": entry.size,
        }

    def on_data(self, stream_id: int, payload: bytes) -> None:
        self._check_cancelled()
        state = self._active.get(stream_id)
        if state is None:
            return
        entry = state.item.entry
        if state.sent + len(payload) > int(entry.size or 0):
            self._fail_stream(state, "size_mismatch")
            return
        try:
            if payload:
                state.sink.write_chunk(payload)
                state.sent += len(payload)
                state.ungranted += len(payload)
                self.bytes_received += len(payload)
            if state.sink.maybe_checkpoint():
                amount = state.ungranted
                state.ungranted = 0
                if amount > 0:
                    self.send_credit(
                        stream_id, state.sink.committed, amount
                    )
        except RemoteError:
            raise
        except Exception as exc:
            log_event(
                "warning",
                "net.execution",
                "file.write_failed",
                exec_id=self.exec_id,
                client_id=self.client_id,
                stream_id=stream_id,
                rel_path=entry.rel_path,
                exc=exc,
            )
            self._fail_stream(state, "write_failed")

    def _fail_stream(self, state: _Upload, code: str) -> None:
        self._active.pop(state.stream_id, None)
        log_event(
            "warning",
            "net.execution",
            "file.stream_failed",
            exec_id=self.exec_id,
            client_id=self.client_id,
            stream_id=state.stream_id,
            rel_path=state.item.entry.rel_path,
            error_code=code,
        )
        try:
            state.sink.abort()
        except (OSError, QfsError) as exc:
            log_event(
                "debug",
                "net.execution",
                "file.abort_failed",
                exec_id=self.exec_id,
                stream_id=state.stream_id,
                exc=exc,
            )
        self.send_error(state.stream_id, code)

    def end_stream(self, stream_id: int, params: dict[str, Any]) -> dict[str, Any]:
        self._check_cancelled()
        state = self._active.get(stream_id)
        if state is None:
            raise RemoteError(tr("远端没有对应的上传流。"), code="invalid_job")
        entry = state.item.entry
        if state.sent != int(entry.size or 0):
            self._fail_stream(state, "size_mismatch")
            raise RemoteError(tr("远端上传数据长度不完整。"), code="size_mismatch")
        self._check_cancelled()
        self._require_trusted()
        try:
            result = state.sink.finish()
        except DigestMismatchError as exc:
            log_event(
                "warning",
                "net.execution",
                "file.commit_failed",
                exec_id=self.exec_id,
                client_id=self.client_id,
                stream_id=stream_id,
                rel_path=entry.rel_path,
                error_code="digest_mismatch",
                exc=exc,
            )
            self._active.pop(stream_id, None)
            raise RemoteError(
                tr("远端校验 BLAKE3 摘要不一致。"), code="digest_mismatch"
            ) from exc
        except (OSError, QfsError) as exc:
            log_event(
                "warning",
                "net.execution",
                "file.commit_failed",
                exec_id=self.exec_id,
                client_id=self.client_id,
                stream_id=stream_id,
                rel_path=entry.rel_path,
                error_code="commit_failed",
                exc=exc,
            )
            self._fail_stream(state, "commit_failed")
            raise RemoteError(
                tr("远端无法提交目标文件。"), code="commit_failed"
            ) from exc
        self._active.pop(stream_id, None)
        state.sink.abort()
        self.upserts.append(result)
        self._finished_jobs.add(state.job_key)
        self.record.add_completed(state.job_key, result)
        self.transferred += 1
        log_event(
            "debug",
            "net.execution",
            "file.committed",
            exec_id=self.exec_id,
            client_id=self.client_id,
            stream_id=stream_id,
            rel_path=entry.rel_path,
            size=entry.size,
        )
        return {"entry": _entry_to_wire(result)}

    def cancel_stream(self, stream_id: int) -> None:
        state = self._active.pop(stream_id, None)
        if state is not None:
            log_event(
                "info",
                "net.execution",
                "file.cancelled",
                exec_id=getattr(self, "exec_id", None),
                client_id=getattr(self, "client_id", None),
                stream_id=stream_id,
            )
            try:
                state.sink.abort()
            except (OSError, QfsError) as exc:
                log_event(
                    "debug",
                    "net.execution",
                    "file.abort_failed",
                    exec_id=self.exec_id,
                    client_id=self.client_id,
                    stream_id=stream_id,
                    exc=exc,
                )

    # ---- finalization ---------------------------------------------------

    def _record_result(self, status: str) -> dict[str, Any]:
        if status == "completed":
            # Re-check before any table update, deletion, or cleanup.
            self._require_trusted()
        if self._finished:
            return self._summary_dict()
        self._finished = True
        for state in list(self._active.values()):
            try:
                state.sink.abort()
            except (OSError, QfsError) as exc:
                log_event(
                    "debug",
                    "net.execution",
                    "file.abort_failed",
                    exec_id=self.exec_id,
                    client_id=self.client_id,
                    stream_id=state.stream_id,
                    exc=exc,
                )
        self._active.clear()
        audit_ok = True
        try:
            self.server.audit.write(
                operation="exec_finish",
                result="started",
                device=self.client_id,
                alias=self.alias,
                subpath=self.subpath,
                bytes_transferred=self.bytes_received,
                plan_digest=self.fingerprint,
                quarantine_id=self.quarantine_id,
            )
        except OSError as exc:
            audit_ok = False
            self.failures.append({"code": "audit_failed"})
            log_event(
                "error",
                "net.execution",
                "audit.write_failed",
                exec_id=self.exec_id,
                client_id=self.client_id,
                alias=self.alias,
                op="exec_finish",
                exc=exc,
            )
        if not audit_ok:
            self._set_failure_status(
                "failed" if status == "completed" else "interrupted"
            )
            summary = self._summary_dict()
            summary["exit_code"] = 1
            return summary
        table_error = False
        try:
            if self.upserts or self.quarantine_remove_keys:
                update_snapshot_entries(
                    self.root,
                    Role.DST,
                    upserts=self.upserts,
                    delete_path_keys=self.quarantine_remove_keys,
                )
        except QfsError as exc:
            log_event(
                "error",
                "net.execution",
                "exec.table_update_failed",
                exec_id=self.exec_id,
                client_id=self.client_id,
                alias=self.alias,
                exc=exc,
            )
            self.failures.append({"code": "table_update_failed"})
            table_error = True
        if status == "completed" and not self.failures and not table_error:
            cancelled = self._cancelled()
            if cancelled:
                self.failures.append(
                    {"code": "delete_failed", "detail": tr("已取消。")}
                )
            elif self.options.delete and self.plan.deletions:
                try:
                    (
                        removed_keys,
                        delete_failures,
                        deleted_count,
                        notes,
                    ) = _delete_extras(
                        self.root,
                        self.plan,
                        cancel_event=self.cancel_event,
                    )
                except CancelledError:
                    self.failures.append(
                        {"code": "delete_failed", "detail": tr("已取消。")}
                    )
                    removed_keys = []
                    delete_failures = []
                    deleted_count = 0
                    notes = []
                self.deleted = deleted_count
                for note in notes:
                    self.notes.append({"code": "delete_note", "detail": note})
                for failure in delete_failures:
                    self.failures.append(
                        {"code": "delete_failed", "detail": failure}
                    )
                if removed_keys:
                    try:
                        update_snapshot_entries(
                            self.root,
                            Role.DST,
                            delete_path_keys=removed_keys,
                        )
                    except QfsError:
                        self.failures.append({"code": "table_update_failed"})
        if status == "completed" and not self.failures and table_error is False:
            if self.run_dir is not None:
                try:
                    _purge_tree(
                        self.run_dir, cancel_event=self.cancel_event
                    )
                except CancelledError:
                    self.failures.append({"code": "quarantine_purge_failed"})
                except OSError:
                    self.failures.append({"code": "quarantine_purge_failed"})
            if not self.failures:
                self.record.remove()
            else:
                self._set_failure_status("failed")
        else:
            self._set_failure_status("failed" if self.failures else "interrupted")
        summary = self._summary_dict()
        summary["exit_code"] = 0 if status == "completed" and not self.failures else 1
        self._audit_finish(summary)
        log_event(
            "info" if summary["exit_code"] == 0 else "warning",
            "net.execution",
            "exec.finished",
            exec_id=self.exec_id,
            client_id=self.client_id,
            alias=self.alias,
            result=status if summary["exit_code"] == 0 else "failed",
            transferred=self.transferred,
            deleted=self.deleted,
            failures=len(self.failures),
            bytes_received=self.bytes_received,
        )
        return summary

    def _set_failure_status(self, status: str) -> None:
        self.record.maybe_flush(force=True)
        self.record.set_meta(
            {
                "status": status,
                "transferred": str(self.transferred),
                "deleted": str(self.deleted),
                "quarantine_id": self.quarantine_id or "",
            }
        )

    def _summary_dict(self) -> dict[str, Any]:
        return {
            "exec_id": self.exec_id,
            "transferred": self.transferred,
            "deleted": self.deleted,
            "bytes_received": self.bytes_received,
            "failures": list(self.failures),
            "notes": list(self.notes),
            "quarantine_id": self.quarantine_id,
            "exit_code": 0 if not self.failures else 1,
        }

    def _audit_finish(self, summary: dict[str, Any]) -> None:
        try:
            self.server.audit.write(
                operation="exec_finish",
                result="ok" if summary.get("exit_code") == 0 else "error",
                device=self.client_id,
                alias=self.alias,
                subpath=self.subpath,
                bytes_transferred=self.bytes_received,
                plan_digest=self.fingerprint,
                quarantine_id=self.quarantine_id,
                error_code=(
                    self.failures[0]["code"] if self.failures else None
                ),
            )
        except OSError as exc:
            log_event(
                "error",
                "net.execution",
                "audit.write_failed",
                exec_id=self.exec_id,
                client_id=self.client_id,
                alias=self.alias,
                op="exec_finish",
                exc=exc,
            )

    def finish(self) -> dict[str, Any]:
        return self._record_result("completed")

    def abort(self) -> dict[str, Any]:
        return self._record_result("interrupted")

    def abort_silent(self) -> None:
        try:
            if not self._finished:
                self._record_result("interrupted")
        except (QfsError, OSError) as exc:
            log_event(
                "debug",
                "net.execution",
                "exec.abort_silent_failed",
                exec_id=self.exec_id,
                client_id=self.client_id,
                exc=exc,
            )

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if not self._finished:
            self.abort_silent()
        try:
            self.record.close()
        except (QfsError, OSError) as exc:
            log_event(
                "debug",
                "net.execution",
                "record.close_failed",
                exec_id=self.exec_id,
                exc=exc,
            )
        context = self.lock_context
        self.lock_context = None
        if context is not None:
            try:
                context.__exit__(None, None, None)
            except (QfsError, OSError, RuntimeError) as exc:
                log_event(
                    "debug",
                    "net.execution",
                    "lock.release_failed",
                    exec_id=self.exec_id,
                    exc=exc,
                )

    def safe_state(self) -> dict[str, Any]:
        return {
            "exec_id": self.exec_id,
            "plan_digest": self.fingerprint,
            "transfers": len(self.plan.transfers),
            "obstacles": len(self.obstacles),
            "deletions": len(self.plan.deletions),
        }


def serve_execution(
    server: Any,
    transport: MessageTransport,
    execution: AgentExecution,
    *,
    record: Any = None,
) -> None:
    """Serve file streams on a dedicated execution connection."""
    execution.transport = transport
    if record is not None:
        execution.cancel_event = record.cancel_event
    activity = (
        (lambda: server._registry.touch(record))
        if record is not None
        else None
    )
    try:
        while True:
            if execution._cancelled():
                break
            message = transport.recv_message(on_activity=activity)
            if record is not None:
                server._registry.touch(record)
            busy = (
                server._registry.busy(record)
                if record is not None
                else nullcontext()
            )
            with busy:
                if message.ftype is FrameType.DATA:
                    execution.on_data(message.stream_id, message.payload)
                    continue
                if message.ftype is FrameType.CANCEL:
                    execution.cancel_stream(message.stream_id)
                    continue
                if message.ftype is not FrameType.REQUEST:
                    continue
                try:
                    header, body = unpack_envelope(message.payload)
                except ProtocolError:
                    execution.send_error(message.stream_id, "invalid_request")
                    continue
                if body:
                    execution.send_error(message.stream_id, "invalid_request")
                    continue
                op = header.get("op")
                params = header.get("params")
                if not isinstance(op, str) or not isinstance(params, dict):
                    execution.send_error(message.stream_id, "invalid_request")
                    continue
                try:
                    if op == "file_begin":
                        response = execution.begin_stream(
                            message.stream_id, params
                        )
                        execution.send_response(
                            message.stream_id, {"ok": True, **response}
                        )
                    elif op == "file_end":
                        response = execution.end_stream(
                            message.stream_id, params
                        )
                        execution.send_response(
                            message.stream_id, {"ok": True, **response}
                        )
                    elif op == "exec_finish":
                        summary = execution.finish()
                        execution.send_response(
                            message.stream_id,
                            {"ok": True, "summary": summary},
                        )
                        return
                    elif op == "exec_abort":
                        summary = execution.abort()
                        execution.send_response(
                            message.stream_id,
                            {"ok": True, "summary": summary},
                        )
                        return
                    else:
                        execution.send_error(
                            message.stream_id, "unknown_operation"
                        )
                except RemoteError as exc:
                    log_event(
                        "warning",
                        "net.execution",
                        "exec.request_failed",
                        exec_id=execution.exec_id,
                        client_id=execution.client_id,
                        op=op,
                        error_code=exc.code or "internal_error",
                        exc=exc,
                    )
                    execution.send_error(
                        message.stream_id,
                        exc.code or "internal_error",
                        exc.args_data,
                    )
                    if exc.code in ("unpaired", "trust_error"):
                        return
                except LockError as exc:
                    log_event(
                        "warning",
                        "net.execution",
                        "exec.request_failed",
                        exec_id=execution.exec_id,
                        client_id=execution.client_id,
                        op=op,
                        error_code="lock_busy",
                        exc=exc,
                    )
                    execution.send_error(
                        message.stream_id,
                        "lock_busy",
                        {"root": execution.alias},
                    )
                except TableError as exc:
                    log_event(
                        "warning",
                        "net.execution",
                        "exec.request_failed",
                        exec_id=execution.exec_id,
                        client_id=execution.client_id,
                        op=op,
                        error_code="table_error",
                        exc=exc,
                    )
                    execution.send_error(message.stream_id, "table_error")
                except Exception as exc:
                    log_event(
                        "error",
                        "net.execution",
                        "exec.request_failed",
                        exec_id=execution.exec_id,
                        client_id=execution.client_id,
                        op=op,
                        error_code="internal_error",
                        exc=exc,
                    )
                    execution.send_error(
                        message.stream_id, "internal_error"
                    )
    except (RemoteError, OSError) as exc:
        log_event(
            "warning",
            "net.execution",
            "exec.connection_lost",
            exec_id=getattr(execution, "exec_id", None),
            client_id=getattr(execution, "client_id", None),
            exc=exc,
        )
    finally:
        execution.close()
