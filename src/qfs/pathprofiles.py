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

"""Path identity profiles used for cross-device snapshot comparison."""

from __future__ import annotations

import os
import re
import unicodedata
from dataclasses import dataclass

MAX_REL_PATH_BYTES = 32_768
_WINDOWS_FORBIDDEN_CHARS = frozenset('\\:*?"<>|')
_FORBIDDEN_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_WINDOWS_RESERVED_NAMES = frozenset(
    {
        "con",
        "prn",
        "aux",
        "nul",
        *(f"com{index}" for index in range(1, 10)),
        *(f"lpt{index}" for index in range(1, 10)),
    }
)


@dataclass(frozen=True, slots=True)
class PathProfile:
    """Rules mapping a relative POSIX path to a filesystem identity key."""

    name: str
    casefold: bool
    unicode_norm: str = "NFC"

    def key(self, rel_path: str) -> str:
        normalized = unicodedata.normalize(self.unicode_norm, rel_path)
        if self.casefold:
            return normalized.lower()
        return normalized


WINDOWS = PathProfile(name="windows", casefold=True)
POSIX = PathProfile(name="posix", casefold=False)
MACOS = PathProfile(name="macos", casefold=True)

SUPPORTED_PROFILES: dict[str, PathProfile] = {
    profile.name: profile for profile in (WINDOWS, POSIX, MACOS)
}


def default_profile() -> PathProfile:
    """Return the identity profile of the current local filesystem."""
    if os.name == "nt":
        return WINDOWS
    return POSIX


def default_profile_name() -> str:
    return default_profile().name


def resolve_profile(name: str) -> PathProfile:
    """Look up a profile by its wire name, rejecting unknown values."""
    try:
        return SUPPORTED_PROFILES[name]
    except KeyError as exc:
        raise ValueError(f"unsupported path profile: {name!r}") from exc


def compute_path_key(rel_path: str, profile: PathProfile | None = None) -> str:
    return (profile or default_profile()).key(rel_path)


def is_forbidden_control(character: str) -> bool:
    """Return whether a character is a C0/C1 control or DEL."""
    code = ord(character)
    return code < 0x20 or 0x7F <= code <= 0x9F


def has_forbidden_controls(text: str) -> bool:
    """Return whether text contains any C0/C1 control or DEL character."""
    return _FORBIDDEN_CONTROL_RE.search(text) is not None


def path_rule_violation(
    rel_path: object,
    profile: PathProfile | None = None,
    *,
    strict_windows: bool = False,
    allow_empty: bool = False,
    max_bytes: int = MAX_REL_PATH_BYTES,
) -> str | None:
    """Return a rule violation code for a root-relative POSIX path, or None.

    Shared rules apply everywhere: a string, non-empty unless allowed, at most
    ``max_bytes`` UTF-8 bytes, no C0/C1/DEL controls, no absolute path or empty
    segments, no ``.``/``..`` segments, and no ``.qfs`` segment (any case).
    Windows rules (forbidden characters, trailing space/dot, reserved device
    names) apply only for the Windows profile or when ``strict_windows`` is
    set. URI subpaths use ``strict_windows=True`` on every platform.
    """
    if not isinstance(rel_path, str):
        return "type"
    if rel_path == "":
        return None if allow_empty else "empty"
    try:
        encoded = rel_path.encode("utf-8")
    except UnicodeEncodeError:
        return "encoding"
    if len(encoded) > max_bytes:
        return "too_long"
    if has_forbidden_controls(rel_path):
        return "control"
    if rel_path.startswith("/"):
        return "absolute"
    if rel_path.endswith("/"):
        return "segment"
    active = profile or default_profile()
    windows_rules = strict_windows or active.name == "windows"
    for part in rel_path.split("/"):
        if part in ("", ".", ".."):
            return "segment"
        if part.lower() == ".qfs":
            return "reserved"
        if windows_rules:
            if any(char in _WINDOWS_FORBIDDEN_CHARS for char in part):
                return "windows_chars"
            if part.endswith((" ", ".")):
                return "windows_trailing"
            stem = part.split(".", 1)[0].lower()
            if stem in _WINDOWS_RESERVED_NAMES:
                return "windows_reserved"
    return None
