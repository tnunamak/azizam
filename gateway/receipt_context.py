"""Who, which app, when and at what cost for one stored receipt.

The Usage list, the Activity list and the receipt detail all read this, so a receipt cannot
name its person or its cost in one view and show "not recorded" in the other. ``created_at``
is the receipts table column: it is not part of the receipt JSON, and a job
submission has no ``accepted_at_ms``.
"""
from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any

from gateway.receipts import REPORTED_COST_PATH

UNATTRIBUTED = "Unattributed request"


def person_label(user: Mapping[str, Any]) -> str:
    return user.get("display_name") or user.get("email") or "Gateway member"


def receipt_source(receipt: Mapping[str, Any], app: Mapping[str, Any]) -> dict[str, Any]:
    app_id = receipt.get("app_id")
    if isinstance(app_id, str) and app_id:
        return {
            "id": f"app:{app_id}",
            "kind": "app",
            "label": str(app.get("name") or receipt.get("api_key_name") or "App"),
            "app_id": app_id,
        }
    return {
        "id": "local-network",
        "kind": "local-network",
        "label": str(receipt.get("source_label") or "Local network · no key"),
        "app_id": None,
        "client_hint": receipt.get("client_hint") if isinstance(receipt.get("client_hint"), str) else None,
    }


def receipt_context(
    receipt: Mapping[str, Any],
    created_at: float,
    *,
    app: Mapping[str, Any],
    person_labels: Mapping[str, str],
    person_id: str | None = None,
) -> dict[str, Any]:
    """The fields every receipt view shows beside the receipt itself.

    ``app`` is the receipt's App row (``{}`` when it is gone) and
    ``person_labels`` maps a user id to its label. ``person_id`` is the receipt's trusted maker; it names the
    person when given, so a member's work through an App someone else owns is not labelled with that owner.
    """
    source = receipt_source(receipt, app)
    return {
        "created_at": created_at,
        "person_label": person_labels.get(person_id if person_id is not None else app.get("owner_user_id"), UNATTRIBUTED),
        "app_label": app.get("name") or source["label"],
        "source": source,
    }


def cost_marks(receipt: Mapping[str, Any]) -> dict[str, Any]:
    """What a receipt view needs to say what the request cost. ``receipt`` is the stored one: a client's copy leaves
    out the backend name, which these rules read."""
    return {
        "remote_spend": receipt_cost(receipt),
        "served_locally": served_locally(receipt),
        "served_on_plan": served_on_plan(receipt),
    }


def receipt_cost(receipt: Mapping[str, Any]) -> float | None:
    """What a receipt says the request cost: the provider's reported figure, else the recorded cost.

    The Usage row and the totals both read this, so a request counts the same way in each.
    """
    for value in (_at(receipt, *REPORTED_COST_PATH), _at(receipt, "cost", "usd")):
        cost = _reported_amount(value)
        if cost is not None:
            return cost
    return None


def _reported_amount(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = float(value)
        return parsed if math.isfinite(parsed) and parsed >= 0 else None
    except (TypeError, ValueError):
        return None


def served_locally(receipt: Mapping[str, Any]) -> bool:
    """Whether the receipt positively shows the request ran on this machine.

    ``remote: false`` alone is the default, so it is not enough. The receipt must also name
    a backend, must not record a charge, and must show the request was served (``served``). A
    request that failed before routing never reached a backend, so it is not counted local and
    reads as a cost not recorded.
    """
    backend = receipt.get("backend")
    if receipt.get("remote") is not False or not isinstance(backend, str) or not backend.strip():
        return False
    # A subscription plan's receipt also says remote: false (no paid key ran), but the plan's provider served it.
    return not on_plan(receipt) and served(receipt) and receipt_cost(receipt) in (None, 0)


def on_plan(receipt: Mapping[str, Any]) -> bool:
    """Whether a subscription plan (ChatGPT, Claude) served the request: its allowance, not a paid key."""
    return _at(receipt, "cost", "cost_class") == "plan"


def served_on_plan(receipt: Mapping[str, Any]) -> bool:
    """Whether the receipt shows a plan served the request with no charge recorded (the plan's allowance paid)."""
    return on_plan(receipt) and served(receipt) and receipt_cost(receipt) in (None, 0)


def served(receipt: Mapping[str, Any]) -> bool:
    """Whether the request reached its backend, which ``started_at_ms`` records.

    Two kinds of receipt have no start time, and there a success is the evidence: those written before start
    times were recorded (no such key), and those of background work (a video, a split song), which begins after
    its request was answered. Any other success without one proves nothing: the receipt of a Responses request
    names the paid provider that the chat request under it used, and says neither ``remote`` nor a cost.
    """
    if receipt.get("started_at_ms") is not None:
        return True
    return receipt.get("status") == "succeeded" and ("started_at_ms" not in receipt or bool(receipt.get("job_id")))


def _at(data: Mapping[str, Any], *keys: str) -> Any:
    current: Any = data
    for key in keys:
        if not isinstance(current, Mapping):
            return None
        current = current.get(key)
    return current
