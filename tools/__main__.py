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

"""Unified entry point: ``python -m tools <tool> [args...]``.

Each tool keeps its own standalone script path and argument parser; this
module only dispatches to the tool's ``main(argv)`` function.
"""

from __future__ import annotations

import importlib
import sys
from collections.abc import Sequence

_TOOLS: dict[str, tuple[str, str]] = {
    "build": ("tools.build", "构建单文件版/普通目录版可执行产物"),
    "release": ("tools.release", "版本校验、发布准备、签名 tag、构建产物校验与校验和"),
    "demo": ("tools.make_demo_tree", "生成手工验收演示树（含场景、种子与安全清理）"),
    "make-demo-tree": (
        "tools.make_demo_tree",
        "生成手工验收演示树（demo 的别名）",
    ),
    "devtool": (
        "tools.devtool",
        "仓库维护：分支/状态、文本卫生、提交签名、GPG 健康检查",
    ),
    "dev": ("tools.devtool", "仓库维护（devtool 的别名）"),
}

_ORDER = ("build", "release", "demo", "devtool")


def _usage() -> str:
    lines = [
        "用法：python -m tools <工具> [参数...]",
        "等价形式：python tools/<脚本>.py [参数...]",
        "",
        "可用工具：",
    ]
    for name in _ORDER:
        _module, description = _TOOLS[name]
        aliases = sorted(
            alias
            for alias, (module, _desc) in _TOOLS.items()
            if module == _module and alias != name
        )
        suffix = f"（别名：{', '.join(aliases)}）" if aliases else ""
        lines.append(f"  {name:<10} {description}{suffix}")
    lines.append("")
    lines.append("查看单个工具帮助：python -m tools <工具> --help")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in ("-h", "--help"):
        print(_usage())
        return 0
    name = args[0]
    entry = _TOOLS.get(name)
    if entry is None:
        print(f"错误：未知工具 {name!r}", file=sys.stderr)
        print(_usage(), file=sys.stderr)
        return 2
    module_name, _description = entry
    try:
        module = importlib.import_module(module_name)
    except (ImportError, OSError) as exc:  # pragma: no cover - import failures are rare
        print(f"错误：无法加载工具 {name}：{exc}", file=sys.stderr)
        return 2
    handler = getattr(module, "main", None)
    if handler is None:
        print(f"错误：工具 {name} 缺少 main()", file=sys.stderr)
        return 2
    try:
        result = handler(args[1:])
    except SystemExit as exc:  # argparse --help / usage errors
        code = exc.code
        if code is None:
            return 0
        if isinstance(code, int):
            return code
        print(str(code), file=sys.stderr)
        return 2
    return int(result or 0)


if __name__ == "__main__":
    raise SystemExit(main())
