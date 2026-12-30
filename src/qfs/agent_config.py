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

"""Persistent agent configuration: listen address and authorized roots."""

from __future__ import annotations

import os
import stat
from dataclasses import dataclass, field
from pathlib import Path

from qfs.errors import RemoteError, RootError, UsageError
from qfs.fs import (
    _stat_is_reparse,
    api_path,
    paths_overlap,
    validate_rel_path,
    validate_root,
)
from qfs.i18n import tr
from qfs.net.identity import (
    agent_state_dir,
    ensure_private_dir,
    read_private_json,
    write_private_json,
)
from qfs.net.permissions import RootMode, parse_root_mode
from qfs.net.uri import (
    format_endpoint,
    parse_host_port,
    validate_alias,
)

DEFAULT_LISTEN_HOST = "127.0.0.1"
DEFAULT_LISTEN_PORT = 7443


@dataclass(frozen=True, slots=True)
class AgentRoot:
    alias: str
    path: str
    mode: RootMode

    def to_dict(self) -> dict[str, str]:
        return {"alias": self.alias, "path": self.path, "mode": self.mode.value}


@dataclass(slots=True)
class AgentConfig:
    listen_host: str = DEFAULT_LISTEN_HOST
    listen_port: int = DEFAULT_LISTEN_PORT
    roots: list[AgentRoot] = field(default_factory=list)

    @property
    def listen_address(self) -> str:
        return format_endpoint(self.listen_host, self.listen_port)

    def root(self, alias: str) -> AgentRoot | None:
        for item in self.roots:
            if item.alias == alias:
                return item
        return None

    def to_dict(self) -> dict[str, object]:
        return {
            "listen": self.listen_address,
            "roots": [item.to_dict() for item in self.roots],
        }


@dataclass(frozen=True, slots=True)
class ResolvedTarget:
    alias: str
    root_path: Path
    target_dir: Path
    subpath: str
    mode: RootMode


def parse_root_override(text: str) -> AgentRoot:
    """Parse ``ALIAS=PATH:MODE`` from --root."""
    if "=" not in text:
        raise UsageError(
            tr("无效的根覆盖参数：{value}（格式：别名=路径:权限）").format(
                value=text
            )
        )
    alias_text, rest = text.split("=", 1)
    if ":" not in rest:
        raise UsageError(
            tr("无效的根覆盖参数：{value}（格式：别名=路径:权限）").format(
                value=text
            )
        )
    path_text, mode_text = rest.rsplit(":", 1)
    alias = validate_alias(alias_text)
    mode = parse_root_mode(mode_text)
    if path_text.strip() == "":
        raise UsageError(
            tr("无效的根覆盖参数：{value}（格式：别名=路径:权限）").format(
                value=text
            )
        )
    try:
        path = validate_root(path_text)
    except RootError as exc:
        raise UsageError(str(exc)) from exc
    return AgentRoot(alias=alias, path=str(path), mode=mode)


def _validate_root_list(roots: list[AgentRoot]) -> None:
    seen_aliases: set[str] = set()
    resolved: list[tuple[AgentRoot, Path]] = []
    for item in roots:
        alias = validate_alias(item.alias)
        if alias != item.alias:
            raise UsageError(
                tr("无效的根别名：{alias}").format(alias=item.alias)
            )
        if alias.casefold() in seen_aliases:
            raise UsageError(
                tr("根别名重复：{alias}").format(alias=alias)
            )
        seen_aliases.add(alias.casefold())
        try:
            path = validate_root(item.path)
        except RootError as exc:
            raise UsageError(
                tr("根目录无效（{alias}）：{error}").format(
                    alias=alias, error=exc
                )
            ) from exc
        for other, other_path in resolved:
            if paths_overlap(path, other_path):
                raise UsageError(
                    tr("根目录重叠：{first} 与 {second}").format(
                        first=other.alias, second=alias
                    )
                )
        resolved.append((item, path))


class AgentConfigStore:
    def __init__(self, state_dir: Path | None = None) -> None:
        self.state_dir = ensure_private_dir(
            state_dir if state_dir is not None else agent_state_dir()
        )
        self.path = self.state_dir / "agent.json"

    def load(self) -> AgentConfig:
        data = read_private_json(self.path, {})
        if not data:
            return AgentConfig()
        listen_text = data.get("listen", f"{DEFAULT_LISTEN_HOST}:{DEFAULT_LISTEN_PORT}")
        if not isinstance(listen_text, str):
            raise RemoteError(tr("状态文件格式无效：{path}").format(path=self.path))
        host, port = parse_host_port(listen_text, default_port=DEFAULT_LISTEN_PORT)
        raw_roots = data.get("roots", [])
        if not isinstance(raw_roots, list):
            raise RemoteError(tr("状态文件格式无效：{path}").format(path=self.path))
        roots: list[AgentRoot] = []
        for raw in raw_roots:
            if not isinstance(raw, dict):
                raise RemoteError(
                    tr("状态文件格式无效：{path}").format(path=self.path)
                )
            try:
                alias = str(raw["alias"])
                path = str(raw["path"])
                mode = parse_root_mode(str(raw["mode"]))
            except (KeyError, UsageError) as exc:
                raise RemoteError(
                    tr("状态文件格式无效：{path}").format(path=self.path)
                ) from exc
            roots.append(AgentRoot(alias=alias, path=path, mode=mode))
        return AgentConfig(listen_host=host, listen_port=port, roots=roots)

    def save(self, config: AgentConfig) -> None:
        _validate_root_list(config.roots)
        write_private_json(self.path, config.to_dict())

    def set_listen(self, host: str, port: int) -> AgentConfig:
        config = self.load()
        config.listen_host = host
        config.listen_port = int(port)
        self.save(config)
        return config

    def add_root(self, alias: str, path: str, mode: RootMode) -> AgentConfig:
        config = self.load()
        try:
            real = validate_root(path)
        except RootError as exc:
            raise UsageError(str(exc)) from exc
        candidate = AgentRoot(alias=validate_alias(alias), path=str(real), mode=mode)
        if config.root(candidate.alias) is not None:
            raise UsageError(
                tr("根别名已存在：{alias}").format(alias=candidate.alias)
            )
        _validate_root_list([*config.roots, candidate])
        config.roots.append(candidate)
        self.save(config)
        return config

    def set_root_mode(self, alias: str, mode: RootMode) -> AgentConfig:
        config = self.load()
        updated = [
            AgentRoot(alias=item.alias, path=item.path, mode=mode)
            if item.alias == alias
            else item
            for item in config.roots
        ]
        if not any(item.alias == alias for item in config.roots):
            raise UsageError(tr("根别名不存在：{alias}").format(alias=alias))
        config.roots = updated
        self.save(config)
        return config

    def remove_root(self, alias: str) -> AgentConfig:
        config = self.load()
        if config.root(alias) is None:
            raise UsageError(tr("根别名不存在：{alias}").format(alias=alias))
        config.roots = [item for item in config.roots if item.alias != alias]
        self.save(config)
        return config


def effective_config(
    stored: AgentConfig,
    *,
    listen: str | None = None,
    root_overrides: list[str] | None = None,
) -> AgentConfig:
    host = stored.listen_host
    port = stored.listen_port
    if listen is not None:
        host, port = parse_host_port(listen, default_port=None)
    roots = list(stored.roots)
    if root_overrides:
        roots = [parse_root_override(item) for item in root_overrides]
    _validate_root_list(roots)
    return AgentConfig(listen_host=host, listen_port=port, roots=roots)


def _check_real_dir_chain(root_path: Path, target_dir: Path) -> None:
    raw_root = api_path(root_path)
    try:
        st = os.lstat(raw_root)
    except OSError as exc:
        raise RemoteError(
            tr("允许根目录不存在或无法访问。"), code="invalid_root"
        ) from exc
    if _stat_is_reparse(st) or not stat.S_ISDIR(st.st_mode):
        raise RemoteError(
            tr("允许根目录不是真实目录。"), code="invalid_root"
        )
    relative = target_dir.relative_to(root_path)
    current = root_path
    for part in relative.parts:
        current = current / part
        raw = api_path(current)
        try:
            st = os.lstat(raw)
        except OSError as exc:
            raise RemoteError(
                tr("远端目标路径不存在或无法访问。"), code="invalid_target"
            ) from exc
        if _stat_is_reparse(st) or not stat.S_ISDIR(st.st_mode):
            raise RemoteError(
                tr("远端目标路径不是真实目录。"), code="invalid_target"
            )


def resolve_target(config: AgentConfig, alias: str, subpath: str) -> ResolvedTarget:
    root = config.root(alias)
    if root is None:
        raise RemoteError(
            tr("远端不存在根别名：{alias}").format(alias=alias),
            code="root_not_found",
            args={"alias": alias},
        )
    if subpath is None:
        validated_subpath = ""
    elif not isinstance(subpath, str):
        raise RemoteError(tr("远端路径无效。"), code="invalid_path")
    else:
        validated_subpath = subpath
    if validated_subpath:
        try:
            validate_rel_path(validated_subpath)
        except RootError as exc:
            raise RemoteError(
                tr("远端路径无效。"), code="invalid_path"
            ) from exc
    try:
        root_path = validate_root(root.path)
    except RootError as exc:
        raise RemoteError(
            tr("允许根目录无效：{alias}").format(alias=alias),
            code="invalid_root",
            args={"alias": alias},
        ) from exc
    if validated_subpath:
        target_dir = root_path.joinpath(*validated_subpath.split("/"))
    else:
        target_dir = root_path
    _check_real_dir_chain(root_path, target_dir)
    return ResolvedTarget(
        alias=alias,
        root_path=root_path,
        target_dir=target_dir,
        subpath=validated_subpath,
        mode=root.mode,
    )
