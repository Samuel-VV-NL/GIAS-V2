# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 The GIAS Authors

"""
Compute records (#67): process CPU and memory, per run and per minute.

GIAS serves many runs from one Python process with many threads, so CPU time
and memory cannot be split per run without a profiler. A run records the
process's CPU seconds and memory (RSS) over its lifetime; those numbers are
exact for the run only when no other run overlapped it. The sampler thread
writes one process_samples row per minute (capacity over time) and checks
memory every 5 s for each active run's peak.

Memory comes from /proc/self/status (Linux); elsewhere it is NULL. No psutil.
"""

import logging
import os
import socket
import threading
import time
from typing import Optional

from core.monitoring import store

logger = logging.getLogger(__name__)

PEAK_INTERVAL_S = 5
SAMPLE_INTERVAL_S = 60

_lock = threading.Lock()
_active: dict[str, dict] = {}  # run_id -> {"cpu": start CPU s, "rss": start MB, "peak": MB}
_sampler: Optional[threading.Thread] = None


def rss_mb() -> Optional[float]:
    """Current resident memory of this process in MB; None off Linux."""
    try:
        with open("/proc/self/status", encoding="ascii") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) / 1024  # kB
    except OSError:
        pass
    return None


def begin(run_id: str) -> None:
    """Remember the process state at the start of a run."""
    rss = rss_mb()
    with _lock:
        _active[run_id] = {"cpu": time.process_time(), "rss": rss, "peak": rss}
    start_sampler()


def finish(run_id: str) -> dict:
    """The run's compute columns; {} if begin() was not called for it."""
    with _lock:
        state = _active.pop(run_id, None)
    if state is None:
        return {}
    rss = rss_mb()
    peaks = [v for v in (state["peak"], rss) if v is not None]
    return {
        "process_cpu_s": round(time.process_time() - state["cpu"], 3),
        "process_rss_start_mb": state["rss"],
        "process_rss_end_mb": rss,
        "process_rss_peak_mb": max(peaks) if peaks else None,
    }


def start_sampler() -> None:
    """Start the per-process sampler once (idempotent)."""
    global _sampler
    with _lock:
        if _sampler is not None and _sampler.is_alive():
            return
        _sampler = threading.Thread(target=_sample_forever, name="gias-metrics-sampler", daemon=True)
        _sampler.start()


def _sample_forever() -> None:
    host, pid = socket.gethostname(), os.getpid()
    last_write = 0.0
    while True:
        try:
            rss = rss_mb()
            with _lock:
                for state in _active.values():
                    if rss is not None and (state["peak"] is None or rss > state["peak"]):
                        state["peak"] = rss
                active = len(_active)
            now = time.monotonic()
            if now - last_write >= SAMPLE_INTERVAL_S:
                last_write = now
                from core.monitoring.context import utc_now  # context imports this module
                store.execute(
                    "INSERT INTO process_samples (ts, host, pid, rss_mb, cpu_s, threads, active_runs)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (utc_now(), host, pid, rss, round(time.process_time(), 3), threading.active_count(), active),
                )
        except Exception as exc:  # the sampler must never die on one bad sample
            logger.warning("Compute sample failed: %s", exc)
        time.sleep(PEAK_INTERVAL_S)
