"""When to ask again for a result that is still being made.

The usual time comes from the workflow's own ``typical_seconds`` and the start from the job record. A job that has no
usual time, or has already taken longer than it, gives no estimate: then a fixed, unhurried poll time is the honest answer.
"""

from __future__ import annotations

import math
from typing import Any

POLL_S = 10                # no estimate, or the estimate is used up
POLL_MIN_S = 5
POLL_MAX_S = 120           # an estimate is a middle value: a faster run must not wait long for its reader


def _seconds(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        return None
    return float(value)


def ask_again_after_s(typical_s: Any, started_at_s: Any, now_s: float) -> int:
    """Whole seconds until the result is likely there, kept between ``POLL_MIN_S`` and ``POLL_MAX_S``."""
    typical, started = _seconds(typical_s), _seconds(started_at_s)
    if typical is None:
        return POLL_S
    left = typical - (max(0.0, now_s - started) if started is not None else 0.0)
    return POLL_S if left <= 0 else int(min(POLL_MAX_S, max(POLL_MIN_S, math.ceil(left))))
