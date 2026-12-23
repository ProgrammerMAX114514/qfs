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

The generated root contains ``src`` and ``dst`` directories with:

* 5 identical files (no transfer)
* 10 files only in ``src`` (new transfers)
* 10 changed files (overwrite transfers)
* 12 extra files only in ``dst`` (deletions with ``--delete``)
* 18 file/directory type conflicts (``src`` regular file, ``dst`` directory)

All paths use long nested segments so that ``qfs plan`` output wraps well
beyond one terminal screen, which makes the tree suitable for exercising the
pager, the transfer dashboard and the interactive wizard on a RAM disk.

Example::

    python tools/make_demo_tree.py --root R:/qfs-pager-demo

Then build both hash tables before calling ``qfs plan`` or ``qfs sync``::

    qfs hash R:/qfs-pager-demo/src --role src
    qfs hash R:/qfs-pager-demo/dst --role dst
    qfs plan R:/qfs-pager-demo/src R:/qfs-pager-demo/dst --delete
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

NEW = "new"
CHANGED = "changed"
EXTRA = "extra"
CONFLICT = "conflict"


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


def _prepare_root(root: Path) -> None:
    resolved = root.expanduser().resolve()
    if resolved.exists():
        if not resolved.is_dir():
            raise SystemExit(f"目标根路径已存在且不是目录：{resolved}")
        if any(resolved.iterdir()):
            raise SystemExit(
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


def make_demo_tree(root: Path) -> dict[str, int]:
    """Create the demo tree under *root* and return generated counts."""
    resolved = root.expanduser().resolve()
    _prepare_root(resolved)
    src = resolved / "src"
    dst = resolved / "dst"
    src.mkdir(parents=True)
    dst.mkdir(parents=True)

    max_full_path = 0

    def record(path: Path) -> None:
        nonlocal max_full_path
        max_full_path = max(max_full_path, len(str(path)))

    # 5 identical files in both trees.
    for index in range(5):
        rel = f"common/identical_file_{index:02d}.txt"
        content = b"same-content-" + str(index).encode("ascii")
        record(_write(src, rel, content))
        record(_write(dst, rel, content))

    # 10 files only in src.
    for index in range(10):
        rel = _long_rel(NEW, index)
        record(_write(src, rel, f"new-file-{index}".encode("ascii")))

    # 10 files with different content on each side.
    for index in range(10):
        rel = _long_rel(CHANGED, index)
        record(_write(src, rel, f"new-content-{index}".encode("ascii")))
        record(_write(dst, rel, f"old-content-{index}".encode("ascii")))

    # 12 extra files only in dst.
    for index in range(12):
        rel = _long_rel(EXTRA, index)
        record(_write(dst, rel, f"extra-dst-file-{index}".encode("ascii")))

    # 18 type conflicts: src is a regular file, dst is a directory with a child.
    for index in range(18):
        rel = _long_rel(CONFLICT, index)
        record(_write(src, rel, f"i am a source file {index}".encode("ascii")))
        dst_dir = dst.joinpath(*rel.split("/"))
        dst_dir.mkdir(parents=True, exist_ok=True)
        record(_write(dst_dir, "old.txt", f"old dst dir child {index}".encode("ascii")))

    src_files = sum(1 for path in src.rglob("*") if path.is_file())
    dst_files = sum(1 for path in dst.rglob("*") if path.is_file())
    return {
        "src_files": src_files,
        "dst_files": dst_files,
        "max_path_length": max_full_path,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "生成 qfs 手工验收用的长路径演示目录（src/dst 两端；不生成哈希表）。"
        )
    )
    parser.add_argument(
        "--root",
        default="R:/qfs-pager-demo",
        help="演示根目录，需不存在或为空（默认：R:/qfs-pager-demo）",
    )
    args = parser.parse_args(argv)
    root = Path(args.root)
    counts = make_demo_tree(root)
    resolved = root.expanduser().resolve()
    src = resolved / "src"
    dst = resolved / "dst"
    print(f"已生成演示目录：{resolved}")
    print(
        "结构：5 个相同文件；10 个新增；10 个覆盖；"
        "12 个目标端多余文件；18 个文件/目录类型冲突"
    )
    print(
        f"文件数：src={counts['src_files']}，dst={counts['dst_files']}；"
        f"最长完整路径 {counts['max_path_length']} 个字符"
    )
    print("下一步：")
    print(f'  qfs hash "{src}" --role src')
    print(f'  qfs hash "{dst}" --role dst')
    print(f'  qfs plan "{src}" "{dst}" --delete')
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
