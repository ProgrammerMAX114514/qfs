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

"""Client sessions and typed RPC helpers for talking to a qfs agent."""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from pathlib import Path
from typing import Any

from qfs.errors import PortableError, ProtocolError, RemoteError
from qfs.exclude import ExcludeRules
from qfs.i18n import tr
from qfs.models import HashSnapshot, Role
from qfs.net.identity import (
    Peer,
    PeerStore,
    client_state_dir,
    ensure_private_dir,
    load_or_create_identity,
)
from qfs.net.permissions import RootMode, mode_allows
from qfs.portable import (
    decode_snapshot,
    to_hash_snapshot,
)
from qfs.net.protocol import (
    FrameType,
    Message,
    pack_envelope,
    unpack_envelope,
)
from qfs.net.transport import (
    ALPN_SESSION,
    DEFAULT_CONNECT_TIMEOUT,
    MessageTransport,
    create_session_client_ssl_context,
    open_client_tls,
)
from qfs.net.uri import RemoteTarget

_REMOTE_ERROR_KEYS = {
    "permission_denied": "远端根“{root}”权限不足：需要 {required} 权限。",
    "root_not_found": "远端不存在根别名：{alias}",
    "invalid_root": "远端允许根目录无效：{alias}",
    "invalid_target": "远端目标路径不存在或不是真实目录。",
    "invalid_path": "远端路径无效。",
    "missing_table": "远端缺少 {role} 角色哈希表，请先在目标端执行 qfs hash。",
    "lock_busy": "远端目标正被其他操作占用：{root}",
    "hash_failed": "远端哈希计算失败。",
    "table_error": "远端哈希表读取失败。",
    "unknown_operation": "远端不支持的操作：{operation}",
    "invalid_request": "远端请求格式无效。",
    "unpaired": "尚未与该远端设备配对。",
    "internal_error": "远端内部错误。",
    "plan_invalid": "远端拒绝执行计划：存在未解决的路径类型冲突或无法安全移除的障碍。",
    "plan_mismatch": "远端重新生成的计划与发送端计划不一致，请重新运行。",
    "stale_plan": "目标端哈希表在规划后发生变化，请重新运行。",
    "unfinished_execution": (
        "目标端存在未完成或失败的历史执行记录；"
        "请重新哈希后再执行，不能复用旧表。"
    ),
    "insufficient_space": "远端目标可用空间不足：至少还需 {size}。",
    "audit_failed": "无法写入审计日志，已拒绝执行。",
    "create_dir_failed": "远端无法创建目标目录。",
    "receive_prepare_failed": "远端无法准备接收文件。",
    "invalid_job": "传输项与已确认的计划不一致。",
    "digest_mismatch": "远端校验 BLAKE3 摘要不一致。",
    "size_mismatch": "远端上传数据长度不完整。",
    "commit_failed": "远端无法提交目标文件。",
    "write_failed": "远端写入目标文件失败。",
    "too_many_streams": "远端并发上传流过多，请稍后重试。",
}


def remote_error_from_code(
    code: str, args: dict[str, Any] | None = None
) -> RemoteError:
    values = args or {}
    template = _REMOTE_ERROR_KEYS.get(code)
    if template is None:
        message = tr("远端错误：{code}").format(code=code)
    else:
        try:
            message = tr(template).format(**values)
        except (KeyError, IndexError):
            message = tr("远端错误：{code}").format(code=code)
    return RemoteError(message, code=code, args=dict(values))


class RemoteSession:
    """An authenticated TLS session to a paired qfs agent."""

    def __init__(
        self,
        target: RemoteTarget,
        *,
        client_state_dir_path: Path | None = None,
        timeout: float = DEFAULT_CONNECT_TIMEOUT,
    ) -> None:
        self.target = target
        state_dir = (
            ensure_private_dir(client_state_dir_path)
            if client_state_dir_path is not None
            else client_state_dir()
        )
        self.identity = load_or_create_identity(state_dir)
        self.peers = PeerStore(state_dir)
        candidates = self.peers.find_for_endpoint(target.host, target.port)
        if not candidates:
            raise RemoteError(
                tr("尚未与该远端设备配对。"), code="unpaired"
            )
        context = create_session_client_ssl_context(
            self.identity, [peer.cert_pem for peer in candidates]
        )
        self._tls = open_client_tls(
            context,
            target.host,
            target.port,
            expect_alpn=ALPN_SESSION,
            timeout=timeout,
        )
        self._tls.settimeout(None)
        self.transport = MessageTransport(self._tls)
        der = self._tls.getpeercert(binary_form=True)
        fingerprint = (
            hashlib.sha256(der).hexdigest() if isinstance(der, bytes) else ""
        )
        peer = next((p for p in candidates if p.id == fingerprint), None)
        if peer is None:
            self.close()
            raise RemoteError(
                tr("远端证书与已配对设备不匹配。"), code="unpaired"
            )
        self.peer: Peer = peer
        self._next_stream = 1

    def __enter__(self) -> "RemoteSession":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def close(self) -> None:
        self.transport.close()

    def call(
        self,
        op: str,
        params: dict[str, Any],
        *,
        timeout: float | None = None,
        body: bytes = b"",
        progress: Callable[[dict[str, Any]], None] | None = None,
    ) -> tuple[dict[str, Any], bytes]:
        stream_id = self._next_stream
        self._next_stream += 2
        request = pack_envelope({"op": op, "params": params}, body)
        self.transport.send_message(FrameType.REQUEST, stream_id, request)
        if timeout is not None:
            self._tls.settimeout(timeout)
        try:
            while True:
                message: Message = self.transport.recv_message()
                if message.stream_id != stream_id:
                    continue
                if message.ftype is FrameType.CONTROL:
                    if progress is not None:
                        try:
                            control_header, _control_body = unpack_envelope(
                                message.payload
                            )
                        except ProtocolError:
                            continue
                        if (
                            control_header.get("type")
                            == "hash_progress"
                        ):
                            try:
                                progress(control_header)
                            except Exception:
                                pass
                    continue
                if message.ftype is FrameType.ERROR:
                    try:
                        header, _body = unpack_envelope(message.payload)
                    except ProtocolError:
                        raise RemoteError(
                            tr("远端错误：{code}").format(code="error_frame")
                        ) from None
                    error = header.get("error", {})
                    code = str(error.get("code", "internal_error"))
                    args = error.get("args", {})
                    if not isinstance(args, dict):
                        args = {}
                    raise remote_error_from_code(code, args)
                if message.ftype is not FrameType.RESPONSE:
                    continue
                try:
                    header, body = unpack_envelope(message.payload)
                except ProtocolError as exc:
                    raise RemoteError(
                        tr("远端响应格式无效。")
                    ) from exc
                if not header.get("ok", False):
                    error = header.get("error", {})
                    if not isinstance(error, dict):
                        error = {}
                    code = str(error.get("code", "internal_error"))
                    args = error.get("args", {})
                    if not isinstance(args, dict):
                        args = {}
                    raise remote_error_from_code(code, args)
                return header, body
        finally:
            if timeout is not None:
                self._tls.settimeout(None)


def remote_roots(session: RemoteSession) -> list[dict[str, str]]:
    header, _body = session.call("roots_list", {})
    raw = header.get("roots", [])
    if not isinstance(raw, list):
        raise RemoteError(tr("远端响应格式无效。"))
    roots: list[dict[str, str]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        alias = item.get("alias")
        mode = item.get("mode")
        if isinstance(alias, str) and isinstance(mode, str):
            roots.append({"alias": alias, "mode": mode})
    return roots


def remote_check_permission(
    session: RemoteSession, alias: str, required: RootMode
) -> RootMode:
    roots = remote_roots(session)
    match = next((item for item in roots if item["alias"] == alias), None)
    if match is None:
        raise remote_error_from_code("root_not_found", {"alias": alias})
    try:
        actual = RootMode(match["mode"])
    except ValueError:
        raise remote_error_from_code("internal_error", {}) from None
    if not mode_allows(actual, required):
        raise remote_error_from_code(
            "permission_denied",
            {"root": alias, "required": required.value, "actual": actual.value},
        )
    return actual


def remote_hash(
    session: RemoteSession,
    target: RemoteTarget,
    role: Role,
    rules: ExcludeRules,
    *,
    rehash: bool = False,
    jobs: int | None = None,
    progress: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    header, _body = session.call(
        "hash",
        {
            "alias": target.alias,
            "subpath": target.subpath,
            "role": role.value,
            "rules": list(rules.patterns),
            "rehash": bool(rehash),
            "jobs": jobs,
        },
        progress=progress,
    )
    return header


def remote_table_snapshot(
    session: RemoteSession,
    target: RemoteTarget,
    role: Role = Role.DST,
) -> HashSnapshot:
    header, body = session.call(
        "table_get",
        {
            "alias": target.alias,
            "subpath": target.subpath,
            "role": role.value,
        },
    )
    portable = decode_snapshot(body)
    if portable.role is not role:
        raise RemoteError(tr("远端快照角色与请求不一致。"))
    try:
        return to_hash_snapshot(portable)
    except PortableError as exc:
        raise RemoteError(str(exc)) from exc


def remote_list_dir(
    session: RemoteSession, target: RemoteTarget
) -> list[dict[str, str]]:
    header, _body = session.call(
        "dir_list",
        {"alias": target.alias, "subpath": target.subpath},
    )
    raw = header.get("entries", [])
    if not isinstance(raw, list):
        raise RemoteError(tr("远端响应格式无效。"))
    entries: list[dict[str, str]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        name = item.get("name")
        kind = item.get("kind")
        if isinstance(name, str) and isinstance(kind, str):
            entries.append({"name": name, "kind": kind})
    return entries
