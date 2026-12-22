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

"""Pure comparison of two hash snapshots into a sync plan."""

from __future__ import annotations

from qfs.errors import PlanError
from qfs.i18n import tr
from qfs.models import (
    Conflict,
    Entry,
    EntryKind,
    HashSnapshot,
    Role,
    SyncPlan,
    TransferItem,
)


def validate_snapshot_pair(src: HashSnapshot, dst: HashSnapshot) -> None:
    if src.role is not Role.SRC:
        raise PlanError(tr("规划时第一张表必须是 src 角色。"))
    if dst.role is not Role.DST:
        raise PlanError(tr("规划时第二张表必须是 dst 角色。"))
    if src.rules_json != dst.rules_json or src.rules_sha256 != dst.rules_sha256:
        raise PlanError(
            tr(
                "两端哈希表的排除规则不一致；请用相同的 --exclude 参数重新执行 qfs hash。"
            )
        )


def _is_protected(key: str, source_specials: tuple[str, ...]) -> bool:
    for prefix in source_specials:
        if key == prefix or key.startswith(prefix + "/"):
            return True
    return False


def build_plan(
    src: HashSnapshot,
    dst: HashSnapshot,
    *,
    delete: bool = False,
) -> SyncPlan:
    validate_snapshot_pair(src, dst)
    plan = SyncPlan()
    source_specials = tuple(
        entry.path_key
        for entry in src.entries.values()
        if entry.kind is EntryKind.SPECIAL
    )
    all_keys = set(src.entries) | set(dst.entries)
    ordered = sorted(
        all_keys,
        key=lambda key: (
            (src.entries.get(key) or dst.entries[key]).rel_path
        ),
    )

    for key in ordered:
        s = src.entries.get(key)
        d = dst.entries.get(key)

        if s is not None and s.kind is EntryKind.SPECIAL:
            plan.special_skips.append(s)
            continue

        if s is None:
            if d is None:
                continue
            if d.kind is EntryKind.SPECIAL:
                continue
            if _is_protected(key, source_specials):
                continue
            if delete:
                plan.deletions.append(d)
            continue

        if d is None:
            if s.kind is EntryKind.DIR:
                plan.mkdirs.append(s)
            elif s.kind is EntryKind.FILE:
                plan.transfers.append(TransferItem(entry=s, overwrite=False))
            continue

        if d.kind is EntryKind.SPECIAL:
            plan.conflicts.append(
                Conflict(
                    rel_path=s.rel_path,
                    path_key=key,
                    src_kind=s.kind,
                    dst_kind=d.kind,
                )
            )
            continue

        if s.kind is EntryKind.DIR and d.kind is EntryKind.DIR:
            continue

        if s.kind is EntryKind.FILE and d.kind is EntryKind.FILE:
            if s.digest is not None and s.digest == d.digest:
                plan.noop_files += 1
            else:
                plan.transfers.append(TransferItem(entry=s, overwrite=True))
            continue

        plan.conflicts.append(
            Conflict(
                rel_path=s.rel_path,
                path_key=key,
                src_kind=s.kind,
                dst_kind=d.kind,
            )
        )

    plan.transfers.sort(key=lambda item: item.entry.rel_path)
    plan.mkdirs.sort(key=lambda item: (item.rel_path.count("/"), item.rel_path))
    plan.deletions.sort(key=lambda item: item.rel_path)
    plan.conflicts.sort(key=lambda item: item.rel_path)
    plan.special_skips.sort(key=lambda item: item.rel_path)
    return plan


def obstacle_covers(conflict: Conflict) -> str:
    """Return the destination subtree an obstacle removal would cover."""
    return conflict.path_key + "/"


def deletion_inside_obstacle(key: str, obstacle_key: str) -> bool:
    return key == obstacle_key or key.startswith(obstacle_key + "/")


def format_conflict(conflict: Conflict) -> str:
    return tr("{path}（src={src}，dst={dst}）").format(
        path=conflict.rel_path,
        src=conflict.src_kind.value,
        dst=conflict.dst_kind.value,
    )
