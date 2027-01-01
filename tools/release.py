#!/usr/bin/env python3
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

"""Local release verification, changelog preparation, and signed tagging."""

from __future__ import annotations

import argparse
import ast
import datetime as _dt
import hashlib
import os
import re
import stat
import subprocess
import sys
import tarfile
import tomllib
import zipfile
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
_SRC = str(REPO_ROOT / "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from qfs.release_docs import (  # noqa: E402
    EMPTY_MARKERS,
    collect_docs_errors,
    parse_changelog,
)
from qfs.versioning import (  # noqa: E402
    canonical_from_tag,
    find_git_executable,
    is_canonical_version,
    tag_from_version,
)

GIT = "git"
Runner = Callable[..., Any]


class ReleaseError(RuntimeError):
    """Release operation failed with an actionable message."""


def _read_text(path: Path, *, label: str | None = None) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ReleaseError(f"无法读取 {label or path}：{exc}") from exc


def _write_text_atomic(path: Path, text: str) -> None:
    tmp: Path | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(
            f".{path.name}.{os.getpid()}.{_dt.datetime.now().timestamp()}.tmp"
        )
        with open(tmp, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except OSError as exc:
        if tmp is not None:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
        raise ReleaseError(f"无法写入 {path}：{exc}") from exc


def read_source_version(repo_root: Path) -> str:
    init_path = repo_root / "src" / "qfs" / "__init__.py"
    text = _read_text(init_path)
    try:
        tree = ast.parse(text)
    except SyntaxError as exc:
        raise ReleaseError(f"无法解析版本源文件 {init_path}：{exc}") from exc
    versions: list[str] = []
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        if not any(
            isinstance(target, ast.Name) and target.id == "__version__"
            for target in node.targets
        ):
            continue
        if not isinstance(node.value, ast.Constant) or not isinstance(
            node.value.value, str
        ):
            raise ReleaseError("__version__ 必须是字符串字面量。")
        versions.append(node.value.value)
    if not versions:
        raise ReleaseError(f"版本源文件缺少 __version__：{init_path}")
    if len(versions) > 1:
        raise ReleaseError(f"版本源文件包含多个 __version__ 赋值：{init_path}")
    version = versions[0]
    if not is_canonical_version(version):
        raise ReleaseError(f"__version__ 不是规范 PEP 440 版本：{version!r}")
    return version


def _verify_pyproject(repo_root: Path, errors: list[str]) -> None:
    pyproject = repo_root / "pyproject.toml"
    try:
        project = tomllib.loads(_read_text(pyproject))
    except (ReleaseError, tomllib.TOMLDecodeError) as exc:
        errors.append(f"pyproject.toml 无效：{exc}")
        return
    metadata = project.get("project")
    if not isinstance(metadata, dict):
        errors.append("pyproject.toml 缺少 [project] 配置")
        return
    if "version" in metadata:
        errors.append("pyproject.toml 不得保留静态 version 字段")
    if metadata.get("dynamic") != ["version"]:
        errors.append('pyproject.toml 必须声明 dynamic = ["version"]')
    hatch_version = (
        project.get("tool", {}).get("hatch", {}).get("version", {})
        if isinstance(project.get("tool"), dict)
        else {}
    )
    if not isinstance(hatch_version, dict) or hatch_version.get("path") != (
        "src/qfs/__init__.py"
    ):
        errors.append(
            'pyproject.toml 缺少 [tool.hatch.version] path = "src/qfs/__init__.py"'
        )


def _metadata_version(text: str) -> str | None:
    for line in text.splitlines():
        if line.startswith("Version:"):
            return line.split(":", 1)[1].strip()
    return None


def verify_dist_metadata(dist_dir: Path, version: str) -> list[str]:
    """Check wheel/sdist filenames and embedded metadata against version."""
    dist = Path(dist_dir).expanduser().resolve()
    errors: list[str] = []
    if not dist.is_dir():
        return [f"构建产物目录不存在：{dist}"]
    wheels = sorted(dist.glob("qfs-*.whl"))
    sdists = sorted(dist.glob("qfs-*.tar.gz"))
    if not wheels and not sdists:
        return [f"构建产物目录中未找到 qfs 的 .whl 或 .tar.gz：{dist}"]
    expected_prefix = f"qfs-{version}"
    for wheel in wheels:
        if not wheel.name.startswith(f"{expected_prefix}-"):
            errors.append(
                f"wheel 文件名版本与当前版本不一致：{wheel.name}"
                f"（期望 {expected_prefix}-...）"
            )
        try:
            with zipfile.ZipFile(wheel) as archive:
                names = [
                    name
                    for name in archive.namelist()
                    if name.endswith("/METADATA")
                ]
                if not names:
                    errors.append(f"wheel 缺少 METADATA：{wheel.name}")
                    continue
                meta = archive.read(sorted(names)[0]).decode(
                    "utf-8", errors="replace"
                )
        except (OSError, zipfile.BadZipFile, KeyError) as exc:
            errors.append(f"无法读取 wheel {wheel.name}：{exc}")
            continue
        embedded = _metadata_version(meta)
        if embedded != version:
            errors.append(
                f"wheel 元数据版本不一致：{wheel.name} 内为 {embedded!r}，"
                f"期望 {version!r}"
            )
    for sdist in sdists:
        if sdist.name != f"qfs-{version}.tar.gz":
            errors.append(
                f"sdist 文件名版本与当前版本不一致：{sdist.name}"
                f"（期望 qfs-{version}.tar.gz）"
            )
        try:
            with tarfile.open(sdist, "r:gz") as archive:
                members = [
                    member
                    for member in archive.getmembers()
                    if member.name.endswith("/PKG-INFO")
                ]
                if not members:
                    errors.append(f"sdist 缺少 PKG-INFO：{sdist.name}")
                    continue
                handle = archive.extractfile(members[0])
                if handle is None:
                    errors.append(f"sdist 无法读取 PKG-INFO：{sdist.name}")
                    continue
                meta = handle.read().decode("utf-8", errors="replace")
        except (OSError, tarfile.TarError) as exc:
            errors.append(f"无法读取 sdist {sdist.name}：{exc}")
            continue
        embedded = _metadata_version(meta)
        if embedded != version:
            errors.append(
                f"sdist 元数据版本不一致：{sdist.name} 内为 {embedded!r}，"
                f"期望 {version!r}"
            )
    return errors


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    try:
        with open(path, "rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError as exc:
        raise ReleaseError(f"无法读取文件计算校验和：{path}：{exc}") from exc
    return digest.hexdigest()


def _is_link_or_reparse(st: os.stat_result) -> bool:
    if stat.S_ISLNK(st.st_mode):
        return True
    reparse = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return bool(getattr(st, "st_file_attributes", 0) & reparse)


def _scan_dist_files(dist: Path) -> tuple[dict[str, Path], list[str]]:
    """Return top-level regular files in *dist* and reject anything else."""
    files: dict[str, Path] = {}
    errors: list[str] = []
    try:
        entries = sorted(os.scandir(dist), key=lambda item: item.name)
    except OSError as exc:
        return {}, [f"无法读取构建产物目录：{exc}"]
    for entry in entries:
        name = entry.name
        if name == "SHA256SUMS.txt":
            continue
        try:
            st = os.lstat(entry.path)
        except OSError as exc:
            errors.append(f"无法读取构建产物条目 {name}：{exc}")
            continue
        if _is_link_or_reparse(st):
            errors.append(f"构建产物不得包含链接或重解析点：{name}")
        elif stat.S_ISDIR(st.st_mode):
            errors.append(f"构建产物目录不得包含子目录：{name}")
        elif not stat.S_ISREG(st.st_mode):
            errors.append(f"构建产物目录包含非普通文件：{name}")
        else:
            files[name] = Path(entry.path)
    return files, errors


def compute_checksums(dist_dir: Path) -> list[tuple[str, str]]:
    """Return sorted ``(sha256, relative_posix_path)`` pairs for a directory."""
    dist = Path(dist_dir).expanduser().resolve()
    if not dist.is_dir():
        raise ReleaseError(f"校验和目录不存在：{dist}")
    files, scan_errors = _scan_dist_files(dist)
    if scan_errors:
        raise ReleaseError("；".join(scan_errors))
    entries = [
        (_sha256_file(path), name) for name, path in sorted(files.items())
    ]
    if not entries:
        raise ReleaseError(f"目录中没有文件可计算校验和：{dist}")
    return entries


def format_checksums(entries: Sequence[tuple[str, str]]) -> str:
    return "".join(f"{digest}  {name}\n" for digest, name in entries)


def write_checksums(dist_dir: Path) -> Path:
    dist = Path(dist_dir).expanduser().resolve()
    entries = compute_checksums(dist)
    target = dist / "SHA256SUMS.txt"
    _write_text_atomic(target, format_checksums(entries))
    return target


def verify_checksums(dist_dir: Path) -> list[str]:
    """Verify ``SHA256SUMS.txt`` and reject extra files, directories, links."""
    dist = Path(dist_dir).expanduser().resolve()
    target = dist / "SHA256SUMS.txt"
    errors: list[str] = []
    if not dist.is_dir():
        return [f"校验和目录不存在：{dist}"]
    try:
        target_stat = os.lstat(target)
    except FileNotFoundError:
        return [f"缺少校验和文件：{target}"]
    except OSError as exc:
        return [f"无法读取校验和文件：{target}：{exc}"]
    if _is_link_or_reparse(target_stat):
        return [f"校验和文件不得是链接或重解析点：{target}"]
    if not stat.S_ISREG(target_stat.st_mode):
        return [f"校验和文件不是普通文件：{target}"]
    try:
        text = _read_text(target)
    except ReleaseError as exc:
        return [str(exc)]
    expected_entries: dict[str, str] = {}
    seen = 0
    for line_no, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line:
            continue
        parts = line.split(None, 1)
        if len(parts) != 2 or len(parts[0]) != 64 or not parts[1]:
            errors.append(f"SHA256SUMS.txt 第 {line_no} 行格式无效")
            continue
        expected, name = parts[0].lower(), parts[1].strip()
        if (
            "/" in name
            or "\\" in name
            or name in (".", "..")
            or name == "SHA256SUMS.txt"
        ):
            errors.append(f"校验和条目必须是顶层普通文件名：{name}")
            continue
        if name in expected_entries:
            errors.append(f"SHA256SUMS.txt 包含重复条目：{name}")
            continue
        expected_entries[name] = expected
        seen += 1
    files, scan_errors = _scan_dist_files(dist)
    errors.extend(scan_errors)
    for name, expected in expected_entries.items():
        path = files.get(name)
        if path is None:
            errors.append(f"校验和条目对应文件缺失：{name}")
            continue
        try:
            actual = _sha256_file(path)
        except ReleaseError as exc:
            errors.append(str(exc))
            continue
        if actual != expected:
            errors.append(f"校验和不匹配：{name}")
    for name in sorted(files):
        if name not in expected_entries:
            errors.append(f"存在未列入校验和的额外文件：{name}")
    if seen == 0 and not errors:
        errors.append("SHA256SUMS.txt 没有任何有效条目")
    return errors


def verify_repository(
    repo_root: Path,
    *,
    tag: str | None = None,
    git_runner: Runner = subprocess.run,
    dist_dir: Path | None = None,
) -> list[str]:
    """Return all source/documentation/tag consistency errors."""
    root = Path(repo_root).resolve()
    errors: list[str] = []
    try:
        version = read_source_version(root)
    except ReleaseError as exc:
        errors.append(str(exc))
        version = None
    _verify_pyproject(root, errors)
    if version is not None:
        try:
            tag_from_version(version)
        except ValueError as exc:
            errors.append(f"版本无法映射为合法 tag：{exc}")
        errors.extend(collect_docs_errors(root, version))
        if tag is not None:
            try:
                canonical = canonical_from_tag(tag)
            except ValueError as exc:
                errors.append(f"tag 无效：{tag!r}：{exc}")
            else:
                if canonical != version:
                    errors.append(
                        f"tag 与当前版本不一致：tag {tag} 对应 {canonical}，"
                        f"当前版本 {version}"
                    )
        if dist_dir is not None:
            errors.extend(verify_dist_metadata(dist_dir, version))
    if tag is not None:
        errors.extend(_verify_git_tag(root, tag, git_runner))
    return errors


def _git_command(
    git: str, root: Path, args: Sequence[str]
) -> list[str]:
    return [git, "-C", str(root), *args]


def _run_capture(
    command: Sequence[str],
    root: Path,
    runner: Runner,
    *,
    timeout: float = 30.0,
) -> Any:
    return runner(
        list(command),
        cwd=str(root),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def _verify_git_tag(
    root: Path, tag: str, git_runner: Runner
) -> list[str]:
    errors: list[str] = []
    git = find_git_executable()
    if git is None:
        return ["无法运行 git：未找到 git 可执行文件"]
    try:
        exists = _run_capture(
            _git_command(git, root, ["rev-parse", "-q", "--verify", f"refs/tags/{tag}"]),
            root,
            git_runner,
            timeout=10.0,
        )
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        return [f"无法检查 tag：{exc}"]
    if exists.returncode != 0:
        return [f"tag 不存在：{tag}"]
    try:
        kind = _run_capture(
            _git_command(git, root, ["cat-file", "-t", f"refs/tags/{tag}"]),
            root,
            git_runner,
            timeout=10.0,
        )
        if kind.returncode != 0 or (kind.stdout or "").strip() != "tag":
            errors.append(f"tag 不是 annotated tag：{tag}")
        verify = _run_capture(
            _git_command(git, root, ["tag", "-v", tag]),
            root,
            git_runner,
            timeout=30.0,
        )
        if verify.returncode != 0:
            detail = (verify.stderr or "").strip().splitlines()
            summary = detail[-1] if detail else "gpg 校验失败"
            errors.append(f"tag 签名校验失败：{tag}（{summary}）")
        tag_commit = _run_capture(
            _git_command(git, root, ["rev-parse", f"{tag}^{{commit}}"]),
            root,
            git_runner,
            timeout=10.0,
        )
        head = _run_capture(
            _git_command(git, root, ["rev-parse", "HEAD"]),
            root,
            git_runner,
            timeout=10.0,
        )
        if (
            tag_commit.returncode != 0
            or head.returncode != 0
            or (tag_commit.stdout or "").strip()
            != (head.stdout or "").strip()
        ):
            errors.append(f"tag 未指向当前 HEAD（main）：{tag}")
        status = _run_capture(
            _git_command(git, root, ["status", "--porcelain", "--untracked-files=normal"]),
            root,
            git_runner,
            timeout=10.0,
        )
        if status.returncode != 0:
            errors.append("无法读取工作树状态")
        elif (status.stdout or "").strip():
            errors.append("工作树不干净，不能验证或创建发布 tag")
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        errors.append(f"检查 tag 失败：{exc}")
    return errors


def _release_note_skeleton(tag: str, canonical: str, date_str: str) -> dict[str, str]:
    return {
        "en": (
            f"# Release Notes - qfs {tag}\n\n"
            f"Release date: {date_str}\n"
            f"Package: qfs {canonical} (sdist / wheel)\n\n"
            "## Highlights\n\n"
            "- TODO: summarize the main user-visible changes.\n\n"
            "## Changes\n\n"
            "- TODO: list notable additions, changes, and fixes.\n\n"
            "## Verification\n\n"
            "- TODO: record tests and checks run for this release.\n\n"
            "## Notes\n\n"
            "- TODO: add compatibility, migration, or security notes if any.\n"
        ),
        "zh-CN": (
            f"# 发布说明 - qfs {tag}\n\n"
            f"Release date: {date_str}\n"
            f"Package: qfs {canonical} (sdist / wheel)\n\n"
            "## 要点\n\n"
            "- TODO：概述本版本主要的用户可见变化。\n\n"
            "## 变更\n\n"
            "- TODO：列出重要新增、调整与修复。\n\n"
            "## 验证\n\n"
            "- TODO：记录本版本执行的测试与校验。\n\n"
            "## 备注\n\n"
            "- TODO：补充兼容性、迁移或安全说明。\n"
        ),
    }


_UNRELEASED_LINK_RE = re.compile(r"^\[Unreleased\]:\s*(\S+)\s*$")


def _update_changelog_links(
    text: str, *, tag: str, previous_tag: str | None
) -> str:
    """Maintain trailing Keep a Changelog compare-link definitions."""
    lines = text.splitlines()
    for index, raw in enumerate(lines):
        match = _UNRELEASED_LINK_RE.match(raw.strip())
        if match is None:
            continue
        url = match.group(1)
        if "/compare/" not in url:
            return text
        base = url.rsplit("/compare/", 1)[0]
        lines[index] = f"[Unreleased]: {base}/compare/{tag}...HEAD"
        label = f"[{tag}]:"
        if not any(line.strip().startswith(label) for line in lines):
            if previous_tag:
                entry = f"[{tag}]: {base}/compare/{previous_tag}...{tag}"
            else:
                entry = f"[{tag}]: {base}/releases/tag/{tag}"
            lines.insert(index + 1, entry)
        return "\n".join(lines).rstrip() + "\n"
    return text


def _prepare_changelog_text(
    text: str, *, language: str, tag: str, date_str: str
) -> str:
    doc = parse_changelog(text, language=language)
    if any(section.tag == tag for section in doc.releases):
        raise ReleaseError(f"CHANGELOG 已存在目标版本节：{tag}（{language}）")
    if doc.unreleased.empty:
        raise ReleaseError(
            f"CHANGELOG 的 [Unreleased] 为空（{language}），没有可发布的变更。"
        )
    lines = text.splitlines()
    start = next(
        index
        for index, line in enumerate(lines)
        if line.strip() == "## [Unreleased]"
    )
    end = next(
        (
            index
            for index in range(start + 1, len(lines))
            if lines[index].startswith("## [")
        ),
        len(lines),
    )
    body = lines[start + 1 : end]
    while body and not body[0].strip():
        body.pop(0)
    while body and not body[-1].strip():
        body.pop()
    if not body:
        raise ReleaseError(f"CHANGELOG 的 [Unreleased] 没有内容（{language}）。")
    marker = EMPTY_MARKERS[language]
    post = lines[end:]
    new_lines = (
        lines[:start]
        + ["## [Unreleased]", "", marker, "", f"## [{tag}] - {date_str}", ""]
        + body
        + ([""] if post else [])
        + post
    )
    new_text = "\n".join(new_lines).rstrip() + "\n"
    previous_tag = doc.releases[0].tag if doc.releases else None
    new_text = _update_changelog_links(
        new_text, tag=tag, previous_tag=previous_tag
    )
    try:
        new_doc = parse_changelog(new_text, language=language)
    except ValueError as exc:
        raise ReleaseError(
            f"迁移后的 CHANGELOG 结构无效（{language}）：{exc}"
        ) from exc
    if new_doc.releases[0].tag != tag or not new_doc.unreleased.empty:
        raise ReleaseError(
            f"迁移后的 CHANGELOG 未生成预期版本节或 [Unreleased] 未清空（{language}）"
        )
    return new_text


def prepare_release(
    repo_root: Path,
    tag: str,
    *,
    date_str: str | None = None,
) -> list[str]:
    """Move [Unreleased] into a new version section and create note skeletons."""
    root = Path(repo_root).resolve()
    version = read_source_version(root)
    try:
        canonical = canonical_from_tag(tag)
    except ValueError as exc:
        raise ReleaseError(f"tag 无效：{tag!r}：{exc}") from exc
    if canonical != version:
        raise ReleaseError(
            f"tag 与当前版本不一致：tag {tag} 对应 {canonical}，"
            f"当前版本 {version}"
        )
    if date_str is None:
        date_str = _dt.date.today().isoformat()
    try:
        _dt.date.fromisoformat(date_str)
    except ValueError as exc:
        raise ReleaseError(f"日期无效：{date_str!r}（应为 YYYY-MM-DD）") from exc
    if len(date_str) != 10:
        raise ReleaseError(f"日期无效：{date_str!r}（应为 YYYY-MM-DD）")

    planned: list[tuple[Path, str]] = []
    for language, filename in (
        ("en", "CHANGELOG.md"),
        ("zh-CN", "CHANGELOG.zh-CN.md"),
    ):
        path = root / filename
        text = _read_text(path, label=filename)
        try:
            new_text = _prepare_changelog_text(
                text, language=language, tag=tag, date_str=date_str
            )
        except ValueError as exc:
            raise ReleaseError(f"{filename} 结构错误：{exc}") from exc
        planned.append((path, new_text))
    notes_dir = root / ".github" / "release-notes"
    for filename in (f"{tag}.md", f"{tag}.zh-CN.md"):
        path = notes_dir / filename
        if path.exists():
            raise ReleaseError(f"发布说明文件已存在，拒绝覆盖：{path}")
    skeletons = _release_note_skeleton(tag, version, date_str)
    planned.append((notes_dir / f"{tag}.md", skeletons["en"]))
    planned.append((notes_dir / f"{tag}.zh-CN.md", skeletons["zh-CN"]))
    changed: list[str] = []
    for path, text in planned:
        _write_text_atomic(path, text)
        changed.append(path.relative_to(root).as_posix())
    return changed


def _run_git_checked(
    root: Path, args: Sequence[str], runner: Runner, *, timeout: float = 120.0
) -> Any:
    git = find_git_executable()
    if git is None:
        raise ReleaseError("无法运行 git：未找到 git 可执行文件")
    try:
        result = _run_capture(
            _git_command(git, root, args), root, runner, timeout=timeout
        )
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise ReleaseError(f"执行 git {' '.join(args)} 失败：{exc}") from exc
    return result


def create_release_tag(
    repo_root: Path,
    tag: str,
    *,
    git_runner: Runner = subprocess.run,
) -> None:
    """Create a signed annotated tag after all preconditions pass."""
    root = Path(repo_root).resolve()
    errors = verify_repository(root, tag=None, git_runner=git_runner)
    if errors:
        raise ReleaseError(
            "发布校验未通过，拒绝创建 tag：\n"
            + "\n".join(f"- {item}" for item in errors)
        )
    version = read_source_version(root)
    try:
        canonical = canonical_from_tag(tag)
    except ValueError as exc:
        raise ReleaseError(f"tag 无效：{tag!r}：{exc}") from exc
    if canonical != version:
        raise ReleaseError(
            f"tag 与当前版本不一致：tag {tag} 对应 {canonical}，"
            f"当前版本 {version}"
        )
    status = _run_git_checked(
        root,
        ["status", "--porcelain", "--untracked-files=normal"],
        git_runner,
        timeout=15.0,
    )
    if status.returncode != 0:
        raise ReleaseError("无法检查工作树状态，拒绝创建 tag。")
    if (status.stdout or "").strip():
        raise ReleaseError("工作树不干净，请先提交或清理改动后再创建 tag。")
    branch = _run_git_checked(
        root, ["rev-parse", "--abbrev-ref", "HEAD"], git_runner, timeout=10.0
    )
    head = _run_git_checked(
        root, ["rev-parse", "HEAD"], git_runner, timeout=10.0
    )
    on_main = (
        branch.returncode == 0
        and (branch.stdout or "").strip() == "main"
    )
    if not on_main:
        main_ref = _run_git_checked(
            root,
            ["rev-parse", "--verify", "main"],
            git_runner,
            timeout=10.0,
        )
        on_main = (
            main_ref.returncode == 0
            and head.returncode == 0
            and (main_ref.stdout or "").strip()
            == (head.stdout or "").strip()
        )
    if not on_main:
        raise ReleaseError("只能在 main 分支（或与 main 指向同一提交时）创建发布 tag。")
    exists = _run_git_checked(
        root,
        ["rev-parse", "-q", "--verify", f"refs/tags/{tag}"],
        git_runner,
        timeout=10.0,
    )
    if exists.returncode == 0:
        raise ReleaseError(f"tag 已存在：{tag}")
    result = _run_git_checked(
        root,
        ["tag", "-s", tag, "-m", f"qfs {tag}"],
        git_runner,
        timeout=120.0,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise ReleaseError(f"创建签名 tag 失败：{detail or tag}")


def _resolve_root(value: Path | None) -> Path:
    return Path(value).expanduser().resolve() if value is not None else REPO_ROOT


def _build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--root",
        type=Path,
        default=argparse.SUPPRESS,
        metavar="PATH",
        help="仓库根目录（默认脚本所在仓库）",
    )
    parser = argparse.ArgumentParser(
        description=(
            "qfs 版本校验、发布准备与签名 tag 辅助工具（仅本地操作，不自动提交或推送）。"
        ),
        parents=[common],
    )
    sub = parser.add_subparsers(dest="command", required=True)
    verify = sub.add_parser(
        "verify",
        parents=[common],
        help="校验版本源、动态配置、双语文档与可选签名 tag",
        description="校验版本与发布文档一致性；带 --tag 时额外校验签名 annotated tag。",
    )
    verify.add_argument(
        "--tag", default=None, metavar="TAG", help="同时校验指定 Git tag"
    )
    verify.add_argument(
        "--dist",
        type=Path,
        default=None,
        metavar="DIR",
        help="同时校验该目录下 qfs wheel/sdist 文件名与元数据版本",
    )
    checksums = sub.add_parser(
        "checksums",
        parents=[common],
        help="生成或校验构建产物目录的 SHA256SUMS.txt",
        description=(
            "默认输出目录内文件的 SHA-256；--write 原子写入 SHA256SUMS.txt；"
            "--check 校验已有 SHA256SUMS.txt。"
        ),
    )
    checksums.add_argument(
        "--dist", type=Path, required=True, metavar="DIR", help="构建产物目录"
    )
    checksum_mode = checksums.add_mutually_exclusive_group()
    checksum_mode.add_argument(
        "--write", action="store_true", help="写入 SHA256SUMS.txt"
    )
    checksum_mode.add_argument(
        "--check", action="store_true", help="校验已有 SHA256SUMS.txt"
    )
    prepare = sub.add_parser(
        "prepare",
        parents=[common],
        help="迁移 [Unreleased] 并生成双语发布说明骨架",
        description="把中英 CHANGELOG 的 [Unreleased] 迁移为新版本节，并生成发布说明骨架。",
    )
    prepare.add_argument("tag", metavar="TAG", help="目标发布 tag，例如 0.1.0-beta")
    prepare.add_argument(
        "--date", default=None, metavar="YYYY-MM-DD", help="发布说明日期（默认当天）"
    )
    tag_cmd = sub.add_parser(
        "tag",
        parents=[common],
        help="在校验与干净 main 上创建签名 annotated tag",
        description="校验通过且工作树干净时执行 git tag -s <tag> -m 'qfs <tag>'。",
    )
    tag_cmd.add_argument("tag", metavar="TAG", help="要创建的发布 tag")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    root = _resolve_root(getattr(args, "root", None))
    try:
        if args.command == "verify":
            errors = verify_repository(
                root, tag=args.tag, dist_dir=args.dist
            )
            if errors:
                print(f"校验失败（{len(errors)} 项）：", file=sys.stderr)
                for item in errors:
                    print(f"- {item}", file=sys.stderr)
                return 1
            version = read_source_version(root)
            print(
                f"校验通过：qfs {version}（tag {tag_from_version(version)}）"
            )
            if args.tag is not None:
                print(f"已核对签名 tag：{args.tag} 指向 HEAD")
            if args.dist is not None:
                print(f"已核对构建产物元数据：{args.dist}")
            return 0
        if args.command == "checksums":
            dist = args.dist.expanduser().resolve()
            if args.check:
                errors = verify_checksums(dist)
                if errors:
                    print(f"校验和校验失败（{len(errors)} 项）：", file=sys.stderr)
                    for item in errors:
                        print(f"- {item}", file=sys.stderr)
                    return 1
                print(f"校验和校验通过：{dist / 'SHA256SUMS.txt'}")
                return 0
            if args.write:
                target = write_checksums(dist)
                print(f"已写入校验和：{target}")
                return 0
            for digest, name in compute_checksums(dist):
                print(f"{digest}  {name}")
            return 0
        if args.command == "prepare":
            changed = prepare_release(root, args.tag, date_str=args.date)
            print(f"已准备发布 {args.tag}：")
            for item in changed:
                print(f"- {item}")
            print("下一步：完善双语发布说明并去除全部 TODO 占位，")
            print("更新 README 当前版本行与 SECURITY 受支持版本表，")
            print("运行 verify 与完整 pytest，再提交合并。")
            return 0
        if args.command == "tag":
            create_release_tag(root, args.tag)
            print(f"已在本地创建签名 tag：{args.tag}（消息：qfs {args.tag}）")
            print("提醒：仅本地创建，未推送；未来有远程时需分别推送 main 与 tag。")
            return 0
        raise ReleaseError(f"未知命令：{args.command}")
    except ReleaseError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("已中断。", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
