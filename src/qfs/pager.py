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

"""less-style full-screen pager for qfs plan output."""

from __future__ import annotations

import os
import select
import shutil
import time
from dataclasses import dataclass

from rich.cells import cell_len
from rich.console import Console as RichConsole
from rich.live import Live
from rich.text import Text

from qfs.i18n import tr
from qfs.output import Console, colorize_message

_HELP_KEYS = (
    "空格 / PageDown / F：下一页",
    "B / PageUp：上一页",
    "J / ↓ / Enter 与 K / ↑：逐行滚动",
    "D / U：向下 / 向上半页",
    "G / End 与 g / Home：跳到末尾 / 开头",
    "H / ?：打开或关闭本说明",
    "Q / Esc / Ctrl-C：退出翻页器",
    "终端缩放时会自动重新换行并保持当前位置",
)

_POSIX_SEQUENCES = {
    b"\x1b[5~": "page_up",
    b"\x1b[6~": "page_down",
    b"\x1b[A": "up",
    b"\x1b[B": "down",
    b"\x1bOA": "up",
    b"\x1bOB": "down",
    b"\x1b[H": "home",
    b"\x1b[F": "end",
    b"\x1b[1~": "home",
    b"\x1b[4~": "end",
    b"\x1b[7~": "home",
    b"\x1b[8~": "end",
    b"\x1bOH": "home",
    b"\x1bOF": "end",
}

_WINDOWS_KEYS = {
    "H": "up",
    "P": "down",
    "I": "page_up",
    "Q": "page_down",
    "G": "home",
    "O": "end",
}


def _terminal_size(console: Console) -> tuple[int, int]:
    try:
        size = os.get_terminal_size(console.out.fileno())
        return max(20, size.columns), max(4, size.lines)
    except (OSError, ValueError, AttributeError):
        size = shutil.get_terminal_size(fallback=(100, 24))
        return max(20, size.columns), max(4, size.lines)


def _make_rich_console(console: Console) -> RichConsole:
    depth = console.palette.depth
    color_system = (
        None
        if depth <= 0
        else "truecolor"
        if depth >= 24
        else "256"
        if depth >= 256
        else "standard"
    )
    return RichConsole(
        file=console.out,
        force_terminal=True,
        color_system=color_system,
        highlight=False,
        markup=False,
        emoji=False,
        soft_wrap=False,
        legacy_windows=False,
    )


def _wrap_lines(
    raw_lines: list[str],
    console: Console,
    width: int,
) -> tuple[list[Text], list[int]]:
    wrap_console = RichConsole(
        width=max(1, width),
        color_system=None,
        force_terminal=False,
        highlight=False,
        markup=False,
        emoji=False,
        soft_wrap=False,
        legacy_windows=False,
    )
    wrapped: list[Text] = []
    sources: list[int] = []
    for index, raw in enumerate(raw_lines):
        colored = colorize_message(console.palette, raw)
        text = Text.from_ansi(colored)
        pieces = list(
            text.wrap(wrap_console, width=max(1, width), overflow="fold")
        )
        if not pieces:
            pieces = [Text("")]
        for piece in pieces:
            wrapped.append(piece)
            sources.append(index)
    return wrapped, sources


def _fit_line(line: Text, width: int) -> Text:
    copy = line.copy()
    if cell_len(copy.plain) > width:
        copy.truncate(max(1, width), overflow="ellipsis")
    return copy


@dataclass(slots=True)
class PagerModel:
    wrapped: list[Text]
    sources: list[int]
    height: int
    top: int = 0
    show_help: bool = False

    @property
    def body_rows(self) -> int:
        return max(1, self.height - 1)

    @property
    def max_top(self) -> int:
        return max(0, len(self.wrapped) - self.body_rows)

    def clamp(self) -> None:
        self.top = max(0, min(self.top, self.max_top))

    def page_down(self) -> None:
        self.top += self.body_rows
        self.clamp()

    def page_up(self) -> None:
        self.top -= self.body_rows
        self.clamp()

    def line_down(self, count: int = 1) -> None:
        self.top += max(1, count)
        self.clamp()

    def line_up(self, count: int = 1) -> None:
        self.top -= max(1, count)
        self.clamp()

    def half_down(self) -> None:
        self.line_down(max(1, self.body_rows // 2))

    def half_up(self) -> None:
        self.line_up(max(1, self.body_rows // 2))

    def to_top(self) -> None:
        self.top = 0

    def to_bottom(self) -> None:
        self.top = self.max_top

    def toggle_help(self) -> None:
        self.show_help = not self.show_help

    def resize(
        self,
        wrapped: list[Text],
        sources: list[int],
        height: int,
    ) -> None:
        anchor = 0
        if self.sources:
            anchor = self.sources[min(self.top, len(self.sources) - 1)]
        self.wrapped = wrapped
        self.sources = sources
        self.height = max(2, height)
        if sources:
            self.top = next(
                (i for i, source in enumerate(sources) if source >= anchor),
                max(0, len(wrapped) - 1),
            )
        else:
            self.top = 0
        self.clamp()

    def status_text(self) -> str:
        total = len(self.wrapped)
        if total <= 0:
            return tr("第 {start}-{end}/{total} 行（{percent}%）").format(
                start=0, end=0, total=0, percent=0
            )
        end = min(total, self.top + self.body_rows)
        percent = 100 if end >= total else int(end * 100 / total)
        return tr("第 {start}-{end}/{total} 行（{percent}%）").format(
            start=self.top + 1, end=end, total=total, percent=percent
        )

    def visible_lines(self) -> list[Text]:
        return self.wrapped[self.top : self.top + self.body_rows]


def _compose_footer(model: PagerModel, width: int) -> Text:
    if model.show_help:
        return _fit_line(
            Text(tr("按任意键返回计划"), style="bold #FBBF24"),
            width,
        )
    status = Text(model.status_text(), style="bold #38BDF8")
    full_hint = tr(
        "空格/PageDown 下一页  B 上一页  J/K/↑↓ 滚动  D/U 半页  G 末尾  H 帮助  Q 退出"
    )
    compact_hint = tr("H 帮助  Q 退出")
    for hints in (full_hint, compact_hint):
        footer = status.copy()
        footer.append("  ")
        footer.append(hints, style="#94A3B8")
        if cell_len(footer.plain) <= width:
            return footer
    return _fit_line(status, width)


def render_pager_frame(model: PagerModel, width: int) -> Text:
    """Render exactly ``model.height`` lines: body plus one footer row."""
    width = max(1, width)
    height = max(2, model.height)
    body_rows = height - 1
    frame = Text()
    if model.show_help:
        help_lines = [tr("翻页按键说明")] + [tr(key) for key in _HELP_KEYS]
        for index in range(body_rows):
            if index < len(help_lines):
                style = "bold #38BDF8" if index == 0 else ""
                line = Text(help_lines[index], style=style)
                frame.append_text(_fit_line(line, width))
            if index < body_rows - 1:
                frame.append("\n")
    else:
        visible = model.wrapped[model.top : model.top + body_rows]
        for index in range(body_rows):
            if index < len(visible):
                frame.append_text(_fit_line(visible[index], width))
            if index < body_rows - 1:
                frame.append("\n")
    frame.append("\n")
    frame.append_text(_compose_footer(model, width))
    return frame


def _decode_escape_buffer(data: bytes) -> tuple[str | None, int, bool]:
    """Decode a leading escape sequence.

    Returns ``(token, consumed, needs_more)``. When ``needs_more`` is true the
    buffer is a prefix of a known sequence (or a lone ESC).
    """
    if not data:
        return None, 0, True
    for token, key in _POSIX_SEQUENCES.items():
        if data.startswith(token):
            return key, len(token), False
    if any(token.startswith(data) for token in _POSIX_SEQUENCES):
        return None, 0, True
    if data == b"\x1b":
        return None, 0, True
    if len(data) >= 2 and data[1:2] in (b"[", b"O"):
        for index in range(2, len(data)):
            if 0x40 <= data[index] <= 0x7E:
                return "ignore", index + 1, False
        if len(data) < 16:
            return None, 0, True
        return "ignore", 2, False
    return "ignore", 1, False


def _map_plain_key(char: str) -> str:
    if char == "\x03":
        return "ctrl_c"
    if char == "\x1b":
        return "esc"
    if char in ("\r", "\n"):
        return "enter"
    if char == " ":
        return "space"
    if char == "G":
        return "end"
    if char == "g":
        return "home"
    return char.lower()


class _KeyReader:
    """Non-blocking single-key reader with terminal mode restoration."""

    def __init__(self, console: Console) -> None:
        self._console = console
        self._fd: int | None = None
        self._saved: object | None = None
        self._pending = b""
        if os.name != "nt":
            fd = console.inp.fileno()
            import termios
            import tty

            self._fd = fd
            self._saved = termios.tcgetattr(fd)
            tty.setcbreak(fd)

    def close(self) -> None:
        if self._fd is None or self._saved is None:
            return
        try:
            import termios

            termios.tcsetattr(self._fd, termios.TCSADRAIN, self._saved)
        except Exception:
            pass
        self._fd = None
        self._saved = None

    def read_key(self, timeout: float) -> str | None:
        if os.name == "nt":
            return self._read_windows(timeout)
        return self._read_posix(timeout)

    def _read_windows(self, timeout: float) -> str | None:
        import msvcrt

        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            if msvcrt.kbhit():
                char = msvcrt.getwch()
                if char in ("\x00", "\xe0"):
                    # The scan code follows the prefix immediately; blocking
                    # here avoids dropping the prefix and treating the scan
                    # code (e.g. "Q" for PageDown) as a plain letter key.
                    code = msvcrt.getwch()
                    token = _WINDOWS_KEYS.get(code.upper())
                    if token is not None:
                        return token
                    continue
                if char == "\x1b":
                    return self._read_windows_escape(msvcrt)
                return _map_plain_key(char)
            if time.monotonic() >= deadline:
                return None
            time.sleep(0.02)

    @staticmethod
    def _read_windows_escape(msvcrt) -> str:
        data = b"\x1b"
        deadline = time.monotonic() + 0.03
        while True:
            token, _consumed, needs_more = _decode_escape_buffer(data)
            if not needs_more:
                return token or "ignore"
            if time.monotonic() >= deadline:
                return "esc" if data == b"\x1b" else "ignore"
            if msvcrt.kbhit():
                char = msvcrt.getwch()
                if char in ("\x00", "\xe0"):
                    # Not a VT escape sequence; consume its scan code.
                    if msvcrt.kbhit():
                        msvcrt.getwch()
                    return "esc" if data == b"\x1b" else "ignore"
                try:
                    data += char.encode("latin1", errors="ignore")
                except Exception:
                    return "ignore"
                continue
            time.sleep(0.003)

    def _read_posix(self, timeout: float) -> str | None:
        fd = self._fd
        if fd is None:
            return None
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            if self._pending:
                key = self._decode_pending()
                if key == "partial":
                    if time.monotonic() >= deadline:
                        pending = self._pending
                        self._pending = b""
                        if pending == b"\x1b":
                            return "esc"
                        return "ignore"
                    ready = select.select([fd], [], [], 0.03)[0]
                    if ready:
                        chunk = os.read(fd, 32)
                        if not chunk:
                            return "ctrl_c"
                        self._pending += chunk
                    continue
                if key != "ignore":
                    return key
                continue
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            ready = select.select([fd], [], [], remaining)[0]
            if not ready:
                return None
            chunk = os.read(fd, 32)
            if not chunk:
                return "ctrl_c"
            self._pending += chunk

    def _decode_pending(self) -> str:
        data = self._pending
        if not data:
            return "ignore"
        if data[0:1] != b"\x1b":
            char = data[0:1].decode("ascii", errors="ignore") or ""
            self._pending = data[1:]
            return _map_plain_key(char) if char else "ignore"
        token, consumed, needs_more = _decode_escape_buffer(data)
        if needs_more:
            return "partial"
        self._pending = data[consumed:]
        return token or "ignore"


def _handle_key(model: PagerModel, key: str) -> bool:
    """Apply a pager key; return False when the pager should exit."""
    if model.show_help:
        if key == "ctrl_c":
            return False
        model.show_help = False
        return True
    if key in ("q", "esc", "ctrl_c"):
        return False
    if key in ("space", "page_down", "f"):
        model.page_down()
    elif key in ("b", "page_up"):
        model.page_up()
    elif key in ("down", "j", "enter"):
        model.line_down()
    elif key in ("up", "k"):
        model.line_up()
    elif key == "d":
        model.half_down()
    elif key == "u":
        model.half_up()
    elif key == "home":
        model.to_top()
    elif key == "end":
        model.to_bottom()
    elif key in ("h", "?"):
        model.toggle_help()
    return True


def _print_direct(raw_lines: list[str], console: Console) -> None:
    for line in raw_lines:
        console.message(line)


def show_pager(raw_lines: list[str], console: Console) -> None:
    """Show plan lines in a less-style pager when interactive and needed."""
    if not raw_lines:
        return
    if not console.is_out_tty() or not console.is_in_tty():
        _print_direct(raw_lines, console)
        return
    width, height = _terminal_size(console)
    wrapped, sources = _wrap_lines(raw_lines, console, width)
    if len(wrapped) <= max(1, height - 1):
        _print_direct(raw_lines, console)
        return
    try:
        reader = _KeyReader(console)
    except Exception:
        _print_direct(raw_lines, console)
        return
    model = PagerModel(wrapped, sources, height)
    rich_console = _make_rich_console(console)
    try:
        with Live(
            console=rich_console,
            screen=True,
            auto_refresh=False,
            redirect_stdout=False,
            redirect_stderr=False,
            vertical_overflow="visible",
        ) as live:
            live.update(render_pager_frame(model, width), refresh=True)
            while True:
                new_width, new_height = _terminal_size(console)
                if new_width != width or new_height != height:
                    width, height = new_width, new_height
                    wrapped, sources = _wrap_lines(raw_lines, console, width)
                    model.resize(wrapped, sources, height)
                    live.update(render_pager_frame(model, width), refresh=True)
                key = reader.read_key(0.15)
                if key is None or key == "ignore":
                    continue
                if not _handle_key(model, key):
                    break
                live.update(render_pager_frame(model, width), refresh=True)
    except (KeyboardInterrupt, OSError):
        pass
    finally:
        reader.close()
