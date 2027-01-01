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

from qfs import __version__  # noqa: F401  (re-exported for compatibility)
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
from qfs.log import log_event
from qfs.models import Role
from qfs.net.uri import is_remote_uri
from qfs.output import ColorMode, Console
from qfs.pager import show_pager
from qfs.planner import build_plan
from qfs.remote_sync import hash_remote, plan_remote, sync_remote
from qfs.snapshot_cli import run_snapshot_command
from qfs.snapshot_store import load_plan_input, snapshot_warning_messages
from qfs.sync import emit_plan, sync_roots
from qfs.tables import load_snapshot
from qfs.ui import HashProgressUI
from qfs.versioning import format_version_line

_LANGUAGE_METAVAR = "{auto,en_US,zh_CN,zh_TW,zh_HK}"


class _VersionAction(argparse.Action):
    """Print the runtime version line, lazily including git build info."""

    def __init__(
        self,
        option_strings,
        dest=argparse.SUPPRESS,
        default=argparse.SUPPRESS,
        help=None,
    ) -> None:
        super().__init__(
            option_strings=option_strings,
            dest=dest,
            default=default,
            nargs=0,
            help=help,
        )

    def __call__(self, parser, namespace, values, option_string=None) -> None:
        parser._print_message(format_version_line() + "\n", sys.stdout)
        parser.exit(0)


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
        action=_VersionAction,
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

    def add_nested(
        subparsers: argparse._SubParsersAction,
        name: str,
        *,
        help_text: str,
        description: str,
    ) -> argparse.ArgumentParser:
        child = subparsers.add_parser(
            name,
            help=help_text,
            description=description,
            color=color,
        )
        child.console = console
        child._positionals.title = tr("位置参数")
        child._optionals.title = tr("选项")
        _add_color_option(child, top=False)
        _add_language_option(child, top=False)
        return child

    sync = add_subparser(
        "sync",
        help_text=tr("更新两端哈希表、对比并同步"),
        description=tr(
            "完整同步：两端分别建表（独立进度）→ 对比 → 实时进度仪表盘传输 → "
            "可选镜像删除。目标端也可以使用 qfs://HOST[:PORT]/ALIAS[/SUBPATH]；"
            "远端目标同样支持推送写入、删除、冲突处理与断点续传。"
        ),
    )
    sync.add_argument(
        "src", metavar="SRC", help=tr("源目录（只读，.qfs 除外；必须为本地路径）")
    )
    sync.add_argument(
        "dst",
        metavar="DST",
        help=tr("目标目录，或 qfs://HOST[:PORT]/ALIAS[/SUBPATH]"),
    )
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
    sync.add_argument(
        "--use-existing-tables",
        action="store_true",
        help=tr("直接复用两端已有哈希表，不扫描、不重算、不写表（与 --rehash 互斥）"),
    )
    _add_color_option(sync, top=False)
    _add_language_option(sync, top=False)

    hash_cmd = add_subparser(
        "hash",
        help_text=tr("只更新一端的指定角色哈希表"),
        description=tr(
            "扫描一个根目录并原子写入 .qfs/hashes-src.sqlite3 或 hashes-dst.sqlite3。"
            "根路径也可以是 qfs://HOST[:PORT]/ALIAS[/SUBPATH]，由远端 agent 本地计算。"
        ),
    )
    hash_cmd.add_argument(
        "root",
        metavar="ROOT",
        help=tr("目录根路径或远端 qfs:// URI"),
    )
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
            "目标端也可以是 qfs://HOST[:PORT]/ALIAS[/SUBPATH]，"
            "或使用 snapshot:REF 引用本地导入的离线快照。"
        ),
    )
    plan_cmd.add_argument("src", metavar="SRC", help=tr("源目录（本地路径）"))
    plan_cmd.add_argument(
        "dst",
        metavar="DST",
        help=tr("目标目录，或 qfs://HOST[:PORT]/ALIAS[/SUBPATH]"),
    )
    plan_cmd.add_argument(
        "--delete", action="store_true", help=tr("在计划中包含多余项删除")
    )
    plan_cmd.add_argument(
        "--no-pager",
        action="store_true",
        help=tr("不启用翻页器，直接输出计划"),
    )
    plan_cmd.add_argument(
        "--require-trusted-snapshot",
        action="store_true",
        help=tr(
            "要求导入快照的签名设备当前仍可信"
            "（实时核对本机身份与已配对设备）"
        ),
    )
    plan_cmd.add_argument(
        "--reject-expired-snapshot",
        action="store_true",
        help=tr("拒绝使用已过期的导入快照"),
    )
    _add_color_option(plan_cmd, top=False)
    _add_language_option(plan_cmd, top=False)

    agent_cmd = add_subparser(
        "agent",
        help_text=tr("启动前台远端代理或管理其配置、根目录与信任"),
        description=tr(
            "无子命令时前台启动远端代理；也支持 config/root/peer 子命令管理持久配置。"
        ),
    )
    agent_cmd.add_argument(
        "--listen",
        metavar="HOST:PORT",
        default=None,
        help=tr("临时覆盖监听地址"),
    )
    agent_cmd.add_argument(
        "--root",
        action="append",
        default=[],
        metavar="ALIAS=PATH:MODE",
        help=tr("临时覆盖允许根（可重复）：别名=路径:ro|rw|full"),
    )
    _add_color_option(agent_cmd, top=False)
    _add_language_option(agent_cmd, top=False)
    agent_sub = agent_cmd.add_subparsers(
        dest="agent_command", metavar=tr("子命令")
    )
    agent_config = add_nested(
        agent_sub,
        "config",
        help_text=tr("查看或修改代理监听配置"),
        description=tr("管理代理持久配置。"),
    )
    agent_config_sub = agent_config.add_subparsers(
        dest="agent_config_command", required=True, metavar=tr("子命令")
    )
    config_show = add_nested(
        agent_config_sub,
        "show",
        help_text=tr("显示代理监听地址与允许根"),
        description=tr("显示当前持久配置（不显示设备私钥）。"),
    )
    _ = config_show
    config_set_listen = add_nested(
        agent_config_sub,
        "set-listen",
        help_text=tr("设置代理监听地址"),
        description=tr("保存新的 HOST:PORT 监听地址。"),
    )
    config_set_listen.add_argument(
        "address", metavar="HOST:PORT", help=tr("新的监听地址")
    )
    agent_root = add_nested(
        agent_sub,
        "root",
        help_text=tr("管理允许的根目录与权限"),
        description=tr("添加、列出、调整或移除允许的根目录。"),
    )
    agent_root_sub = agent_root.add_subparsers(
        dest="agent_root_command", required=True, metavar=tr("子命令")
    )
    root_add = add_nested(
        agent_root_sub,
        "add",
        help_text=tr("添加允许根目录"),
        description=tr("登记一个真实目录及其访问权限（ro、rw 或 full）。"),
    )
    root_add.add_argument("alias", metavar="ALIAS", help=tr("根别名"))
    root_add.add_argument("path", metavar="PATH", help=tr("本地目录路径"))
    root_add.add_argument(
        "--mode",
        required=True,
        choices=("ro", "rw", "full"),
        help=tr("根访问权限：ro、rw 或 full"),
    )
    root_list = add_nested(
        agent_root_sub,
        "list",
        help_text=tr("列出允许根目录"),
        description=tr("列出所有允许根目录、权限与路径。"),
    )
    _ = root_list
    root_set_mode = add_nested(
        agent_root_sub,
        "set-mode",
        help_text=tr("调整允许根权限"),
        description=tr("修改某个允许根的访问权限。"),
    )
    root_set_mode.add_argument("alias", metavar="ALIAS", help=tr("根别名"))
    root_set_mode.add_argument(
        "mode", choices=("ro", "rw", "full"), help=tr("新的根权限")
    )
    root_remove = add_nested(
        agent_root_sub,
        "remove",
        help_text=tr("移除允许根目录"),
        description=tr("从配置中移除某个根别名。"),
    )
    root_remove.add_argument("alias", metavar="ALIAS", help=tr("根别名"))
    agent_peer = add_nested(
        agent_sub,
        "peer",
        help_text=tr("管理受信任的客户端"),
        description=tr("列出或撤销已配对的客户端设备。"),
    )
    agent_peer_sub = agent_peer.add_subparsers(
        dest="agent_peer_command", required=True, metavar=tr("子命令")
    )
    agent_peer_list = add_nested(
        agent_peer_sub,
        "list",
        help_text=tr("列出受信任的客户端"),
        description=tr("列出已配对的客户端设备指纹与配对时间。"),
    )
    _ = agent_peer_list
    agent_peer_revoke = add_nested(
        agent_peer_sub,
        "revoke",
        help_text=tr("撤销客户端信任"),
        description=tr("撤销某个客户端设备的长期信任。"),
    )
    agent_peer_revoke.add_argument(
        "selector", metavar="ID", help=tr("客户端设备指纹或唯一前缀")
    )
    agent_audit = add_nested(
        agent_sub,
        "audit",
        help_text=tr("校验代理审计日志"),
        description=tr("校验审计日志的 HMAC 链与签名头。"),
    )
    agent_audit_sub = agent_audit.add_subparsers(
        dest="agent_audit_command", required=True, metavar=tr("子命令")
    )
    add_nested(
        agent_audit_sub,
        "verify",
        help_text=tr("校验审计日志"),
        description=tr(
            "校验 audit.jsonl 与 audit.jsonl.1 的哈希链、签名头和轮转段。"
        ),
    )

    pair_cmd = add_subparser(
        "pair",
        help_text=tr("与远端代理完成一次性配对"),
        description=tr(
            "使用一次性配对码与远端代理交换并固定 Ed25519 设备证书。"
        ),
    )
    pair_cmd.add_argument(
        "uri",
        metavar="URI",
        help=tr("远端地址，例如 qfs://HOST[:PORT]"),
    )
    pair_cmd.add_argument(
        "--name",
        default=None,
        metavar="NAME",
        help=tr("本次配对的设备显示名称"),
    )
    _add_color_option(pair_cmd, top=False)
    _add_language_option(pair_cmd, top=False)

    peer_cmd = add_subparser(
        "peer",
        help_text=tr("管理本机已配对的远端设备"),
        description=tr("列出或移除已保存的远端设备信任。"),
    )
    peer_sub = peer_cmd.add_subparsers(
        dest="peer_command", required=True, metavar=tr("子命令")
    )
    peer_list = add_nested(
        peer_sub,
        "list",
        help_text=tr("列出已配对设备"),
        description=tr("列出本机已配对的远端设备。"),
    )
    _ = peer_list
    peer_remove = add_nested(
        peer_sub,
        "remove",
        help_text=tr("移除已配对设备"),
        description=tr("移除某个已配对设备的本地信任记录。"),
    )
    peer_remove.add_argument(
        "selector", metavar="SELECTOR", help=tr("设备标识前缀或名称")
    )

    snapshot_cmd = add_subparser(
        "snapshot",
        help_text=tr("导出、导入或管理离线签名快照"),
        description=tr(
            "导出由本机设备密钥签名的 .qfsnap，或验签导入到本地导入区；"
            "导入快照不覆盖角色 SQLite 表，可用于离线只读规划。"
        ),
    )
    _add_color_option(snapshot_cmd, top=False)
    _add_language_option(snapshot_cmd, top=False)
    snapshot_sub = snapshot_cmd.add_subparsers(
        dest="snapshot_command", required=True, metavar=tr("子命令")
    )
    snapshot_export = add_nested(
        snapshot_sub,
        "export",
        help_text=tr("导出签名离线快照"),
        description=tr(
            "读取本机已有角色哈希表，写入由本机设备密钥签名的 .qfsnap 文件。"
        ),
    )
    snapshot_export.add_argument(
        "root", metavar="ROOT", help=tr("包含角色哈希表的本地根目录")
    )
    snapshot_export.add_argument(
        "--role",
        required=True,
        choices=("src", "dst"),
        help=tr("哈希表角色：src 或 dst"),
    )
    snapshot_export.add_argument(
        "--output",
        required=True,
        metavar="FILE",
        help=tr("输出 .qfsnap 文件路径"),
    )
    snapshot_export.add_argument(
        "--valid-for-hours",
        type=_positive_int,
        default=None,
        metavar="N",
        help=tr("可选：设置快照有效小时数（到期仅提示，不阻止使用）"),
    )
    snapshot_import = add_nested(
        snapshot_sub,
        "import",
        help_text=tr("验签并导入离线快照"),
        description=tr(
            "验证 .qfsnap 的 Ed25519 签名与快照完整性，并存入本地导入区。"
        ),
    )
    snapshot_import.add_argument(
        "file", metavar="FILE", help=tr("已导出的 .qfsnap 文件路径")
    )
    snapshot_import.add_argument(
        "--require-trusted-snapshot",
        action="store_true",
        help=tr(
            "要求导入快照的签名设备当前仍可信"
            "（实时核对本机身份与已配对设备）"
        ),
    )
    snapshot_import.add_argument(
        "--reject-expired-snapshot",
        action="store_true",
        help=tr("拒绝导入已过期的快照"),
    )
    add_nested(
        snapshot_sub,
        "list",
        help_text=tr("列出导入区的离线快照"),
        description=tr("列出本地导入区内的快照引用、角色、签名设备与过期信息。"),
    )
    snapshot_remove = add_nested(
        snapshot_sub,
        "remove",
        help_text=tr("移除导入的离线快照"),
        description=tr("从本地导入区移除指定引用并删除其快照文件。"),
    )
    snapshot_remove.add_argument(
        "ref",
        metavar="REF",
        help=tr("导入快照引用（如 snap-xxxxxxxxxxxxxxxx）"),
    )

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
    rules = ExcludeRules(tuple(args.exclude))
    role = Role(args.role)
    if is_remote_uri(args.root):
        return hash_remote(
            args.root,
            role,
            rules,
            rehash=args.rehash,
            jobs=args.jobs,
            console=console,
        )
    root = validate_root(args.root)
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
    if is_remote_uri(args.src):
        raise UsageError(tr("目前仅目标端支持远端 URI。"))
    if is_remote_uri(args.dst):
        return plan_remote(
            args.src,
            args.dst,
            delete=args.delete,
            no_pager=args.no_pager,
            console=console,
            require_trusted_snapshot=args.require_trusted_snapshot,
            reject_expired_snapshot=args.reject_expired_snapshot,
        )
    src_loaded = load_plan_input(
        args.src,
        Role.SRC,
        require_trusted=args.require_trusted_snapshot,
        reject_expired=args.reject_expired_snapshot,
    )
    dst_loaded = load_plan_input(
        args.dst,
        Role.DST,
        require_trusted=args.require_trusted_snapshot,
        reject_expired=args.reject_expired_snapshot,
    )
    warning_lines: list[str] = []
    if src_loaded is not None:
        src_snapshot, _signed, src_record = src_loaded
        warning_lines.extend(snapshot_warning_messages(src_record))
    else:
        src = validate_root(args.src)
        src_snapshot = load_snapshot(
            src,
            Role.SRC,
            hint=tr("请先运行：qfs hash {root} --role {role}").format(
                root=src, role=Role.SRC.value
            ),
        )
    if dst_loaded is not None:
        dst_snapshot, _signed, dst_record = dst_loaded
        warning_lines.extend(snapshot_warning_messages(dst_record))
    else:
        dst = validate_root(args.dst)
        if src_loaded is None:
            ensure_roots_distinct(src, dst)
        dst_snapshot = load_snapshot(
            dst,
            Role.DST,
            hint=tr("请先运行：qfs hash {root} --role {role}").format(
                root=dst, role=Role.DST.value
            ),
        )
    if src_loaded is not None or dst_loaded is not None:
        for warning in warning_lines:
            console.message(warning)
        console.message(
            tr(
                "提示：使用导入快照进行离线规划；结果仅基于快照元数据，"
                "真正执行仍需连接目标端并核对基线。"
            )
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
    if args.rehash and args.use_existing_tables:
        raise UsageError(tr("--use-existing-tables 与 --rehash 不能同时使用。"))
    rules = ExcludeRules(tuple(args.exclude))
    if is_remote_uri(args.dst):
        confirm = None
        if not args.yes and not args.dry_run and console.is_in_tty():

            def confirm(message: str) -> bool:
                return _ask_confirmation(console, message)

        return sync_remote(
            args.src,
            args.dst,
            rules,
            delete=args.delete,
            force=args.force,
            no_quarantine=args.no_quarantine,
            dry_run=args.dry_run,
            yes=args.yes,
            rehash=args.rehash,
            use_existing_tables=args.use_existing_tables,
            jobs=args.jobs,
            retries=args.retries,
            resume=not args.no_resume,
            confirm=confirm,
            console=console,
        )
    if args.use_existing_tables:
        raise UsageError(
            tr("--use-existing-tables 目前仅支持远端目标。")
        )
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


def _command_agent(args: argparse.Namespace, console: Console) -> int:
    from qfs.agent_cli import run_agent_command

    return run_agent_command(args, console)


def _command_pair(args: argparse.Namespace, console: Console) -> int:
    from qfs.agent_cli import run_pair_command

    return run_pair_command(args, console)


def _command_peer(args: argparse.Namespace, console: Console) -> int:
    from qfs.agent_cli import run_peer_command

    return run_peer_command(args, console)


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
    command_name = getattr(args, "command", None)
    log_event("debug", "qfs.cli", "command.start", command=command_name)
    try:
        if args.command == "sync":
            result = _command_sync(args, console)
        elif args.command == "hash":
            result = _command_hash(args, console)
        elif args.command == "plan":
            result = _command_plan(args, console)
        elif args.command == "agent":
            result = _command_agent(args, console)
        elif args.command == "pair":
            result = _command_pair(args, console)
        elif args.command == "peer":
            result = _command_peer(args, console)
        elif args.command == "wizard":
            result = _command_wizard(args, console)
        elif args.command == "snapshot":
            result = run_snapshot_command(args, console)
        else:
            raise UsageError(tr("未知命令：{command}").format(command=args.command))
        log_event(
            "debug",
            "qfs.cli",
            "command.finish",
            command=command_name,
            exit_code=result,
        )
        return result
    except QfsError as exc:
        log_event(
            "warning",
            "qfs.cli",
            "command.failed",
            command=command_name,
            error_code=getattr(exc, "code", None),
            exc=exc,
        )
        console.error(tr("错误：{message}").format(message=exc))
        return exc.exit_code
    except KeyboardInterrupt:
        log_event(
            "warning",
            "qfs.cli",
            "command.interrupted",
            command=command_name,
        )
        console.error(tr("错误：已中断。"))
        return 130
