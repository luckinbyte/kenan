"""Lightweight server-load sampling for the public ``/api/metrics`` endpoint.

A single background asyncio task samples CPU / memory / disk-active-time every
couple of seconds and caches the latest snapshot. Every HTTP client reads that
same cached snapshot, so the cost is constant regardless of how many browsers
are polling.
"""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import Any

try:
    import psutil  # type: ignore
    _HAVE_PSUTIL = True
except ImportError:  # pragma: no cover - psutil is a declared dependency
    psutil = None  # type: ignore
    _HAVE_PSUTIL = False


@dataclass
class MetricsSnapshot:
    cpu: float | None = None
    mem_percent: float | None = None
    mem_used_gb: float | None = None
    mem_total_gb: float | None = None
    disk_active_percent: float | None = None
    disabled: bool = False


_latest: dict[str, Any] = {"disabled": True}
_task: asyncio.Task[None] | None = None

_SAMPLE_INTERVAL = 2.0  # seconds; independent of the clients' 5s poll

_prev_disk_busy: dict[str, float] | None = None
_prev_ts: float | None = None


def _sample() -> None:
    """Refresh the cached snapshot (non-blocking)."""
    global _prev_disk_busy, _prev_ts
    if not _HAVE_PSUTIL:
        return

    snap: dict[str, Any] = {}

    try:
        snap["cpu"] = round(psutil.cpu_percent(interval=None), 1)
    except Exception:  # noqa: BLE001
        snap["cpu"] = None

    try:
        m = psutil.virtual_memory()
        snap["mem_percent"] = round(m.percent, 1)
        snap["mem_used_gb"] = round(m.used / 1024**3, 2)
        snap["mem_total_gb"] = round(m.total / 1024**3, 2)
    except Exception:  # noqa: BLE001
        pass

    try:
        perdisk = psutil.disk_io_counters(perdisk=True) or {}
        now = time.monotonic()
        cur = {
            name: float(getattr(c, "busy_time", None) or 0.0)
            for name, c in perdisk.items()
            if getattr(c, "busy_time", None) is not None
        }
        pct: float | None = None
        if _prev_disk_busy is not None and _prev_ts is not None:
            dt = now - _prev_ts
            if dt > 0:
                per = [
                    max(0.0, min(100.0, (busy - _prev_disk_busy.get(name, busy)) / (dt * 10.0)))
                    for name, busy in cur.items()
                ]
                if per:
                    pct = max(per)
        _prev_disk_busy = cur
        _prev_ts = now
        snap["disk_active_percent"] = round(pct, 1) if pct is not None else 0.0
    except Exception:  # noqa: BLE001
        snap["disk_active_percent"] = None

    snap["disabled"] = False
    _latest.clear()
    _latest.update(snap)


async def _loop() -> None:
    _sample()
    while True:
        await asyncio.sleep(_SAMPLE_INTERVAL)
        try:
            _sample()
        except Exception:  # noqa: BLE001
            pass


def start() -> None:
    """Start the sampler (idempotent). Must be called inside the event loop."""
    global _task
    if not _HAVE_PSUTIL or _task is not None:
        return
    _task = asyncio.ensure_future(_loop())


async def stop() -> None:
    """Cancel the sampler on shutdown."""
    global _task
    if _task is not None:
        _task.cancel()
        try:
            await _task
        except asyncio.CancelledError:
            pass
        _task = None


def latest() -> dict[str, Any]:
    """Return a copy of the latest snapshot (or ``{disabled: True}``)."""
    return dict(_latest)
