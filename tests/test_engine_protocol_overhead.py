"""The http-v1 executor stays within a small multiple of a hand-written mapping (contract v2.1 section 4)."""

from __future__ import annotations

import importlib.util
import timeit
from unittest.mock import patch
from pathlib import Path

import pytest

BENCH = Path(__file__).resolve().parent.parent / "scripts" / "bench_engine_protocol.py"

# Cases that include the work every request needs anyway. The 3x aim is documented in
# docs/design/ENGINE_PROTOCOL_EXECUTOR.md; this guard is looser so a loaded host cannot fail it,
# yet an order-of-magnitude regression (a JSONata-class interpreter is 375x or more) still does.
GUARDED = ("request map + JSON write", "SSE event, parsed and mapped", "whole invoke (loop + stub transport)")
GUARD_RATIO = 6.0


def _interleaved(executor, hand, number: int, scale: float, *, rounds: int = 25) -> tuple[float, float]:
    """Alternating short rounds; Timer disables GC during each sample."""
    count = max(1, int(number * scale / 5))
    timers = (timeit.Timer(executor), timeit.Timer(hand))
    best = [float("inf"), float("inf")]
    for round_index in range(rounds):
        for i in (range(2) if round_index % 2 == 0 else reversed(range(2))):
            best[i] = min(best[i], timers[i].timeit(number=count))
    return tuple(value * 1e6 / count for value in best)


@pytest.fixture(scope="module")
def pairs():
    spec = importlib.util.spec_from_file_location("bench_engine_protocol", BENCH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    calls = []

    def capture(fn, number, repeat=9, scale=1.0):
        calls.append((fn, number, scale))
        # The benchmark defines the workload and per-event units. Collect its
        # callables without measuring them in two separate batches.
        return 3.0

    with patch.object(module, "best", capture):
        layout = module.measure(scale=0.05)
    assert len(calls) == 2 * len(layout)
    result = {}
    for i, (name, row) in enumerate(layout.items()):
        executor, n, scale = calls[2 * i]
        hand, hand_n, hand_scale = calls[2 * i + 1]
        assert (n, scale) == (hand_n, hand_scale)
        assert row["executor_us"] == row["hand_written_us"]
        result[name] = (executor, hand, n, scale, row["executor_us"] / 3.0)
    return result


@pytest.fixture(scope="module")
def rows(pairs) -> dict[str, dict[str, float]]:
    result = {}
    for name in GUARDED:
        executor, hand, n, scale, unit = pairs[name]
        a, b = _interleaved(executor, hand, n, scale)
        result[name] = {"executor_us": a * unit, "hand_written_us": b * unit, "ratio": a / b}
    return result


def _assert_guard(row):
    assert row["ratio"] < GUARD_RATIO, row


def test_the_benchmark_reports_executor_and_hand_written_cost_per_case(rows) -> None:
    for name in GUARDED:
        row = rows[name]
        assert row["executor_us"] > 0 and row["hand_written_us"] > 0
        assert row["ratio"] == pytest.approx(row["executor_us"] / row["hand_written_us"], rel=0.01)


@pytest.mark.parametrize("case", GUARDED)
def test_executor_overhead_stays_near_a_hand_written_mapping(rows, case) -> None:
    _assert_guard(rows[case])


def test_interleaved_guard_still_rejects_a_deliberately_slower_executor(pairs) -> None:
    executor, hand, n, scale, _ = pairs["SSE event, parsed and mapped"]

    def slower():
        for _ in range(20):
            executor()

    a, b = _interleaved(slower, hand, n, scale)
    with pytest.raises(AssertionError):
        _assert_guard({"ratio": a / b})
