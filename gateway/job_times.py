"""What a job's own record says about its time: whether it waits or is being made, since when, how far it got, and when to
ask again for the result.

Only facts that were seen are told. ``running`` in the job store means the job was handed over; the engine may still have it
in its queue. So the runner writes down when it saw the engine begin (``MAKING_STARTED_KEY``) and every percent the engine
really reported (``PROGRESS_READING_KEY``). The store's own ``progress`` column also moves on a hand-over and on a retry, so
it is never shown as a reading.

The usual time comes from the workflow's own ``typical_seconds``; a workflow without one is measured by its own last runs
(``usual_from_runs``). A job that has no usual time, or has already taken longer
than it, gives no estimate: then a fixed, unhurried poll time is the honest answer.
"""

from __future__ import annotations

import math
import statistics
from collections.abc import Mapping, Sequence
from typing import Any

# Keys of a job's metadata. Internal: a caller reads the fields that ``public_facts`` makes from them.
MAKING_STARTED_KEY = "making_started_at"      # Unix seconds: the engine was first seen at work on this attempt
PROGRESS_READING_KEY = "progress_reading"     # 1 to 99: the last percent the engine itself reported
ENGINE_QUEUE_KEY = "engine_queue_ahead"       # jobs before this one in the engine's own queue, while it waits there
ATTEMPT_KEYS = (MAKING_STARTED_KEY, PROGRESS_READING_KEY, ENGINE_QUEUE_KEY)      # a new attempt starts without them

WAITING, MAKING = "waiting", "making"
TIME_FIELDS = ("phase", "making_started_at", "elapsed_seconds")

POLL_S = 10                # no estimate, or the estimate is used up
POLL_MIN_S = 5
POLL_MAX_S = 120           # an estimate is a middle value: a faster run must not wait long for its reader

RUNS_MIN = 3               # fewer runs say nothing about the usual time
RUNS_SPREAD = 2            # the middle half of the runs must lie within this factor


def _seconds(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        return None
    return float(value)


def making_since(job: Mapping[str, Any]) -> int | None:
    """When the engine was seen to begin, or None: the job still waits, or nobody saw the start."""
    since = _seconds((job.get("metadata") or {}).get(MAKING_STARTED_KEY))
    return None if since is None or job.get("status") == "queued" else int(since)


def progress_reading(job: Mapping[str, Any]) -> int | None:
    """The percent a caller may be shown: 100 for a finished job, the engine's last reading, or None without one."""
    if job.get("status") == "succeeded":
        return 100
    reading = _seconds((job.get("metadata") or {}).get(PROGRESS_READING_KEY))
    return None if reading is None or reading < 1 else int(min(99, reading))


def public_facts(job: Mapping[str, Any], now_s: float) -> dict[str, Any]:
    """``phase`` (unfinished jobs only), ``making_started_at`` and ``elapsed_seconds``, each left out when it is not known.
    ``elapsed_seconds`` counts from the engine's start: up to now, or up to the end of a finished job."""
    unfinished, since = job.get("status") in ("queued", "running"), making_since(job)
    facts: dict[str, Any] = {"phase": WAITING if since is None else MAKING} if unfinished else {}
    if since is not None:
        facts["making_started_at"] = since
        end = now_s if unfinished else _seconds(job.get("finished_at"))
        if end is not None:
            facts["elapsed_seconds"] = max(0, int(end - since))
    return facts


def usual_from_runs(seconds: Sequence[float]) -> int | None:
    """The usual time of a workflow whose data names none: the median of its last runs, in whole seconds. None when there
    are too few, or when they differ so much (a short and a long video) that one number would be wrong for most."""
    if len(seconds) < RUNS_MIN:
        return None
    low, middle, high = statistics.quantiles([max(1.0, value) for value in seconds], n=4, method="inclusive")
    return round(middle) if high <= RUNS_SPREAD * low else None


def ask_again_after_s(typical_s: Any, started_at_s: Any, now_s: float) -> int:
    """Whole seconds until the result is likely there, kept between ``POLL_MIN_S`` and ``POLL_MAX_S``."""
    typical, started = _seconds(typical_s), _seconds(started_at_s)
    if typical is None:
        return POLL_S
    left = typical - (max(0.0, now_s - started) if started is not None else 0.0)
    return POLL_S if left <= 0 else int(min(POLL_MAX_S, max(POLL_MIN_S, math.ceil(left))))
