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

"""Configurable network limits and timeout defaults for qfs agent/client."""

from __future__ import annotations

import json
import math
import os
from collections.abc import Mapping
from dataclasses import dataclass, fields

NET_LIMITS_ENV = "QFS_NET_LIMITS"

_INT_FIELDS = frozenset(
    {"max_connections", "max_per_ip", "max_pair_connections"}
)


@dataclass(frozen=True, slots=True)
class NetLimits:
    """Connection admission, idle timeout, and heartbeat settings."""

    connect: float = 10.0
    handshake: float = 10.0
    max_connections: int = 64
    max_per_ip: int = 8
    max_pair_connections: int = 4
    session_idle: float = 300.0
    exec_idle: float = 120.0
    rpc_idle: float = 30.0
    hash_idle: float = 120.0
    heartbeat: float = 5.0
    watchdog: float = 1.0
    stop_join: float = 5.0
    send_stall: float = 30.0
    legacy_rpc_idle: float = 300.0
    legacy_long_op_idle: float = 6.0 * 3600.0

    def __post_init__(self) -> None:
        for field in fields(self):
            value = getattr(self, field.name)
            if isinstance(value, bool):
                raise ValueError(f"网络限额 {field.name} 不能是布尔值。")
            if field.name in _INT_FIELDS:
                if not isinstance(value, int) or value < 1:
                    raise ValueError(
                        f"网络限额 {field.name} 必须为正整数。"
                    )
            else:
                if not isinstance(value, (int, float)):
                    raise ValueError(f"网络限额 {field.name} 必须为数值。")
                if not math.isfinite(float(value)) or float(value) <= 0:
                    raise ValueError(
                        f"网络限额 {field.name} 必须为正的有限数值。"
                    )

    @classmethod
    def from_env(
        cls,
        environ: Mapping[str, str] | None = None,
        *,
        base: "NetLimits | None" = None,
    ) -> "NetLimits":
        """Load defaults with optional per-field JSON overrides."""
        current = base if base is not None else cls()
        env = os.environ if environ is None else environ
        raw = env.get(NET_LIMITS_ENV)
        if raw is None or not raw.strip():
            return current
        try:
            data = json.loads(raw)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{NET_LIMITS_ENV} 必须是合法的 JSON 对象。") from exc
        if not isinstance(data, dict):
            raise ValueError(f"{NET_LIMITS_ENV} 必须是 JSON 对象。")
        known = {field.name for field in fields(cls)}
        unknown = sorted(set(data) - known)
        if unknown:
            raise ValueError(
                f"{NET_LIMITS_ENV} 包含未知字段：{', '.join(unknown)}"
            )
        values: dict[str, object] = {
            field.name: getattr(current, field.name) for field in fields(cls)
        }
        for name, value in data.items():
            if name in _INT_FIELDS:
                if isinstance(value, bool) or not isinstance(value, int):
                    raise ValueError(
                        f"{NET_LIMITS_ENV} 的 {name} 必须为整数。"
                    )
                values[name] = value
            else:
                if isinstance(value, bool) or not isinstance(value, (int, float)):
                    raise ValueError(
                        f"{NET_LIMITS_ENV} 的 {name} 必须为数值。"
                    )
                values[name] = float(value)
        return cls(**values)  # type: ignore[arg-type]
