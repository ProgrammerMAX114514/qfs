"""Chinese command line interface for qfs."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence

from qfs import __version__
from qfs.errors import QfsError, RootError, UsageError
from qfs.exclude import ExcludeRules
from qfs.fs import ensure_roots_distinct, locked_roots, validate_root
from qfs.hashing import hash_root
from qfs.models import Role
from qfs.planner import build_plan
from qfs.sync import emit_plan, sync_roots
from qfs.tables import load_snapshot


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


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="qfs",
        description=(
            "QuickFileSync：基于 BLAKE3 内容哈希的本地增量文件同步工具。"
            "默认以 src 为准新增和覆盖，不删除目标多余文件。"
        ),
    )
    parser.add_argument("--version", action="version", version=f"qfs {__version__}")
    sub = parser.add_subparsers(dest="command", required=True, metavar="命令")

    sync = sub.add_parser(
        "sync",
        help="更新两端哈希表、对比并同步",
        description="完整同步：两端增量建表 → 对比 → 校验传输 → 可选镜像删除。",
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

    hash_cmd = sub.add_parser(
        "hash",
        help="只更新一端的指定角色哈希表",
        description="扫描一个根目录并原子写入 .qfs/hashes-src.sqlite3 或 hashes-dst.sqlite3。",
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

    plan_cmd = sub.add_parser(
        "plan",
        help="只读已有哈希表并显示计划",
        description="不扫描、不计算哈希、不写文件；要求两端表使用相同排除规则。",
    )
    plan_cmd.add_argument("src", metavar="SRC", help="源目录")
    plan_cmd.add_argument("dst", metavar="DST", help="目标目录")
    plan_cmd.add_argument("--delete", action="store_true", help="在计划中包含多余项删除")
    return parser


def _emit(message: str) -> None:
    print(message, flush=True)


def _command_hash(args: argparse.Namespace) -> int:
    root = validate_root(args.root)
    rules = ExcludeRules(tuple(args.exclude))
    role = Role(args.role)
    with locked_roots([root]):
        _emit(f"正在建立 {role.value} 哈希表：{root}")
        result = hash_root(
            root,
            role,
            rules,
            rehash=args.rehash,
            jobs=args.jobs,
        )
    _emit(
        f"完成：{len(result.snapshot.entries)} 个条目，"
        f"复用 {result.cache_hits}，重算 {result.hashed_files} 个文件。"
    )
    for warning in result.warnings[:30]:
        _emit(f"警告：{warning}")
    if len(result.warnings) > 30:
        _emit(f"警告：另有 {len(result.warnings) - 30} 条记录未显示。")
    return 0


def _command_plan(args: argparse.Namespace) -> int:
    src = validate_root(args.src)
    dst = validate_root(args.dst)
    ensure_roots_distinct(src, dst)
    src_snapshot = load_snapshot(
        src,
        Role.SRC,
        hint=f"请先运行：qfs hash {src} --role src --exclude ...",
    )
    dst_snapshot = load_snapshot(
        dst,
        Role.DST,
        hint=f"请先运行：qfs hash {dst} --role dst --exclude ...",
    )
    plan = build_plan(src_snapshot, dst_snapshot, delete=args.delete)
    emit_plan(_emit, plan, delete=args.delete, obstacles=[])
    if plan.conflicts:
        _emit("存在路径类型冲突；完整同步会在写入前中止。")
        return 2
    return 0


def _ask_confirmation(message: str) -> bool:
    _emit(message)
    try:
        answer = input("> ")
    except EOFError:
        return False
    return answer.strip().lower() in ("y", "yes")


def _command_sync(args: argparse.Namespace) -> int:
    if args.force and not args.delete:
        raise UsageError("--force 只能与 --delete 一起使用。")
    rules = ExcludeRules(tuple(args.exclude))
    confirm = None
    if not args.yes and sys.stdin.isatty():
        confirm = _ask_confirmation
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
        emit=_emit,
    )
    return result.exit_code


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "sync":
            return _command_sync(args)
        if args.command == "hash":
            return _command_hash(args)
        if args.command == "plan":
            return _command_plan(args)
        raise UsageError(f"未知命令：{args.command}")
    except QfsError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return exc.exit_code
    except KeyboardInterrupt:
        print("已中断。", file=sys.stderr)
        return 130
    except RootError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return exc.exit_code
