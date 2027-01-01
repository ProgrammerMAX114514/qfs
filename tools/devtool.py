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

"""Repository maintenance helpers: status, text hygiene, signatures, GPG.

Read-only by default. The only mutating subcommand is
``merged-branches --prune --yes`` which deletes already merged local
branches with ``git branch -d`` (never force-deletes).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
_SRC = str(REPO_ROOT / "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from qfs.versioning import find_git_executable  # noqa: E402

_TEXT_SKIP_DIRS = {
    ".git",
    ".venv",
    ".workbuddy",
    "dist",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
}


class DevtoolError(RuntimeError):
    """A maintenance operation could not complete."""


# ---- git helpers ------------------------------------------------------


def resolve_git() -> str:
    """Return the git executable path or raise an actionable error."""
    exe = find_git_executable()
    if not exe:
        raise DevtoolError(
            "无法运行 git：未找到 git 可执行文件（PATH 与常见安装位置均未命中）。"
        )
    return exe


def _git(
    root: Path,
    *args: str,
    timeout: float = 60.0,
    check: bool = False,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    command = [resolve_git(), "-C", str(root), *args]
    try:
        proc = subprocess.run(
            command,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=env,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise DevtoolError(f"运行 git 失败：{exc}") from exc
    if check and proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise DevtoolError(
            f"git {' '.join(args)} 失败：{detail or proc.returncode}"
        )
    return proc


def _require_repo(root: Path) -> Path:
    resolved = root.expanduser().resolve()
    proc = _git(resolved, "rev-parse", "--git-dir")
    if proc.returncode != 0:
        raise DevtoolError(f"不是 Git 仓库：{resolved}")
    return resolved


def _lines(text: str) -> list[str]:
    return [line.strip() for line in text.splitlines() if line.strip()]


# ---- status -----------------------------------------------------------


def repository_status(root: Path) -> dict[str, Any]:
    resolved = _require_repo(root)
    head_proc = _git(resolved, "rev-parse", "--verify", "HEAD")
    if head_proc.returncode != 0:
        raise DevtoolError(f"仓库还没有提交：{resolved}")
    branch = _git(
        resolved, "rev-parse", "--abbrev-ref", "HEAD", check=True
    ).stdout.strip()
    head_proc = _git(resolved, "log", "-1", "--format=%h%x00%s", check=True)
    parts = head_proc.stdout.rstrip("\n").split("\x00")
    short_hash = parts[0] if parts else ""
    subject = parts[1] if len(parts) > 1 else ""
    status_proc = _git(
        resolved, "status", "--porcelain", "--untracked-files=normal", check=True
    )
    dirty_lines = _lines(status_proc.stdout)
    upstream: str | None = None
    ahead = behind = 0
    upstream_proc = _git(
        resolved,
        "rev-parse",
        "--abbrev-ref",
        "--symbolic-full-name",
        "@{upstream}",
    )
    if upstream_proc.returncode == 0:
        upstream = upstream_proc.stdout.strip()
        counts = _git(
            resolved,
            "rev-list",
            "--left-right",
            "--count",
            "@{upstream}...HEAD",
        )
        if counts.returncode == 0:
            behind_text, _, ahead_text = counts.stdout.strip().partition("\t")
            try:
                behind = int(behind_text)
                ahead = int(ahead_text)
            except ValueError:
                behind = ahead = 0
    tags_proc = _git(
        resolved,
        "for-each-ref",
        "--sort=-creatordate",
        "--format=%(refname:short)",
        "refs/tags",
    )
    tags = _lines(tags_proc.stdout) if tags_proc.returncode == 0 else []
    merged = _local_branches(resolved, "--merged", "HEAD")
    unmerged = _local_branches(resolved, "--no-merged", "HEAD")
    return {
        "root": str(resolved),
        "branch": branch,
        "head": short_hash,
        "subject": subject,
        "dirty_count": len(dirty_lines),
        "dirty_paths": dirty_lines[:20],
        "upstream": upstream,
        "ahead": ahead,
        "behind": behind,
        "tags": tags[:10],
        "merged_branches": [name for name in merged if name != branch],
        "unmerged_branches": [name for name in unmerged if name != branch],
    }


def _local_branches(root: Path, *mode: str) -> list[str]:
    proc = _git(
        root, "branch", *mode, "--format=%(refname:short)", check=True
    )
    return _lines(proc.stdout)


def _print_status(data: dict[str, Any]) -> None:
    print(f"仓库：{data['root']}")
    print(f"分支：{data['branch']}  HEAD：{data['head']}  {data['subject']}")
    if data["dirty_count"]:
        print(f"工作树：有 {data['dirty_count']} 项改动")
        for line in data["dirty_paths"]:
            print(f"  {line}")
    else:
        print("工作树：干净")
    if data["upstream"]:
        print(
            f"上游：{data['upstream']}  领先 {data['ahead']}，落后 {data['behind']}"
        )
    else:
        print("上游：未设置")
    if data["tags"]:
        print("最近 tag：" + ", ".join(data["tags"]))
    else:
        print("最近 tag：无")
    merged = data["merged_branches"]
    print(
        "已合并到 HEAD 的分支："
        + (", ".join(merged) if merged else "无")
    )
    unmerged = data["unmerged_branches"]
    print(
        "未合并到 HEAD 的分支："
        + (", ".join(unmerged) if unmerged else "无")
    )


# ---- merged branches --------------------------------------------------


def merged_branch_candidates(
    root: Path, base: str
) -> list[str]:
    resolved = _require_repo(root)
    exists = _git(
        resolved, "rev-parse", "--verify", "--quiet", f"refs/heads/{base}"
    )
    if exists.returncode != 0:
        raise DevtoolError(f"基准分支不存在：{base}")
    current = _git(
        resolved, "rev-parse", "--abbrev-ref", "HEAD", check=True
    ).stdout.strip()
    merged = _local_branches(resolved, "--merged", base)
    return [
        name
        for name in merged
        if name not in (base, current)
    ]


def prune_merged_branches(
    root: Path, base: str, names: Sequence[str]
) -> tuple[list[str], list[tuple[str, str]]]:
    resolved = _require_repo(root)
    deleted: list[str] = []
    failed: list[tuple[str, str]] = []
    for name in names:
        proc = _git(resolved, "branch", "-d", name)
        if proc.returncode == 0:
            deleted.append(name)
        else:
            detail = (proc.stderr or proc.stdout or "").strip()
            failed.append((name, detail or f"退出码 {proc.returncode}"))
    return deleted, failed


# ---- text hygiene -----------------------------------------------------


def _git_tracked_files(root: Path) -> list[Path] | None:
    proc = _git(root, "ls-files", "-z")
    if proc.returncode != 0:
        return None
    names = [item for item in proc.stdout.split("\x00") if item]
    if not names and not (root / ".git").exists():
        return None
    return [root / name for name in names]


def _walk_files(root: Path) -> list[Path]:
    found: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(
            name for name in dirnames if name not in _TEXT_SKIP_DIRS
        )
        for name in sorted(filenames):
            found.append(Path(dirpath) / name)
    return found


def check_text_file(path: Path) -> list[str]:
    """Return text-hygiene issues for one file (empty when clean)."""
    try:
        data = path.read_bytes()
    except OSError as exc:
        return [f"无法读取：{exc}"]
    if b"\x00" in data[:8192]:
        return []  # binary file
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        return [f"不是有效 UTF-8（字节偏移 {exc.start}）"]
    issues: list[str] = []
    if text.startswith("\ufeff"):
        issues.append("含 UTF-8 BOM")
        text = text.lstrip("\ufeff")
    if "\r" in text:
        crlf = text.count("\r\n")
        lone_lf = text.count("\n") - crlf
        lone_cr = text.count("\r") - crlf
        if lone_cr:
            issues.append(f"含孤立 CR 行尾 {lone_cr} 处")
        if crlf and lone_lf:
            issues.append(
                f"混合行尾（CRLF {crlf} 行 / LF {lone_lf} 行）"
            )
        normalized = text.replace("\r\n", "\n")
    else:
        normalized = text
    body = normalized[:-1] if normalized.endswith("\n") else normalized
    lines = body.split("\n") if body else []
    trailing = [
        index + 1
        for index, line in enumerate(lines)
        if line != line.rstrip(" \t")
    ]
    if trailing:
        issues.append(
            f"尾随空白 {len(trailing)} 行（首个在第 {trailing[0]} 行）"
        )
    if data and not text.endswith("\n"):
        issues.append("文件末尾缺少换行")
    return issues


def collect_text_files(
    root: Path, paths: Sequence[str] | None = None
) -> list[Path]:
    resolved = root.expanduser().resolve()
    if paths:
        selected: list[Path] = []
        for raw in paths:
            candidate = Path(raw)
            if not candidate.is_absolute():
                candidate = resolved / candidate
            if candidate.is_dir():
                selected.extend(_walk_files(candidate))
            else:
                selected.append(candidate)
        return selected
    tracked = _git_tracked_files(resolved)
    if tracked is not None:
        return tracked
    return _walk_files(resolved)


def check_text(
    root: Path, paths: Sequence[str] | None = None
) -> tuple[int, list[tuple[str, list[str]]]]:
    files = collect_text_files(root, paths)
    findings: list[tuple[str, list[str]]] = []
    checked = 0
    for path in files:
        if not path.is_file():
            findings.append((str(path), ["文件不存在或不是普通文件"]))
            continue
        checked += 1
        issues = check_text_file(path)
        if issues:
            findings.append((str(path), issues))
    return checked, findings


# ---- signatures -------------------------------------------------------


def commit_has_gpgsig(raw_commit: str) -> bool:
    """Detect a git commit signature header without calling GnuPG."""
    header = raw_commit.partition("\n\n")[0]
    for line in header.split("\n"):
        if line.startswith("gpgsig ") or line.startswith("gpgsig-sha256 "):
            return True
    return False


def commit_subject(raw_commit: str) -> str:
    _, separator, message = raw_commit.partition("\n\n")
    if not separator:
        return ""
    for line in message.split("\n"):
        if line.strip():
            return line.strip()
    return ""


FINGERPRINT_RE = re.compile(r"[0-9A-Fa-f]{40}(?:[0-9A-Fa-f]{24})?")
_VALIDSIG_RE = re.compile(
    r"^\[GNUPG:\]\s+VALIDSIG\s+([0-9A-Fa-f]{40}(?:[0-9A-Fa-f]{24})?)\b",
    re.MULTILINE,
)
_IDENTITY_LINE_RE = re.compile(
    r"^(author|committer) (.*) <([^<>]*)> (\d+) ([+-]\d{4})$"
)
WEB_FLOW_FINGERPRINTS = frozenset(
    {
        "5DE3E0509C47EA3CF04A42D34AEE18F83AFDEB23",
        "968479A1AFF927E37D1A566BB5690EEEBB952194",
    }
)
_DEPENDABOT_EMAILS = frozenset(
    {
        "dependabot[bot]@users.noreply.github.com",
        "49699333+dependabot[bot]@users.noreply.github.com",
    }
)


def split_commit_header(raw_commit: str) -> list[str]:
    return raw_commit.partition("\n\n")[0].split("\n")


def commit_parent_count(raw_commit: str) -> int:
    return sum(
        1 for line in split_commit_header(raw_commit) if line.startswith("parent ")
    )


def commit_identities(raw_commit: str) -> tuple[tuple[str, str], tuple[str, str]]:
    found: dict[str, tuple[str, str]] = {}
    for line in split_commit_header(raw_commit):
        match = _IDENTITY_LINE_RE.match(line)
        if match is None:
            continue
        role, name, email, _stamp, _tz = match.groups()
        if role not in found:
            found[role] = (name.strip(), email.strip())
    return found.get("author", ("", "")), found.get("committer", ("", ""))


def is_dependabot_commit(raw_commit: str) -> bool:
    author, committer = commit_identities(raw_commit)
    for name, email in (author, committer):
        if name.casefold() == "dependabot[bot]":
            return True
        lowered = email.casefold()
        if lowered in _DEPENDABOT_EMAILS:
            return True
        if lowered.endswith("@users.noreply.github.com") and "dependabot[bot]" in lowered:
            return True
    return False


def load_allowed_signers(path: Path) -> set[str]:
    try:
        text = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise DevtoolError(f"无法读取允许签名者文件：{path}：{exc}") from exc
    signers: set[str] = set()
    for line_no, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        token = line.split(None, 1)[0]
        if FINGERPRINT_RE.fullmatch(token) is None:
            raise DevtoolError(
                f"允许签名者文件第 {line_no} 行格式无效"
            )
        signers.add(token.upper())
    if not signers:
        raise DevtoolError("允许签名者文件没有任何有效指纹")
    return signers


def extract_validsig(output: str) -> str | None:
    matches = _VALIDSIG_RE.findall(output)
    if len(matches) != 1:
        return None
    return matches[0].upper()


def evaluate_signer_policy(
    fingerprint: str,
    *,
    allowed_signers: set[str],
    web_flow: frozenset[str] = WEB_FLOW_FINGERPRINTS,
    is_merge: bool,
    is_dependabot: bool,
) -> tuple[bool, str, str | None]:
    normalized = fingerprint.upper()
    if normalized in allowed_signers:
        return True, "maintainer", None
    if normalized in web_flow:
        if is_merge or is_dependabot:
            return True, "web-flow", None
        return (
            False,
            "web-flow",
            "web-flow 签名仅允许用于合并提交或 Dependabot 提交",
        )
    return False, "unknown", f"签名指纹不在允许列表中：{normalized}"


def verify_commit_signature(
    root: Path,
    sha: str,
    *,
    env: dict[str, str] | None = None,
) -> tuple[bool, str | None, str | None]:
    sub_env = os.environ.copy()
    if env:
        sub_env.update(env)
    proc = _git(
        root,
        "verify-commit",
        "--raw",
        sha,
        timeout=120.0,
        env=sub_env,
    )
    combined = f"{proc.stdout or ''}\n{proc.stderr or ''}"
    fingerprint = extract_validsig(combined)
    if proc.returncode != 0 or fingerprint is None:
        details = [
            line.strip()
            for line in combined.splitlines()
            if line.strip() and not line.startswith("[GNUPG:]")
        ]
        message = details[-1] if details else "gpg 校验失败"
        return False, fingerprint, message
    return True, fingerprint, None


def inspect_signatures(
    root: Path,
    *,
    base: str | None = None,
    limit: int = 20,
    crypto: bool = False,
    mode: str | None = None,
    allowed_signers_file: Path | str | None = None,
    env: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    resolved = _require_repo(root)
    if mode not in (None, "pr", "main"):
        raise DevtoolError(f"未知签名验证模式：{mode}")
    allowed_signers: set[str] | None = None
    if mode is not None:
        if not crypto:
            raise DevtoolError("--mode 需要同时启用 --crypto")
        if not base:
            raise DevtoolError("--mode 需要提供 --base")
        if allowed_signers_file is None:
            raise DevtoolError("--mode 需要提供 --allowed-signers-file")
        allowed_signers = load_allowed_signers(Path(allowed_signers_file))
    elif allowed_signers_file is not None:
        raise DevtoolError("--allowed-signers-file 需要与 --mode 一起使用")
    limit = max(1, int(limit))
    rev_args = ["rev-list"]
    if mode is None:
        rev_args.append(f"--max-count={limit}")
    if base:
        exists = _git(
            resolved, "rev-parse", "--verify", "--quiet", f"{base}^{{commit}}"
        )
        if exists.returncode != 0:
            raise DevtoolError(f"基准提交不存在：{base}")
        rev_args.append(f"{base}..HEAD")
    else:
        rev_args.append("HEAD")
    commits_proc = _git(resolved, *rev_args)
    if commits_proc.returncode != 0:
        raise DevtoolError(
            "无法列出提交："
            + ((commits_proc.stderr or "").strip() or "未知错误")
        )
    shas = _lines(commits_proc.stdout)
    if mode == "main":
        head_proc = _git(resolved, "rev-parse", "--verify", "HEAD")
        if head_proc.returncode == 0:
            head_sha = head_proc.stdout.strip()
            if head_sha and head_sha not in shas:
                shas.insert(0, head_sha)
    results: list[dict[str, Any]] = []
    for sha in shas:
        raw_proc = _git(resolved, "cat-file", "commit", sha)
        if raw_proc.returncode != 0:
            results.append(
                {
                    "sha": sha,
                    "signed": False,
                    "subject": "",
                    "crypto_ok": None,
                    "error": "无法读取提交对象",
                    "parents": 0,
                    "author": "",
                    "committer": "",
                    "fingerprint": None,
                    "signer": None,
                    "policy_ok": None,
                }
            )
            continue
        raw = raw_proc.stdout
        author, committer = commit_identities(raw)
        item: dict[str, Any] = {
            "sha": sha,
            "signed": commit_has_gpgsig(raw),
            "subject": commit_subject(raw),
            "crypto_ok": None,
            "error": None,
            "parents": commit_parent_count(raw),
            "author": f"{author[0]} <{author[1]}>",
            "committer": f"{committer[0]} <{committer[1]}>",
            "fingerprint": None,
            "signer": None,
            "policy_ok": None,
        }
        if crypto and item["signed"]:
            crypto_ok, fingerprint, error = verify_commit_signature(
                resolved, sha, env=env
            )
            item["crypto_ok"] = crypto_ok
            item["fingerprint"] = fingerprint
            if not crypto_ok:
                item["error"] = error
            elif allowed_signers is not None and fingerprint is not None:
                policy_ok, signer, policy_error = evaluate_signer_policy(
                    fingerprint,
                    allowed_signers=allowed_signers,
                    is_merge=item["parents"] >= 2,
                    is_dependabot=is_dependabot_commit(raw),
                )
                item["policy_ok"] = policy_ok
                item["signer"] = signer
                if not policy_ok:
                    item["crypto_ok"] = False
                    item["error"] = policy_error or "签名策略校验失败"
        results.append(item)
    return results


# ---- gpg health -------------------------------------------------------


def _find_gpg(explicit: str | None) -> str | None:
    if explicit:
        return explicit
    found = shutil.which("gpg") or shutil.which("gpg.exe")
    if found:
        return found
    if os.name == "nt":
        candidates = [
            Path("F:/Program Files/GnuPG/bin/gpg.exe"),
            Path("C:/Program Files/GnuPG/bin/gpg.exe"),
            Path("C:/Program Files (x86)/GnuPG/bin/gpg.exe"),
        ]
        for candidate in candidates:
            if candidate.is_file():
                return str(candidate)
    return None


def _find_gpgconf(gpg: str, explicit: str | None) -> str | None:
    if explicit:
        return explicit
    sibling = Path(gpg).with_name(
        "gpgconf.exe" if Path(gpg).suffix.lower() == ".exe" else "gpgconf"
    )
    if sibling.is_file():
        return str(sibling)
    return shutil.which("gpgconf") or shutil.which("gpgconf.exe")


def _run_tool(
    command: Sequence[str], timeout: float = 30.0
) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            list(command),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except FileNotFoundError as exc:
        raise DevtoolError(f"无法运行：{command[0]}") from exc
    except (OSError, subprocess.SubprocessError) as exc:
        raise DevtoolError(f"运行 {command[0]} 失败：{exc}") from exc


def gpg_health(
    *, gpg: str | None = None, gpgconf: str | None = None
) -> tuple[int, dict[str, Any]]:
    exe = _find_gpg(gpg)
    if exe is None:
        return 2, {
            "gpg": None,
            "version": None,
            "gpgconf": None,
            "programs": 0,
            "ok": False,
            "detail": "未找到 gpg 可执行文件（可用 --gpg 指定）。",
        }
    info: dict[str, Any] = {
        "gpg": exe,
        "version": None,
        "gpgconf": None,
        "programs": 0,
        "ok": False,
        "detail": "",
    }
    try:
        version = _run_tool([exe, "--version"])
    except DevtoolError as exc:
        info["detail"] = str(exc)
        return 1, info
    if version.returncode != 0:
        info["detail"] = (
            "gpg --version 失败："
            + ((version.stderr or "").strip() or str(version.returncode))
        )
        return 1, info
    first_line = next(
        (line for line in version.stdout.splitlines() if line.strip()), ""
    )
    info["version"] = first_line.strip()
    conf = _find_gpgconf(exe, gpgconf)
    if conf is None:
        info["detail"] = "未找到 gpgconf，无法检查守护进程组件。"
        return 1, info
    info["gpgconf"] = conf
    try:
        check = _run_tool([conf, "--check-programs"])
    except DevtoolError as exc:
        info["detail"] = str(exc)
        return 1, info
    if check.returncode != 0:
        info["detail"] = (
            "gpgconf --check-programs 失败："
            + ((check.stderr or check.stdout or "").strip() or str(check.returncode))
        )
        return 1, info
    info["programs"] = len(
        [line for line in check.stdout.splitlines() if line.strip()]
    )
    info["ok"] = True
    return 0, info


# ---- CLI --------------------------------------------------------------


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
            "qfs 仓库维护工具：状态、已合并分支、文本卫生、提交签名与 GPG 健康检查。"
        ),
        parents=[common],
    )
    sub = parser.add_subparsers(dest="command", required=True)

    status = sub.add_parser(
        "status",
        parents=[common],
        help="查看当前分支、工作树、上游、tag 与已合并/未合并分支",
        description="只读查看仓库与分支状态。",
    )
    status.add_argument(
        "--json", action="store_true", help="以 JSON 输出（便于脚本处理）"
    )

    branches = sub.add_parser(
        "merged-branches",
        parents=[common],
        help="列出（可选安全清理）已合并到基准分支的本地分支",
        description=(
            "默认只列出候选分支；加 --prune 时仅执行 git branch -d 删除已合并分支，"
            "且必须同时提供 --yes。"
        ),
    )
    branches.add_argument(
        "--base", default="main", metavar="BRANCH", help="基准分支（默认 main）"
    )
    branches.add_argument(
        "--prune", action="store_true", help="删除已合并分支（默认 dry-run）"
    )
    branches.add_argument(
        "--yes", action="store_true", help="确认执行 --prune 的删除"
    )

    text = sub.add_parser(
        "check-text",
        parents=[common],
        help="只读检查 UTF-8、行尾、尾随空白与文件末尾换行",
        description=(
            "检查跟踪文件（或指定路径）的文本卫生；只报告不修改，发现问题返回 1。"
        ),
    )
    text.add_argument(
        "--path",
        action="append",
        dest="paths",
        metavar="PATH",
        help="仅检查指定文件或目录（可重复；默认检查 git 跟踪文件）",
    )
    text.add_argument(
        "--max-reports",
        type=int,
        default=50,
        metavar="N",
        help="最多显示多少个文件的问题（默认 50）",
    )

    sig = sub.add_parser(
        "check-signatures",
        parents=[common],
        help="检查最近提交是否带 gpgsig 头（可选实际 gpg 校验）",
        description=(
            "读取提交对象判断是否存在 gpgsig 头，避免 git log --format=%G? 在部分环境下挂起；"
            "加 --crypto 时逐条运行 git verify-commit。"
        ),
    )
    sig.add_argument(
        "--base",
        default=None,
        metavar="REV",
        help="只检查该提交之后的新提交（base..HEAD），默认检查最近 --limit 条",
    )
    sig.add_argument(
        "--limit", type=int, default=20, metavar="N", help="最多检查多少条提交（默认 20）"
    )
    sig.add_argument(
        "--crypto", action="store_true", help="对带签名的提交运行 gpg 实际校验"
    )
    sig.add_argument(
        "--mode",
        choices=("pr", "main"),
        default=None,
        help="严格签名策略模式：pr 或 main（需同时使用 --crypto、--base 与 --allowed-signers-file）",
    )
    sig.add_argument(
        "--allowed-signers-file",
        type=Path,
        default=None,
        metavar="PATH",
        help="可信维护者指纹列表文件（自 base 可信引用提取，配合 --mode 使用）",
    )

    gpg = sub.add_parser(
        "gpg-health",
        parents=[common],
        help="检查 gpg/gpgconf 可用性与守护进程组件",
        description=(
            "检查 gpg --version 与 gpgconf --check-programs；失败时给出恢复建议。"
        ),
    )
    gpg.add_argument("--gpg", default=None, metavar="PATH", help="指定 gpg 可执行文件")
    gpg.add_argument(
        "--gpgconf", default=None, metavar="PATH", help="指定 gpgconf 可执行文件"
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    root = (
        Path(getattr(args, "root", None)).expanduser().resolve()
        if getattr(args, "root", None) is not None
        else REPO_ROOT
    )
    try:
        if args.command == "status":
            data = repository_status(root)
            if args.json:
                print(json.dumps(data, ensure_ascii=False, indent=2))
            else:
                _print_status(data)
            return 0
        if args.command == "merged-branches":
            candidates = merged_branch_candidates(root, args.base)
            if not candidates:
                print(f"没有已合并到 {args.base} 的其他本地分支。")
                return 0
            print(f"已合并到 {args.base} 的本地分支：")
            for name in candidates:
                print(f"  {name}")
            if not args.prune:
                print("dry-run：未删除任何分支；确认后可加 --prune --yes。")
                return 0
            if not args.yes:
                print(
                    "错误：实际删除需要同时提供 --prune 与 --yes。",
                    file=sys.stderr,
                )
                return 2
            deleted, failed = prune_merged_branches(
                root, args.base, candidates
            )
            for name in deleted:
                print(f"已删除：{name}")
            for name, detail in failed:
                print(f"删除失败：{name}：{detail}", file=sys.stderr)
            return 1 if failed else 0
        if args.command == "check-text":
            checked, findings = check_text(root, args.paths)
            if not findings:
                print(f"文本检查通过：{checked} 个文件。")
                return 0
            print(
                f"文本检查发现 {len(findings)} 个文件的问题（只读报告，未修改文件）："
            )
            for path, issues in findings[: max(0, args.max_reports)]:
                print(f"- {path}")
                for issue in issues:
                    print(f"    {issue}")
            if len(findings) > args.max_reports:
                print(f"……另有 {len(findings) - args.max_reports} 个文件未显示")
            return 1
        if args.command == "check-signatures":
            if args.mode is not None:
                if not args.crypto or not args.base or args.allowed_signers_file is None:
                    parser.error(
                        "--mode 需要同时提供 --crypto、--base 与 --allowed-signers-file"
                    )
            elif args.allowed_signers_file is not None:
                parser.error("--allowed-signers-file 需要与 --mode 一起使用")
            results = inspect_signatures(
                root,
                base=args.base,
                limit=args.limit,
                crypto=args.crypto,
                mode=args.mode,
                allowed_signers_file=args.allowed_signers_file,
            )
            if not results:
                print("没有可检查的提交。")
                return 0
            bad = 0
            for item in results:
                if not item["signed"]:
                    state = "未签名"
                    bad += 1
                elif item["crypto_ok"] is False:
                    state = "签名无效"
                    bad += 1
                elif item["crypto_ok"] is True:
                    state = "签名有效"
                else:
                    state = "有签名头"
                print(f"{state}  {item['sha'][:10]}  {item['subject']}")
                if item.get("error"):
                    print(f"    错误：{item['error']}")
            print(
                f"共检查 {len(results)} 条提交："
                f"{len(results) - bad} 条通过，{bad} 条未签名或校验失败。"
            )
            return 1 if bad else 0
        if args.command == "gpg-health":
            code, info = gpg_health(gpg=args.gpg, gpgconf=args.gpgconf)
            if info["gpg"]:
                print(f"gpg：{info['gpg']}")
            if info["version"]:
                print(f"版本：{info['version']}")
            if info["gpgconf"]:
                print(f"gpgconf：{info['gpgconf']}")
            if info["ok"]:
                print(f"守护组件检查通过（{info['programs']} 个组件）。")
                return code
            print(f"检查失败：{info['detail']}", file=sys.stderr)
            print(
                "可尝试恢复：gpgconf --kill gpg-agent keyboxd 后重试。",
                file=sys.stderr,
            )
            return code
        raise DevtoolError(f"未知命令：{args.command}")
    except DevtoolError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("已中断。", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
