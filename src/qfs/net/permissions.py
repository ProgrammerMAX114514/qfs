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

"""Agent root permission levels and required-operation checks."""

from __future__ import annotations

from enum import StrEnum

from qfs.errors import UsageError
from qfs.i18n import tr


class RootMode(StrEnum):
    RO = "ro"
    RW = "rw"
    FULL = "full"


_MODE_ORDER = {
    RootMode.RO: 0,
    RootMode.RW: 1,
    RootMode.FULL: 2,
}


def parse_root_mode(text: str) -> RootMode:
    try:
        return RootMode(text.strip().lower())
    except ValueError as exc:
        raise UsageError(
            tr("无效的根权限：{mode}（可选 ro、rw、full）").format(mode=text)
        ) from exc


def mode_allows(actual: RootMode, required: RootMode) -> bool:
    return _MODE_ORDER[actual] >= _MODE_ORDER[required]


def required_mode_for_preview(
    *, delete: bool = False, force: bool = False, no_quarantine: bool = False
) -> RootMode:
    if delete or force or no_quarantine:
        return RootMode.FULL
    return RootMode.RO
