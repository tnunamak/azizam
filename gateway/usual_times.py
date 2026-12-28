"""How long a workflow usually takes, measured from its own last runs (docs/design/JOB_TRUTH.md).

Asked only for a workflow whose data names no ``typical_seconds``. The sample of runs is kept for ten minutes, because every look at
a job asks, and a usual time does not change from one look to the next.
"""
from __future__ import annotations

import logging
import time
from collections.abc import Callable
from pathlib import Path

from gateway import job_times, media_jobs

KEPT_S = 600.0
_log = logging.getLogger(__name__)


class UsualTimes:
    def __init__(self, path: Callable[[], Path], clock: Callable[[], float] = time.monotonic) -> None:
        self._path, self._clock = path, clock
        self._known: dict[tuple[Path, frozenset[str]], tuple[float, list[tuple[float | None, float]]]] = {}

    def of(self, *names: str, length: float | None = None) -> int | None:
        """Whole seconds, or None when the runs do not say. ``names`` are the names one workflow's jobs may carry."""
        path = self._path()
        key, now = (path, frozenset(names)), self._clock()
        known = self._known.get(key)
        if known is not None and now - known[0] < KEPT_S:
            return job_times.usual_for_length(known[1], length)
        try:
            runs = media_jobs.recent_making_runs(names, path=path)
        except Exception as exc:  # noqa: BLE001 - a job is shown without its usual time rather than not at all
            _log.warning("the usual time could not be read: %s", type(exc).__name__)
            runs = []
        self._known[key] = (now, runs)
        return job_times.usual_for_length(runs, length)
