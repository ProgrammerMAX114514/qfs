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

"""Color-aware terminal output for every qfs command."""

from __future__ import annotations

import ctypes
import os
import re
import sys
from enum import StrEnum
from typing import TextIO

from qfs.i18n import tr
from qfs.terminal import sanitize_sgr_text, sanitize_terminal_text


class ColorMode(StrEnum):
    AUTO = "auto"
    ALWAYS = "always"
    NEVER = "never"


_ROLE_STYLES: dict[str, tuple[tuple[int, int, int], bool, int, str]] = {
    # role: (rgb, bold, xterm-256, ansi-16)
    "title": ((56, 189, 248), True, 39, "1;36"),
    "accent": ((34, 211, 238), False, 51, "36"),
    "success": ((74, 222, 128), False, 41, "32"),
    "warning": ((251, 191, 36), True, 214, "1;33"),
    "error": ((248, 113, 113), True, 203, "1;31"),
    "dim": ((148, 163, 184), False, 247, "90"),
    "total": ((56, 189, 248), True, 39, "1;36"),
    "file": ((74, 222, 128), False, 41, "32"),
    "bar_track": ((71, 85, 105), False, 240, "90"),
    "paused": ((251, 191, 36), True, 214, "1;33"),
    "key": ((34, 211, 238), True, 51, "1;36"),
    "mode_auto": ((56, 189, 248), True, 39, "1;36"),
    "mode_full": ((74, 222, 128), True, 41, "1;32"),
    "mode_medium": ((251, 191, 36), True, 214, "1;33"),
    "mode_low": ((96, 165, 250), True, 75, "1;34"),
}

def _palette_sgr_codes() -> frozenset[str]:
    # Must stay in sync with Palette.paint(): write_raw preserves only these
    # exact SGR parameter strings (plus the reset code "0"); any new paint()
    # format or reset/combined sequence must be added here.
    codes = {"0"}
    for style in _ROLE_STYLES.values():
        (red, green, blue), bold, code256, ansi16 = style
        prefix = "1;" if bold else ""
        codes.add(f"{prefix}38;2;{red};{green};{blue}")
        codes.add(f"{prefix}38;5;{code256}")
        codes.add(ansi16)
    return frozenset(codes)


_PALETTE_SGR_CODES = _palette_sgr_codes()

_STAGE_RE = re.compile(r"^(\[\d+/\d+\])(.*)$")
_LABEL_RE = re.compile(r"^(\s*(?:- )?[^：:\n]{1,40})([：:])(.*)$")
_ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")


def strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text)


def _enable_windows_vt(stream: TextIO) -> None:
    if os.name != "nt":
        return
    try:
        import msvcrt

        handle = msvcrt.get_osfhandle(stream.fileno())
        kernel32 = ctypes.windll.kernel32
        mode = ctypes.c_ulong()
        if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            kernel32.SetConsoleMode(handle, mode.value | 0x0004)
    except Exception:
        pass


def _environment_depth() -> int:
    env = os.environ
    colorterm = env.get("COLORTERM", "").lower()
    term = env.get("TERM", "").lower()
    term_program = env.get("TERM_PROGRAM", "").lower()
    if (
        colorterm in ("truecolor", "24bit")
        or env.get("WT_SESSION")
        or env.get("ConEmuANSI") == "ON"
        or term_program in ("vscode", "wezterm", "iterm.app", "ghostty")
        or "truecolor" in term
        or "24bit" in term
    ):
        return 24
    if "256color" in term:
        return 256
    return 16


def detect_color_depth(stream: TextIO, mode: ColorMode) -> int:
    if mode is ColorMode.NEVER:
        return 0
    if mode is ColorMode.AUTO:
        if os.environ.get("NO_COLOR") is not None:
            return 0
        if os.environ.get("TERM", "").lower() == "dumb":
            return 0
        try:
            if not stream.isatty():
                return 0
        except Exception:
            return 0
    else:
        try:
            if stream.isatty():
                _enable_windows_vt(stream)
        except Exception:
            pass
    return _environment_depth()


class Palette:
    def __init__(self, depth: int) -> None:
        self.depth = depth

    @property
    def enabled(self) -> bool:
        return self.depth > 0

    def paint(self, text: str, role: str) -> str:
        if not text or not self.enabled:
            return text
        style = _ROLE_STYLES.get(role)
        if style is None:
            return text
        (red, green, blue), bold, code256, ansi16 = style
        if self.depth >= 24:
            prefix = "1;" if bold else ""
            code = f"{prefix}38;2;{red};{green};{blue}"
        elif self.depth >= 256:
            prefix = "1;" if bold else ""
            code = f"{prefix}38;5;{code256}"
        else:
            code = ansi16
        return f"\x1b[{code}m{text}\x1b[0m"


def colorize_message(palette: Palette, text: str) -> str:
    # Sanitize dynamic data before adding our own SGR sequences so any ESC,
    # OSC/CSI, C0/C1, CR, or bidi control in paths/names is shown literally.
    clean = sanitize_terminal_text(text, keep_newlines=True)
    lines: list[str] = []
    for line in clean.splitlines() or [""]:
        lines.append(_colorize_line(palette, line))
    return "\n".join(lines)


def _colorize_line(palette: Palette, line: str) -> str:
    if not palette.enabled or not line:
        return line
    stripped = line.strip()
    stage = _STAGE_RE.match(line)
    if stage:
        return palette.paint(stage.group(1), "accent") + palette.paint(
            stage.group(2), "title"
        )
    if stripped.startswith(tr("错误：")):
        return palette.paint(line, "error")
    if stripped.startswith(tr("警告：")):
        return palette.paint(line, "warning")
    if stripped.startswith(tr("同步完成：")):
        return palette.paint(line, "success")
    if stripped.startswith(tr("完成：")):
        return palette.paint(line, "success")
    if stripped.startswith(tr("同步计划：")):
        return palette.paint(line, "title")
    if stripped.startswith(tr("同步结束：")) and tr("问题") in stripped:
        return palette.paint(line, "warning")
    if stripped.startswith(tr("同步未完全成功")):
        return palette.paint(line, "warning")
    if stripped.startswith(tr("干跑结束")):
        return palette.paint(line, "accent")
    if stripped.startswith(tr("输入 y 确认")):
        return palette.paint(line, "warning")
    if stripped.startswith(tr("提示：")):
        return palette.paint(line, "dim")
    if stripped.startswith(tr("隔离区保留在")) or stripped.startswith(
        tr("因存在失败")
    ):
        return palette.paint(line, "warning")
    if stripped.startswith(tr("说明：")):
        return palette.paint(line, "dim")
    if stripped.startswith(tr("- 删除")) or stripped.startswith(tr("- 隔离")):
        return palette.paint(line, "warning")
    if stripped.startswith("- ") and "src=" in stripped and "dst=" in stripped:
        return palette.paint(line, "warning")
    match = _LABEL_RE.match(line)
    if match:
        label, separator, rest = match.group(1), match.group(2), match.group(3)
        return (
            palette.paint(label, "accent")
            + separator
            + rest
        )
    if stripped.startswith(tr("正在建立")) or stripped.startswith(tr("正在")):
        return palette.paint(line, "accent")
    return line


class Console:
    """Shared stdout/stderr palette and semantic message writer."""

    def __init__(
        self,
        *,
        out: TextIO | None = None,
        err: TextIO | None = None,
        inp: TextIO | None = None,
        color_mode: ColorMode = ColorMode.AUTO,
    ) -> None:
        self.out = out if out is not None else sys.stdout
        self.err = err if err is not None else sys.stderr
        self.inp = inp if inp is not None else sys.stdin
        self.color_mode = color_mode
        self.palette = Palette(detect_color_depth(self.out, color_mode))
        self.err_palette = Palette(detect_color_depth(self.err, color_mode))

    def message(self, text: str) -> None:
        print(colorize_message(self.palette, text), file=self.out, flush=True)

    def plain(self, text: str = "", *, end: str = "\n", err: bool = False) -> None:
        print(
            sanitize_terminal_text(text, keep_newlines=True),
            file=self.err if err else self.out,
            end=end,
            flush=True,
        )

    def error(self, text: str) -> None:
        print(
            colorize_message(self.err_palette, text),
            file=self.err,
            flush=True,
        )

    def write_raw(self, text: str) -> None:
        # Raw writes may carry our own palette SGR sequences; only those exact
        # codes are preserved and every other control/escape sequence is
        # shown literally.
        self.out.write(
            sanitize_sgr_text(text, allowed=_PALETTE_SGR_CODES)
        )
        self.out.flush()

    def is_out_tty(self) -> bool:
        try:
            return self.out.isatty()
        except Exception:
            return False

    def is_in_tty(self) -> bool:
        try:
            return self.inp.isatty()
        except Exception:
            return False
