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

"""Localized, colorized command line interface for qfs."""

from __future__ import annotations

import argparse
import os
import re
import sys
from collections.abc import Sequence

from qfs import __version__
from qfs.errors import QfsError, UsageError
from qfs.exclude import ExcludeRules
from qfs.fs import ensure_roots_distinct, locked_roots, validate_root
from qfs.hashing import hash_root
from qfs.i18n import (
    detect_language,
    first_invalid_language_override,
    parse_language_option,
    set_language,
    tr,
)
from qfs.models import Role
from qfs.output import ColorMode, Console
from qfs.pager import show_pager
from qfs.planner import build_plan
from qfs.sync import emit_plan, sync_roots
from qfs.tables import load_snapshot
from qfs.ui import HashProgressUI

_LANGUAGE_METAVAR = "{auto,en_US,zh_CN,zh_TW,zh_HK}"


def _positive_int(text: str) -> int:
    try:
        value = int(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(tr("必须是正整数")) from exc
    if value < 1:
        raise argparse.ArgumentTypeError(tr("必须是正整数"))
    return value


def _nonnegative_int(text: str) -> int:
    try:
        value = int(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(tr("必须是非负整数")) from exc
    if value < 0:
        raise argparse.ArgumentTypeError(tr("必须是非负整数"))
    return value


class _LocalizedHelpFormatter(argparse.HelpFormatter):
    def _format_usage(self, usage, actions, groups, prefix):
        if prefix is None:
            prefix = tr("用法：")
        return super()._format_usage(usage, actions, groups, prefix)


def _localize_argparse_error(message: str) -> str:
    match = re.fullmatch(r"the following arguments are required: (.+)", message)
    if match:
        return tr("缺少必需的参数：{names}").format(names=match.group(1))
    match = re.fullmatch(r"unrecognized arguments: (.+)", message)
    if match:
        return tr("无法识别的参数：{names}").format(names=match.group(1))
    match = re.fullmatch(r"argument ([^:]+): expected one argument", message)
    if match:
        return tr("参数 {name} 需要一个值").format(name=match.group(1))
    match = re.fullmatch(
        r"argument ([^:]+): invalid choice: (.*?) \(choose from (.+)\)", message
    )
    if match:
        return tr("参数 {name} 的取值无效：{value}（可选：{choices}）").format(
            name=match.group(1),
            value=match.group(2),
            choices=match.group(3),
        )
    match = re.fullmatch(r"argument ([^:]+): (.*)", message)
    if match:
        return tr("参数 {name}：{message}").format(
            name=match.group(1), message=match.group(2)
        )
    return message


class _LocalizedArgumentParser(argparse.ArgumentParser):
    console: Console | None = None

    def __init__(self, *args, **kwargs) -> None:
        kwargs.setdefault("formatter_class", _LocalizedHelpFormatter)
        kwargs.setdefault("add_help", False)
        kwargs.setdefault("allow_abbrev", False)
        super().__init__(*args, **kwargs)
        self.add_argument(
            "-h",
            "--help",
            action="help",
            default=argparse.SUPPRESS,
            help=tr("显示此帮助并退出"),
        )

    def error(self, message: str) -> None:
        localized = _localize_argparse_error(message)
        self.print_usage(sys.stderr)
        text = tr("错误：{message}").format(message=localized)
        if self.console is not None:
            self.console.error(text)
        else:
            print(text, file=sys.stderr)
        self.exit(2)


def _add_color_option(parser: argparse.ArgumentParser, *, top: bool) -> None:
    kwargs: dict[str, object] = {
        "choices": ("auto", "always", "never"),
        "help": tr("着色策略：auto 自动、always 总是、never 关闭"),
    }
    if top:
        kwargs["default"] = "auto"
    else:
        kwargs["default"] = argparse.SUPPRESS
    parser.add_argument("--color", **kwargs)


def _add_language_option(parser: argparse.ArgumentParser, *, top: bool) -> None:
    kwargs: dict[str, object] = {
        "metavar": _LANGUAGE_METAVAR,
        "help": tr("界面语言：auto 自动，或 en_US、zh_CN、zh_TW、zh_HK"),
    }
    if top:
        kwargs["default"] = "auto"
    else:
        kwargs["default"] = argparse.SUPPRESS
    parser.add_argument("--lang", **kwargs)


def build_parser(
    *,
    color: bool = True,
    console: Console | None = None,
) -> argparse.ArgumentParser:
    parser = _LocalizedArgumentParser(
        prog="qfs",
        description=tr(
            "QuickFileSync：基于 BLAKE3 内容哈希的本地增量文件同步工具。"
            "默认以 src 为准新增和覆盖，不删除目标多余文件。"
        ),
        color=color,
    )
    parser.console = console
    parser._positionals.title = tr("命令")
    parser._optionals.title = tr("选项")
    parser.add_argument(
        "--version",
        action="version",
        version=f"qfs {__version__}",
        help=tr("显示版本号并退出"),
    )
    _add_color_option(parser, top=True)
    _add_language_option(parser, top=True)
    sub = parser.add_subparsers(
        dest="command", required=True, metavar=tr("子命令")
    )

    def add_subparser(
        name: str,
        *,
        help_text: str,
        description: str,
    ) -> argparse.ArgumentParser:
        child = sub.add_parser(
            name,
            help=help_text,
            description=description,
            color=color,
        )
        child.console = console
        child._positionals.title = tr("位置参数")
        child._optionals.title = tr("选项")
        return child

    sync = add_subparser(
        "sync",
        help_text=tr("更新两端哈希表、对比并同步"),
        description=tr(
            "完整同步：两端分别建表（独立进度）→ 对比 → 实时进度仪表盘传输 → "
            "可选镜像删除。"
        ),
    )
    sync.add_argument("src", metavar="SRC", help=tr("源目录（只读，.qfs 除外）"))
    sync.add_argument("dst", metavar="DST", help=tr("目标目录"))
    sync.add_argument(
        "--exclude",
        action="append",
        default=[],
        metavar=tr("模式"),
        help=tr("Git 风格排除规则，可重复且按顺序生效"),
    )
    sync.add_argument(
        "--rehash",
        action="store_true",
        help=tr("忽略缓存，强制重算全部哈希"),
    )
    sync.add_argument(
        "--dry-run",
        action="store_true",
        help=tr("更新哈希表并显示计划，但不写目标文件、不删除"),
    )
    sync.add_argument(
        "--delete", action="store_true", help=tr("启用镜像删除（需确认）")
    )
    sync.add_argument(
        "--force",
        action="store_true",
        help=tr("与 --delete 连用，允许处理可完整移除的类型冲突障碍"),
    )
    sync.add_argument(
        "--no-quarantine",
        action="store_true",
        help=tr(
            "与 --delete --force 连用，直接删除冲突项而不保留隔离副本"
        ),
    )
    sync.add_argument("--yes", action="store_true", help=tr("跳过删除交互确认"))
    sync.add_argument(
        "--no-resume", action="store_true", help=tr("丢弃旧传输进度从头开始")
    )
    sync.add_argument(
        "--jobs",
        type=_positive_int,
        default=None,
        metavar="N",
        help=tr("并行上限"),
    )
    sync.add_argument(
        "--retries",
        type=_nonnegative_int,
        default=3,
        metavar="N",
        help=tr("单文件失败后的自动重试次数（默认 3）"),
    )
    _add_color_option(sync, top=False)
    _add_language_option(sync, top=False)

    hash_cmd = add_subparser(
        "hash",
        help_text=tr("只更新一端的指定角色哈希表"),
        description=tr(
            "扫描一个根目录并原子写入 .qfs/hashes-src.sqlite3 或 hashes-dst.sqlite3。"
        ),
    )
    hash_cmd.add_argument("root", metavar="ROOT", help=tr("目录根路径"))
    hash_cmd.add_argument(
        "--role",
        required=True,
        choices=("src", "dst"),
        help=tr("哈希表角色：src 或 dst"),
    )
    hash_cmd.add_argument(
        "--exclude",
        action="append",
        default=[],
        metavar=tr("模式"),
        help=tr("Git 风格排除规则，可重复且按顺序生效"),
    )
    hash_cmd.add_argument(
        "--rehash", action="store_true", help=tr("忽略缓存，强制重算")
    )
    hash_cmd.add_argument(
        "--jobs",
        type=_positive_int,
        default=None,
        metavar="N",
        help=tr("并行上限"),
    )
    _add_color_option(hash_cmd, top=False)
    _add_language_option(hash_cmd, top=False)

    plan_cmd = add_subparser(
        "plan",
        help_text=tr("只读已有哈希表并显示计划"),
        description=tr(
            "不扫描、不计算哈希、不写文件；要求两端表使用相同排除规则。"
        ),
    )
    plan_cmd.add_argument("src", metavar="SRC", help=tr("源目录"))
    plan_cmd.add_argument("dst", metavar="DST", help=tr("目标目录"))
    plan_cmd.add_argument(
        "--delete", action="store_true", help=tr("在计划中包含多余项删除")
    )
    plan_cmd.add_argument(
        "--no-pager",
        action="store_true",
        help=tr("不启用翻页器，直接输出计划"),
    )
    _add_color_option(plan_cmd, top=False)
    _add_language_option(plan_cmd, top=False)

    wizard_cmd = add_subparser(
        "wizard",
        help_text=tr("交互式向导模式，逐步完成同步"),
        description=tr(
            "通过 Textual 交互界面逐步完成路径设置、计划预览与同步；"
            "支持多会话保存、暂停退出与恢复。"
        ),
    )
    wizard_cmd.add_argument(
        "--resume",
        nargs="?",
        const="",
        default=None,
        metavar="NAME",
        help=tr("恢复会话：省略名称时恢复最近未完成的会话"),
    )
    wizard_cmd.add_argument(
        "--new",
        action="store_true",
        help=tr("忽略未完成会话，直接新建向导会话"),
    )
    _add_color_option(wizard_cmd, top=False)
    _add_language_option(wizard_cmd, top=False)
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


def _prescan_language(argv: Sequence[str]) -> str | None:
    value: str | None = None
    items = list(argv)
    for index, item in enumerate(items):
        if item == "--lang" and index + 1 < len(items):
            value = items[index + 1]
        elif item.startswith("--lang="):
            value = item.split("=", 1)[1]
    return value


def _resolve_initial_language(requested: str | None) -> str | None:
    """Apply --lang/QFS_LANG/system detection; return an invalid override."""
    if requested is not None:
        try:
            parsed = parse_language_option(requested)
        except ValueError:
            set_language(detect_language())
            return requested
        if parsed is not None:
            set_language(parsed)
            return None
        invalid = first_invalid_language_override()
        set_language(detect_language())
        return invalid
    invalid = first_invalid_language_override()
    set_language(detect_language())
    return invalid


def _command_hash(args: argparse.Namespace, console: Console) -> int:
    root = validate_root(args.root)
    rules = ExcludeRules(tuple(args.exclude))
    role = Role(args.role)
    with locked_roots([root]):
        console.message(
            tr("正在建立 {role} 哈希表：{root}").format(
                role=role.value, root=root
            )
        )
        result = hash_root(
            root,
            role,
            rules,
            rehash=args.rehash,
            jobs=args.jobs,
            progress=HashProgressUI(
                tr("哈希表·{role}").format(role=role.value), console
            ),
        )
    console.message(
        tr(
            "完成：{count} 个条目，复用 {hits}，重算 {hashed} 个文件。"
        ).format(
            count=len(result.snapshot.entries),
            hits=result.cache_hits,
            hashed=result.hashed_files,
        )
    )
    for warning in result.warnings[:30]:
        console.message(tr("警告：{message}").format(message=warning))
    if len(result.warnings) > 30:
        console.message(
            tr("警告：另有 {count} 条记录未显示。").format(
                count=len(result.warnings) - 30
            )
        )
    return 0


def _command_plan(args: argparse.Namespace, console: Console) -> int:
    src = validate_root(args.src)
    dst = validate_root(args.dst)
    ensure_roots_distinct(src, dst)
    src_snapshot = load_snapshot(
        src,
        Role.SRC,
        hint=tr("请先运行：qfs hash {root} --role {role}").format(
            root=src, role=Role.SRC.value
        ),
    )
    dst_snapshot = load_snapshot(
        dst,
        Role.DST,
        hint=tr("请先运行：qfs hash {root} --role {role}").format(
            root=dst, role=Role.DST.value
        ),
    )
    plan = build_plan(src_snapshot, dst_snapshot, delete=args.delete)
    lines: list[str] = []
    emit_plan(lines.append, plan, delete=args.delete, obstacles=[])
    if plan.conflicts:
        lines.append(tr("存在路径类型冲突；完整同步会在写入前中止。"))
    if args.no_pager:
        for line in lines:
            console.message(line)
    else:
        show_pager(lines, console)
    if plan.conflicts:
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
        raise UsageError(tr("--force 只能与 --delete 一起使用。"))
    if args.no_quarantine and not (args.delete and args.force):
        raise UsageError(tr("--no-quarantine 需要与 --delete --force 一起使用。"))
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
        no_quarantine=args.no_quarantine,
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


def _command_wizard(args: argparse.Namespace, console: Console) -> int:
    if args.resume is not None and args.new:
        raise UsageError(tr("--resume 与 --new 不能同时使用。"))
    from qfs.wizard import run_wizard

    return run_wizard(resume=args.resume, new=args.new, console=console)


def main(argv: Sequence[str] | None = None) -> int:
    raw_args = list(sys.argv[1:] if argv is None else argv)
    invalid_language = _resolve_initial_language(_prescan_language(raw_args))
    prescanned = _prescan_color(raw_args)
    parser_color = prescanned is not ColorMode.NEVER and not (
        prescanned is ColorMode.AUTO and os.environ.get("NO_COLOR") is not None
    )
    console = Console(color_mode=prescanned)
    if invalid_language is not None:
        console.error(
            tr("警告：不支持的语言“{value}”，已回退到自动模式。").format(
                value=invalid_language
            )
        )
    parser = build_parser(color=parser_color, console=console)
    if not raw_args:
        parser.print_help()
        if not console.is_out_tty() or not console.is_in_tty():
            return 0
        prompt = tr("是否进入向导模式？[y/N] ")
        console.write_raw(console.palette.paint(prompt, "accent"))
        try:
            answer = sys.stdin.readline()
        except KeyboardInterrupt:
            console.error("")
            return 130
        if answer.strip().lower() in ("y", "yes"):
            from qfs.wizard import run_wizard

            return run_wizard(console=console)
        return 0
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
    console.color_mode = ColorMode(getattr(args, "color", "auto"))
    try:
        if args.command == "sync":
            return _command_sync(args, console)
        if args.command == "hash":
            return _command_hash(args, console)
        if args.command == "plan":
            return _command_plan(args, console)
        if args.command == "wizard":
            return _command_wizard(args, console)
        raise UsageError(tr("未知命令：{command}").format(command=args.command))
    except QfsError as exc:
        console.error(tr("错误：{message}").format(message=exc))
        return exc.exit_code
    except KeyboardInterrupt:
        console.error(tr("错误：已中断。"))
        return 130
