"""A job's part in the card check (gateway/card_rules.py): it passes before the job is marked as sent, tells its caller when
it must wait, and ends the wait when the job is cancelled.

The two events are the ones every wait for a busy card writes (``job_retry_hint``): a caller that waits for the job in the same
request reads them, so it can withdraw a job that has sent nothing and say "busy" instead of "timed out".
"""

from __future__ import annotations

import contextlib
import inspect
import logging
import time
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

from gateway import engine_egress, gpu_admission, job_retry_hint, media_jobs
from gateway.card_rules import RETRY_AFTER_S, CardWaitCancelled

LOG = logging.getLogger(__name__)


@contextlib.asynccontextmanager
async def hold(service_id: str | None, job_id: str, *, cancelled: Callable[[], Any], path: Path,
               resumed: bool = False) -> AsyncIterator[None]:
    """Hold the job's engine from before its submit until the block ends. ``resumed`` says that the engine has this job already,
    so there is nothing to wait for. Raises ``CardBusy``, or ``CardWaitCancelled`` when the job was cancelled meanwhile."""
    if (scope := gpu_admission.current_scope()) is not None:
        await scope.prepare()  # the pool first, then the card, as every job does
    waited_since: float | None = None

    def waiting(wait_s: float) -> None:
        nonlocal waited_since
        waited_since = time.monotonic()
        with _courtesy():
            job_retry_hint.write(job_id, RETRY_AFTER_S, path=path)
            _event(job_id, job_retry_hint.WAITING, {"phase": job_retry_hint.WAITING, "reason": "gpu_busy", "wait_s": int(wait_s)}, path)

    kind = None
    with _courtesy("the kind of a job was not read, so it counts as the largest"):
        kind = (media_jobs.get(job_id, audience="internal", include_deleted=True, path=path) or {}).get("workflow")
    async with engine_egress.hold_card(service_id, cancelled=cancelled, on_wait=waiting, kind=kind, resumed=resumed):
        if waited_since is not None:
            for _try in range(2):  # a caller that times out must not read this job as still waiting
                with _courtesy():
                    _event(job_id, job_retry_hint.READY, {"phase": "running", "waited_s": int(time.monotonic() - waited_since)}, path)
                    break
            gone = cancelled()
            if await gone if inspect.isawaitable(gone) else gone:
                raise CardWaitCancelled(str(service_id))
        yield


def _event(job_id: str, kind: str, payload: dict[str, Any], path: Path) -> None:
    job = media_jobs.get(job_id, audience="internal", include_deleted=True, path=path) or {}
    media_jobs.append_event(job_id, kind, {"status": media_jobs.STATUS_RUNNING, "progress": int(job.get("progress") or 0), **payload},
                            path=path)


@contextlib.contextmanager
def _courtesy(lost: str = "the wait for the graphics card was not recorded"):
    """An event that cannot be written, or a detail that cannot be read, never stops the job."""
    try:
        yield
    except Exception:  # noqa: BLE001 - reported
        LOG.exception(lost)
