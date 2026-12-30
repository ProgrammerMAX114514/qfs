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

from qfs.models import Entry, EntryKind, SyncPlan, TransferItem
from qfs.net.dispatch import remote_error_from_code
from qfs.output import ColorMode, Console, Palette, colorize_message
from qfs.pager import _wrap_lines
from qfs.remote_sync import (
    _emit_remote_warnings,
    _failure_texts,
    _note_texts,
)
from qfs.sync import emit_plan
from qfs.terminal import (
    sanitize_sgr_text,
    sanitize_terminal_text,
)
from qfs.ui import shorten_filename
from qfs.wizard import _colorize_lines, _safe, _safe_message

_OSC52 = "\x1b]52;c;ZmFrZQ==\x07"
_CSI = "\x1b[2J\x1b[H"


def test_sanitize_terminal_text_escapes_control_sequences() -> None:
    text = "a" + _OSC52 + _CSI + "b\r\nc\td\x7f\x9b31m"
    clean = sanitize_terminal_text(text)
    assert "\x1b" not in clean
    assert "\x07" not in clean
    assert "\r" not in clean
    assert "\n" not in clean
    assert "\t" not in clean
    assert "\x7f" not in clean
    assert "\x9b" not in clean
    assert "\\x1b]52;c;ZmFrZQ==\\x07" in clean
    assert "\\x1b[2J\\x1b[H" in clean
    assert "b\\r\\nc\\td\\x7f\\x9b31m" in clean


def test_sanitize_terminal_text_bidi_line_separators_and_keep_newlines() -> None:
    text = "ok\u202eabc\u2066x\u2028y\u2029z"
    clean = sanitize_terminal_text(text)
    for char in ("\u202e", "\u2066", "\u2028", "\u2029"):
        assert char not in clean
    assert "\\u202e" in clean
    assert "\\u2066" in clean
    assert "\\u2028" in clean
    assert "\\u2029" in clean

    multiline = sanitize_terminal_text("a\nb\r\nc", keep_newlines=True)
    assert multiline == "a\nb\\r\nc"


def test_sanitize_terminal_text_max_chars_counts_escaped_output() -> None:
    escaped = sanitize_terminal_text("\x1b" * 5, max_chars=6)
    assert len(escaped) == 6
    assert escaped.endswith("…")
    assert "\x1b" not in escaped
    # Truncation happens after escaping, so the escape is expanded first.
    truncated = sanitize_terminal_text("a" * 9 + "\x1b", max_chars=10)
    assert len(truncated) == 10
    assert truncated.endswith("…")
    # Normal text is not modified.
    assert sanitize_terminal_text("dir/文件名 (1).txt") == "dir/文件名 (1).txt"
    assert sanitize_terminal_text("") == ""


def test_colorize_message_sanitizes_before_style() -> None:
    palette = Palette(24)
    line = "传输 " + _OSC52 + _CSI + "name.txt"
    colored = colorize_message(palette, line)
    assert "\\x1b]52;c;ZmFrZQ==\\x07" in colored
    assert "\\x1b[2J\\x1b[H" in colored
    # Only palette-generated SGR sequences remain as raw escapes.
    remainder = colored
    while "\x1b[" in remainder:
        start = remainder.index("\x1b[")
        end = remainder.index("m", start) + 1
        assert remainder[start + 2 : end - 1].replace(";", "").isdigit()
        remainder = remainder[:start] + remainder[end:]
    assert "\x1b" not in remainder
    assert "\x07" not in remainder
    # Disabled palette still returns sanitized text.
    plain_palette = Palette(0)
    assert "\x1b]52" not in colorize_message(plain_palette, line)


def test_console_message_error_plain_and_write_raw() -> None:
    out = io.StringIO()
    err = io.StringIO()
    console = Console(
        out=out, err=err, color_mode=ColorMode.ALWAYS
    )
    console.message("路径 " + _OSC52 + _CSI)
    message = out.getvalue()
    assert "\\x1b]52;c;ZmFrZQ==\\x07" in message
    assert "\\x1b[2J\\x1b[H" in message
    assert "\x1b]52" not in message
    assert "\x07" not in message

    err_out = io.StringIO()
    console_err = Console(
        out=io.StringIO(), err=err_out, color_mode=ColorMode.ALWAYS
    )
    console_err.error("错误 " + _OSC52)
    error_text = err_out.getvalue()
    assert "\\x1b]52;c;ZmFrZQ==\\x07" in error_text
    assert "\x1b]52" not in error_text

    plain_out = io.StringIO()
    plain_console = Console(
        out=plain_out, color_mode=ColorMode.ALWAYS
    )
    plain_console.plain("第一行 " + _CSI + "\n第二行\x07")
    plain = plain_out.getvalue()
    assert "\\x1b[2J\\x1b[H" in plain
    assert "第二行\\x07" in plain
    assert plain.count("\n") == 2
    assert "\x1b[2J" not in plain
    assert "\x07" not in plain

    raw_out = io.StringIO()
    raw_console = Console(out=raw_out, color_mode=ColorMode.ALWAYS)
    painted = raw_console.palette.paint("提示", "accent")
    raw_console.write_raw(painted + _OSC52 + "\x1b[31mdata")
    raw = raw_out.getvalue()
    assert painted in raw
    assert "\\x1b]52;c;ZmFrZQ==\\x07" in raw
    assert "\\x1b[31mdata" in raw
    assert "\x1b]52" not in raw
    assert "\x1b[31mdata" not in raw
    assert sanitize_sgr_text("\x1b[1;31mok\x1b[0m\x07") == (
        "\x1b[1;31mok\x1b[0m\\x07"
    )


def _entry(path: str) -> Entry:
    return Entry(
        rel_path=path,
        path_key=path,
        kind=EntryKind.FILE,
        size=10,
        mtime_ns=1,
        digest=b"\x00" * 32,
    )


def test_plan_output_escapes_malicious_paths() -> None:
    bad = "evil" + _OSC52 + _CSI + "\nnext.txt"
    plan = SyncPlan(
        transfers=[TransferItem(entry=_entry(bad), overwrite=False)],
        deletions=[_entry(bad)],
    )
    lines: list[str] = []
    emit_plan(lines.append, plan, delete=True, obstacles=[])
    text = "\n".join(lines)
    assert "evil" in text
    assert "\\x1b]52;c;ZmFrZQ==\\x07" in text
    assert "\\x1b[2J\\x1b[H" in text
    assert "\\nnext.txt" in text
    assert "\x1b]52" not in text
    assert "\x07" not in text
    # The newline inside the path must not create an extra plan line.
    for line in lines:
        for raw_line in line.splitlines():
            assert "\x1b" not in raw_line
            assert raw_line.count("next.txt") <= 1


def test_pager_and_wizard_do_not_parse_data_ansi() -> None:
    console = Console(out=io.StringIO(), color_mode=ColorMode.ALWAYS)
    wrapped, _sources = _wrap_lines(
        ["传输 " + "\x1b[31mred\x1b[0m" + _OSC52],
        console,
        width=120,
    )
    pager_text = "".join(piece.plain for piece in wrapped)
    assert "\\x1b[31mred" in pager_text
    assert "\\x1b]52;c;ZmFrZQ==\\x07" in pager_text
    assert "\x1b" not in pager_text

    wizard_texts = _colorize_lines(
        ["错误 \x1b[31mred\x1b[0m" + _OSC52]
    )
    wizard_text = "".join(item.plain for item in wizard_texts)
    assert "\\x1b[31mred" in wizard_text
    assert "\\x1b]52;c;ZmFrZQ==\\x07" in wizard_text
    assert "\x1b" not in wizard_text
    assert _safe("a\nb\x1b") == "a\\nb\\x1b"
    assert _safe_message("line1\nline2\x1b") == "line1\nline2\\x1b"


def test_remote_warnings_errors_and_summaries_are_sanitized() -> None:
    out = io.StringIO()
    console = Console(out=out, color_mode=ColorMode.ALWAYS)
    _emit_remote_warnings(
        console,
        {
            "warnings": ["remote " + _OSC52 + "\nfake line"],
            "warning_total": 1,
        },
    )
    warning_text = out.getvalue()
    assert "\\x1b]52;c;ZmFrZQ==\\x07" in warning_text
    assert "remote " in warning_text
    assert "\\nfake line" in warning_text
    assert "\x1b]52" not in warning_text
    assert "\x07" not in warning_text
    # Warning stays on one logical output line.
    assert warning_text.count("\n") == 1

    error = remote_error_from_code("bogus" + _CSI, {})
    assert "\x1b" not in str(error)
    assert "\\x1b[2J\\x1b[H" in str(error)

    failures = _failure_texts(
        {
            "failures": [
                {"code": "delete_failed", "detail": "x" + _OSC52 + "\ny"},
                {"code": "unknown" + _CSI},
            ]
        }
    )
    joined = "\n".join(failures)
    assert "\x1b" not in joined
    assert "\x07" not in joined
    assert "\\x1b]52" in joined
    assert "\\x1b[2J" in joined

    notes = _note_texts(
        {"notes": [{"detail": "note " + _OSC52 + "\nnext"}]}
    )
    assert notes == ["note \\x1b]52;c;ZmFrZQ==\\x07\\nnext"]


def test_dashboard_filename_uses_shared_terminal_sanitizer() -> None:
    name = "a\u202eb\x1b[31mc.txt"
    cleaned = shorten_filename(name, 40)
    assert "\u202e" not in cleaned
    assert "\x1b" not in cleaned
    assert "\\u202e" in cleaned
    assert "\\x1b[31m" in cleaned
