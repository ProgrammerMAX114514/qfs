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

"""Chinese colorized command line interface for qfs."""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Sequence

from qfs import __version__
from qfs.errors import QfsError, UsageError
from qfs.exclude import ExcludeRules
from qfs.fs import ensure_roots_distinct, locked_roots, validate_root
from qfs.hashing import hash_root
from qfs.models import Role
from qfs.output import ColorMode, Console
from qfs.planner import build_plan
from qfs.sync import emit_plan, sync_roots
from qfs.tables import load_snapshot
from qfs.ui import HashProgressUI

_COLOR_HELP = "着色策略：auto 自动、always 总是、never 关闭"


def _positive_int(text: str) -> int:
    try:
        value = int(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("必须是正整数") from exc
    if value < 1:
        raise argparse.ArgumentTypeError("必须是正整数")
    return value


def _nonnegative_int(text: str) -> int:
    try:
        value = int(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("必须是非负整数") from exc
    if value < 0:
        raise argparse.ArgumentTypeError("必须是非负整数")
    return value


def _add_color_option(parser: argparse.ArgumentParser, *, top: bool) -> None:
    kwargs: dict[str, object] = {
        "choices": ("auto", "always", "never"),
        "help": _COLOR_HELP,
    }
    if top:
        kwargs["default"] = "auto"
    else:
        kwargs["default"] = argparse.SUPPRESS
    parser.add_argument("--color", **kwargs)


def build_parser(*, color: bool = True) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="qfs",
        description=(
            "QuickFileSync：基于 BLAKE3 内容哈希的本地增量文件同步工具。"
            "默认以 src 为准新增和覆盖，不删除目标多余文件。"
        ),
        color=color,
    )
    parser.add_argument("--version", action="version", version=f"qfs {__version__}")
    _add_color_option(parser, top=True)
    sub = parser.add_subparsers(dest="command", required=True, metavar="命令")

    sync = sub.add_parser(
        "sync",
        help="更新两端哈希表、对比并同步",
        description=(
            "完整同步：两端分别建表（独立进度）→ 对比 → 实时进度仪表盘传输 → "
            "可选镜像删除。"
        ),
        color=color,
    )
    sync.add_argument("src", metavar="SRC", help="源目录（只读，.qfs 除外）")
    sync.add_argument("dst", metavar="DST", help="目标目录")
    sync.add_argument(
        "--exclude",
        action="append",
        default=[],
        metavar="模式",
        help="Git 风格排除规则，可重复且按顺序生效",
    )
    sync.add_argument("--rehash", action="store_true", help="忽略缓存，强制重算全部哈希")
    sync.add_argument(
        "--dry-run",
        action="store_true",
        help="更新哈希表并显示计划，但不写目标文件、不删除",
    )
    sync.add_argument("--delete", action="store_true", help="启用镜像删除（需确认）")
    sync.add_argument(
        "--force",
        action="store_true",
        help="与 --delete 连用，允许隔离可完整移除的类型冲突障碍",
    )
    sync.add_argument("--yes", action="store_true", help="跳过删除交互确认")
    sync.add_argument("--no-resume", action="store_true", help="丢弃旧传输进度从头开始")
    sync.add_argument("--jobs", type=_positive_int, default=None, metavar="N", help="并行上限")
    sync.add_argument(
        "--retries",
        type=_nonnegative_int,
        default=3,
        metavar="N",
        help="单文件失败后的自动重试次数（默认 3）",
    )
    _add_color_option(sync, top=False)

    hash_cmd = sub.add_parser(
        "hash",
        help="只更新一端的指定角色哈希表",
        description="扫描一个根目录并原子写入 .qfs/hashes-src.sqlite3 或 hashes-dst.sqlite3。",
        color=color,
    )
    hash_cmd.add_argument("root", metavar="ROOT", help="目录根路径")
    hash_cmd.add_argument(
        "--role",
        required=True,
        choices=("src", "dst"),
        help="哈希表角色：src 或 dst",
    )
    hash_cmd.add_argument(
        "--exclude",
        action="append",
        default=[],
        metavar="模式",
        help="Git 风格排除规则，可重复且按顺序生效",
    )
    hash_cmd.add_argument("--rehash", action="store_true", help="忽略缓存，强制重算")
    hash_cmd.add_argument("--jobs", type=_positive_int, default=None, metavar="N", help="并行上限")
    _add_color_option(hash_cmd, top=False)

    plan_cmd = sub.add_parser(
        "plan",
        help="只读已有哈希表并显示计划",
        description="不扫描、不计算哈希、不写文件；要求两端表使用相同排除规则。",
        color=color,
    )
    plan_cmd.add_argument("src", metavar="SRC", help="源目录")
    plan_cmd.add_argument("dst", metavar="DST", help="目标目录")
    plan_cmd.add_argument("--delete", action="store_true", help="在计划中包含多余项删除")
    _add_color_option(plan_cmd, top=False)
    return parser


def _prescan_color(argv: Sequence[str]) -> ColorMode:
    mode = ColorMode.AUTO
    items = list(argv)
    for index, item in enumerate(items):
        if item == "--color" and index + 1 < len(items):
            try:
                mode = ColorMode(items[index + 1])
            except ValueError:
                pass
        elif item.startswith("--color="):
            try:
                mode = ColorMode(item.split("=", 1)[1])
            except ValueError:
                pass
    return mode


def _command_hash(args: argparse.Namespace, console: Console) -> int:
    root = validate_root(args.root)
    rules = ExcludeRules(tuple(args.exclude))
    role = Role(args.role)
    with locked_roots([root]):
        console.message(f"正在建立 {role.value} 哈希表：{root}")
        result = hash_root(
            root,
            role,
            rules,
            rehash=args.rehash,
            jobs=args.jobs,
            progress=HashProgressUI(f"哈希表·{role.value}", console),
        )
    console.message(
        f"完成：{len(result.snapshot.entries)} 个条目，"
        f"复用 {result.cache_hits}，重算 {result.hashed_files} 个文件。"
    )
    for warning in result.warnings[:30]:
        console.message(f"警告：{warning}")
    if len(result.warnings) > 30:
        console.message(f"警告：另有 {len(result.warnings) - 30} 条记录未显示。")
    return 0


def _command_plan(args: argparse.Namespace, console: Console) -> int:
    src = validate_root(args.src)
    dst = validate_root(args.dst)
    ensure_roots_distinct(src, dst)
    src_snapshot = load_snapshot(
        src,
        Role.SRC,
        hint=f"请先运行：qfs hash {src} --role src",
    )
    dst_snapshot = load_snapshot(
        dst,
        Role.DST,
        hint=f"请先运行：qfs hash {dst} --role dst",
    )
    plan = build_plan(src_snapshot, dst_snapshot, delete=args.delete)
    emit_plan(console.message, plan, delete=args.delete, obstacles=[])
    if plan.conflicts:
        console.message("存在路径类型冲突；完整同步会在写入前中止。")
        return 2
    return 0


def _ask_confirmation(console: Console, message: str) -> bool:
    console.message(message)
    try:
        answer = input("> ")
    except EOFError:
        return False
    return answer.strip().lower() in ("y", "yes")


def _command_sync(args: argparse.Namespace, console: Console) -> int:
    if args.force and not args.delete:
        raise UsageError("--force 只能与 --delete 一起使用。")
    rules = ExcludeRules(tuple(args.exclude))
    confirm = None
    if not args.yes and console.is_in_tty():
        def confirm(message: str) -> bool:
            return _ask_confirmation(console, message)

    result = sync_roots(
        args.src,
        args.dst,
        rules,
        delete=args.delete,
        force=args.force,
        dry_run=args.dry_run,
        yes=args.yes,
        rehash=args.rehash,
        jobs=args.jobs,
        retries=args.retries,
        resume=not args.no_resume,
        confirm=confirm,
        emit=console.message,
        console=console,
    )
    return result.exit_code


def main(argv: Sequence[str] | None = None) -> int:
    raw_args = list(sys.argv[1:] if argv is None else argv)
    prescanned = _prescan_color(raw_args)
    parser_color = prescanned is not ColorMode.NEVER and not (
        prescanned is ColorMode.AUTO and os.environ.get("NO_COLOR") is not None
    )
    parser = build_parser(color=parser_color)
    saved_force = os.environ.get("FORCE_COLOR")
    saved_no_color = os.environ.get("NO_COLOR")
    force_argparse = prescanned is ColorMode.ALWAYS
    if force_argparse:
        os.environ["FORCE_COLOR"] = "1"
        os.environ.pop("NO_COLOR", None)
    try:
        args = parser.parse_args(raw_args)
    finally:
        if force_argparse:
            if saved_force is None:
                os.environ.pop("FORCE_COLOR", None)
            else:
                os.environ["FORCE_COLOR"] = saved_force
            if saved_no_color is not None:
                os.environ["NO_COLOR"] = saved_no_color
    console = Console(color_mode=ColorMode(getattr(args, "color", "auto")))
    try:
        if args.command == "sync":
            return _command_sync(args, console)
        if args.command == "hash":
            return _command_hash(args, console)
        if args.command == "plan":
            return _command_plan(args, console)
        raise UsageError(f"未知命令：{args.command}")
    except QfsError as exc:
        console.error(f"错误：{exc}")
        return exc.exit_code
    except KeyboardInterrupt:
        console.error("错误：已中断。")
        return 130
