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

"""Generate a deterministic demo tree for manual qfs acceptance testing.

Scenarios (``--scenario``):

* ``pager`` (default): long nested paths for pager/plan/dashboard checks.
  5 identical, 10 new, 10 overwritten, 12 extra destination files, and
  18 file/directory type conflicts.
* ``wizard``: small mixed tree with shared/new/changed/extra files, one
  conflict, an empty file, and an empty source directory.
* ``resume``: a handful of larger deterministic binary files (about 2 MiB
  total, never huge) suited for interrupt and resume checks, including
  long file names for the fixed dashboard columns.

Every generated root receives a ``.qfs-demo-root.json`` marker. ``--clean``
only removes a root that carries that marker and contains no symlinks or
reparse points; non-empty unmarked directories are refused.

Example::

    python tools/make_demo_tree.py --root R:/qfs-pager-demo
    python tools/make_demo_tree.py --root R:/qfs-resume-demo --scenario resume --seed 7
    python tools/make_demo_tree.py --root R:/qfs-resume-demo --clean

Then build both hash tables before calling ``qfs plan`` or ``qfs sync``::

    qfs hash R:/qfs-pager-demo/src --role src
    qfs hash R:/qfs-pager-demo/dst --role dst
    qfs plan R:/qfs-pager-demo/src R:/qfs-pager-demo/dst --delete
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import stat
import sys
from pathlib import Path

NEW = "new"
CHANGED = "changed"
EXTRA = "extra"
CONFLICT = "conflict"

MARKER_NAME = ".qfs-demo-root.json"
MARKER_VALUE = "qfs-demo-tree"
MARKER_VERSION = 1
DEFAULT_SEED = 20261225
SCENARIOS = ("pager", "wizard", "resume")

_RESUME_NEW_FILES = 5
_RESUME_NEW_SIZE = 256 * 1024
_RESUME_CHANGED_FILES = 2
_RESUME_CHANGED_SIZE = 128 * 1024


class DemoTreeError(RuntimeError):
    """Demo tree generation or cleaning failed with an actionable message."""


def _long_rel(kind: str, index: int) -> str:
    return "/".join(
        [
            f"long_pager_section_{kind}",
            f"nested_level_two_directory_segment_{index:02d}",
            f"nested_level_three_directory_segment_{index:02d}",
            f"nested_level_four_directory_segment_{index:02d}",
            f"very_long_file_name_for_pager_wrapping_demo_{kind}_{index:02d}.txt",
        ]
    )


def _write(base: Path, rel: str, data: bytes) -> Path:
    path = base.joinpath(*rel.split("/"))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _seeded_bytes(seed: int, label: str, size: int) -> bytes:
    return hashlib.shake_128(
        f"qfs-demo:{seed}:{label}".encode("utf-8")
    ).digest(size)


def _is_reparse(st: os.stat_result) -> bool:
    if stat.S_ISLNK(st.st_mode):
        return True
    if os.name == "nt":
        attributes = getattr(st, "st_file_attributes", 0)
        flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
        if attributes & flag:
            return True
    return False


def _prepare_root(root: Path) -> Path:
    resolved = root.expanduser().resolve()
    if resolved.exists():
        if not resolved.is_dir():
            raise DemoTreeError(f"目标根路径已存在且不是目录：{resolved}")
        if any(resolved.iterdir()):
            raise DemoTreeError(
                f"目标根目录已存在且非空：{resolved}\n"
                "请先将其删除，或通过 --root 指定一个新的空目录。"
            )
    else:
        resolved.mkdir(parents=True)
    if os.name == "nt" and len(str(resolved)) > 40:
        print(
            "警告：根路径较长，可能接近 Windows 路径长度上限；"
            "建议使用较短的路径（如 R:/qfs-pager-demo）。",
            file=sys.stderr,
        )
    return resolved


def _write_marker(root: Path, scenario: str, seed: int) -> None:
    payload = {
        "marker": MARKER_VALUE,
        "version": MARKER_VERSION,
        "scenario": scenario,
        "seed": seed,
    }
    (root / MARKER_NAME).write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def _build_pager(src: Path, dst: Path, seed: int) -> None:
    # 5 identical files in both trees.
    for index in range(5):
        rel = f"common/identical_file_{index:02d}.txt"
        content = b"same-content-" + str(index).encode("ascii")
        _write(src, rel, content)
        _write(dst, rel, content)

    # 10 files only in src.
    for index in range(10):
        rel = _long_rel(NEW, index)
        _write(src, rel, f"new-file-{index}".encode("ascii"))

    # 10 files with different content on each side.
    for index in range(10):
        rel = _long_rel(CHANGED, index)
        _write(src, rel, f"new-content-{index}".encode("ascii"))
        _write(dst, rel, f"old-content-{index}".encode("ascii"))

    # 12 extra files only in dst.
    for index in range(12):
        rel = _long_rel(EXTRA, index)
        _write(dst, rel, f"extra-dst-file-{index}".encode("ascii"))

    # 18 type conflicts: src is a regular file, dst is a directory with a child.
    for index in range(18):
        rel = _long_rel(CONFLICT, index)
        _write(src, rel, f"i am a source file {index}".encode("ascii"))
        dst_dir = dst.joinpath(*rel.split("/"))
        dst_dir.mkdir(parents=True, exist_ok=True)
        _write(
            dst_dir,
            "old.txt",
            f"old dst dir child {index}".encode("ascii"),
        )


def _build_wizard(src: Path, dst: Path, seed: int) -> None:
    for index in range(3):
        rel = f"docs/shared_{index:02d}.txt"
        content = f"shared-content-{index}".encode("ascii")
        _write(src, rel, content)
        _write(dst, rel, content)
    for index in range(3):
        _write(
            src,
            f"docs/guide/part_{index:02d}.txt",
            f"new wizard guide part {index}".encode("ascii"),
        )
    _write(src, "docs/guide/empty.txt", b"")
    (src / "assets" / "empty_dir").mkdir(parents=True, exist_ok=True)
    for index in range(3):
        rel = f"notes/changed_{index:02d}.txt"
        _write(src, rel, f"new note {index}".encode("ascii"))
        _write(dst, rel, f"old note {index}".encode("ascii"))
    for index in range(2):
        _write(
            dst,
            f"old/extra_{index:02d}.txt",
            f"extra wizard file {index}".encode("ascii"),
        )
    _write(src, "conflict/leaf.txt", b"source file replacing a directory")
    (dst / "conflict" / "leaf.txt").mkdir(parents=True, exist_ok=True)
    _write(
        dst,
        "conflict/leaf.txt/child.txt",
        b"child inside conflicting destination directory",
    )


def _build_resume(src: Path, dst: Path, seed: int) -> None:
    for index in range(_RESUME_NEW_FILES):
        rel = (
            "resume/"
            f"very_long_name_for_fixed_width_dashboard_column_demo_payload_{index:02d}.bin"
        )
        _write(
            src,
            rel,
            _seeded_bytes(seed, f"new:{index}", _RESUME_NEW_SIZE),
        )
    for index in range(_RESUME_CHANGED_FILES):
        rel = f"resume/replaced_{index:02d}.bin"
        _write(
            src,
            rel,
            _seeded_bytes(seed, f"src-changed:{index}", _RESUME_CHANGED_SIZE),
        )
        _write(
            dst,
            rel,
            _seeded_bytes(seed, f"dst-old:{index}", _RESUME_CHANGED_SIZE),
        )
    _write(src, "resume/small.txt", f"small resume marker seed={seed}".encode("ascii"))


_BUILDERS = {
    "pager": _build_pager,
    "wizard": _build_wizard,
    "resume": _build_resume,
}

_SCENARIO_SUMMARIES = {
    "pager": (
        "5 个相同文件；10 个新增；10 个覆盖；"
        "12 个目标端多余文件；18 个文件/目录类型冲突"
    ),
    "wizard": (
        "3 个相同；4 个新增（含空文件）与 1 个空目录；3 个覆盖；"
        "2 个目标端多余文件；1 个类型冲突"
    ),
    "resume": (
        f"{_RESUME_NEW_FILES} 个新增（各 {_RESUME_NEW_SIZE // 1024} KiB）；"
        f"{_RESUME_CHANGED_FILES} 个覆盖（各 {_RESUME_CHANGED_SIZE // 1024} KiB）；"
        "1 个新增小文件"
    ),
}


def _count_tree(base: Path) -> tuple[int, int]:
    files = 0
    max_length = 0
    for path in base.rglob("*"):
        max_length = max(max_length, len(str(path)))
        if path.is_file():
            files += 1
    return files, max_length


def make_demo_tree(
    root: Path,
    *,
    scenario: str = "pager",
    seed: int = DEFAULT_SEED,
) -> dict[str, int | str]:
    """Create the demo tree under *root* and return generated counts."""
    if scenario not in _BUILDERS:
        raise DemoTreeError(f"未知场景：{scenario!r}")
    resolved = _prepare_root(root)
    src = resolved / "src"
    dst = resolved / "dst"
    src.mkdir(parents=True)
    dst.mkdir(parents=True)
    _BUILDERS[scenario](src, dst, int(seed))
    src_files, src_max = _count_tree(src)
    dst_files, dst_max = _count_tree(dst)
    _write_marker(resolved, scenario, int(seed))
    return {
        "root": str(resolved),
        "scenario": scenario,
        "seed": int(seed),
        "src_files": src_files,
        "dst_files": dst_files,
        "max_path_length": max(src_max, dst_max),
    }


def clean_demo_tree(root: Path) -> str:
    """Remove a demo root only when it carries the tool's marker file.

    Returns ``"removed"`` or ``"missing"``. Raises ``DemoTreeError`` when
    the marker is absent/mismatched or the tree contains symlinks or
    reparse points.
    """
    resolved = root.expanduser().resolve()
    if not resolved.exists():
        return "missing"
    if not resolved.is_dir():
        raise DemoTreeError(f"目标根不是目录，拒绝清理：{resolved}")
    if _is_reparse(os.lstat(resolved)):
        raise DemoTreeError(f"目标根是符号链接/重解析点，拒绝清理：{resolved}")
    marker = resolved / MARKER_NAME
    if not marker.is_file():
        raise DemoTreeError(
            f"缺少 {MARKER_NAME} 标记，拒绝清理：{resolved}"
        )
    try:
        payload = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError) as exc:
        raise DemoTreeError(f"演示根标记无法读取：{exc}") from exc
    if (
        not isinstance(payload, dict)
        or payload.get("marker") != MARKER_VALUE
        or payload.get("version") != MARKER_VERSION
    ):
        raise DemoTreeError(f"演示根标记不匹配，拒绝清理：{resolved}")

    for dirpath, dirnames, filenames in os.walk(
        resolved, topdown=True, followlinks=False
    ):
        for name in list(dirnames) + list(filenames):
            full = Path(dirpath) / name
            try:
                st = os.lstat(full)
            except OSError as exc:
                raise DemoTreeError(f"无法检查路径 {full}：{exc}") from exc
            if _is_reparse(st):
                raise DemoTreeError(
                    f"演示根包含符号链接/重解析点，拒绝清理：{full}"
                )
    try:
        for dirpath, dirnames, filenames in os.walk(
            resolved, topdown=False, followlinks=False
        ):
            for name in filenames:
                os.unlink(Path(dirpath) / name)
            for name in dirnames:
                os.rmdir(Path(dirpath) / name)
        os.rmdir(resolved)
    except OSError as exc:
        raise DemoTreeError(f"清理演示根失败：{exc}") from exc
    return "removed"


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "生成 qfs 手工验收用的演示目录（src/dst 两端；不生成哈希表），"
            "或用 --clean 安全清理带标记的演示根。"
        )
    )
    parser.add_argument(
        "--root",
        default="R:/qfs-pager-demo",
        help="演示根目录，需不存在或为空（默认：R:/qfs-pager-demo）",
    )
    parser.add_argument(
        "--scenario",
        choices=SCENARIOS,
        default="pager",
        help="演示场景（默认：pager）",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=DEFAULT_SEED,
        help=f"内容与标记的可复现种子（默认：{DEFAULT_SEED}）",
    )
    parser.add_argument(
        "--clean",
        action="store_true",
        help="仅清理带 .qfs-demo-root.json 标记且无链接/重解析点的演示根",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    root = Path(args.root)
    if args.clean:
        try:
            outcome = clean_demo_tree(root)
        except DemoTreeError as exc:
            print(f"错误：{exc}", file=sys.stderr)
            return 1
        resolved = root.expanduser().resolve()
        if outcome == "missing":
            print(f"演示根不存在，无需清理：{resolved}")
        else:
            print(f"已清理带标记的演示根：{resolved}")
        return 0
    try:
        counts = make_demo_tree(
            root, scenario=args.scenario, seed=args.seed
        )
    except DemoTreeError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1
    resolved = Path(str(counts["root"]))
    src = resolved / "src"
    dst = resolved / "dst"
    print(f"已生成演示目录：{resolved}（场景 {counts['scenario']}，种子 {counts['seed']}）")
    print(f"结构：{_SCENARIO_SUMMARIES[str(counts['scenario'])]}")
    print(
        f"文件数：src={counts['src_files']}，dst={counts['dst_files']}；"
        f"最长完整路径 {counts['max_path_length']} 个字符"
    )
    print("下一步：")
    print(f'  qfs hash "{src}" --role src')
    print(f'  qfs hash "{dst}" --role dst')
    print(f'  qfs plan "{src}" "{dst}" --delete')
    print("清理演示根：")
    print(f'  python tools/make_demo_tree.py --root "{resolved}" --clean')
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
