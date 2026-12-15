"""In-memory run registry: run metadata + full-resolution screenshots.

Runs are kept in a bounded LRU-ish store (oldest finished runs are evicted)
so long-lived servers don't accumulate unbounded screenshot memory.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Any, Optional


@dataclass
class RunRecord:
    run_id: str
    query: str
    stage: int
    countries: list[str]
    demo_mode: bool
    created_at: float
    status: str = "running"  # running | complete | error | cancelled
    error: Optional[str] = None
    # Full-resolution screenshots for the Visual Proof Strip / zoom lightbox.
    screenshots: dict[str, bytes] = field(default_factory=dict)
    screenshot_meta: dict[str, dict[str, Any]] = field(default_factory=dict)


class RunStore:
    """Thread-safe (asyncio-safe) bounded store of recent runs."""

    def __init__(self, max_runs: int = 12) -> None:
        self._runs: dict[str, RunRecord] = {}
        self._max_runs = max_runs
        self._lock = threading.Lock()

    def create(
        self,
        run_id: str,
        *,
        query: str,
        stage: int,
        countries: list[str],
        demo_mode: bool,
    ) -> RunRecord:
        record = RunRecord(
            run_id=run_id,
            query=query,
            stage=stage,
            countries=list(countries),
            demo_mode=demo_mode,
            created_at=time.time(),
        )
        with self._lock:
            self._runs[run_id] = record
            self._evict_overflow()
        return record

    def get(self, run_id: str) -> Optional[RunRecord]:
        return self._runs.get(run_id)

    def put_screenshot(
        self, run_id: str, country: str, png_bytes: bytes, meta: dict[str, Any]
    ) -> None:
        record = self._runs.get(run_id)
        if record is None:
            return
        record.screenshots[country] = png_bytes
        record.screenshot_meta[country] = meta

    def _evict_overflow(self) -> None:
        if len(self._runs) <= self._max_runs:
            return
        ordered = sorted(self._runs.items(), key=lambda item: item[1].created_at)
        # Prefer evicting finished oldest runs first.
        for run_id, record in ordered:
            if len(self._runs) <= self._max_runs:
                break
            if record.status != "running":
                del self._runs[run_id]
        # Still over (all running)? drop the oldest regardless.
        while len(self._runs) > self._max_runs:
            oldest_id = min(self._runs, key=lambda rid: self._runs[rid].created_at)
            del self._runs[oldest_id]

    def __len__(self) -> int:
        return len(self._runs)
