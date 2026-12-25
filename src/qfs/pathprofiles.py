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
import unicodedata
from dataclasses import dataclass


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
