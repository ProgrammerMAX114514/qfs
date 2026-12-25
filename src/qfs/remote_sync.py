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

"""CLI-facing read-only remote hash, plan, and sync dry-run flows."""

from __future__ import annotations

from pathlib import Path

from qfs.errors import UsageError
from qfs.exclude import ExcludeRules
from qfs.fs import validate_root
from qfs.hashing import hash_root
from qfs.i18n import tr
from qfs.models import Role
from qfs.net.client import (
    RemoteSession,
    remote_check_permission,
    remote_hash,
    remote_table_snapshot,
)
from qfs.net.permissions import RootMode
from qfs.net.uri import is_remote_uri, parse_remote_target
from qfs.output import Console
from qfs.pager import show_pager
from qfs.pathprofiles import default_profile_name, resolve_profile
from qfs.planner import build_plan
from qfs.sync import _confirm_message, _human_size, emit_plan
from qfs.tables import load_snapshot
from qfs.ui import HashProgressUI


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
    profile = resolve_profile(
        dst_snapshot.profile or default_profile_name()
    )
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
    if is_remote_uri(src_arg):
        raise UsageError(tr("目前仅目标端支持远端 URI。"))
    src = validate_root(src_arg)
    target = parse_remote_target(dst_uri)
    required = (
        RootMode.FULL
        if (delete or force or no_quarantine)
        else RootMode.RO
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
            dst_snapshot = remote_table_snapshot(
                session, target, Role.DST
            )
    console.message(tr("[3/4] 对比哈希表……"))
    profile = resolve_profile(
        dst_snapshot.profile or default_profile_name()
    )
    plan = build_plan(
        src_snapshot,
        dst_snapshot,
        delete=delete,
        target_profile=profile,
    )
    lines: list[str] = []
    emit_plan(
        lines.append,
        plan,
        delete=delete,
        obstacles=[],
        no_quarantine=no_quarantine,
    )
    for line in lines:
        console.message(line)
    if plan.conflicts:
        console.message(tr("存在路径类型冲突；完整同步会在写入前中止。"))
        return 2
    if delete and plan.deletions:
        console.message(tr("预期删除确认信息："))
        console.message(
            _confirm_message(plan, [], no_quarantine=no_quarantine)
        )
    console.message(tr("干跑结束：未写入目标文件，未执行删除或隔离。"))
    return 0
