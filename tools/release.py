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
import os
import subprocess
import sys
import tomllib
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


def verify_repository(
    repo_root: Path,
    *,
    tag: str | None = None,
    git_runner: Runner = subprocess.run,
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
            errors = verify_repository(root, tag=args.tag)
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
