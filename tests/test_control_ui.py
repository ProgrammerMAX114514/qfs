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
import threading
import time

import pytest
from rich.cells import cell_len
from rich.console import Console as RichConsole

from qfs.control import (
    ModeStatus,
    PauseState,
    ProgressRow,
    SpeedMode,
    TransferControl,
    TransferSnapshot,
)
from qfs.errors import CancelledError
from qfs.output import ColorMode, Console, Palette, colorize_message
from qfs.ui import (
    render_dashboard,
    render_hash_progress,
    shorten_filename,
)
from tests.helpers import transfer_item


class FakePool:
    def __init__(self) -> None:
        self.target = 1
        self.calls: list[int] = []
        self.queue_waiting = 0

    def set_target(self, value: int) -> None:
        self.target = value
        self.calls.append(value)


def _plain(renderable, width: int = 100) -> str:
    buffer = io.StringIO()
    console = RichConsole(
        file=buffer,
        width=width,
        color_system=None,
        force_terminal=False,
        record=False,
    )
    console.print(renderable)
    return buffer.getvalue()


def test_filename_shortening_keeps_suffix_and_width() -> None:
    name = "2026-12-22_旅行照片备份_" + ("很长的名字" * 8) + ".jpeg"
    short = shorten_filename(name, 24)
    assert cell_len(short) <= 24
    assert short.endswith(".jpeg")
    assert "..." in short

    weird = "abcdefghijklmnopqrstuvwxyz.this_extension_is_far_too_long"
    short_weird = shorten_filename(weird, 20)
    assert cell_len(short_weird) <= 20
    assert "..." in short_weird

    assert shorten_filename("\x1b[31mbad\nname.txt", 40).find("\x1b") == -1
    assert cell_len(shorten_filename("报告😀.pdf", 10)) <= 10


def test_snapshot_keeps_all_rows_and_total_in_one_frame() -> None:
    status = ModeStatus(
        mode=SpeedMode.AUTO,
        pause_state=PauseState.RUNNING,
        cancelled=False,
        calibrating=False,
        pending=False,
        target_workers=2,
        maximum_workers=8,
        rate_limit=None,
        peak_rate=10_000_000.0,
        peak_workers=4,
        disk_active_percent=20.0,
    )
    rows = tuple(
        ProgressRow(
            slot_id=index + 1,
            name=f"file_{index + 1}.bin",
            total=1000,
            done=500,
            rate=100.0,
        )
        for index in range(4)
    )
    snapshot = TransferSnapshot(
        status=status,
        total_bytes=4000,
        done_bytes=2000,
        rate=400.0,
        eta=5.0,
        rows=rows,
    )
    text = _plain(render_dashboard(snapshot, width=110, height=12))
    assert "总进度" in text
    for index in range(1, 5):
        assert f"[{index}]" in text
        assert f"file_{index}.bin" in text
    assert "50%" in text
    assert "00:00:05" in text
    assert "模式：自动" in text


def test_short_terminal_hides_rows_with_explicit_overflow_not_stale() -> None:
    status = ModeStatus(
        mode=SpeedMode.LOW,
        pause_state=PauseState.PAUSED,
        cancelled=False,
        calibrating=False,
        pending=False,
        target_workers=1,
        maximum_workers=8,
        rate_limit=1024.0,
        peak_rate=10240.0,
        peak_workers=3,
        disk_active_percent=None,
    )
    rows = tuple(
        ProgressRow(index, f"f{index}.txt", 10, 5, 0.0) for index in range(1, 6)
    )
    snapshot = TransferSnapshot(status, 50, 25, 0.0, None, rows)
    text = _plain(render_dashboard(snapshot, width=80, height=4))
    assert "总进度" in text
    assert "另 5 个活动线程" in text
    assert "f1.txt" not in text
    assert "已暂停" in text

    help_text = _plain(
        render_dashboard(snapshot, width=100, height=14, show_help=True)
    )
    assert "按键与运行说明" in help_text
    assert "速度档位" in help_text
    assert "全速" in help_text
    assert "整体限速" in help_text


def test_color_output_and_no_color_mode() -> None:
    colored = Palette(24)
    assert "\x1b[" in colored.paint("完成", "success")
    assert colored.paint("完成", "success").startswith("\x1b[")
    message = colorize_message(colored, "[1/2] 阶段\n警告：注意\n完成：好")
    assert message.count("\x1b[") >= 6

    plain = Palette(0)
    assert plain.paint("完成", "success") == "完成"

    always = Console(
        out=io.StringIO(),
        err=io.StringIO(),
        inp=io.StringIO(),
        color_mode=ColorMode.ALWAYS,
    )
    always.message("警告：磁盘忙")
    assert "\x1b[" in always.out.getvalue()
    never = Console(
        out=io.StringIO(),
        err=io.StringIO(),
        inp=io.StringIO(),
        color_mode=ColorMode.NEVER,
    )
    never.message("警告：磁盘忙")
    assert "\x1b[" not in never.out.getvalue()


def test_hash_progress_is_independent_line() -> None:
    renderable = render_hash_progress(
        "哈希表·src",
        done_files=3,
        total_files=10,
        done_bytes=3 * 1024 * 1024,
        total_bytes=10 * 1024 * 1024,
        rate=2 * 1024 * 1024,
        eta=3.5,
        width=100,
    )
    text = _plain(renderable, width=100)
    assert "哈希表·src" in text
    assert "30%" in text
    assert "3/10" in text
    assert "MiB/s" in text


def test_control_calibration_modes_and_rate_caps() -> None:
    items = [transfer_item(f"f{i}.bin", b"x" * 10000, mtime_ns=1) for i in range(6)]
    clock = [0.0]
    control = TransferControl(
        items,
        {},
        maximum=4,
        initial=1,
        clock=lambda: clock[0],
        load_provider=lambda: (None, None, None),
        window_seconds=0.5,
        probe_windows=2,
    )
    pool = FakePool()
    control.attach_pool(pool)
    token = control.begin_file(items[0])
    done = 0

    def advance(now: float, written: int, load=None) -> None:
        nonlocal done
        clock[0] = now
        done += written
        control.set_progress(token, done, written)
        control.tick(now=now, load=load, waiting=5)

    advance(1.0, 100)  # warm-up
    assert control.status().calibrating is True
    advance(2.0, 200)  # begin probe target 2
    assert pool.target == 2
    advance(3.0, 300)
    advance(4.0, 300)  # probe succeeds
    assert control.status().calibrating is True
    advance(5.0, 300)  # begin probe target 3
    assert pool.target == 3
    advance(6.0, 200)
    advance(7.0, 200)  # no significant gain: revert and finish
    status = control.status()
    assert status.calibrating is False
    assert status.peak_workers == 2
    assert pool.target == 2
    assert status.peak_rate is not None and status.peak_rate > 0

    control.cycle_mode()  # FULL
    assert control.status().mode is SpeedMode.FULL
    assert pool.target == 2
    assert control.status().rate_limit is None

    control.cycle_mode()  # MEDIUM
    status = control.status()
    assert status.mode is SpeedMode.MEDIUM
    assert pool.target == 1
    assert status.rate_limit == pytest.approx(status.peak_rate * 0.5)

    control.cycle_mode()  # LOW
    status = control.status()
    assert status.mode is SpeedMode.LOW
    assert pool.target == 1
    assert status.rate_limit == pytest.approx(status.peak_rate * 0.10)

    control.cycle_mode()  # AUTO
    assert control.status().mode is SpeedMode.AUTO
    assert pool.target == 2
    assert control.status().rate_limit is None

    # AUTO backs off on sustained disk activity and recovers gradually.
    advance(8.0, 100, load=(10.0, 0.5, 95.0))
    assert pool.target == 2
    advance(9.0, 100, load=(10.0, 0.5, 95.0))
    assert pool.target == 1
    advance(10.0, 100, load=(10.0, 0.5, 20.0))
    advance(11.0, 100, load=(10.0, 0.5, 20.0))
    assert pool.target == 2

    # FULL ignores CPU, memory, and disk guards.
    control.cycle_mode()  # FULL
    assert pool.target == 2
    for index in range(2):
        advance(12.0 + index, 100, load=(99.0, 0.05, 99.0))
    assert control.status().mode is SpeedMode.FULL
    assert pool.target == 2
    control.end_file(token)


def test_pause_stages_resume_and_cancel() -> None:
    items = [transfer_item("a.bin", b"a" * 100), transfer_item("b.bin", b"b" * 100)]
    control = TransferControl(items, {}, maximum=1, initial=1)
    pool = FakePool()
    control.attach_pool(pool)
    token = control.begin_file(items[0])
    control.toggle_pause()
    assert control.pause_state is PauseState.GRACEFUL
    control.checkpoint()  # active file may continue during graceful pause
    control.toggle_pause()
    assert control.pause_state is PauseState.PAUSED

    entered = threading.Event()

    def waiter() -> None:
        control.checkpoint()
        entered.set()

    thread = threading.Thread(target=waiter)
    thread.start()
    time.sleep(0.05)
    assert not entered.is_set()
    control.toggle_pause()
    thread.join(timeout=1.0)
    assert entered.is_set()
    assert control.pause_state is PauseState.RUNNING
    control.end_file(token)

    second = TransferControl(items[:1], {}, maximum=1, initial=1)
    second.attach_pool(FakePool())
    token2 = second.begin_file(items[0])
    second.toggle_pause()
    assert second.pause_state is PauseState.GRACEFUL
    second.end_file(token2)
    assert second.pause_state is PauseState.PAUSED
    second.cancel_graceful_pause()
    assert second.pause_state is PauseState.PAUSED

    second.toggle_pause()
    second.request_cancel()
    with pytest.raises(CancelledError):
        second.checkpoint()
    with pytest.raises(CancelledError):
        second.begin_file(items[0])


def test_progress_snapshot_counts_resume_prefix_and_slot_release() -> None:
    items = [transfer_item("a.bin", b"a" * 100), transfer_item("b.bin", b"b" * 100)]
    first_key = __import__("qfs.transfer", fromlist=["job_key_for"]).job_key_for(
        items[0].entry
    )
    control = TransferControl(
        items,
        {first_key: 40},
        maximum=2,
        initial=2,
        load_provider=lambda: (None, None, None),
    )
    control.attach_pool(FakePool())
    token = control.begin_file(items[0])
    control.set_progress(token, 70, written_delta=30)
    control.tick(now=control._clock() + 1.0, load=(None, None, None), waiting=0)
    snapshot = control.snapshot()
    assert snapshot.total_bytes == 200
    assert snapshot.done_bytes == 70
    assert snapshot.rows[0].done == 70
    assert snapshot.rows[0].name == "a.bin"
    control.set_progress(token, 0, written_delta=0)
    assert control.snapshot().done_bytes == 0
    control.end_file(token)
    assert control.snapshot().rows == ()
