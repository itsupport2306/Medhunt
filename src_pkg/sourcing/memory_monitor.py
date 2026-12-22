"""Low-frequency Render memory diagnostics. Never log job or user data."""
from __future__ import annotations

import logging
from pathlib import Path
import threading

from . import contact_lookup_queue

_logger = logging.getLogger("medhunt.memory")


def _rss_mib() -> int:
    for line in Path("/proc/self/status").read_text().splitlines():
        if line.startswith("VmRSS:"):
            return int(line.split()[1]) // 1024
    return 0


def _trim_idle_heap() -> None:
    # glibc can retain free arenas from a burst long after the workers exit.
    # This is optional on Linux hosts without glibc. No forced Python GC.
    import ctypes
    trim = getattr(ctypes.CDLL(None), "malloc_trim", None)
    if trim is not None:
        trim.argtypes = [ctypes.c_size_t]
        trim.restype = ctypes.c_int
        trim(0)


def _sample() -> None:
    busy, workers = contact_lookup_queue.worker_counts()
    before = after = _rss_mib()
    if before >= 320 and not busy:
        _trim_idle_heap()
        after = _rss_mib()
    # Root INFO is normally suppressed by uvicorn. Use its configured logger
    # for normal samples and the application warning channel under pressure.
    log = _logger.warning if after >= 400 else logging.getLogger("uvicorn.error").info
    log("medhunt_memory rss_mib=%d prior_mib=%d lookup_busy=%d lookup_threads=%d threads=%d",
        after, before, busy, workers, threading.active_count())


def _monitor(stop: threading.Event) -> None:
    while not stop.wait(60):
        try:
            _sample()
        except (OSError, ValueError, IndexError, AttributeError):
            _logger.warning("Render memory counters unavailable")
            return


def start() -> threading.Event:
    stop = threading.Event()
    threading.Thread(target=_monitor, args=(stop,), name="memory-sampler", daemon=True).start()
    return stop
