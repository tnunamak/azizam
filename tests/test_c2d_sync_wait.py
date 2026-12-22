"""How long a sync media request waits, and the busy retry delay, come from the frontend row or the owner's setting."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import proxy
from gateway import frontend_shapes
from tests.support.config_snapshot import publish_section


def waited(shape, row) -> float:
    seen: list[float] = []

    async def wait(_job_id, _caller, timeout_s):
        seen.append(timeout_s)
        return SimpleNamespace(status="canceled", job_id="j")

    outcome = SimpleNamespace(status="queued", job_id="j")
    asyncio.run(shape.to_response(outcome, row, jobs=SimpleNamespace(wait=wait), caller=None))
    return seen[0]


def mesh_row():
    return next(row for row in frontend_shapes.bundled_rows() if row.id == "mesh-generations")


def test_the_rows_hold_the_shipped_wait_and_retry_delay():
    row = mesh_row()
    assert (row.sync_wait_s, row.busy_retry_after_s) == (300.0, 30)
    assert waited(frontend_shapes.build_shape(row), row) == 300.0


def test_the_owner_shortens_the_wait_and_sets_the_retry_delay(monkeypatch):
    publish_section(monkeypatch, "images", {**proxy.config.get("images", {}), "media_jobs": {
        "sync_wait_seconds": 45, "busy_retry_after_seconds": 7}})
    row = mesh_row()
    shape = frontend_shapes.build_shape(row)
    assert waited(shape, row) == 45.0
    view = SimpleNamespace(status="queued", job_id="j")
    jobs = SimpleNamespace(events=lambda *_a, **_k: (), withdraw_unsent=lambda *_a: True, cancel=lambda *_a: None)
    assert shape.abandon_gpu_wait(view, row, jobs, None).headers["Retry-After"] == "7"
