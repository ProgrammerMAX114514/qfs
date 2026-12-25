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

"""Product version parsing, tag mapping, and git build information."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

_NUMBER = r"(?:0|[1-9][0-9]*)"
_CANONICAL_RE = re.compile(
    rf"^(?P<major>{_NUMBER})\.(?P<minor>{_NUMBER})\.(?P<patch>{_NUMBER})"
    rf"(?:(?P<pre_kind>b|rc)(?P<pre_number>0|[1-9][0-9]*))?$"
)
_TAG_RE = re.compile(
    rf"^(?P<major>{_NUMBER})\.(?P<minor>{_NUMBER})\.(?P<patch>{_NUMBER})"
    rf"(?:-(?P<pre>beta(?:\.[1-9][0-9]*)?|rc\.[1-9][0-9]*))?$"
)
_GIT_HASH_RE = re.compile(r"^[0-9a-f]{4,64}$")


@dataclass(frozen=True, slots=True)
class ParsedVersion:
    major: int
    minor: int
    patch: int
    pre_kind: str | None = None
    pre_number: int | None = None

    def canonical(self) -> str:
        base = f"{self.major}.{self.minor}.{self.patch}"
        if self.pre_kind is None:
            return base
        return f"{base}{self.pre_kind}{self.pre_number}"


def parse_version(text: str) -> ParsedVersion:
    """Parse a canonical PEP 440 product version (no post/dev/local parts)."""
    if not isinstance(text, str):
        raise ValueError("version must be a string")
    match = _CANONICAL_RE.fullmatch(text)
    if match is None:
        raise ValueError(f"invalid canonical version: {text!r}")
    kind = match.group("pre_kind")
    number = match.group("pre_number")
    return ParsedVersion(
        major=int(match.group("major")),
        minor=int(match.group("minor")),
        patch=int(match.group("patch")),
        pre_kind=kind,
        pre_number=int(number) if number is not None else None,
    )


def is_canonical_version(text: str) -> bool:
    try:
        parse_version(text)
    except ValueError:
        return False
    return True


def canonical_from_tag(tag: str) -> str:
    """Map a release tag such as 0.1.0-beta.1 to canonical 0.1.0b1."""
    if not isinstance(tag, str):
        raise ValueError("tag must be a string")
    match = _TAG_RE.fullmatch(tag)
    if match is None:
        raise ValueError(f"invalid release tag: {tag!r}")
    base = f"{match.group('major')}.{match.group('minor')}.{match.group('patch')}"
    pre = match.group("pre")
    if pre is None:
        return base
    if pre == "beta":
        return f"{base}b0"
    if pre.startswith("beta."):
        return f"{base}b{pre.split('.', 1)[1]}"
    if pre.startswith("rc."):
        return f"{base}rc{pre.split('.', 1)[1]}"
    raise ValueError(f"invalid release tag: {tag!r}")


def tag_from_version(version: str) -> str:
    """Map a canonical version such as 0.1.0b0 to release tag 0.1.0-beta."""
    parsed = parse_version(version)
    base = f"{parsed.major}.{parsed.minor}.{parsed.patch}"
    if parsed.pre_kind is None:
        return base
    if parsed.pre_kind == "b":
        if parsed.pre_number == 0:
            return f"{base}-beta"
        return f"{base}-beta.{parsed.pre_number}"
    if parsed.pre_kind == "rc":
        return f"{base}-rc.{parsed.pre_number}"
    raise ValueError(f"unsupported pre-release kind: {parsed.pre_kind}")


def find_git_root(start: Path) -> Path | None:
    """Walk upward from start looking for a .git directory or gitfile."""
    try:
        current = Path(start).resolve()
    except OSError:
        current = Path(start).absolute()
    if current.is_file():
        current = current.parent
    for candidate in (current, *current.parents):
        git_marker = candidate / ".git"
        try:
            if git_marker.exists() or git_marker.is_symlink():
                return candidate
        except OSError:
            continue
    return None


def _msys_to_windows_path(entry: str) -> str | None:
    if len(entry) >= 3 and entry[0] == "/" and entry[1].isalpha() and entry[2] == "/":
        return f"{entry[1].upper()}:{entry[2:]}".replace("/", "\\")
    return None


def find_git_executable() -> str | None:
    """Locate git, including common Windows install and MSYS PATH entries."""
    override = os.environ.get("QFS_GIT")
    if override:
        candidate = Path(override).expanduser()
        if candidate.is_file():
            return str(candidate)
    which = shutil.which("git")
    if which:
        return which
    search_dirs: list[Path] = []
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        if not entry:
            continue
        search_dirs.append(Path(entry))
        converted = _msys_to_windows_path(entry)
        if converted:
            search_dirs.append(Path(converted))
    if os.name == "nt":
        for env_name in ("ProgramFiles", "ProgramFiles(x86)", "ProgramW6432"):
            base = os.environ.get(env_name)
            if base:
                search_dirs.extend(
                    (
                        Path(base) / "Git" / "cmd",
                        Path(base) / "Git" / "bin",
                    )
                )
        local = os.environ.get("LOCALAPPDATA")
        if local:
            search_dirs.extend(
                (
                    Path(local) / "Programs" / "Git" / "cmd",
                    Path(local) / "Programs" / "Git" / "bin",
                )
            )
        try:
            import winreg

            for hive, subkey in (
                (winreg.HKEY_CURRENT_USER, r"SOFTWARE\GitForWindows"),
                (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\GitForWindows"),
                (
                    winreg.HKEY_LOCAL_MACHINE,
                    r"SOFTWARE\WOW6432Node\GitForWindows",
                ),
            ):
                try:
                    with winreg.OpenKey(hive, subkey) as key:
                        install_path, _kind = winreg.QueryValueEx(
                            key, "InstallPath"
                        )
                except OSError:
                    continue
                if isinstance(install_path, str) and install_path:
                    root = Path(install_path)
                    search_dirs.extend((root / "cmd", root / "bin"))
        except ImportError:
            pass
    names = ("git.exe", "git") if os.name == "nt" else ("git",)
    for directory in search_dirs:
        for name in names:
            candidate = directory / name
            try:
                if candidate.is_file():
                    return str(candidate)
            except OSError:
                continue
    return None


def short_git_commit(repo_root: Path) -> str | None:
    """Return git's short HEAD hash, or None when unavailable."""
    git = find_git_executable()
    if git is None:
        return None
    try:
        result = subprocess.run(
            [git, "rev-parse", "--short", "HEAD"],
            cwd=str(repo_root),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=3.0,
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    if result.returncode != 0:
        return None
    value = (result.stdout or "").strip()
    if not _GIT_HASH_RE.fullmatch(value):
        return None
    return value


def git_worktree_dirty(repo_root: Path) -> bool:
    """Return True when git reports tracked or untracked non-ignored changes."""
    git = find_git_executable()
    if git is None:
        return False
    try:
        result = subprocess.run(
            [git, "status", "--porcelain", "--untracked-files=normal"],
            cwd=str(repo_root),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=3.0,
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return False
    if result.returncode != 0:
        return False
    return bool((result.stdout or "").strip())


def format_version_line(
    version: str | None = None,
    *,
    repo_root: Path | None = None,
) -> str:
    """Format the non-localized --version line with optional git information."""
    if version is None:
        from qfs import __version__ as version
    parse_version(version)
    line = f"qfs {version}"
    search_root = (
        Path(repo_root).resolve()
        if repo_root is not None
        else Path(__file__).resolve().parent
    )
    git_root = find_git_root(search_root)
    if git_root is None:
        return line
    commit = short_git_commit(git_root)
    if not commit:
        return line
    if git_worktree_dirty(git_root):
        return f"{line} (git {commit}-dirty)"
    return f"{line} (git {commit})"
