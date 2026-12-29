"""Pure display ordering: only rows already allowed for the model compete."""
from itertools import product

from gateway import models_catalog
from gateway.capabilities import Capability


STATES = ("ready", "idle", "starting", "busy", "degraded", "unknown", "unavailable")


def row(state, backend, *, allowed=True, reason=None, required=False):
    availability = {"status": state, "available": state not in ("unknown", "unavailable")}
    if reason:
        availability["reason_code"] = reason
    if required:
        availability["evidence"] = {"kind": "required"}
    return Capability(intent="image.generate", backend=backend, model="fixture",
                      policy_available=allowed, availability=availability)


def test_best_engine_in_either_order():
    for left, right in product(STATES, repeat=2):
        rows = [row(left, "a"), row(right, "b")]
        best = min((left, right), key=STATES.index)
        for given in (rows, rows[::-1]):
            result = models_catalog._availability(given, target=None)
            assert (result["status"], result["available"]) == (best, best not in ("unknown", "unavailable")), (left, right)


def test_missing_file_only_wins_with_no_better_engine():
    missing = row("unavailable", "a", reason="required_file_missing")
    down = row("unavailable", "b")
    ready = row("ready", "c")
    for rows in ([missing, down], [down, missing]):
        assert models_catalog._availability(rows, target=None) == dict(missing.availability)
    for rows in ([missing, ready], [ready, missing]):
        assert models_catalog._availability(rows, target=None) == dict(ready.availability)


def test_required_result_and_single_unavailable_row_keep_priority():
    missing = row("unavailable", "a", reason="required_file_missing", required=True)
    ready = row("ready", "b")
    for rows in ([missing, ready], [ready, missing], [missing]):
        assert models_catalog._availability(rows, target=None) == dict(missing.availability)
    down = row("unavailable", "c")
    assert models_catalog._availability([down], target=None) == dict(down.availability)


def test_policy_filtered_rows_do_not_compete():
    denied_ready = row("ready", "a", allowed=False)
    down = row("unavailable", "b")
    for rows in ([denied_ready, down], [down, denied_ready]):
        assert models_catalog._availability(rows, target=None) == dict(down.availability)
    denied_down = row("unavailable", "a", allowed=False)
    ready = row("ready", "b")
    for rows in ([denied_down, ready], [ready, denied_down]):
        assert models_catalog._availability(rows, target=None) == dict(ready.availability)
    assert models_catalog._availability([denied_ready], target=None)["available"] is False
