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

"""Remote target URI and endpoint parsing for qfs agents."""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urlsplit

from qfs.errors import UsageError
from qfs.i18n import tr

DEFAULT_PORT = 7443

_ALIAS_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_RESERVED_WINDOWS_NAMES = {
    "con",
    "prn",
    "aux",
    "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
}
_FORBIDDEN_SEGMENT_CHARS = set('\\:*?"<>|')


@dataclass(frozen=True, slots=True)
class RemoteTarget:
    host: str
    port: int
    alias: str
    subpath: str = ""

    @property
    def endpoint(self) -> tuple[str, int]:
        return (self.host.lower(), self.port)

    @property
    def address(self) -> str:
        return format_endpoint(self.host, self.port)

    def __str__(self) -> str:
        path = self.alias if not self.subpath else f"{self.alias}/{self.subpath}"
        return f"qfs://{self.address}/{path}"


def format_endpoint(host: str, port: int) -> str:
    if ":" in host and not host.startswith("["):
        return f"[{host}]:{port}"
    return f"{host}:{port}"


def is_remote_uri(value: str) -> bool:
    return value.lower().startswith("qfs://")


def validate_alias(alias: str) -> str:
    if not isinstance(alias, str) or not _ALIAS_RE.fullmatch(alias):
        raise UsageError(
            tr(
                "无效的根别名：{alias}（仅允许字母、数字、点、下划线和连字符，"
                "以字母或数字开头，最长 64 个字符）"
            ).format(alias=alias)
        )
    return alias


def validate_subpath(subpath: str) -> str:
    if not subpath:
        return ""
    if "\x00" in subpath or "\\" in subpath or subpath.startswith("/"):
        raise UsageError(
            tr("无效的远端子路径：{path}").format(path=subpath)
        )
    parts = subpath.split("/")
    for part in parts:
        if part in ("", ".", ".."):
            raise UsageError(
                tr("无效的远端子路径：{path}").format(path=subpath)
            )
        if part.lower() == ".qfs":
            raise UsageError(
                tr("远端子路径不得包含保留名称：{path}").format(path=subpath)
            )
        if any(
            ord(char) < 0x20 or char in _FORBIDDEN_SEGMENT_CHARS
            for char in part
        ):
            raise UsageError(
                tr("无效的远端子路径：{path}").format(path=subpath)
            )
        if part.endswith((" ", ".")):
            raise UsageError(
                tr("无效的远端子路径：{path}").format(path=subpath)
            )
        stem = part.split(".", 1)[0].lower()
        if stem in _RESERVED_WINDOWS_NAMES:
            raise UsageError(
                tr("无效的远端子路径：{path}").format(path=subpath)
            )
    return subpath


def _parse_host_port(
    host: str | None, port: int | None, raw: str
) -> tuple[str, int]:
    if not host:
        raise UsageError(tr("远端 URI 缺少主机名：{uri}").format(uri=raw))
    if any(char.isspace() for char in host):
        raise UsageError(tr("远端 URI 主机名无效：{uri}").format(uri=raw))
    resolved_port = DEFAULT_PORT if port is None else port
    if not 1 <= resolved_port <= 65535:
        raise UsageError(tr("远端端口无效：{port}").format(port=resolved_port))
    return host, resolved_port


def parse_remote_target(text: str) -> RemoteTarget:
    """Parse ``qfs://HOST[:PORT]/ALIAS[/SUBPATH]`` strictly."""
    if not isinstance(text, str) or not is_remote_uri(text):
        raise UsageError(tr("无效的远端 URI：{uri}").format(uri=text))
    try:
        parts = urlsplit(text)
        port = parts.port
    except ValueError as exc:
        raise UsageError(tr("无效的远端 URI：{uri}").format(uri=text)) from exc
    if parts.scheme.lower() != "qfs":
        raise UsageError(tr("无效的远端 URI：{uri}").format(uri=text))
    if parts.username is not None or parts.password is not None:
        raise UsageError(
            tr("远端 URI 不允许包含用户信息：{uri}").format(uri=text)
        )
    if parts.query or parts.fragment:
        raise UsageError(
            tr("远端 URI 不允许包含查询或片段：{uri}").format(uri=text)
        )
    if "%" in parts.path or "%" in parts.netloc:
        raise UsageError(
            tr("远端 URI 不允许使用百分号编码：{uri}").format(uri=text)
        )
    host, resolved_port = _parse_host_port(
        parts.hostname, port, text
    )
    raw_path = parts.path
    if raw_path in ("", "/"):
        raise UsageError(tr("远端 URI 缺少根别名：{uri}").format(uri=text))
    if raw_path.startswith("//"):
        raise UsageError(tr("无效的远端路径：{uri}").format(uri=text))
    trimmed = raw_path[1:]
    if trimmed.endswith("/"):
        trimmed = trimmed[:-1]
    segments = trimmed.split("/")
    if not segments or any(segment == "" for segment in segments):
        raise UsageError(tr("无效的远端路径：{uri}").format(uri=text))
    alias = validate_alias(segments[0])
    subpath = validate_subpath("/".join(segments[1:]))
    return RemoteTarget(
        host=host, port=resolved_port, alias=alias, subpath=subpath
    )


def parse_remote_endpoint(text: str) -> tuple[str, int]:
    """Parse ``qfs://HOST[:PORT]`` used by pairing."""
    if not isinstance(text, str) or not is_remote_uri(text):
        raise UsageError(tr("无效的远端 URI：{uri}").format(uri=text))
    try:
        parts = urlsplit(text)
        port = parts.port
    except ValueError as exc:
        raise UsageError(tr("无效的远端 URI：{uri}").format(uri=text)) from exc
    if parts.scheme.lower() != "qfs":
        raise UsageError(tr("无效的远端 URI：{uri}").format(uri=text))
    if parts.username is not None or parts.password is not None:
        raise UsageError(
            tr("远端 URI 不允许包含用户信息：{uri}").format(uri=text)
        )
    if parts.query or parts.fragment:
        raise UsageError(
            tr("远端 URI 不允许包含查询或片段：{uri}").format(uri=text)
        )
    if parts.path not in ("", "/"):
        raise UsageError(
            tr("配对时请只提供主机与端口：{uri}").format(uri=text)
        )
    return _parse_host_port(parts.hostname, port, text)


def parse_host_port(
    text: str, *, default_port: int | None = None
) -> tuple[str, int]:
    """Parse a listen address such as ``127.0.0.1:7443``."""
    raw = text.strip()
    if not raw:
        raise UsageError(tr("监听地址不能为空。"))
    host: str
    port_text: str | None
    if raw.startswith("["):
        close = raw.find("]")
        if close < 0:
            raise UsageError(
                tr("无效的监听地址：{address}").format(address=text)
            )
        host = raw[1:close]
        rest = raw[close + 1 :]
        if rest.startswith(":"):
            port_text = rest[1:]
        elif rest == "":
            port_text = None
        else:
            raise UsageError(
                tr("无效的监听地址：{address}").format(address=text)
            )
    elif raw.count(":") == 1:
        host, port_text = raw.split(":", 1)
    elif raw.count(":") > 1:
        # Unbracketed IPv6 is accepted only when no port is supplied.
        host, port_text = raw, None
    else:
        host, port_text = raw, None
    host = host.strip()
    if not host:
        raise UsageError(tr("监听地址缺少主机名：{address}").format(address=text))
    port: int | None
    if port_text is None:
        port = default_port
    else:
        try:
            port = int(port_text)
        except ValueError as exc:
            raise UsageError(
                tr("无效的端口：{port}").format(port=port_text)
            ) from exc
    if port is None:
        raise UsageError(tr("监听地址缺少端口：{address}").format(address=text))
    if not 1 <= port <= 65535:
        raise UsageError(tr("无效的端口：{port}").format(port=port))
    return host, port
