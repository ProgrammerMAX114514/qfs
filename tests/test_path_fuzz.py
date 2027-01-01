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

from __future__ import annotations

import random

import pytest

from qfs.errors import RootError, UsageError
from qfs.fs import validate_rel_path
from qfs.net.uri import validate_subpath
from qfs.pathprofiles import (
    MAX_REL_PATH_BYTES,
    POSIX,
    WINDOWS,
    has_forbidden_controls,
    path_rule_violation,
)

_SEED = 20270101
_ROUNDS = 200
_PROFILES = (WINDOWS, POSIX)
_RESERVED = frozenset(
    {
        "con",
        "prn",
        "aux",
        "nul",
        *(f"com{i}" for i in range(1, 10)),
        *(f"lpt{i}" for i in range(1, 10)),
    }
)
_VIOLATIONS = frozenset(
    {
        "type",
        "empty",
        "encoding",
        "too_long",
        "control",
        "absolute",
        "segment",
        "reserved",
        "windows_chars",
        "windows_trailing",
        "windows_reserved",
    }
)
_ATOMS = (
    "a",
    "file.txt",
    "dir-1",
    "中文",
    "😀",
    "CON",
    "con.txt",
    "NUL",
    "com1",
    "LPT9.log",
    ".qfs",
    ".QFS",
    "..",
    ".",
    "...",
    "trail.",
    "trail ",
    "a:b",
    "a*b",
    "a?b",
    'a"b',
    "a|b",
    "a<b",
    "a>b",
    "back\\slash",
    "\x00",
    "\x1b",
    "\x7f",
    "\x85",
    "\u202e",
)


def _candidate(rng: random.Random) -> str:
    mode = rng.randrange(10)
    if mode in (0, 1):
        parts = [rng.choice(_ATOMS) for _ in range(rng.randrange(1, 6))]
        return "/".join(parts)
    if mode in (2, 3):
        return "".join(
            chr(rng.randrange(0, 0x2500))
            for _ in range(rng.randrange(0, 40))
        )
    if mode == 4:
        base = "a" * rng.randrange(1, 30)
        return "/".join([base, base, base])
    if mode == 5:
        length = MAX_REL_PATH_BYTES + rng.randrange(-2, 3)
        segment = "a" * max(1, length)
        if rng.random() < 0.5 and len(segment) > 2:
            return segment[: len(segment) // 2] + "/" + segment[len(segment) // 2 :]
        return segment
    if mode == 6:
        return rng.choice(
            [
                "",
                "/",
                "//",
                "/abs/path",
                "a//b",
                "a/./b",
                "a/../b",
                "a/",
                "./a",
                "../a",
                "a/.qfs/b",
                "a/.QFS/b",
            ]
        )
    if mode == 7:
        return "x/" + rng.choice(_ATOMS) + "/y"
    if mode == 8:
        # Include lone surrogates to exercise encoding rejection.
        return "ok/" + chr(rng.randrange(0xD800, 0xE000)) + "/tail"
    chars = "abcXYZ019/\\:*?\"<>| ._-中文😀\x00\x1b\x7f\x85"
    return "".join(
        rng.choice(chars) for _ in range(rng.randrange(1, 50))
    )


def _assert_accepted(path: str, profile, strict: bool) -> None:
    encoded = path.encode("utf-8")
    assert 0 < len(encoded) <= MAX_REL_PATH_BYTES
    assert not has_forbidden_controls(path)
    assert not path.startswith("/") and not path.endswith("/")
    parts = path.split("/")
    windows_rules = strict or profile is WINDOWS
    for part in parts:
        assert part not in ("", ".", "..")
        assert part.lower() != ".qfs"
        if windows_rules:
            assert not any(char in '\\:*?"<>|' for char in part)
            assert not part.endswith((" ", "."))
            assert part.split(".", 1)[0].lower() not in _RESERVED


def test_path_rule_fuzz_fixed_seed_boundaries() -> None:
    rng = random.Random(_SEED)
    accepted = 0
    rejected = 0
    for _ in range(_ROUNDS):
        candidate = _candidate(rng)
        profile = rng.choice(_PROFILES)
        strict = rng.random() < 0.5
        reason = path_rule_violation(
            candidate, profile, strict_windows=strict
        )
        if reason is None:
            accepted += 1
            _assert_accepted(candidate, profile, strict)
            validate_rel_path(candidate, profile)
            if strict and candidate:
                assert validate_subpath(candidate) == candidate
            # Identity keys are deterministic and bounded for accepted paths.
            key = profile.key(candidate)
            assert isinstance(key, str) and key
        else:
            rejected += 1
            assert reason in _VIOLATIONS
            if profile is WINDOWS or reason not in {
                "windows_chars",
                "windows_trailing",
                "windows_reserved",
            }:
                with pytest.raises(RootError):
                    validate_rel_path(candidate, profile)
            if strict and candidate:
                with pytest.raises((RootError, UsageError)):
                    validate_subpath(candidate)
    assert accepted > 0
    assert rejected > 0


def test_path_rule_fuzz_current_profile_and_uri_subpath() -> None:
    rng = random.Random(_SEED + 1)
    for _ in range(_ROUNDS):
        candidate = _candidate(rng)
        reason = path_rule_violation(candidate, WINDOWS, strict_windows=True)
        uri_reason = path_rule_violation(
            candidate, POSIX, strict_windows=True
        )
        assert reason == uri_reason
        if candidate == "":
            assert reason == "empty"
            assert validate_subpath("") == ""
            continue
        if reason is None:
            assert validate_subpath(candidate) == candidate
            with pytest.raises(UsageError):
                validate_subpath(candidate + "\x00")
        else:
            with pytest.raises(UsageError):
                validate_subpath(candidate)
