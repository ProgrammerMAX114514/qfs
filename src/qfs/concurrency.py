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

"""Bounded worker pool, hardware sizing, and throughput controller."""

from __future__ import annotations

import ctypes
import os
import queue
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import TypeVar

T = TypeVar("T")
R = TypeVar("R")

_MIB = 1024 * 1024


@dataclass(frozen=True, slots=True)
class WorkerLimits:
    maximum: int
    initial: int
    logical_cpus: int
    available_memory: int | None
    total_memory: int | None


def memory_info() -> tuple[int | None, int | None]:
    """Return (total, available) physical memory bytes, best effort."""
    if os.name == "nt":
        class _MemoryStatusEx(ctypes.Structure):
            _fields_ = [
                ("dwLength", ctypes.c_ulong),
                ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong),
                ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong),
                ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong),
                ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
            ]

        status = _MemoryStatusEx()
        status.dwLength = ctypes.sizeof(status)
        try:
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
                return int(status.ullTotalPhys), int(status.ullAvailPhys)
        except (AttributeError, OSError):
            return None, None
        return None, None
    total = available = None
    try:
        page_size = int(os.sysconf("SC_PAGE_SIZE"))
        total_pages = int(os.sysconf("SC_PHYS_PAGES"))
        if total_pages > 0 and page_size > 0:
            total = total_pages * page_size
        try:
            available = int(os.sysconf("SC_AVPHYS_PAGES")) * page_size
        except (ValueError, OSError, AttributeError):
            pass
    except (ValueError, OSError, AttributeError):
        pass
    return total, available


def available_memory_bytes() -> int | None:
    return memory_info()[1]


def worker_limits(phase: str, *, jobs: int | None = None) -> WorkerLimits:
    """Size a phase from CPU, available memory, and the optional user cap."""
    logical = os.process_cpu_count() or os.cpu_count() or 1
    per_worker = 2 * _MIB
    total, available = memory_info()
    cpu_cap = min(32, max(1, 2 * logical))
    mem_cap = 32
    if available is not None:
        reserve = max(256 * _MIB, available // 4)
        usable = max(0, available - reserve)
        mem_cap = max(1, usable // per_worker)
    maximum = max(1, min(cpu_cap, mem_cap))
    if jobs is not None:
        maximum = max(1, min(maximum, jobs))
    initial = min(maximum, 4)
    return WorkerLimits(
        maximum=maximum,
        initial=initial,
        logical_cpus=logical,
        available_memory=available,
        total_memory=total,
    )


@dataclass(slots=True)
class AdaptiveController:
    """EWMA/AIMD controller used by the hash-table phase."""

    minimum: int
    maximum: int
    target: int
    _ewma: float | None = field(default=None, init=False, repr=False)
    _probe_baseline: float | None = field(default=None, init=False, repr=False)
    _probe_from: int | None = field(default=None, init=False, repr=False)
    _decline_streak: int = field(default=0, init=False, repr=False)

    def observe(self, throughput: float, *, workers: int, backlog: bool) -> int:
        if not backlog or throughput <= 0:
            self._probe_baseline = None
            self._probe_from = None
            self._decline_streak = 0
            return self.target

        if self._ewma is None:
            self._ewma = throughput
            return self.target

        if self._probe_baseline is not None:
            baseline = self._probe_baseline
            previous = self._probe_from if self._probe_from is not None else self.target
            self._ewma = 0.35 * throughput + 0.65 * self._ewma
            if throughput >= baseline * 1.05:
                self._decline_streak = 0
                if self.target >= self.maximum:
                    self._probe_baseline = None
                    self._probe_from = None
                    return self.target
                self._probe_baseline = throughput
                self._probe_from = self.target
                self.target = min(self.maximum, self.target + 1)
                return self.target
            if throughput <= baseline * 0.90:
                self.target = max(self.minimum, min(previous, self.target - 1))
                self._ewma = throughput
                self._probe_baseline = None
                self._probe_from = None
                self._decline_streak = 0
                return self.target
            self._probe_baseline = None
            self._probe_from = None
            self._ewma = throughput
            return self.target

        previous_ewma = self._ewma
        self._ewma = 0.35 * throughput + 0.65 * self._ewma
        if (
            throughput >= previous_ewma * 1.05
            and workers >= self.target
            and self.target < self.maximum
        ):
            self._probe_baseline = throughput
            self._probe_from = self.target
            self.target = min(self.maximum, self.target + 1)
            self._decline_streak = 0
            return self.target
        if throughput <= previous_ewma * 0.88:
            self._decline_streak += 1
            if self._decline_streak >= 2 and self.target > self.minimum:
                self.target = max(self.minimum, self.target - 1)
                self._ewma = throughput
                self._probe_baseline = None
                self._probe_from = None
                self._decline_streak = 0
                return self.target
        else:
            self._decline_streak = 0
        return self.target


class TaskPool:
    """Bounded worker pool whose target concurrency can change at runtime."""

    def __init__(
        self,
        fn: Callable[[T], R],
        *,
        maximum: int,
        initial: int,
        weight: Callable[[T], int] | None = None,
    ) -> None:
        self._fn = fn
        self._maximum = max(1, maximum)
        self._target = max(1, min(initial, self._maximum))
        self._weight = weight
        self._queue: queue.Queue[T] = queue.Queue(maxsize=max(2, self._maximum * 2))
        self._done = threading.Event()
        self._cond = threading.Condition()
        self._pending_cond = threading.Condition()
        self._pending = 0
        self._abort = threading.Event()
        self._active = 0
        self._threads: list[threading.Thread] = []
        self._results: list = []
        self._results_lock = threading.Lock()
        self._stats_lock = threading.Lock()
        self._completed_bytes = 0
        self._completed_jobs = 0

    @property
    def maximum(self) -> int:
        return self._maximum

    @property
    def target(self) -> int:
        with self._cond:
            return self._target

    @property
    def active(self) -> int:
        with self._cond:
            return self._active

    @property
    def queue_waiting(self) -> int:
        return self._queue.qsize()

    def backlog(self) -> bool:
        return not self._queue.empty() or self.active > 0

    def _spawn_locked(self) -> None:
        while len(self._threads) < self._target:
            index = len(self._threads)
            thread = threading.Thread(
                target=self._work,
                name=f"qfs-worker-{index}",
                daemon=True,
            )
            self._threads.append(thread)
            thread.start()

    def start(self) -> None:
        with self._cond:
            self._spawn_locked()

    def set_target(self, value: int) -> None:
        value = max(1, min(self._maximum, value))
        with self._cond:
            self._target = value
            self._spawn_locked()

    def snapshot_stats(self) -> tuple[int, int]:
        with self._stats_lock:
            return self._completed_bytes, self._completed_jobs

    def finish_submission(self) -> None:
        self._done.set()

    def _work(self) -> None:
        from qfs.models import JobOutcome

        while True:
            try:
                job = self._queue.get(timeout=0.1)
            except queue.Empty:
                if self._done.is_set():
                    return
                continue
            if self._abort.is_set():
                self._finish_pending()
                self._queue.task_done()
                continue
            try:
                weight = int(self._weight(job)) if self._weight is not None else 1
                weight = max(1, weight)
            except Exception:
                weight = 1
            with self._cond:
                while self._active >= self._target and not self._abort.is_set():
                    self._cond.wait(0.1)
                if self._abort.is_set():
                    aborted = True
                else:
                    aborted = False
                    self._active += 1
            if aborted:
                self._finish_pending()
                self._queue.task_done()
                continue
            try:
                value = self._fn(job)
                outcome = JobOutcome(item=job, value=value, error=None)
            except BaseException as exc:
                outcome = JobOutcome(item=job, value=None, error=exc)
            finally:
                with self._cond:
                    self._active -= 1
                    self._cond.notify_all()
            with self._results_lock:
                self._results.append(outcome)
            with self._stats_lock:
                self._completed_bytes += weight
                self._completed_jobs += 1
            self._finish_pending()
            self._queue.task_done()

    def _finish_pending(self) -> None:
        with self._pending_cond:
            self._pending = max(0, self._pending - 1)
            if self._pending == 0:
                self._pending_cond.notify_all()

    def put(
        self, job: T, *, cancel_event: threading.Event | None = None
    ) -> bool:
        reserved = False
        try:
            while True:
                if self._abort.is_set():
                    return False
                if cancel_event is not None and cancel_event.is_set():
                    return False
                if not reserved:
                    with self._pending_cond:
                        self._pending += 1
                    reserved = True
                try:
                    self._queue.put(job, timeout=0.05)
                except queue.Full:
                    continue
                reserved = False
                return True
        finally:
            if reserved:
                self._finish_pending()

    def drain(self, timeout: float | None = None) -> bool:
        deadline = None if timeout is None else time.monotonic() + max(0.0, timeout)
        with self._pending_cond:
            while self._pending > 0:
                if deadline is None:
                    self._pending_cond.wait()
                else:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return False
                    self._pending_cond.wait(remaining)
            return True

    def abort(self) -> None:
        with self._cond:
            self._abort.set()
            self._done.set()
            self._cond.notify_all()
        # Queued jobs are discarded by workers (each adjusts the pending
        # counter); running jobs unblock through the caller's cancellation.

    def stop_workers(self, timeout: float | None = None) -> bool:
        self.finish_submission()
        deadline = None if timeout is None else time.monotonic() + max(0.0, timeout)
        for thread in list(self._threads):
            if deadline is None:
                thread.join()
            else:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                thread.join(timeout=remaining)
        return not any(thread.is_alive() for thread in self._threads)

    def results(self) -> list:
        with self._results_lock:
            return list(self._results)


def run_jobs(
    jobs: Iterable[T],
    fn: Callable[[T], R],
    *,
    maximum: int,
    initial: int | None = None,
    job_weight: Callable[[T], int] | None = None,
    window_seconds: float = 0.5,
    cancel_event: threading.Event | None = None,
) -> list:
    """Run all jobs in a bounded dynamically sized pool, returning outcomes."""
    maximum = max(1, maximum)
    start = max(
        1,
        min(initial if initial is not None else min(4, maximum), maximum),
    )
    pool = TaskPool(fn, maximum=maximum, initial=start, weight=job_weight)
    controller = AdaptiveController(minimum=1, maximum=maximum, target=start)
    stop_monitor = threading.Event()
    pool.start()

    def monitor() -> None:
        last_bytes, _ = pool.snapshot_stats()
        last_time = time.monotonic()
        while not stop_monitor.wait(window_seconds):
            now = time.monotonic()
            current_bytes, _ = pool.snapshot_stats()
            elapsed = max(1e-6, now - last_time)
            delta = max(0, current_bytes - last_bytes)
            throughput = delta / elapsed
            new_target = controller.observe(
                throughput,
                workers=pool.active,
                backlog=pool.backlog(),
            )
            if new_target != pool.target:
                pool.set_target(new_target)
            last_bytes = current_bytes
            last_time = now

    monitor_thread = threading.Thread(target=monitor, name="qfs-monitor", daemon=False)
    monitor_thread.start()
    interrupted: BaseException | None = None
    try:
        for job in jobs:
            if cancel_event is not None and cancel_event.is_set():
                break
            pool.put(job)
    except BaseException as exc:
        interrupted = exc
        if cancel_event is not None:
            cancel_event.set()
    finally:
        pool.finish_submission()
    try:
        pool.drain()
    except BaseException as exc:
        if interrupted is None:
            interrupted = exc
        if cancel_event is not None:
            cancel_event.set()
    stop_monitor.set()
    monitor_thread.join()
    pool.finish_submission()
    pool.stop_workers()
    if interrupted is not None:
        raise interrupted
    return pool.results()
