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
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from qfs.errors import PortableError, RemoteError
from qfs.exclude import ExcludeRules
from qfs.i18n import tr
from qfs.log import log_event
from qfs.models import HashSnapshot, Role
from qfs.net.dispatch import (
    Dispatcher,
    remote_error_from_code,
)
from qfs.net.identity import (
    Peer,
    PeerStore,
    cert_pem_expiry_warning,
    certificate_expiry_warning,
    client_state_dir,
    ensure_private_dir,
    load_or_create_identity,
)
from qfs.net.limits import NetLimits
from qfs.net.permissions import RootMode, mode_allows
from qfs.portable import (
    decode_snapshot,
    to_hash_snapshot,
)
from qfs.net.transport import (
    ALPN_SESSION,
    MessageTransport,
    create_session_client_ssl_context,
    open_client_tls,
)
from qfs.net.uri import RemoteTarget

__all__ = [
    "DIR_LIST_PAGE_LIMIT",
    "RemoteSession",
    "remote_check_permission",
    "remote_error_from_code",
    "remote_hash",
    "remote_list_dir",
    "remote_list_dir_page",
    "remote_roots",
    "remote_table_snapshot",
]

DIR_LIST_PAGE_LIMIT = 1000
_WARNED_EXPIRY: set[str] = set()


def _warn_expiry_once(key: str, message: str | None) -> None:
    if not message or key in _WARNED_EXPIRY:
        return
    _WARNED_EXPIRY.add(key)
    print(message, file=sys.stderr, flush=True)


class RemoteSession:
    """An authenticated TLS session to a paired qfs agent."""

    def __init__(
        self,
        target: RemoteTarget,
        *,
        client_state_dir_path: Path | None = None,
        timeout: float | None = None,
        limits: NetLimits | None = None,
        negotiate: bool = True,
    ) -> None:
        self.target = target
        self.limits = limits if limits is not None else NetLimits.from_env()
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
        connect_timeout = (
            self.limits.connect if timeout is None else float(timeout)
        )
        self._tls = open_client_tls(
            context,
            target.host,
            target.port,
            expect_alpn=ALPN_SESSION,
            timeout=connect_timeout,
        )
        self._tls.settimeout(None)
        self.transport = MessageTransport(self._tls)
        der = self._tls.getpeercert(binary_form=True)
        fingerprint = (
            hashlib.sha256(der).hexdigest() if isinstance(der, bytes) else ""
        )
        peer = next((p for p in candidates if p.id == fingerprint), None)
        if peer is None:
            log_event(
                "warning",
                "net.client",
                "auth.peer_mismatch",
                alias=target.alias,
            )
            self.transport.close()
            raise RemoteError(
                tr("远端证书与已配对设备不匹配。"), code="unpaired"
            )
        self.peer: Peer = peer
        log_event(
            "info",
            "net.client",
            "session.established",
            alias=target.alias,
            peer_id=peer.id,
            device_id=self.identity.device_id,
        )
        _warn_expiry_once(
            f"local:{self.identity.device_id}",
            certificate_expiry_warning(
                self.identity.certificate,
                device_id=self.identity.device_id,
            ),
        )
        _warn_expiry_once(
            f"peer:{peer.id}",
            cert_pem_expiry_warning(peer.cert_pem, device_id=peer.id),
        )
        self.dispatcher = Dispatcher(self.transport, limits=self.limits)
        if negotiate:
            try:
                self.dispatcher.negotiate()
            except BaseException as exc:
                log_event(
                    "warning",
                    "net.client",
                    "session.negotiate_failed",
                    alias=target.alias,
                    peer_id=peer.id,
                    exc=exc,
                )
                self.dispatcher.close()
                raise

    def __enter__(self) -> "RemoteSession":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def close(self) -> None:
        log_event(
            "debug",
            "net.client",
            "session.closing",
            alias=self.target.alias,
            peer_id=self.peer.id,
        )
        self.dispatcher.close()

    def call(
        self,
        op: str,
        params: dict[str, Any],
        *,
        timeout: float | None = None,
        body: bytes = b"",
        progress: Callable[[dict[str, Any]], None] | None = None,
        kind: str | None = None,
        cancel_event: Any = None,
    ) -> tuple[dict[str, Any], bytes]:
        return self.dispatcher.call(
            op,
            params,
            body=body,
            progress=progress,
            timeout=timeout,
            kind=kind,
            cancel_event=cancel_event,
        )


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


def _parse_dir_entries(
    header: dict[str, Any],
) -> tuple[list[dict[str, str]], str | None]:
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
    next_cursor = header.get("next_cursor")
    if not isinstance(next_cursor, str) or not next_cursor:
        next_cursor = None
    return entries, next_cursor


def remote_list_dir_page(
    session: RemoteSession,
    target: RemoteTarget,
    *,
    limit: int = DIR_LIST_PAGE_LIMIT,
    cursor: str | None = None,
) -> tuple[list[dict[str, str]], str | None]:
    params: dict[str, Any] = {
        "alias": target.alias,
        "subpath": target.subpath,
        "limit": limit,
    }
    if cursor:
        params["cursor"] = cursor
    header, _body = session.call("dir_list", params)
    return _parse_dir_entries(header)


def remote_list_dir(
    session: RemoteSession, target: RemoteTarget
) -> list[dict[str, str]]:
    entries: list[dict[str, str]] = []
    cursor: str | None = None
    while True:
        page, next_cursor = remote_list_dir_page(
            session, target, cursor=cursor
        )
        entries.extend(page)
        if not next_cursor:
            break
        if next_cursor == cursor:
            raise RemoteError(tr("远端响应格式无效。"))
        cursor = next_cursor
    return entries
