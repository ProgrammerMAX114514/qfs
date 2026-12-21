"""Command line interface for qfs."""

from __future__ import annotations

import argparse
from collections.abc import Sequence

from qfs import __version__


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="qfs",
        description="QuickFileSync：基于 BLAKE3 内容哈希的本地增量文件同步工具。",
    )
    parser.add_argument("--version", action="version", version=f"qfs {__version__}")
    parser.add_argument("command", nargs="?", help="sync、hash 或 plan")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    parser.parse_args(argv)
    parser.print_help()
    return 0
