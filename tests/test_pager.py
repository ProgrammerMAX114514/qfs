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

from __future__ import annotations

import io

import pytest
from rich.cells import cell_len
from rich.text import Text

from qfs import pager as pager_module
from qfs.cli import build_parser
from qfs.output import ColorMode, Console
from qfs.pager import (
    PagerModel,
    _decode_escape_buffer,
    _handle_key,
    _wrap_lines,
    render_pager_frame,
    show_pager,
)


def _console() -> tuple[Console, io.StringIO]:
    out = io.StringIO()
    console = Console(
        out=out,
        err=io.StringIO(),
        inp=io.StringIO(),
        color_mode=ColorMode.NEVER,
    )
    return console, out


def test_pager_wraps_long_lines_to_width_and_keeps_mapping() -> None:
    console, _out = _console()
    raw = ["同步计划：", "  " + "x" * 55, "第二行"]
    wrapped, sources = _wrap_lines(raw, console, width=20)
    assert wrapped
    assert all(cell_len(line.plain) <= 20 for line in wrapped)
    assert sources[0] == 0
    assert sources[-1] == 2
    assert max(sources) == 2
    assert any(line.plain.startswith("xxxxxxxx") for line in wrapped)


def test_pager_scroll_clamping_status_and_half_pages() -> None:
    lines = [Text(f"L{index}") for index in range(12)]
    model = PagerModel(lines, list(range(12)), height=5)  # body rows = 4
    assert model.status_text() == "第 1-4/12 行（33%）"
    model.page_down()
    assert model.top == 4
    assert model.status_text() == "第 5-8/12 行（66%）"
    model.page_down()
    assert model.top == 8
    assert model.status_text() == "第 9-12/12 行（100%）"
    model.page_down()
    assert model.top == 8
    model.page_up()
    assert model.top == 4
    model.line_down(2)
    assert model.top == 6
    model.line_up()
    assert model.top == 5
    model.half_down()
    assert model.top == 7
    model.half_up()
    assert model.top == 5
    model.to_bottom()
    assert model.top == 8
    model.to_top()
    assert model.top == 0


def test_pager_resize_keeps_anchor_line() -> None:
    lines = [Text(f"L{index}") for index in range(12)]
    model = PagerModel(lines, list(range(12)), height=5)
    model.top = 4
    new_lines = [Text(f"L{index}") for index in range(12) for _ in range(2)]
    new_sources = [index for index in range(12) for _ in range(2)]
    model.resize(new_lines, new_sources, height=6)
    assert model.top == 8
    assert model.wrapped[model.top].plain == "L4"
    assert model.height == 6


def test_pager_frame_layout_hints_and_help_overlay() -> None:
    lines = [Text(f"file_{index}.bin") for index in range(10)]
    model = PagerModel(lines, list(range(10)), height=6)
    frame = render_pager_frame(model, width=100)
    rendered = frame.plain.splitlines()
    assert len(rendered) == 6
    assert rendered[0] == "file_0.bin"
    assert rendered[4] == "file_4.bin"
    assert "第 1-5/10 行" in rendered[5]
    assert "Q 退出" in rendered[5]

    model.toggle_help()
    help_frame = render_pager_frame(model, width=100)
    help_rendered = help_frame.plain.splitlines()
    assert len(help_rendered) == 6
    assert "翻页按键说明" in help_rendered[0]
    assert "按任意键返回计划" in help_rendered[-1]

    _handle_key(model, "x")
    assert model.show_help is False


def test_escape_sequence_decoding_for_vt_keys() -> None:
    assert _decode_escape_buffer(b"\x1b[6~") == ("page_down", 4, False)
    assert _decode_escape_buffer(b"\x1b[5~") == ("page_up", 4, False)
    assert _decode_escape_buffer(b"\x1b[A") == ("up", 3, False)
    assert _decode_escape_buffer(b"\x1b[B") == ("down", 3, False)
    assert _decode_escape_buffer(b"\x1b[H") == ("home", 3, False)
    assert _decode_escape_buffer(b"\x1b[F") == ("end", 3, False)
    assert _decode_escape_buffer(b"\x1b[") == (None, 0, True)
    assert _decode_escape_buffer(b"\x1b") == (None, 0, True)
    assert _decode_escape_buffer(b"\x1b[3~") == ("ignore", 4, False)


def test_pager_key_dispatch_and_quit() -> None:
    lines = [Text(f"L{index}") for index in range(20)]
    model = PagerModel(lines, list(range(20)), height=5)
    assert _handle_key(model, "space") is True
    assert model.top == 4
    assert _handle_key(model, "b") is True
    assert model.top == 0
    assert _handle_key(model, "end") is True
    assert model.top == 16
    assert _handle_key(model, "home") is True
    assert model.top == 0
    assert _handle_key(model, "h") is True
    assert model.show_help is True
    assert _handle_key(model, "q") is True
    assert model.show_help is False
    assert _handle_key(model, "q") is False
    assert _handle_key(model, "ctrl_c") is False

    bottom = PagerModel(lines, list(range(20)), height=5)
    bottom.to_bottom()
    assert _handle_key(bottom, "page_down") is True
    assert bottom.top == bottom.max_top
    assert _handle_key(bottom, "page_down") is True
    assert bottom.top == bottom.max_top


def test_windows_scan_code_mapping_consumes_prefix(monkeypatch) -> None:
    msvcrt = pytest.importorskip("msvcrt")
    for prefix in ("\xe0", "\x00"):
        keys = iter([prefix, "Q"])
        monkeypatch.setattr(msvcrt, "kbhit", lambda: True)
        monkeypatch.setattr(msvcrt, "getwch", lambda: next(keys))
        reader = object.__new__(pager_module._KeyReader)
        assert reader._read_windows(0.0) == "page_down"

    keys = iter(["Q"])
    monkeypatch.setattr(msvcrt, "kbhit", lambda: True)
    monkeypatch.setattr(msvcrt, "getwch", lambda: next(keys))
    reader = object.__new__(pager_module._KeyReader)
    assert reader._read_windows(0.0) == "q"


def test_pager_direct_output_when_not_tty() -> None:
    console, out = _console()
    show_pager(["同步计划：", "  传输文件：0 个"], console)
    assert out.getvalue() == "同步计划：\n  传输文件：0 个\n"


def test_plan_cli_accepts_no_pager_flag() -> None:
    parser = build_parser(color=False)
    args = parser.parse_args(["plan", "SRC", "DST", "--no-pager"])
    assert args.command == "plan"
    assert args.no_pager is True
    default = parser.parse_args(["plan", "SRC", "DST"])
    assert default.no_pager is False
