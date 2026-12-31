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

"""CLI handlers for signed offline snapshot export/import management."""

from __future__ import annotations

from typing import Any

from qfs.errors import UsageError
from qfs.i18n import tr
from qfs.models import Role
from qfs.output import Console
from qfs.terminal import sanitize_terminal_text
from qfs.snapshot_store import (
    ImportedSnapshot,
    SnapshotStore,
    export_snapshot,
    format_time_ns,
    parse_snapshot_ref,
)


def _device_status(record: ImportedSnapshot) -> str:
    if record.local:
        return tr("本机设备")
    if record.trusted:
        if record.device_name:
            return tr("已配对设备：{name}").format(
                name=sanitize_terminal_text(record.device_name)
            )
        return tr("已配对设备")
    return tr("未知设备（请人工核对设备指纹）")


def _export(args: Any, console: Console) -> int:
    role = Role(args.role)
    result = export_snapshot(
        args.root,
        role,
        args.output,
        valid_for_hours=args.valid_for_hours,
    )
    console.message(
        tr("已导出签名快照：{path}").format(
            path=sanitize_terminal_text(str(result.output))
        )
    )
    console.message(
        tr("  角色：{role}，{count} 个条目").format(
            role=result.role.value, count=result.entries
        )
    )
    console.message(
        tr("  签名设备：{device_id}").format(device_id=result.device_id)
    )
    console.message(
        tr("  内容摘要：{digest}").format(digest=result.content_digest)
    )
    if result.expires_at_ns is not None:
        console.message(
            tr("  过期时间：{time}").format(
                time=format_time_ns(result.expires_at_ns)
            )
        )
    else:
        console.message(tr("  过期时间：未设置"))
    console.message(
        tr(
            "提示：快照只签名完整性，不加密文件名或路径；"
            "请通过可信渠道人工核对设备指纹。"
        )
    )
    return 0


def _import(args: Any, console: Console) -> int:
    store = SnapshotStore()
    record = store.import_file(
        args.file,
        require_trusted=args.require_trusted_snapshot,
        reject_expired=args.reject_expired_snapshot,
    )
    console.message(
        tr("已导入签名快照：{ref}").format(
            ref=sanitize_terminal_text(record.ref)
        )
    )
    console.message(
        tr("  角色：{role}，{count} 个条目").format(
            role=record.role.value, count=record.entries
        )
    )
    console.message(
        tr("  签名设备：{device_id}（{status}）").format(
            device_id=sanitize_terminal_text(record.device_id),
            status=_device_status(record),
        )
    )
    if record.expired:
        console.message(
            tr("警告：该快照已过期（{time}）。").format(
                time=format_time_ns(record.expires_at_ns)
            )
        )
    console.message(
        tr(
            "提示：快照只签名完整性，不加密文件名或路径；"
            "离线比较仅基于快照元数据，真正执行仍需连接目标端并核对基线。"
        )
    )
    return 0


def _list(args: Any, console: Console) -> int:
    _ = args
    records = SnapshotStore().list_records()
    if not records:
        console.message(tr("导入区为空，尚未导入任何快照。"))
        return 0
    for record in records:
        expiry = format_time_ns(record.expires_at_ns)
        if record.expired:
            expiry += tr("（已过期）")
        console.message(
            tr(
                "{ref}  角色 {role}  {entries} 个条目  设备 {device_id}"
                "（{status}）  导入 {imported}  过期 {expiry}"
            ).format(
                ref=sanitize_terminal_text(record.ref),
                role=record.role.value,
                entries=record.entries,
                device_id=sanitize_terminal_text(record.device_id),
                status=_device_status(record),
                imported=record.imported_at,
                expiry=expiry,
            )
        )
    return 0


def _remove(args: Any, console: Console) -> int:
    value = args.ref.strip()
    ref = parse_snapshot_ref(value) or value
    record = SnapshotStore().remove(ref)
    console.message(
        tr("已移除导入快照：{ref}").format(
            ref=sanitize_terminal_text(record.ref)
        )
    )
    return 0


def run_snapshot_command(args: Any, console: Console) -> int:
    command = getattr(args, "snapshot_command", None)
    if command == "export":
        return _export(args, console)
    if command == "import":
        return _import(args, console)
    if command == "list":
        return _list(args, console)
    if command == "remove":
        return _remove(args, console)
    raise UsageError(tr("未知快照子命令：{command}").format(command=command))
