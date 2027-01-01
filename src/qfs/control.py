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

"""Transfer speed modes, rate limiting, pause control, and live progress."""

from __future__ import annotations

import ctypes
import math
import os
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from qfs.concurrency import memory_info
from qfs.errors import CancelledError
from qfs.i18n import tr
from qfs.models import TransferItem
from qfs.transfer import COPY_CHUNK, job_key_for

_MIB = 1024 * 1024
_RATE_HALF_LIFE = 3.0


class SpeedMode(StrEnum):
    AUTO = "auto"
    FULL = "full"
    MEDIUM = "medium"
    LOW = "low"


MODE_CYCLE = (
    SpeedMode.AUTO,
    SpeedMode.FULL,
    SpeedMode.MEDIUM,
    SpeedMode.LOW,
)

_MODE_LABEL_KEYS = {
    SpeedMode.AUTO: "自动",
    SpeedMode.FULL: "全速",
    SpeedMode.MEDIUM: "中速",
    SpeedMode.LOW: "低速",
}


def mode_label(mode: SpeedMode) -> str:
    """Return the localized display label for a speed mode."""
    return tr(_MODE_LABEL_KEYS[mode])


class PauseState(StrEnum):
    RUNNING = "running"
    GRACEFUL = "graceful"
    PAUSED = "paused"


@dataclass(frozen=True, slots=True)
class ModeStatus:
    mode: SpeedMode
    pause_state: PauseState
    cancelled: bool
    calibrating: bool
    pending: bool
    target_workers: int
    maximum_workers: int
    rate_limit: float | None
    peak_rate: float | None
    peak_workers: int | None
    disk_active_percent: float | None
    manual_workers: int | None = None


@dataclass(frozen=True, slots=True)
class ProgressRow:
    slot_id: int
    name: str
    total: int
    done: int
    rate: float
    retry_attempt: int = 0
    retry_total: int = 0


@dataclass(frozen=True, slots=True)
class TransferSnapshot:
    status: ModeStatus
    total_bytes: int
    done_bytes: int
    rate: float
    eta: float | None
    rows: tuple[ProgressRow, ...]


@dataclass(slots=True)
class _Slot:
    slot_id: int
    job_key: str
    rel_path: str
    name: str
    total: int
    written: int = 0
    last_written: int = 0
    rate: float = 0.0
    retry_attempt: int = 0
    retry_total: int = 0


class _TokenBucket:
    def __init__(self, clock: Callable[[], float]) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._rate: float | None = None
        self._capacity = float(COPY_CHUNK)
        self._tokens = 0.0
        self._updated = clock()

    @property
    def rate(self) -> float | None:
        with self._lock:
            return self._rate

    @staticmethod
    def _capacity_for(rate: float) -> float:
        return max(
            float(COPY_CHUNK),
            min(float(4 * _MIB), max(float(COPY_CHUNK), rate * 0.5)),
        )

    def _refill_locked(self, now: float) -> None:
        if self._rate is None:
            self._updated = now
            return
        elapsed = max(0.0, now - self._updated)
        self._updated = now
        self._tokens = min(self._capacity, self._tokens + elapsed * self._rate)

    def set_rate(self, rate: float | None) -> None:
        if rate is not None and rate <= 0:
            rate = None
        with self._lock:
            now = self._clock()
            self._refill_locked(now)
            old = self._rate
            self._rate = rate
            if rate is None:
                self._tokens = 0.0
                return
            self._capacity = self._capacity_for(rate)
            if old is None:
                self._tokens = self._capacity
            else:
                self._tokens = min(self._tokens, self._capacity)

    def acquire(self, amount: int, control: "TransferControl") -> None:
        amount = max(1, int(amount))
        while True:
            control.checkpoint()
            with self._lock:
                rate = self._rate
                if rate is None:
                    return
                now = self._clock()
                self._refill_locked(now)
                if self._tokens + 1e-9 >= amount:
                    self._tokens -= amount
                    return
                deficit = amount - self._tokens
                wait_for = deficit / rate
            control.wait_short(min(0.05, max(0.005, wait_for * 0.5)))


class _FileTime(ctypes.Structure):
    _fields_ = [("low", ctypes.c_ulong), ("high", ctypes.c_ulong)]


class _CpuSampler:
    def __init__(self) -> None:
        self._previous: tuple[int, int] | None = None
        self._windows = os.name == "nt"
        self._linux = sys.platform.startswith("linux")
        if self._windows:
            try:
                self._kernel32 = ctypes.windll.kernel32
                self._kernel32.GetSystemTimes.argtypes = [
                    ctypes.POINTER(_FileTime),
                    ctypes.POINTER(_FileTime),
                    ctypes.POINTER(_FileTime),
                ]
                self._kernel32.GetSystemTimes.restype = ctypes.c_int
            except Exception:
                self._windows = False

    def sample(self) -> float | None:
        if self._windows:
            return self._sample_windows()
        if self._linux:
            return self._sample_linux()
        return None

    def _sample_windows(self) -> float | None:
        idle = _FileTime()
        kernel = _FileTime()
        user = _FileTime()
        try:
            ok = self._kernel32.GetSystemTimes(
                ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)
            )
        except Exception:
            return None
        if not ok:
            return None
        def to_int(ft):
            return (ft.high << 32) | ft.low

        idle_v = to_int(idle)
        total_v = to_int(kernel) + to_int(user)
        previous = self._previous
        self._previous = (idle_v, total_v)
        if previous is None:
            return None
        delta_idle = idle_v - previous[0]
        delta_total = total_v - previous[1]
        if delta_total <= 0:
            return None
        busy = 100.0 * (1.0 - delta_idle / delta_total)
        return max(0.0, min(100.0, busy))

    def _sample_linux(self) -> float | None:
        try:
            with open("/proc/stat", "r", encoding="ascii") as handle:
                first = handle.readline().split()
        except OSError:
            return None
        if not first or first[0] != "cpu" or len(first) < 5:
            return None
        try:
            values = [int(item) for item in first[1:9]]
        except ValueError:
            return None
        idle = values[3] + (values[4] if len(values) > 4 else 0)
        total = sum(values)
        previous = self._previous
        self._previous = (idle, total)
        if previous is None:
            return None
        delta_idle = idle - previous[0]
        delta_total = total - previous[1]
        if delta_total <= 0:
            return None
        busy = 100.0 * (1.0 - delta_idle / delta_total)
        return max(0.0, min(100.0, busy))


class _DiskSampler:
    """Best-effort system disk active-time sampler (percent 0..100)."""

    def __init__(self) -> None:
        self._windows = os.name == "nt"
        self._linux = sys.platform.startswith("linux")
        self._query: Any = None
        self._counter: Any = None
        self._previous_ticks: dict[str, int] | None = None
        self._previous_time: float | None = None
        if self._windows:
            self._init_windows()

    def _init_windows(self) -> None:
        try:
            from ctypes import wintypes

            self._pdh = ctypes.windll.pdh
            pdh = self._pdh
            pdh.PdhOpenQueryW.argtypes = [
                wintypes.LPCWSTR,
                ctypes.c_void_p,
                ctypes.POINTER(ctypes.c_void_p),
            ]
            pdh.PdhOpenQueryW.restype = ctypes.c_ulong
            pdh.PdhAddEnglishCounterW.argtypes = [
                ctypes.c_void_p,
                wintypes.LPCWSTR,
                ctypes.c_void_p,
                ctypes.POINTER(ctypes.c_void_p),
            ]
            pdh.PdhAddEnglishCounterW.restype = ctypes.c_ulong
            pdh.PdhCollectQueryData.argtypes = [ctypes.c_void_p]
            pdh.PdhCollectQueryData.restype = ctypes.c_ulong
            pdh.PdhGetFormattedCounterValue.argtypes = [
                ctypes.c_void_p,
                ctypes.c_ulong,
                ctypes.c_void_p,
                ctypes.c_void_p,
            ]
            pdh.PdhGetFormattedCounterValue.restype = ctypes.c_ulong
            pdh.PdhCloseQuery.argtypes = [ctypes.c_void_p]
            pdh.PdhCloseQuery.restype = ctypes.c_ulong

            query = ctypes.c_void_p()
            status = pdh.PdhOpenQueryW(None, None, ctypes.byref(query))
            if status != 0:
                return
            counter = ctypes.c_void_p()
            status = pdh.PdhAddEnglishCounterW(
                query,
                r"\PhysicalDisk(_Total)\% Idle Time",
                None,
                ctypes.byref(counter),
            )
            if status != 0:
                pdh.PdhCloseQuery(query)
                return
            if pdh.PdhCollectQueryData(query) != 0:
                pdh.PdhCloseQuery(query)
                return
            self._query = query
            self._counter = counter
        except Exception:
            self._windows = False
            self._query = None
            self._counter = None

    def _sample_windows(self) -> float | None:
        if self._query is None or self._counter is None:
            return None
        try:
            pdh = self._pdh
            if pdh.PdhCollectQueryData(self._query) != 0:
                return None

            class _CounterValue(ctypes.Structure):
                class _Value(ctypes.Union):
                    _fields_ = [
                        ("longValue", ctypes.c_long),
                        ("doubleValue", ctypes.c_double),
                        ("largeValue", ctypes.c_longlong),
                        ("AnsiStringValue", ctypes.c_char_p),
                        ("WideStringValue", ctypes.c_wchar_p),
                    ]

                _fields_ = [("CStatus", ctypes.c_ulong), ("value", _Value)]

            value = _CounterValue()
            if (
                pdh.PdhGetFormattedCounterValue(
                    self._counter,
                    0x00000200,
                    None,
                    ctypes.byref(value),
                )
                != 0
            ):
                return None
            if value.CStatus != 0:
                return None
            idle = float(value.value.doubleValue)
            return max(0.0, min(100.0, 100.0 - idle))
        except Exception:
            return None

    def _sample_linux(self) -> float | None:
        names: set[str] | None = None
        try:
            names = set(os.listdir("/sys/block"))
        except OSError:
            names = None
        totals: dict[str, int] = {}
        try:
            with open("/proc/diskstats", "r", encoding="ascii") as handle:
                for line in handle:
                    parts = line.split()
                    if len(parts) < 13:
                        continue
                    name = parts[2]
                    if names is not None:
                        if name not in names:
                            continue
                    elif any(ch.isdigit() for ch in name) and not name[-1].isalpha():
                        continue
                    totals[name] = int(parts[12])
        except (OSError, ValueError):
            return None
        now = time.monotonic()
        previous_ticks = self._previous_ticks
        previous_time = self._previous_time
        self._previous_ticks = totals
        self._previous_time = now
        if previous_ticks is None or previous_time is None:
            return None
        elapsed_ms = (now - previous_time) * 1000.0
        if elapsed_ms <= 0:
            return None
        active: list[float] = []
        for name, ticks in totals.items():
            old = previous_ticks.get(name)
            if old is None:
                continue
            delta = max(0, ticks - old)
            active.append(100.0 * delta / elapsed_ms)
        if not active:
            return None
        return max(0.0, min(100.0, max(active)))

    def sample(self) -> float | None:
        if self._windows:
            return self._sample_windows()
        if self._linux:
            return self._sample_linux()
        return None

    def close(self) -> None:
        if os.name == "nt" and self._query is not None:
            try:
                self._pdh.PdhCloseQuery(self._query)
            except Exception:
                pass
            self._query = None


class TransferControl:
    """Shared state for transfer workers, scheduler, dashboard, and tests."""

    def __init__(
        self,
        items: Sequence[TransferItem],
        initial_done: Mapping[str, int] | None = None,
        *,
        maximum: int,
        initial: int,
        clock: Callable[[], float] = time.monotonic,
        load_provider: Callable[[], tuple[float | None, float | None, float | None]]
        | None = None,
        window_seconds: float = 0.5,
        rate_fractions: tuple[float, float] = (0.5, 0.10),
        auto_cpu_high: float = 75.0,
        auto_cpu_low: float = 55.0,
        auto_mem_low: float = 0.15,
        auto_disk_high: float = 85.0,
        auto_disk_low: float = 60.0,
    ) -> None:
        self._clock = clock
        self._window_seconds = window_seconds
        self._maximum = max(1, int(maximum))
        self._target = max(1, min(int(initial), self._maximum))
        self._medium_fraction, self._low_fraction = rate_fractions
        self._auto_cpu_high = auto_cpu_high
        self._auto_cpu_low = auto_cpu_low
        self._auto_mem_low = auto_mem_low
        self._auto_disk_high = auto_disk_high
        self._auto_disk_low = auto_disk_low

        self._cond = threading.Condition()
        self._mode = SpeedMode.AUTO
        self._pause_state = PauseState.RUNNING
        self._cancelled = False
        self._active_files = 0
        self._slots: dict[int, _Slot] = {}
        self._job_done: dict[str, int] = {}
        self._job_totals: dict[str, int] = {}
        total = 0
        initial_total = 0
        for item in items:
            entry = item.entry
            key = job_key_for(entry)
            size = max(0, int(entry.size or 0))
            self._job_totals[key] = size
            seeded = 0
            if initial_done is not None:
                try:
                    seeded = int(initial_done.get(key, 0))
                except (TypeError, ValueError):
                    seeded = 0
            seeded = max(0, min(size, seeded))
            self._job_done[key] = seeded
            initial_total += seeded
            total += size
        self._total_bytes = total
        self._total_done = initial_total
        self._written_total = 0
        self._overall_rate = 0.0
        self._rate_initialized = False
        self._last_tick_time = clock()
        self._last_written_total = 0

        self._limiter = _TokenBucket(clock)
        self._rate_limit: float | None = None
        self._pool: Any = None

        self._calibrating = True
        self._baseline_ready = False
        self._best_rate: float | None = None
        self._best_workers: int | None = None
        self._peak_rate: float | None = None
        self._peak_workers: int | None = None
        self._high_streak = 0
        self._low_streak = 0
        self._last_disk_percent: float | None = None
        self._manual_workers: int | None = None

        self._cpu_sampler = _CpuSampler()
        self._disk_sampler = _DiskSampler()
        self._load_provider = load_provider or self._default_load
        self._monitor_stop = threading.Event()
        self._monitor_thread: threading.Thread | None = None

    def _default_load(self) -> tuple[float | None, float | None, float | None]:
        cpu = self._cpu_sampler.sample()
        disk = self._disk_sampler.sample()
        total, available = memory_info()
        mem_ratio = (
            float(available) / float(total)
            if total and available is not None and total > 0
            else None
        )
        return cpu, mem_ratio, disk

    # ---- lifecycle and UI-facing state ---------------------------------

    def attach_pool(self, pool: Any) -> None:
        with self._cond:
            self._pool = pool
            pool.set_target(self._target)

    def start_monitor(self) -> None:
        if self._monitor_thread is not None:
            return
        self._monitor_stop.clear()
        self._last_tick_time = self._clock()
        thread = threading.Thread(
            target=self._monitor_loop,
            name="qfs-transfer-monitor",
            daemon=False,
        )
        self._monitor_thread = thread
        thread.start()

    def stop_monitor(self) -> None:
        self._monitor_stop.set()
        thread = self._monitor_thread
        if thread is not None:
            thread.join()
        self._monitor_thread = None
        self._disk_sampler.close()

    def _monitor_loop(self) -> None:
        while not self._monitor_stop.wait(self._window_seconds):
            with self._cond:
                mode = self._mode
            if mode is SpeedMode.AUTO:
                load = self._load_provider()
            else:
                load = (None, None, None)
            self.tick(load=load)

    def _push_target_locked(self) -> None:
        if self._pool is not None:
            self._pool.set_target(self._target)
        self._cond.notify_all()

    def _set_target_locked(self, value: int) -> None:
        value = max(1, min(self._maximum, int(value)))
        if value != self._target:
            self._target = value
            self._push_target_locked()

    def _status_locked(self) -> ModeStatus:
        pending = (
            self._mode in (SpeedMode.MEDIUM, SpeedMode.LOW)
            and not self._baseline_ready
        )
        return ModeStatus(
            mode=self._mode,
            pause_state=self._pause_state,
            cancelled=self._cancelled,
            calibrating=self._calibrating,
            pending=pending,
            target_workers=self._target,
            maximum_workers=self._maximum,
            rate_limit=self._rate_limit,
            peak_rate=self._peak_rate,
            peak_workers=self._peak_workers,
            disk_active_percent=self._last_disk_percent,
            manual_workers=self._manual_workers,
        )

    def status(self) -> ModeStatus:
        with self._cond:
            return self._status_locked()

    def toggle_pause(self) -> None:
        with self._cond:
            if self._cancelled:
                return
            if self._pause_state is PauseState.RUNNING:
                if self._active_files == 0:
                    self._pause_state = PauseState.PAUSED
                else:
                    self._pause_state = PauseState.GRACEFUL
                self._high_streak = 0
                self._low_streak = 0
            elif self._pause_state is PauseState.GRACEFUL:
                self._pause_state = PauseState.PAUSED
            else:
                self._pause_state = PauseState.RUNNING
                self._rate_initialized = False
                self._overall_rate = 0.0
                self._last_written_total = self._written_total
                for slot in self._slots.values():
                    slot.last_written = slot.written
                    slot.rate = 0.0
                self._high_streak = 0
                self._low_streak = 0
            self._cond.notify_all()

    def cancel_graceful_pause(self) -> None:
        with self._cond:
            if self._pause_state is PauseState.GRACEFUL:
                self._pause_state = PauseState.RUNNING
                self._high_streak = 0
                self._low_streak = 0
                self._cond.notify_all()

    def request_cancel(self) -> None:
        with self._cond:
            self._cancelled = True
            self._pause_state = PauseState.RUNNING
            self._cond.notify_all()

    @property
    def cancelled(self) -> bool:
        with self._cond:
            return self._cancelled

    @property
    def pause_state(self) -> PauseState:
        with self._cond:
            return self._pause_state

    def cycle_mode(self) -> SpeedMode:
        with self._cond:
            if self._cancelled:
                return self._mode
            index = MODE_CYCLE.index(self._mode)
            self._mode = MODE_CYCLE[(index + 1) % len(MODE_CYCLE)]
            # Switching the speed mode hands concurrency back to the scheduler.
            self._manual_workers = None
            self._apply_mode_locked()
            self._cond.notify_all()
            return self._mode

    def adjust_workers(self, delta: int) -> int:
        """Manually raise or lower the concurrent worker count."""
        with self._cond:
            if self._cancelled:
                return self._target
            step = int(delta)
            if step == 0:
                return self._target
            if self._calibrating:
                self._finish_calibration_locked()
            value = max(1, min(self._maximum, self._target + step))
            self._manual_workers = value
            self._set_target_locked(value)
            self._cond.notify_all()
            return value

    def checkpoint(self) -> None:
        with self._cond:
            while True:
                if self._cancelled:
                    raise CancelledError(tr("传输已取消。"))
                if self._pause_state is not PauseState.PAUSED:
                    return
                self._cond.wait(0.1)

    def wait_short(self, seconds: float) -> None:
        with self._cond:
            self._cond.wait(max(0.0, seconds))

    def sleep(self, seconds: float) -> None:
        deadline = self._clock() + max(0.0, seconds)
        while True:
            self.checkpoint()
            remaining = deadline - self._clock()
            if remaining <= 0:
                return
            self.wait_short(min(remaining, 0.1))

    # ---- worker callbacks ----------------------------------------------

    def begin_file(self, item: TransferItem) -> int:
        entry = item.entry
        key = job_key_for(entry)
        with self._cond:
            while True:
                if self._cancelled:
                    raise CancelledError(tr("传输已取消。"))
                if (
                    self._pause_state is PauseState.RUNNING
                    and self._active_files < self._target
                ):
                    break
                if (
                    self._pause_state is PauseState.GRACEFUL
                    and self._active_files == 0
                ):
                    self._pause_state = PauseState.PAUSED
                self._cond.wait(0.1)
            slot_id = 1
            while slot_id in self._slots:
                slot_id += 1
            total = self._job_totals.get(key, int(entry.size or 0))
            if key not in self._job_done:
                self._job_done[key] = 0
            slot = _Slot(
                slot_id=slot_id,
                job_key=key,
                rel_path=entry.rel_path,
                name=entry.rel_path.rsplit("/", 1)[-1],
                total=total,
            )
            self._slots[slot_id] = slot
            self._active_files += 1
            return slot_id

    def end_file(self, slot_id: int) -> None:
        with self._cond:
            slot = self._slots.pop(slot_id, None)
            if slot is None:
                return
            self._active_files = max(0, self._active_files - 1)
            if (
                self._pause_state is PauseState.GRACEFUL
                and self._active_files == 0
            ):
                self._pause_state = PauseState.PAUSED
            self._cond.notify_all()

    def set_progress(self, slot_id: int, done: int, written_delta: int = 0) -> None:
        with self._cond:
            slot = self._slots.get(slot_id)
            if slot is None:
                return
            new_done = max(0, min(slot.total, int(done)))
            old_done = self._job_done.get(slot.job_key, 0)
            if new_done != old_done:
                self._job_done[slot.job_key] = new_done
                self._total_done = max(
                    0,
                    min(self._total_bytes, self._total_done + new_done - old_done),
                )
            if written_delta > 0:
                slot.written += int(written_delta)
                self._written_total += int(written_delta)
            self._cond.notify_all()

    def set_retry(self, slot_id: int, attempt: int, total: int) -> None:
        """Mark one active file as being retried."""
        with self._cond:
            slot = self._slots.get(slot_id)
            if slot is None:
                return
            slot.retry_attempt = max(0, int(attempt))
            slot.retry_total = max(0, int(total))
            self._cond.notify_all()

    def clear_retry(self, slot_id: int) -> None:
        """Clear the retry marker of one active file."""
        with self._cond:
            slot = self._slots.get(slot_id)
            if slot is None:
                return
            slot.retry_attempt = 0
            slot.retry_total = 0
            self._cond.notify_all()

    def acquire_rate(self, amount: int) -> None:
        self._limiter.acquire(amount, self)

    def snapshot(self) -> TransferSnapshot:
        with self._cond:
            rows = []
            for slot in sorted(self._slots.values(), key=lambda item: item.slot_id):
                rows.append(
                    ProgressRow(
                        slot_id=slot.slot_id,
                        name=slot.name,
                        total=slot.total,
                        done=self._job_done.get(slot.job_key, 0),
                        rate=slot.rate,
                        retry_attempt=slot.retry_attempt,
                        retry_total=slot.retry_total,
                    )
                )
            remaining = max(0, self._total_bytes - self._total_done)
            paused = self._pause_state is not PauseState.RUNNING
            rate = 0.0 if paused else (
                self._overall_rate if self._rate_initialized else 0.0
            )
            if paused or remaining == 0:
                eta: float | None = 0.0 if remaining == 0 else None
            elif rate > 0:
                eta = remaining / rate
            else:
                eta = None
            return TransferSnapshot(
                status=self._status_locked(),
                total_bytes=self._total_bytes,
                done_bytes=self._total_done,
                rate=rate,
                eta=eta,
                rows=tuple(rows),
            )

    # ---- adaptive controller -------------------------------------------

    def _apply_mode_locked(self) -> None:
        if self._manual_workers is not None:
            # A manual concurrency override stays in charge until the speed
            # mode is switched again.
            return
        if self._mode in (SpeedMode.MEDIUM, SpeedMode.LOW) and not self._baseline_ready:
            self._rate_limit = None
            self._limiter.set_rate(None)
            return
        if self._mode in (SpeedMode.AUTO, SpeedMode.FULL):
            self._rate_limit = None
            self._limiter.set_rate(None)
            if self._baseline_ready and self._peak_workers is not None:
                self._set_target_locked(self._peak_workers)
        elif self._mode is SpeedMode.MEDIUM:
            peak_workers = self._peak_workers or self._target
            peak_rate = self._peak_rate or 0.0
            rate = peak_rate * self._medium_fraction if peak_rate > 0 else None
            self._rate_limit = rate
            self._limiter.set_rate(rate)
            self._set_target_locked(max(1, peak_workers // 2))
        elif self._mode is SpeedMode.LOW:
            peak_rate = self._peak_rate or 0.0
            rate = peak_rate * self._low_fraction if peak_rate > 0 else None
            self._rate_limit = rate
            self._limiter.set_rate(rate)
            self._set_target_locked(1)
        self._high_streak = 0
        self._low_streak = 0

    def _update_rates_locked(self, delta: int, dt: float) -> bool:
        inst = float(delta) / dt if dt > 0 else 0.0
        if not self._rate_initialized:
            self._overall_rate = inst
            self._rate_initialized = True
            for slot in self._slots.values():
                slot.last_written = slot.written
                slot.rate = 0.0
            return True
        alpha = 1.0 - math.exp(-dt / _RATE_HALF_LIFE)
        self._overall_rate += alpha * (inst - self._overall_rate)
        for slot in self._slots.values():
            written_delta = max(0, slot.written - slot.last_written)
            slot.last_written = slot.written
            file_inst = float(written_delta) / dt if dt > 0 else 0.0
            slot.rate += alpha * (file_inst - slot.rate)
        return False

    def _record_best_locked(self) -> None:
        rate = self._overall_rate
        if rate <= 0:
            return
        if self._best_rate is None or rate > self._best_rate:
            self._best_rate = rate
            self._best_workers = self._target

    def _finish_calibration_locked(self) -> None:
        if self._baseline_ready:
            return
        if self._best_rate is None or self._best_rate <= 0:
            self._best_rate = max(0.0, self._overall_rate)
            self._best_workers = self._target
        self._peak_rate = max(float(self._best_rate or 0.0), self._overall_rate)
        self._peak_workers = max(
            1,
            min(self._maximum, int(self._best_workers or self._target)),
        )
        self._baseline_ready = True
        self._calibrating = False
        self._apply_mode_locked()

    def tick(
        self,
        now: float | None = None,
        *,
        load: tuple[float | None, float | None, float | None] | None = None,
        waiting: int | None = None,
    ) -> int:
        """Consume one control window; returns the desired worker count."""
        now_value = self._clock() if now is None else now
        with self._cond:
            dt = max(1e-6, now_value - self._last_tick_time)
            self._last_tick_time = now_value
            delta = max(0, self._written_total - self._last_written_total)
            self._last_written_total = self._written_total
            if self._pause_state is not PauseState.RUNNING:
                # Paused: stop rate accounting and drop the smoothing state so
                # the first window after resuming starts a fresh warm-up.
                self._rate_initialized = False
                self._overall_rate = 0.0
                for slot in self._slots.values():
                    slot.last_written = slot.written
                    slot.rate = 0.0
                self._high_streak = 0
                self._low_streak = 0
                return self._target
            warmup = self._update_rates_locked(delta, dt)

            cpu = mem = disk = None
            if load is not None:
                cpu, mem, disk = load
            self._last_disk_percent = disk

            if self._cancelled:
                return self._target
            if self._pause_state is not PauseState.RUNNING:
                self._high_streak = 0
                self._low_streak = 0
                return self._target
            if warmup:
                return self._target

            if waiting is None:
                waiting_count = (
                    self._pool.queue_waiting if self._pool is not None else 0
                )
            else:
                waiting_count = waiting
            if delta <= 0 or self._active_files <= 0:
                return self._target

            if self._manual_workers is not None:
                # Manual concurrency wins over the adaptive scheduler.
                return self._target

            if self._mode is SpeedMode.AUTO:
                high_cpu = cpu is not None and cpu >= self._auto_cpu_high
                low_mem = mem is not None and mem < self._auto_mem_low
                high_disk = disk is not None and disk >= self._auto_disk_high
                high = high_cpu or low_mem or high_disk
                low = (
                    (cpu is None or cpu <= self._auto_cpu_low)
                    and (mem is None or mem >= self._auto_mem_low)
                    and (disk is None or disk <= self._auto_disk_low)
                )
                if high:
                    self._high_streak += 1
                    self._low_streak = 0
                elif low:
                    self._low_streak += 1
                    self._high_streak = 0
                else:
                    self._high_streak = 0
                    self._low_streak = 0
                if self._high_streak >= 2:
                    new_target = (
                        1 if low_mem else max(1, self._target - 1)
                    )
                    self._set_target_locked(new_target)
                    self._high_streak = 1
                    return self._target
                if (
                    self._baseline_ready
                    and self._low_streak >= 2
                    and self._peak_workers is not None
                    and self._target < self._peak_workers
                ):
                    self._set_target_locked(self._target + 1)
                    self._low_streak = 1
                    return self._target
            else:
                self._high_streak = 0
                self._low_streak = 0

            if self._baseline_ready:
                if self._mode in (SpeedMode.AUTO, SpeedMode.FULL):
                    if (
                        self._peak_rate is not None
                        and self._overall_rate > self._peak_rate
                    ):
                        self._peak_rate = self._overall_rate
                return self._target

            # Calibration ramp: increase concurrency one step per window until
            # the maximum is reached or there is no queued work left.
            self._record_best_locked()
            if self._target >= self._maximum or waiting_count <= 0:
                self._finish_calibration_locked()
                return self._target
            self._set_target_locked(self._target + 1)
            return self._target
