"""Bounded dynamic worker pool and throughput controller."""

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


def available_memory_bytes() -> int | None:
    """Return available physical memory without stressing the machine."""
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
                return int(status.ullAvailPhys)
        except (AttributeError, OSError):
            return None
        return None
    try:
        pages = os.sysconf("SC_AVPHYS_PAGES")
        page_size = os.sysconf("SC_PAGE_SIZE")
        if pages > 0 and page_size > 0:
            return int(pages * page_size)
    except (ValueError, OSError, AttributeError):
        pass
    return None


def worker_limits(phase: str, *, jobs: int | None = None) -> WorkerLimits:
    """Size a phase from CPU, available memory, and the optional user cap."""
    logical = os.process_cpu_count() or os.cpu_count() or 1
    per_worker = 4 * _MIB if phase == "transfer" else 2 * _MIB
    available = available_memory_bytes()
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
    )


@dataclass(slots=True)
class AdaptiveController:
    """EWMA/AIMD controller that adjusts target workers by one per window."""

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
                previous = self.target
                self.target = max(self.minimum, self.target - 1)
                self._ewma = throughput
                self._probe_baseline = None
                self._probe_from = None
                self._decline_streak = 0
                _ = previous
                return self.target
        else:
            self._decline_streak = 0
        return self.target


class _Pool:
    def __init__(
        self,
        fn: Callable[[T], R],
        *,
        maximum: int,
        initial: int,
        weight: Callable[[T], int] | None,
    ) -> None:
        self._fn = fn
        self._maximum = max(1, maximum)
        self._target = max(1, min(initial, self._maximum))
        self._weight = weight
        self._queue: queue.Queue[T] = queue.Queue(maxsize=max(2, self._maximum * 2))
        self._done = threading.Event()
        self._cond = threading.Condition()
        self._active = 0
        self._threads: list[threading.Thread] = []
        self._results: list = []
        self._results_lock = threading.Lock()
        self._stats_lock = threading.Lock()
        self._completed_bytes = 0
        self._completed_jobs = 0

    def _spawn_locked(self) -> None:
        while len(self._threads) < self._target:
            index = len(self._threads)
            thread = threading.Thread(
                target=self._work,
                name=f"qfs-worker-{index}",
                daemon=False,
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

    @property
    def target(self) -> int:
        with self._cond:
            return self._target

    @property
    def active(self) -> int:
        with self._cond:
            return self._active

    def backlog(self) -> bool:
        return not self._queue.empty() or self.active > 0

    def snapshot_stats(self) -> tuple[int, int]:
        with self._stats_lock:
            data = (self._completed_bytes, self._completed_jobs)
        return data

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
            weight = 1
            try:
                if self._weight is not None:
                    weight = max(1, int(self._weight(job)))
            except Exception:
                weight = 1
            with self._cond:
                while self._active >= self._target:
                    self._cond.wait(0.1)
                self._active += 1
            try:
                value = self._fn(job)
                outcome = JobOutcome(item=job, value=value, error=None)
            except BaseException as exc:  # record worker failures for the caller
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
            self._queue.task_done()

    def put(self, job: T) -> None:
        self._queue.put(job)

    def drain(self) -> None:
        self._queue.join()

    def stop_workers(self) -> None:
        self.finish_submission()
        for thread in list(self._threads):
            thread.join()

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
    """Run jobs in a bounded, dynamically sized pool and return all outcomes."""
    maximum = max(1, maximum)
    start = max(1, min(initial if initial is not None else min(4, maximum), maximum))
    pool = _Pool(fn, maximum=maximum, initial=start, weight=job_weight)
    controller = AdaptiveController(
        minimum=1,
        maximum=maximum,
        target=start,
    )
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
