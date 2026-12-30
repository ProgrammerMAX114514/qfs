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

import hashlib
import json

from qfs.errors import PlanError, RootError
from qfs.fs import validate_rel_path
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
from qfs.pathprofiles import PathProfile, default_profile, resolve_profile


def _target_profile(
    dst: HashSnapshot, explicit: PathProfile | None
) -> PathProfile:
    if explicit is not None:
        return explicit
    if dst.profile:
        return resolve_profile(dst.profile)
    return default_profile()


def _index_for_target(
    entries: dict[str, Entry],
    profile: PathProfile,
    *,
    side: str,
) -> dict[str, Entry]:
    indexed: dict[str, Entry] = {}
    for entry in entries.values():
        try:
            validate_rel_path(entry.rel_path, profile)
        except RootError as exc:
            raise PlanError(str(exc)) from exc
        key = profile.key(entry.rel_path)
        existing = indexed.get(key)
        if existing is not None and existing.rel_path != entry.rel_path:
            if side == "src":
                raise PlanError(
                    tr(
                        "源端多个路径在目标端路径规则下映射到同一位置："
                        "{first} 与 {second}"
                    ).format(
                        first=sanitize_terminal_text(existing.rel_path),
                        second=sanitize_terminal_text(entry.rel_path),
                    )
                )
            raise PlanError(
                tr(
                    "目标端哈希表在目标路径规则下存在重复路径：{first} 与 {second}"
                ).format(
                    first=sanitize_terminal_text(existing.rel_path),
                    second=sanitize_terminal_text(entry.rel_path),
                )
            )
        indexed[key] = entry
    return indexed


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
    target_profile: PathProfile | None = None,
) -> SyncPlan:
    validate_snapshot_pair(src, dst)
    profile = _target_profile(dst, target_profile)
    src_entries = _index_for_target(src.entries, profile, side="src")
    dst_entries = _index_for_target(dst.entries, profile, side="dst")
    plan = SyncPlan()
    source_specials = tuple(
        key
        for key, entry in src_entries.items()
        if entry.kind is EntryKind.SPECIAL
    )
    all_keys = set(src_entries) | set(dst_entries)
    ordered = sorted(
        all_keys,
        key=lambda key: (
            (
                src_entries.get(key) or dst_entries[key]
            ).rel_path
        ),
    )

    for key in ordered:
        s = src_entries.get(key)
        d = dst_entries.get(key)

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
                plan.transfers.append(
                    TransferItem(
                        entry=s,
                        overwrite=False,
                        target_rel_path=s.rel_path,
                        target_path_key=key,
                    )
                )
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
                plan.transfers.append(
                    TransferItem(
                        entry=s,
                        overwrite=True,
                        target_rel_path=d.rel_path,
                        target_path_key=key,
                    )
                )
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


def plan_fingerprint(plan: SyncPlan, obstacles: list[Conflict]) -> str:
    """Return a stable digest binding a client plan to the agent's plan."""
    payload = {
        "transfers": [
            [
                item.target_rel_path or item.entry.rel_path,
                item.entry.digest.hex() if item.entry.digest is not None else "",
                int(item.entry.size or 0),
                bool(item.overwrite),
            ]
            for item in plan.transfers
        ],
        "mkdirs": [entry.rel_path for entry in plan.mkdirs],
        "deletions": [
            [entry.rel_path, entry.kind.value] for entry in plan.deletions
        ],
        "obstacles": [
            [
                conflict.rel_path,
                conflict.path_key,
                conflict.src_kind.value,
                conflict.dst_kind.value,
            ]
            for conflict in obstacles
        ],
        "noop_files": int(plan.noop_files),
    }
    encoded = json.dumps(
        payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def format_conflict(conflict: Conflict) -> str:
    return tr("{path}（src={src}，dst={dst}）").format(
        path=sanitize_terminal_text(conflict.rel_path),
        src=conflict.src_kind.value,
        dst=conflict.dst_kind.value,
    )
