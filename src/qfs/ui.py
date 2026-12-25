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

"""Rich-powered live transfer dashboard and interactive keys."""

from __future__ import annotations

import math
import os
import select
import shutil
import sys
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from rich.cells import cell_len
from rich.console import Console as RichConsole
from rich.console import Group
from rich.live import Live
from rich.progress_bar import ProgressBar
from rich.table import Table
from rich.text import Text

from qfs.control import (
    PauseState,
    ProgressRow,
    SpeedMode,
    TransferControl,
    TransferSnapshot,
    mode_label,
)
from qfs.i18n import tr
from qfs.output import Console

_SUFFIX_LIMIT = 12
_BAR_TRACK = "#475569"
_MODE_STYLES = {
    SpeedMode.AUTO: "#38BDF8",
    SpeedMode.FULL: "#4ADE80",
    SpeedMode.MEDIUM: "#FBBF24",
    SpeedMode.LOW: "#60A5FA",
}
_PAUSE_STYLES = {
    PauseState.RUNNING: "#4ADE80",
    PauseState.GRACEFUL: "#FBBF24",
    PauseState.PAUSED: "#FBBF24",
}
_STATE_LABEL_KEYS = {
    PauseState.RUNNING: "运行中",
    PauseState.GRACEFUL: "等待当前文件完成",
    PauseState.PAUSED: "已暂停（块边界）",
}


def _state_label(state: PauseState) -> str:
    return tr(_STATE_LABEL_KEYS[state])


def _eta_text(seconds: float | None) -> str:
    return tr("剩 {time}").format(time=format_duration(seconds))


def format_bytes(value: float) -> str:
    number = max(0.0, float(value))
    if number < 1024:
        return f"{int(number)} B"
    units = ("KiB", "MiB", "GiB", "TiB", "PiB")
    for unit in units:
        number /= 1024.0
        if number < 1024.0 or unit == units[-1]:
            return f"{number:.1f} {unit}"
    return f"{int(number)} B"


def format_rate(value: float | None) -> str:
    if value is None or value <= 0:
        return "0 B/s"
    return format_bytes(value) + "/s"


def format_duration(seconds: float | None) -> str:
    if seconds is None:
        return "--:--:--"
    total = max(0, int(seconds))
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


def _sanitize_name(name: str) -> str:
    cleaned = []
    for char in name:
        code = ord(char)
        if code < 32 or code == 127 or char == "\x1b" or 0x80 <= code < 0xA0:
            cleaned.append("?")
        else:
            cleaned.append(char)
    return "".join(cleaned) or "?"


def _split_suffix(name: str) -> tuple[str, str]:
    index = name.rfind(".")
    if index <= 0 or index >= len(name) - 1:
        return name, ""
    suffix = name[index:]
    if cell_len(suffix) > _SUFFIX_LIMIT:
        return name, ""
    tail = suffix[1:]
    if not tail:
        return name, ""
    if any(not (ch.isalnum() or ch in "._-+") for ch in tail):
        return name, ""
    return name[:index], suffix


def _take_prefix(text: str, width: int) -> str:
    if width <= 0:
        return ""
    used = 0
    out: list[str] = []
    for char in text:
        w = cell_len(char)
        if used + w > width:
            break
        out.append(char)
        used += w
    return "".join(out)


def _take_suffix(text: str, width: int) -> str:
    if width <= 0:
        return ""
    used = 0
    out: list[str] = []
    for char in reversed(text):
        w = cell_len(char)
        if used + w > width:
            break
        out.append(char)
        used += w
    return "".join(reversed(out))


def shorten_filename(name: str, width: int) -> str:
    """Keep the final suffix where reasonable, shortening the middle."""
    clean = _sanitize_name(name)
    if width <= 0:
        return ""
    if cell_len(clean) <= width:
        return clean
    if width <= 3:
        return _take_prefix(clean, width)
    stem, suffix = _split_suffix(clean)
    suffix_width = cell_len(suffix)
    ellipsis = "..."
    if suffix and suffix_width + 3 <= width:
        budget = width - 3 - suffix_width
        prefix_width = (budget + 1) // 2
        tail_width = budget - prefix_width
        prefix = _take_prefix(stem, prefix_width)
        tail = _take_suffix(stem, tail_width)
        return prefix + ellipsis + tail + suffix
    budget = width - 3
    prefix_width = (budget + 1) // 2
    tail_width = budget - prefix_width
    return _take_prefix(clean, prefix_width) + ellipsis + _take_suffix(clean, tail_width)


def fit_filename(name: str, width: int) -> str:
    """Fit a file name into a fixed cell width.

    The extension is kept when it fits; the remaining budget is split between
    the head and the tail of the stem so both ends stay recognizable. Names
    whose extension is too long are shortened as a whole.
    """
    cleaned = _sanitize_name(name)
    if width <= 0:
        return ""
    if cell_len(cleaned) <= width:
        return cleaned
    stem, suffix = _split_suffix(cleaned)
    if suffix and cell_len(suffix) + 3 <= width:
        budget = width - cell_len(suffix) - 1
        head = (budget + 1) // 2
        tail = budget - head
        return _take_prefix(stem, head) + "…" + _take_suffix(stem, tail) + suffix
    budget = width - 1
    if budget < 2:
        return _take_prefix(cleaned, width)
    head = (budget + 1) // 2
    tail = budget - head
    return _take_prefix(cleaned, head) + "…" + _take_suffix(cleaned, tail)


def _max_suffix_width(rows: list[ProgressRow] | tuple[ProgressRow, ...]) -> int:
    result = 0
    for row in rows:
        _stem, suffix = _split_suffix(_sanitize_name(row.name))
        result = max(result, cell_len(suffix))
    return result


def _pct_text(done: int, total: int) -> str:
    if total <= 0:
        return "100%"
    value = max(0, min(100, int(done * 100 / total)))
    return f"{value}%"


def _truncate_text(text: Text, width: int) -> Text:
    copy = text.copy()
    if width > 0 and copy.cell_len > width:
        copy.truncate(width, overflow="ellipsis")
    return copy


def _mode_heading(snapshot: TransferSnapshot) -> tuple[str, str, str]:
    status = snapshot.status
    mode = status.mode
    label = mode_label(mode)
    if status.pending:
        mode_text = tr("{label}（待校准后生效）").format(label=label)
    elif status.calibrating and mode in (SpeedMode.AUTO, SpeedMode.FULL):
        mode_text = tr("{label}（校准中）").format(label=label)
    elif status.calibrating:
        mode_text = tr("{label}（校准中）").format(label=label)
    else:
        mode_text = label
    if status.cancelled:
        state_text, state_style = tr("正在取消，等待当前块结束"), "#F87171"
    else:
        state_text = _state_label(status.pause_state)
        state_style = _PAUSE_STYLES[status.pause_state]
    return mode_text, state_text, state_style


def _build_footer(
    snapshot: TransferSnapshot,
    *,
    width: int,
    keys_enabled: bool,
    cancel_armed: bool,
) -> Text:
    status = snapshot.status
    mode_text, state_text, state_style = _mode_heading(snapshot)
    limit_text = (
        tr("不限速")
        if status.rate_limit is None
        else tr("限速 {rate}").format(rate=format_rate(status.rate_limit))
    )
    status_text = Text()
    status_text.append(tr("模式："), style="#94A3B8")
    status_text.append(mode_text, style=f"bold {_MODE_STYLES[status.mode]}")
    status_text.append(tr("  状态："), style="#94A3B8")
    status_text.append(state_text, style=f"bold {state_style}")
    status_text.append(
        tr("  并发：{current}/{maximum}{manual}  {limit}").format(
            current=status.target_workers,
            maximum=status.maximum_workers,
            manual=(
                tr("（手动）")
                if status.manual_workers is not None
                else ""
            ),
            limit=limit_text,
        ),
        style="#94A3B8",
    )

    if not keys_enabled:
        key_text = Text(tr("标准输入不是终端，按键不可用"), style="#94A3B8")
    elif cancel_armed:
        key_text = Text(tr("再按 Q 确认取消，其他键撤销"), style="bold #FBBF24")
    else:
        key_text = Text()
        hints = [
            ("空格", "暂停/继续"),
            ("S", "速度"),
            ("↑/↓", "并发"),
            ("H", "帮助"),
            ("Q", "取消"),
            ("Esc", "撤销/关闭"),
        ]
        for index, (key, description) in enumerate(hints):
            if index:
                key_text.append("  ")
            key_text.append(tr(key), style="bold #22D3EE")
            key_text.append(" " + tr(description), style="#94A3B8")

    if key_text.cell_len + 2 + status_text.cell_len <= width:
        footer = key_text.copy()
        footer.append("  ")
        footer.append_text(status_text)
        return _truncate_text(footer, width)
    if cancel_armed and key_text.cell_len <= width:
        return key_text
    if status_text.cell_len <= width:
        return status_text
    plain = status_text.plain
    if width <= 3:
        return Text(plain[:width], style="#94A3B8")
    return Text(plain[: width - 3] + "...", style="#94A3B8")


def _help_lines(snapshot: TransferSnapshot, width: int) -> list[Text]:
    status = snapshot.status
    lines: list[Text] = []

    def add(left: str, right: str, style: str = "") -> None:
        text = Text()
        text.append(left, style="bold #22D3EE")
        text.append(right, style=style)
        lines.append(_truncate_text(text, width))

    lines.append(Text(tr("按键与运行说明"), style="bold #38BDF8"))
    add(
        tr("  空格   "),
        tr("暂停/继续：第一次按等待当前文件完成，再按一次块边界暂停；已暂停时按空格继续"),
    )
    add(
        "  S      ",
        tr("速度档位：自动 → 全速 → 中速 → 低速 → 自动"),
    )
    add(
        "  ↑ / ↓  ",
        tr("手动增减并发（1 到 {maximum}）；按 S 切回自动调度").format(
            maximum=status.maximum_workers
        ),
    )
    add(
        "  ↻      ",
        tr("文件重试中：标签显示已重试次数与总尝试次数"),
    )
    add("  H / ?  ", tr("打开或关闭本帮助"))
    add(
        "  Q      ",
        tr("连按两次确认取消；其他键撤销，已写数据与检查点保留"),
    )
    add(
        "  Esc    ",
        tr("关闭帮助、撤销取消确认，或取消尚未生效的暂停请求"),
    )
    add(tr("  自动   "), tr("依据吞吐、系统 CPU/内存和磁盘活动时间调整并发"))
    add(
        tr("  全速   "),
        tr("不启用 CPU、内存与磁盘活动保护，逐级增加并发直至上限或队列清空"),
    )
    add(tr("  中/低速"), tr("按实测峰值速率的比例整体限速，并按档位减少并发"))
    peak = (
        tr("峰值校准中")
        if not status.calibrating and status.peak_rate is None
        else (
            tr("实测峰值 {rate}，最优并发 {workers}").format(
                rate=format_rate(status.peak_rate),
                workers=status.peak_workers,
            )
            if status.peak_workers is not None
            else tr("峰值校准中")
        )
    )
    limit = (
        tr("不限速")
        if status.rate_limit is None
        else tr("限速 {rate}").format(rate=format_rate(status.rate_limit))
    )
    detail = Text(
        tr("  {peak}；当前并发 {current}/{maximum}；{limit}").format(
            peak=peak,
            current=status.target_workers,
            maximum=status.maximum_workers,
            limit=limit,
        ),
        style="#94A3B8",
    )
    lines.append(_truncate_text(detail, width))
    if status.disk_active_percent is not None:
        disk = Text(
            tr(
                "  最近系统磁盘活动时间：{percent}%（仅自动档参与保护）"
            ).format(percent=round(status.disk_active_percent)),
            style="#94A3B8",
        )
        lines.append(_truncate_text(disk, width))
    return lines


@dataclass(slots=True)
class _Columns:
    enabled_size: bool
    enabled_rate: bool
    enabled_eta: bool
    label_w: int
    name_w: int
    bar_w: int
    pct_w: int
    size_w: int
    rate_w: int
    eta_w: int


def _choose_columns(
    snapshot: TransferSnapshot,
    rows: list[ProgressRow],
    width: int,
) -> _Columns:
    """Compute a fixed column layout that only depends on the terminal width.

    Column widths never follow the content, so changing file names cannot make
    the dashboard re-flow or jump.
    """
    label_w = 8
    pct_w = 5
    size_w = 21
    rate_w = 12
    eta_w = max(
        cell_len(tr("剩 {time}").format(time="00:00:00")),
        cell_len(tr("剩 {time}").format(time="--:--:--")),
    )

    enabled_size = enabled_rate = enabled_eta = True
    min_name = 8
    min_bar = 8
    available = 0
    while True:
        fixed_extra = label_w + 2 + pct_w + 1
        if enabled_size:
            fixed_extra += size_w + 1
        if enabled_rate:
            fixed_extra += rate_w + 1
        if enabled_eta:
            fixed_extra += eta_w
        available = width - fixed_extra
        if available >= min_name + min_bar:
            break
        if enabled_eta:
            enabled_eta = False
            continue
        if enabled_rate:
            enabled_rate = False
            continue
        if enabled_size:
            enabled_size = False
            continue
        min_name = 4
        min_bar = 4
        if available >= min_name + min_bar:
            break
        break

    if available < min_name + 4:
        min_name = max(1, min(min_name, available - 4))
    target_bar = max(6, min(20, width // 6))
    # The name column adds two padding cells, the bar column one more, and one
    # spare cell keeps the right-most column from being clipped.
    bar_w = min(target_bar, max(min_bar, available - min_name - 3))
    name_w = max(1, available - bar_w - 4)
    return _Columns(
        enabled_size=enabled_size,
        enabled_rate=enabled_rate,
        enabled_eta=enabled_eta,
        label_w=label_w,
        name_w=name_w,
        bar_w=max(1, bar_w),
        pct_w=pct_w,
        size_w=size_w,
        rate_w=rate_w,
        eta_w=eta_w,
    )


def _bar(
    done: int,
    total: int,
    width: int,
    complete_style: str,
) -> ProgressBar:
    denominator = float(total) if total > 0 else 1.0
    completed = float(min(max(done, 0), total)) if total > 0 else 0.0
    return ProgressBar(
        total=denominator,
        completed=completed,
        width=width,
        style=_BAR_TRACK,
        complete_style=complete_style,
        finished_style=complete_style,
    )


def render_dashboard(
    snapshot: TransferSnapshot,
    *,
    width: int,
    height: int,
    show_help: bool = False,
    cancel_armed: bool = False,
    keys_enabled: bool = True,
) -> Group:
    """Render one complete frame; kept pure for tests and terminal reuse."""
    max_lines = max(1, height - 1)
    width = max(20, width)
    footer_enabled = max_lines >= 2
    body_capacity = max(0, max_lines - 1 - (1 if footer_enabled else 0))

    active_rows = list(snapshot.rows)
    shown_rows: list[ProgressRow]
    overflow: str | None = None
    help_content: list[Text] | None = None

    if show_help:
        shown_rows = []
        help_content = _help_lines(snapshot, width)
        if len(help_content) > body_capacity:
            if body_capacity <= 0:
                help_content = []
            elif body_capacity == 1:
                help_content = help_content[:1]
            else:
                help_content = help_content[: body_capacity - 1]
                help_content.append(
                    Text(
                        tr("……帮助内容因终端高度不足已截断"),
                        style="#FBBF24",
                    )
                )
    elif len(active_rows) <= body_capacity:
        shown_rows = active_rows
    else:
        show_count = max(0, body_capacity - 1) if body_capacity > 0 else 0
        shown_rows = active_rows[:show_count]
        hidden = len(active_rows) - show_count
        if body_capacity > 0:
            overflow = tr(
                "另 {count} 个活动线程未显示（增大终端高度可查看）"
            ).format(count=hidden)

    columns = _choose_columns(snapshot, shown_rows, width)
    status = snapshot.status
    paused = status.pause_state is not PauseState.RUNNING
    if status.cancelled:
        total_style = "#F87171"
        file_style = "#F87171"
    elif status.pause_state is not PauseState.RUNNING:
        total_style = "#FBBF24"
        file_style = "#FBBF24"
    else:
        total_style = "#38BDF8"
        file_style = "#4ADE80"

    def row_cells(
        *,
        label: str,
        label_style: str,
        name: str,
        name_style: str,
        done: int,
        total: int,
        bar_style: str,
        size_text: str,
        rate_text: str,
        eta_text: str,
        pct_text: str,
    ):
        cells = [
            Text(label, style=label_style),
            Text(fit_filename(name, columns.name_w), style=name_style),
            _bar(done, total, columns.bar_w, bar_style),
            Text(pct_text, justify="right", style="bold"),
        ]
        if columns.enabled_size:
            cells.append(Text(size_text, justify="right", style="#94A3B8"))
        if columns.enabled_rate:
            cells.append(Text(rate_text, justify="right"))
        if columns.enabled_eta:
            cells.append(Text(eta_text, justify="right", style="#94A3B8"))
        return cells

    table = Table.grid(padding=0, pad_edge=False, expand=False)
    widths = {
        "label": columns.label_w + 2,
        "name": columns.name_w + 2,
        "bar": columns.bar_w + 1,
        "pct": columns.pct_w + 1,
        "size": columns.size_w + 1,
        "rate": columns.rate_w + 1,
        "eta": columns.eta_w,
    }
    enabled_columns = ["label", "name", "bar", "pct"]
    if columns.enabled_size:
        enabled_columns.append("size")
    if columns.enabled_rate:
        enabled_columns.append("rate")
    if columns.enabled_eta:
        enabled_columns.append("eta")
    for column_name in enabled_columns:
        table.add_column(
            width=widths[column_name],
            no_wrap=True,
            overflow="clip",
            vertical="middle",
        )

    total_size = f"{format_bytes(snapshot.done_bytes)}/{format_bytes(snapshot.total_bytes)}"
    table.add_row(
        *row_cells(
            label=tr("总进度"),
            label_style=f"bold {total_style}",
            name=tr("全部文件"),
            name_style="#94A3B8",
            done=snapshot.done_bytes,
            total=snapshot.total_bytes,
            bar_style=total_style,
            size_text=total_size,
            rate_text="--" if paused else format_rate(snapshot.rate),
            eta_text=_eta_text(snapshot.eta),
            pct_text=_pct_text(snapshot.done_bytes, snapshot.total_bytes),
        )
    )

    for row in shown_rows:
        eta = (
            (row.total - row.done) / row.rate
            if row.rate > 0
            else (0.0 if row.done >= row.total else None)
        )
        retrying = row.retry_total > 0
        label = f"[{row.slot_id}]"
        label_style = "bold #94A3B8"
        if retrying:
            label = f"[{row.slot_id}]↻{row.retry_attempt}/{row.retry_total}"
            label_style = "bold #FBBF24"
        table.add_row(
            *row_cells(
                label=label,
                label_style=label_style,
                name=row.name,
                name_style="bold",
                done=row.done,
                total=row.total,
                bar_style=file_style,
                size_text=f"{format_bytes(row.done)}/{format_bytes(row.total)}",
                rate_text="--" if paused else format_rate(row.rate),
                eta_text=_eta_text(eta),
                pct_text=_pct_text(row.done, row.total),
            )
        )

    children: list[object] = [table]
    if help_content is not None:
        children.extend(help_content)
    elif overflow is not None:
        children.append(
            _truncate_text(Text(overflow, style="#94A3B8"), width)
        )
    if footer_enabled:
        children.append(
            _build_footer(
                snapshot,
                width=width,
                keys_enabled=keys_enabled,
                cancel_armed=cancel_armed,
            )
        )
    return Group(*children)


class HashProgressUI:
    """Independent live progress for one hash-table build; never mixes with transfer."""

    def __init__(self, label: str, console: Console, *, refresh_interval: float = 0.1) -> None:
        self._label = label
        self._console = console
        self._refresh = refresh_interval
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._done_files = 0
        self._total_files = 0
        self._done_bytes = 0
        self._total_bytes = 0
        self._rate = 0.0
        self._eta: float | None = None
        self.enabled = console.is_out_tty()

    def start(self, total_files: int, total_bytes: int) -> None:
        if not self.enabled or total_files <= 0 or self._thread is not None:
            return
        with self._lock:
            self._done_files = 0
            self._total_files = max(1, total_files)
            self._done_bytes = 0
            self._total_bytes = max(0, total_bytes)
            self._rate = 0.0
            self._eta = None
        depth = self._console.palette.depth
        color_system = (
            None
            if depth <= 0
            else "truecolor"
            if depth >= 24
            else "256"
            if depth >= 256
            else "standard"
        )
        rich_console = RichConsole(
            file=self._console.out,
            force_terminal=True,
            color_system=color_system,
            highlight=False,
            markup=False,
            emoji=False,
            soft_wrap=False,
            legacy_windows=False,
        )
        self._stop.clear()
        thread = threading.Thread(
            target=self._run,
            args=(rich_console,),
            name="qfs-hash-progress",
            daemon=False,
        )
        self._thread = thread
        thread.start()

    def add_file(self, byte_count: int) -> None:
        with self._lock:
            self._done_files += 1
            self._done_bytes += max(0, int(byte_count))

    def stop(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None:
            thread.join()
        self._thread = None

    def _size(self) -> tuple[int, int]:
        try:
            size = os.get_terminal_size(self._console.out.fileno())
            return max(20, size.columns), max(3, size.lines)
        except (OSError, ValueError, AttributeError):
            size = shutil.get_terminal_size(fallback=(100, 24))
            return max(20, size.columns), max(3, size.lines)

    def _run(self, rich_console: RichConsole) -> None:
        last_bytes = 0
        last_time = time.monotonic()
        ewma = 0.0
        with Live(
            console=rich_console,
            auto_refresh=False,
            transient=True,
            screen=False,
            redirect_stdout=False,
            redirect_stderr=False,
            vertical_overflow="visible",
        ) as live:
            while not self._stop.is_set():
                with self._lock:
                    files = self._done_files
                    total_files = self._total_files
                    done_bytes = self._done_bytes
                    total_bytes = self._total_bytes
                now = time.monotonic()
                dt = max(1e-6, now - last_time)
                delta = max(0, done_bytes - last_bytes)
                inst = delta / dt
                alpha = 1.0 - pow(2.718281828, -dt / 3.0)
                ewma = inst if ewma == 0.0 and delta > 0 else ewma + alpha * (inst - ewma)
                last_bytes = done_bytes
                last_time = now
                remaining = max(0, total_bytes - done_bytes)
                if remaining == 0:
                    eta: float | None = 0.0
                elif ewma > 0:
                    eta = remaining / ewma
                else:
                    eta = None
                width, _height = self._size()
                frame = render_hash_progress(
                    self._label,
                    done_files=files,
                    total_files=total_files,
                    done_bytes=done_bytes,
                    total_bytes=total_bytes,
                    rate=ewma,
                    eta=eta,
                    width=width,
                )
                live.update(frame, refresh=True)
                self._stop.wait(self._refresh)


def render_hash_progress(
    label: str,
    *,
    done_files: int,
    total_files: int,
    done_bytes: int,
    total_bytes: int,
    rate: float,
    eta: float | None,
    width: int,
) -> Table:
    width = max(20, width)
    pct = _pct_text(done_bytes, total_bytes)
    files_text = tr("{done}/{total} 文件").format(
        done=done_files, total=total_files
    )
    bytes_text = f"{format_bytes(done_bytes)}/{format_bytes(total_bytes)}"
    rate_text = format_rate(rate)
    eta_text = _eta_text(eta)
    label_w = max(cell_len(label), 10)
    pct_w = max(4, cell_len(pct))
    files_w = max(cell_len(files_text), 6)
    bytes_w = max(cell_len(bytes_text), 8)
    rate_w = max(cell_len(rate_text), 6)
    eta_w = cell_len(eta_text)

    enabled = {"files": True, "bytes": True, "rate": True, "eta": True}
    while True:
        fixed = label_w + 2 + pct_w + 1
        if enabled["files"]:
            fixed += files_w + 1
        if enabled["bytes"]:
            fixed += bytes_w + 1
        if enabled["rate"]:
            fixed += rate_w + 1
        if enabled["eta"]:
            fixed += eta_w
        available = width - fixed
        if available >= 12:
            break
        for key in ("eta", "rate", "bytes", "files"):
            if enabled[key]:
                enabled[key] = False
                break
        else:
            break
    bar_w = max(4, min(32, available))
    columns: list[tuple[str, int]] = [
        ("label", label_w + 2),
        ("bar", bar_w + 1),
        ("pct", pct_w + 1),
    ]
    if enabled["files"]:
        columns.append(("files", files_w + 1))
    if enabled["bytes"]:
        columns.append(("bytes", bytes_w + 1))
    if enabled["rate"]:
        columns.append(("rate", rate_w + 1))
    if enabled["eta"]:
        columns.append(("eta", eta_w))
    table = Table.grid(padding=0, pad_edge=False, expand=False)
    for _name, column_width in columns:
        table.add_column(
            width=column_width,
            no_wrap=True,
            overflow="clip",
            vertical="middle",
        )
    cells: list[object] = [
        Text(label, style="bold #38BDF8"),
        _bar(done_bytes, total_bytes, bar_w, "#38BDF8"),
        Text(pct, justify="right", style="bold"),
    ]
    if enabled["files"]:
        cells.append(Text(files_text, justify="right", style="#94A3B8"))
    if enabled["bytes"]:
        cells.append(Text(bytes_text, justify="right", style="#94A3B8"))
    if enabled["rate"]:
        cells.append(Text(rate_text, justify="right"))
    if enabled["eta"]:
        cells.append(Text(eta_text, justify="right", style="#94A3B8"))
    table.add_row(*cells)
    return table


class HashProgressBoard:
    """Thread-safe multi-track hash progress state with Rich rendering."""

    def __init__(
        self,
        keys: Sequence[str] = ("src", "dst"),
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._order: list[str] = []
        self._tracks: dict[str, dict[str, Any]] = {}
        now = clock()
        self._last_tick = now
        for key in keys:
            self._ensure_locked(str(key), now)

    def _new_track(self, key: str, now: float) -> dict[str, Any]:
        return {
            "key": key,
            "label": key,
            "status": "waiting",
            "total_files": 0,
            "done_files": 0,
            "total_bytes": 0,
            "done_bytes": 0,
            "rate": 0.0,
            "last_bytes": 0,
            "rate_initialized": False,
            "last_time": now,
        }

    def _ensure_locked(self, key: str, now: float | None = None) -> dict[str, Any]:
        track = self._tracks.get(key)
        if track is None:
            track = self._new_track(
                key, self._clock() if now is None else now
            )
            self._tracks[key] = track
            if key not in self._order:
                self._order.append(key)
        return track

    def configure(self, key: str, label: str) -> None:
        with self._lock:
            track = self._ensure_locked(key)
            track["label"] = label

    def waiting(self, key: str) -> None:
        with self._lock:
            track = self._ensure_locked(key)
            now = self._clock()
            track.update(
                status="waiting",
                total_files=0,
                done_files=0,
                total_bytes=0,
                done_bytes=0,
                rate=0.0,
                last_bytes=0,
                rate_initialized=False,
                last_time=now,
            )

    def scanning(self, key: str) -> None:
        with self._lock:
            track = self._ensure_locked(key)
            if track["status"] == "hashing":
                return
            now = self._clock()
            track.update(
                status="scanning",
                total_files=0,
                done_files=0,
                total_bytes=0,
                done_bytes=0,
                rate=0.0,
                last_bytes=0,
                rate_initialized=False,
                last_time=now,
            )

    def start(self, key: str, total_files: int, total_bytes: int) -> None:
        with self._lock:
            track = self._ensure_locked(key)
            now = self._clock()
            track.update(
                status="hashing",
                total_files=max(0, int(total_files)),
                done_files=0,
                total_bytes=max(0, int(total_bytes)),
                done_bytes=0,
                rate=0.0,
                last_bytes=0,
                rate_initialized=False,
                last_time=now,
            )

    def add_file(self, key: str, byte_count: int) -> None:
        with self._lock:
            track = self._ensure_locked(key)
            if track["status"] != "hashing":
                return
            track["done_files"] += 1
            track["done_bytes"] += max(0, int(byte_count))

    def sync_progress(
        self,
        key: str,
        *,
        done_files: int,
        total_files: int,
        done_bytes: int,
        total_bytes: int,
        status: str = "hashing",
    ) -> None:
        with self._lock:
            track = self._ensure_locked(key)
            previous = track["status"]
            track["total_files"] = max(0, int(total_files))
            track["done_files"] = max(0, int(done_files))
            track["total_bytes"] = max(0, int(total_bytes))
            track["done_bytes"] = max(0, int(done_bytes))
            track["status"] = status
            if status != "hashing" or previous != "hashing":
                track["rate"] = 0.0
                track["last_bytes"] = track["done_bytes"]
                track["rate_initialized"] = status == "done"
                track["last_time"] = self._clock()

    def complete(self, key: str) -> None:
        with self._lock:
            track = self._ensure_locked(key)
            if track["status"] == "hashing":
                track["done_files"] = track["total_files"]
                track["done_bytes"] = track["total_bytes"]
            track["status"] = "done"
            track["rate"] = 0.0
            track["last_bytes"] = track["done_bytes"]
            track["last_time"] = self._clock()

    def tick(self, now: float | None = None) -> None:
        with self._lock:
            current = self._clock() if now is None else now
            dt = max(1e-6, current - self._last_tick)
            self._last_tick = current
            for track in self._tracks.values():
                if track["status"] != "hashing":
                    track["rate"] = 0.0
                    track["last_bytes"] = track["done_bytes"]
                    track["last_time"] = current
                    continue
                delta = max(
                    0, int(track["done_bytes"]) - int(track["last_bytes"])
                )
                instant = float(delta) / dt
                if not track["rate_initialized"]:
                    if delta > 0:
                        track["rate"] = instant
                        track["rate_initialized"] = True
                else:
                    alpha = 1.0 - math.exp(-dt / 3.0)
                    track["rate"] += alpha * (instant - float(track["rate"]))
                track["last_bytes"] = track["done_bytes"]
                track["last_time"] = current

    def snapshot(self) -> list[dict[str, Any]]:
        self.tick()
        with self._lock:
            result: list[dict[str, Any]] = []
            for key in self._order:
                track = self._tracks[key]
                item = dict(track)
                remaining = max(
                    0, int(track["total_bytes"]) - int(track["done_bytes"])
                )
                if track["status"] == "hashing":
                    if remaining <= 0:
                        item["eta"] = 0.0
                    elif float(track["rate"]) > 0:
                        item["eta"] = remaining / float(track["rate"])
                    else:
                        item["eta"] = None
                elif track["status"] == "done":
                    item["eta"] = 0.0
                else:
                    item["eta"] = None
                result.append(item)
            return result

    def render(self, width: int) -> Group:
        rows: list[Any] = []
        for track in self.snapshot():
            label = str(track["label"])
            status = track["status"]
            if status == "waiting":
                rows.append(
                    Text(
                        f"{label}  {tr('等待开始…')}",
                        style="bold #38BDF8",
                    )
                )
                continue
            if status == "scanning":
                rows.append(
                    Text(
                        f"{label}  {tr('扫描目录…')}",
                        style="bold #38BDF8",
                    )
                )
                continue
            if (
                status == "done"
                and int(track["total_files"]) <= 0
                and int(track["total_bytes"]) <= 0
            ):
                rows.append(
                    Text(
                        f"{label}  {tr('已完成')}",
                        style="bold #4ADE80",
                    )
                )
                continue
            rows.append(
                render_hash_progress(
                    label,
                    done_files=int(track["done_files"]),
                    total_files=int(track["total_files"]),
                    done_bytes=int(track["done_bytes"]),
                    total_bytes=int(track["total_bytes"]),
                    rate=float(track["rate"]) if status == "hashing" else 0.0,
                    eta=track["eta"] if status == "hashing" else 0.0,
                    width=width,
                )
            )
        return Group(*rows)


def apply_hash_progress_update(
    board: HashProgressBoard, key: str, header: dict[str, Any]
) -> None:
    """Apply one hash_progress CONTROL message from the remote agent."""

    def _amount(name: str) -> int:
        value = header.get(name, 0)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            return 0
        return value

    phase = header.get("phase")
    if phase == "scanning":
        board.scanning(key)
        return
    if phase == "hashing":
        board.sync_progress(
            key,
            done_files=_amount("files_done"),
            total_files=_amount("files_total"),
            done_bytes=_amount("bytes_done"),
            total_bytes=_amount("bytes_total"),
            status="hashing",
        )
        return
    if phase == "done":
        board.sync_progress(
            key,
            done_files=_amount("files_done"),
            total_files=_amount("files_total"),
            done_bytes=_amount("bytes_done"),
            total_bytes=_amount("bytes_total"),
            status="done",
        )


class BoardHashSink:
    """HashProgressSink adapter driving one track on a HashProgressBoard."""

    def __init__(
        self, board: HashProgressBoard, key: str, label: str
    ) -> None:
        self._board = board
        self._key = key
        board.configure(key, label)
        board.scanning(key)

    def start(self, total_files: int, total_bytes: int) -> None:
        self._board.start(self._key, total_files, total_bytes)

    def add_file(self, byte_count: int) -> None:
        self._board.add_file(self._key, byte_count)

    def stop(self) -> None:
        self._board.complete(self._key)

    def apply_remote_progress(self, header: dict[str, Any]) -> None:
        apply_hash_progress_update(self._board, self._key, header)


class HashProgressBoardUI:
    """Background Rich Live renderer for a HashProgressBoard (CLI)."""

    def __init__(
        self,
        board: HashProgressBoard,
        console: Console,
        *,
        refresh_interval: float = 0.1,
    ) -> None:
        self._board = board
        self._console = console
        self._refresh = refresh_interval
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self.enabled = console.is_out_tty()

    @property
    def active(self) -> bool:
        with self._lock:
            return self._thread is not None

    def start(self) -> None:
        if not self.enabled:
            return
        with self._lock:
            if self._thread is not None:
                return
            depth = self._console.palette.depth
            color_system = (
                None
                if depth <= 0
                else "truecolor"
                if depth >= 24
                else "256"
                if depth >= 256
                else "standard"
            )
            rich_console = RichConsole(
                file=self._console.out,
                force_terminal=True,
                color_system=color_system,
                highlight=False,
                markup=False,
                emoji=False,
                soft_wrap=False,
                legacy_windows=False,
            )
            self._stop.clear()
            thread = threading.Thread(
                target=self._run,
                args=(rich_console,),
                name="qfs-hash-board",
                daemon=False,
            )
            self._thread = thread
            thread.start()

    def stop(self) -> None:
        self._stop.set()
        with self._lock:
            thread = self._thread
            self._thread = None
        if thread is not None:
            thread.join()

    def _size(self) -> tuple[int, int]:
        try:
            size = os.get_terminal_size(self._console.out.fileno())
            return max(20, size.columns), max(3, size.lines)
        except (OSError, ValueError, AttributeError):
            size = shutil.get_terminal_size(fallback=(100, 24))
            return max(20, size.columns), max(3, size.lines)

    def _run(self, rich_console: RichConsole) -> None:
        with Live(
            console=rich_console,
            auto_refresh=False,
            transient=True,
            screen=False,
            redirect_stdout=False,
            redirect_stderr=False,
            vertical_overflow="visible",
        ) as live:
            while not self._stop.is_set():
                width, _height = self._size()
                live.update(self._board.render(width), refresh=True)
                self._stop.wait(self._refresh)


class TransferUI:
    """Background renderer/key handler for an interactive TTY transfer."""

    def __init__(
        self,
        control: TransferControl,
        console: Console,
        *,
        refresh_interval: float = 0.1,
    ) -> None:
        self._control = control
        self._console = console
        self._refresh_interval = refresh_interval
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._show_help = False
        self._cancel_armed = False
        self._keys_enabled = False
        self._term_attrs = None
        self._stdin_fd: int | None = None
        self.enabled = console.is_out_tty()

    def start(self) -> None:
        if not self.enabled or self._thread is not None:
            return
        depth = self._console.palette.depth
        color_system = (
            None
            if depth <= 0
            else "truecolor"
            if depth >= 24
            else "256"
            if depth >= 256
            else "standard"
        )
        self._rich = RichConsole(
            file=self._console.out,
            force_terminal=True,
            color_system=color_system,
            highlight=False,
            markup=False,
            emoji=False,
            soft_wrap=False,
            legacy_windows=False,
        )
        self._keys_enabled = self._console.is_in_tty()
        self._stop.clear()
        thread = threading.Thread(
            target=self._run,
            name="qfs-dashboard",
            daemon=False,
        )
        self._thread = thread
        thread.start()

    def stop(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None:
            thread.join()
        self._thread = None

    def _size(self) -> tuple[int, int]:
        try:
            size = os.get_terminal_size(self._console.out.fileno())
            return max(20, size.columns), max(3, size.lines)
        except (OSError, ValueError, AttributeError):
            size = shutil.get_terminal_size(fallback=(100, 24))
            return max(20, size.columns), max(3, size.lines)

    def _setup_input(self) -> None:
        if not self._keys_enabled or os.name == "nt":
            return
        try:
            import termios
            import tty

            fd = self._console.inp.fileno()
            self._stdin_fd = fd
            self._term_attrs = termios.tcgetattr(fd)
            tty.setcbreak(fd)
        except Exception:
            self._stdin_fd = None
            self._term_attrs = None
            self._keys_enabled = False

    def _restore_input(self) -> None:
        if self._stdin_fd is None or self._term_attrs is None:
            return
        try:
            import termios

            termios.tcsetattr(
                self._stdin_fd, termios.TCSADRAIN, self._term_attrs
            )
        except Exception:
            pass
        self._stdin_fd = None
        self._term_attrs = None

    def _poll_keys(self) -> None:
        if not self._keys_enabled:
            return
        try:
            if os.name == "nt":
                import msvcrt

                while msvcrt.kbhit():
                    char = msvcrt.getwch()
                    if char in ("\x00", "\xe0"):
                        if msvcrt.kbhit():
                            code = msvcrt.getwch()
                            if char == "\xe0":
                                if code == "H":
                                    self._handle_key("\x1b[A")
                                elif code == "P":
                                    self._handle_key("\x1b[B")
                        continue
                    self._handle_key(char)
            else:
                fd = self._stdin_fd
                if fd is None:
                    return
                ready, _, _ = select.select([fd], [], [], 0)
                if not ready:
                    return
                data = os.read(fd, 64)
                if not data:
                    return
                if data.startswith(b"\x1b["):
                    if data.startswith(b"\x1b[A"):
                        self._handle_key("\x1b[A")
                    elif data.startswith(b"\x1b[B"):
                        self._handle_key("\x1b[B")
                    return
                if data.startswith(b"\x1bO"):
                    return
                text = data.decode("utf-8", errors="ignore")
                for char in text:
                    self._handle_key(char)
        except Exception:
            return

    def _handle_key(self, key: str) -> None:
        if key == "\x03":
            self._control.request_cancel()
            return
        if key == "\x1b[A":
            self._control.adjust_workers(1)
            return
        if key == "\x1b[B":
            self._control.adjust_workers(-1)
            return
        if key in ("q", "Q"):
            if self._cancel_armed:
                self._cancel_armed = False
                self._control.request_cancel()
            else:
                self._cancel_armed = True
            return
        was_armed = self._cancel_armed
        self._cancel_armed = False
        if key == " ":
            self._control.toggle_pause()
        elif key in ("s", "S"):
            self._control.cycle_mode()
        elif key in ("h", "H", "?"):
            self._show_help = not self._show_help
        elif key == "\x1b":
            if self._show_help:
                self._show_help = False
            elif not was_armed:
                self._control.cancel_graceful_pause()

    def _render(self) -> Group:
        width, height = self._size()
        return render_dashboard(
            self._control.snapshot(),
            width=width,
            height=height,
            show_help=self._show_help,
            cancel_armed=self._cancel_armed,
            keys_enabled=self._keys_enabled,
        )

    def _run(self) -> None:
        self._setup_input()
        live = Live(
            console=self._rich,
            auto_refresh=False,
            transient=True,
            screen=False,
            redirect_stdout=False,
            redirect_stderr=False,
            vertical_overflow="visible",
        )
        try:
            with live:
                while not self._stop.is_set():
                    self._poll_keys()
                    live.update(self._render(), refresh=True)
                    self._stop.wait(self._refresh_interval)
        finally:
            self._restore_input()
