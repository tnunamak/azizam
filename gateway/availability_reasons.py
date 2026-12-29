"""Why a model is not usable right now: one closed set of codes for callers to branch on.

The same code is in ``azizam_availability.reason`` on ``GET /v1/models`` and in ``error.reason`` of a refusal the
gateway makes for that model, so a program reads one word in both places. A name that is already a refusal code
(``GATEWAY_CODES`` in ``gateway.client_errors``) keeps that name. The sentence is for the docs
(docs/api/MODEL_METADATA.md, "Reason codes"); a reply to a caller never carries text from an engine.

The set is closed on purpose: a cause that fits none of these is a new row here and in the doc, with its test, not
a new string at the place that notices it.
"""

from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Any, Mapping

# The evidence kind and the reason code of a workflow no engine of this install can run. It is a fact of the registry (no
# record offers that kind of work), never of a health check: an engine that is stopped, busy, restarting, paused or turned
# off is a record, so it is connected.
NOT_CONNECTED = "engine_not_connected"
FILE_MISSING = "required_file_missing"

REASONS: dict[str, str] = {
    "backend_unavailable": "The engine behind this model is stopped, failed, unreachable or not set up.",
    "engine_transitioning": "The engine is starting or loading and does not take requests yet.",
    "model_not_deployed": "No engine behind this name is deployed.",
    "engine_not_connected": "This install has no engine that can run the model. The owner can connect one.",
    "current_model_unavailable": "The name follows the loaded model, and no backend has one loaded.",
    "service_disabled": "The owner turned off the service that runs this model.",
    "service_maintenance": "The owner took the service out of use for now (maintenance or draining).",
    "health_unknown": "The gateway has no recent health reading for the service.",
    "required_file_missing": "A model file or custom node the workflow declares is not on its engine.",
}

# The delay a refusal and the list give for an operator override that sets none.
DEFAULT_RETRY_AFTER_S = 10
DISABLED_RETRY_AFTER_S = 300

# What an operator override of a service says, as the reason a caller sees. `available` and `degraded` take a
# service out of no use.
OVERRIDE_REASONS: dict[str, str] = {
    "disabled": "service_disabled",
    "maintenance": "service_maintenance",
    "draining": "service_maintenance",
}


def reason_priority(availability: Mapping[str, Any] | None) -> int:
    """Which reason a page shows when several rows of one thing are equally out of use: what the owner decided comes
    first, then a missing file (the thing a person can repair), then an engine that is only down or off."""
    row = availability or {}
    evidence = row.get("evidence") or {}
    if row.get("status") == "unavailable" and (evidence.get("kind") == "maintenance" or "since" in evidence):
        return 2
    return 1 if row.get("reason_code") == FILE_MISSING else 0


def stamp(error: dict[str, Any]) -> dict[str, Any]:
    """Add ``reason`` to a refusal's ``error`` object when its ``code`` is a reason code; never replace one already set."""
    code = error.get("code")
    if isinstance(code, str) and code in REASONS and "reason" not in error:
        error["reason"] = code
    return error


def name_reason(body: dict[str, Any], reason: str | None) -> None:
    """Put ``reason`` in the ``error`` object of a refusal body, when there is a reason and the body has such an object
    (an Ollama-shaped refusal carries its error as text and stays as it is)."""
    error = body.get("error")
    if reason is not None and isinstance(error, dict):
        error["reason"] = reason


def override_reason(override: Mapping[str, Any] | None) -> str | None:
    """The reason code for an operator override of a service, or ``None`` when it leaves the service in use."""
    state = str((override or {}).get("state") or "").strip().lower()
    return OVERRIDE_REASONS.get(state)


def override_retry_after_s(
    override: Mapping[str, Any] | None, *, now: datetime | None = None,
) -> int:
    """The delay in whole seconds an operator override gives, or the default when it sets none; one reading for the
    refusal's ``Retry-After`` and the list's ``retry_after_s``."""
    disabled = override_reason(override) == "service_disabled"
    default = DISABLED_RETRY_AFTER_S if disabled else DEFAULT_RETRY_AFTER_S
    # Only an explicitly public, future planned end can support a shorter
    # disabled-service delay. It is still advice, not an availability promise.
    if disabled and (end := public_end(override)):
        try:
            planned = datetime.fromisoformat(end.replace("Z", "+00:00"))
            current = now if now is not None else datetime.now(timezone.utc)
            if planned.tzinfo is not None and current.tzinfo is not None:
                remaining = math.ceil((planned - current).total_seconds())
                if remaining > 0:
                    return remaining
        except (ValueError, TypeError, OverflowError):
            pass
    value = (override or {}).get("retry_after_seconds")
    if isinstance(value, float) and not value.is_integer():
        return default
    try:
        seconds = int(value)
    except (TypeError, ValueError, OverflowError):
        return default
    if seconds <= 0:
        return default
    return max(seconds, default) if disabled else seconds


def public_sentence(mark: Mapping[str, Any] | None) -> str | None:
    """The sentence of an availability mark that is meant for everyone, or None."""
    return str(mark["reason"]) if mark and mark.get("public") is True and mark.get("reason") else None


def public_end(mark: Mapping[str, Any] | None) -> str | None:
    """The planned end of an availability mark that is meant for everyone (ISO 8601, UTC), or None when none is known."""
    return str(mark["resumes_at"]) if mark and mark.get("public") is True and mark.get("resumes_at") else None
