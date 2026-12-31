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

"""CLI handlers for qfs agent, pair, and peer commands."""

from __future__ import annotations

import argparse
import getpass
import os
import sys
import time

from qfs.agent_config import AgentConfigStore, effective_config
from qfs.errors import QfsError, UsageError
from qfs.i18n import tr
from qfs.log import log_event
from qfs.net.audit import AuditError, AuditLog
from qfs.net.identity import (
    PeerStore,
    TrustedClients,
    cert_pem_expiry_warning,
    certificate_expiry_warning,
    client_state_dir,
    load_identity,
)
from qfs.net.pairing import pair_with_agent
from qfs.net.permissions import parse_root_mode
from qfs.net.server import AgentServer
from qfs.net.uri import format_endpoint, parse_host_port, parse_remote_endpoint
from qfs.output import Console
from qfs.terminal import sanitize_terminal_text


def _read_tty_key(timeout: float = 0.2) -> str | None:
    if os.name == "nt":
        import msvcrt

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if msvcrt.kbhit():
                return msvcrt.getwch()
            time.sleep(0.03)
        return None
    import select

    try:
        ready, _w, _x = select.select([sys.stdin], [], [], timeout)
    except (OSError, ValueError):
        return None
    if not ready:
        return None
    try:
        return sys.stdin.read(1)
    except OSError:
        return None


def _agent_key_loop(server: AgentServer, console: Console) -> None:
    console.message(tr("按 P 生成一次性配对码，按 Ctrl-C 退出。"))
    while True:
        key = _read_tty_key()
        if key is None:
            continue
        if key == "" or key == "\x03":
            # On Windows msvcrt.getwch() returns Ctrl+C as \x03 instead of
            # raising KeyboardInterrupt; treat it (and POSIX EOF) as exit.
            return
        if key in ("p", "P"):
            invite = server.invitations.create_invitation()
            log_event(
                "info",
                "agent.cli",
                "pair.invitation_created",
            )
            console.message(
                tr(
                    "一次性配对码：{code}（5 分钟内有效，仅可使用一次）"
                ).format(code=invite.code)
            )


def _run_agent_foreground(args: argparse.Namespace, console: Console) -> int:
    store = AgentConfigStore()
    stored = store.load()
    config = effective_config(
        stored,
        listen=getattr(args, "listen", None),
        root_overrides=getattr(args, "root", None) or None,
    )
    if not config.roots:
        raise UsageError(
            tr("尚未配置允许的根目录，请先使用 qfs agent root add 添加。")
        )
    server = AgentServer(config)
    host, port = server.bind()
    log_event(
        "info",
        "agent.cli",
        "agent.started",
        listen=format_endpoint(host, port),
        device_id=server.identity.device_id,
    )
    console.message(
        tr("qfs agent 已启动，监听 {address}").format(
            address=format_endpoint(host, port)
        )
    )
    console.message(
        tr("设备指纹：{fingerprint}").format(
            fingerprint=server.identity.device_id
        )
    )
    expiry_warning = certificate_expiry_warning(
        server.identity.certificate,
        device_id=server.identity.device_id,
    )
    if expiry_warning:
        console.message(expiry_warning)
    for root in config.roots:
        console.message(
            tr("允许根 {alias}（{mode}）：{path}").format(
                alias=sanitize_terminal_text(root.alias),
                mode=root.mode.value,
                path=sanitize_terminal_text(str(root.path)),
            )
        )
    if not console.is_in_tty():
        console.message(
            tr("标准输入不是终端，无法通过 P 生成配对码。")
        )
    server.start_background()
    try:
        if console.is_in_tty():
            _agent_key_loop(server, console)
        else:
            server.wait()
    except KeyboardInterrupt:
        pass
    finally:
        server.stop()
    log_event("info", "agent.cli", "agent.stopped")
    console.message(tr("qfs agent 已停止。"))
    return 0


def _print_roots(console: Console, config) -> None:
    if not config.roots:
        console.message(tr("允许的根目录：无"))
        return
    console.message(tr("允许的根目录："))
    for root in config.roots:
        console.message(
            f"  {sanitize_terminal_text(root.alias)}  "
            f"[{root.mode.value}]  {sanitize_terminal_text(str(root.path))}"
        )


def run_agent_command(args: argparse.Namespace, console: Console) -> int:
    command = getattr(args, "agent_command", None)
    if command is None:
        return _run_agent_foreground(args, console)
    store = AgentConfigStore()
    if command == "config":
        sub = getattr(args, "agent_config_command", None)
        if sub == "show":
            config = store.load()
            console.message(
                tr("监听地址：{address}").format(
                    address=config.listen_address
                )
            )
            _print_roots(console, config)
            return 0
        if sub == "set-listen":
            host, port = parse_host_port(args.address, default_port=None)
            store.set_listen(host, port)
            console.message(
                tr("已更新监听地址：{address}").format(
                    address=format_endpoint(host, port)
                )
            )
            return 0
    if command == "root":
        sub = getattr(args, "agent_root_command", None)
        if sub == "add":
            store.add_root(
                args.alias, args.path, parse_root_mode(args.mode)
            )
            console.message(
                tr("已添加根目录：{alias}（{mode}）→ {path}").format(
                    alias=sanitize_terminal_text(args.alias),
                    mode=args.mode,
                    path=sanitize_terminal_text(args.path),
                )
            )
            return 0
        if sub == "list":
            _print_roots(console, store.load())
            return 0
        if sub == "set-mode":
            store.set_root_mode(
                args.alias, parse_root_mode(args.mode)
            )
            console.message(
                tr("已更新根权限：{alias} → {mode}").format(
                    alias=sanitize_terminal_text(args.alias),
                    mode=args.mode,
                )
            )
            return 0
        if sub == "remove":
            store.remove_root(args.alias)
            console.message(
                tr("已移除根目录：{alias}").format(
                    alias=sanitize_terminal_text(args.alias)
                )
            )
            return 0
    if command == "peer":
        sub = getattr(args, "agent_peer_command", None)
        clients = TrustedClients(store.state_dir)
        if sub == "list":
            try:
                agent_identity = load_identity(store.state_dir)
            except (QfsError, OSError):
                agent_identity = None
            if agent_identity is not None:
                warning = certificate_expiry_warning(
                    agent_identity.certificate,
                    device_id=agent_identity.device_id,
                )
                if warning:
                    console.message(warning)
            items = clients.list()
            if not items:
                console.message(tr("暂无受信任的客户端。"))
                return 0
            for item in items:
                console.message(
                    f"{sanitize_terminal_text(item.device_id)}  "
                    f"{sanitize_terminal_text(item.paired_at)}"
                )
                warning = cert_pem_expiry_warning(
                    item.cert_pem, device_id=item.device_id
                )
                if warning:
                    console.message(warning)
            return 0
        if sub == "revoke":
            removed = clients.revoke(args.selector)
            log_event(
                "info",
                "agent.cli",
                "trust.client_revoked",
                device_id=removed.device_id,
            )
            console.message(
                tr("已撤销客户端信任：{device}").format(
                    device=sanitize_terminal_text(removed.device_id[:16])
                )
            )
            return 0
    if command == "audit":
        sub = getattr(args, "agent_audit_command", None)
        if sub == "verify":
            try:
                result = AuditLog.verify_existing(store.state_dir)
            except AuditError as exc:
                log_event(
                    "warning",
                    "agent.cli",
                    "audit.verify_failed",
                    exc=exc,
                )
                console.error(
                    tr("错误：{message}").format(
                        message=sanitize_terminal_text(str(exc))
                    )
                )
                return 2
            console.message(
                tr(
                    "审计日志校验通过：{current} 条当前记录，"
                    "{rotated} 条上一段记录。"
                ).format(
                    current=result.current_records,
                    rotated=result.rotated_records,
                )
            )
            if result.recovered_bytes:
                console.message(
                    tr("已恢复审计日志尾部：截断 {bytes} 字节。").format(
                        bytes=result.recovered_bytes
                    )
                )
            return 0
    raise UsageError(
        tr("未知命令：{command}").format(command=str(command))
    )


def run_pair_command(args: argparse.Namespace, console: Console) -> int:
    host, port = parse_remote_endpoint(args.uri)
    try:
        code = getpass.getpass(tr("请输入一次性配对码："))
    except EOFError as exc:
        raise UsageError(tr("未输入配对码。")) from exc
    if not code.strip():
        raise UsageError(tr("配对码不能为空。"))
    try:
        peer = pair_with_agent(host, port, code, name=args.name)
    except QfsError as exc:
        log_event(
            "warning",
            "agent.pair",
            "pair.failed",
            host=host,
            port=port,
            exc=exc,
        )
        raise
    log_event(
        "info",
        "agent.pair",
        "pair.completed",
        host=host,
        port=port,
        device_id=peer.id,
    )
    console.message(
        tr("已配对设备：{name}（{id}）@{address}").format(
            name=sanitize_terminal_text(peer.name),
            id=sanitize_terminal_text(peer.id),
            address=sanitize_terminal_text(peer.endpoint_label),
        )
    )
    return 0


def run_peer_command(args: argparse.Namespace, console: Console) -> int:
    store = PeerStore(client_state_dir())
    command = getattr(args, "peer_command", None)
    if command == "list":
        try:
            local_identity = load_identity(client_state_dir())
        except (QfsError, OSError):
            local_identity = None
        if local_identity is not None:
            warning = certificate_expiry_warning(
                local_identity.certificate,
                device_id=local_identity.device_id,
            )
            if warning:
                console.message(warning)
        peers = store.list()
        if not peers:
            console.message(tr("尚未配对任何设备。"))
            return 0
        for peer in peers:
            console.message(
                f"{sanitize_terminal_text(peer.name)}  "
                f"{sanitize_terminal_text(peer.id)}  "
                f"{sanitize_terminal_text(peer.endpoint_label)}"
            )
            warning = cert_pem_expiry_warning(
                peer.cert_pem, device_id=peer.id
            )
            if warning:
                console.message(warning)
        return 0
    if command == "remove":
        removed = store.remove(args.selector)
        log_event(
            "info",
            "agent.cli",
            "trust.peer_removed",
            device_id=removed.id,
        )
        console.message(
            tr("已移除设备：{name}（{id}）").format(
                name=sanitize_terminal_text(removed.name),
                id=sanitize_terminal_text(removed.id[:16]),
            )
        )
        return 0
    raise UsageError(
        tr("未知命令：{command}").format(command=str(command))
    )
