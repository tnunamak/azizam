"""A restart waits for every kind of job the gateway works on without an open request (docs/ops/SAFE_RESTART.md)."""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

import proxy

# Every set of running job tasks in proxy.py, and the counter that tells the restart about it.
JOB_TASKS = {
    "_image_media_job_tasks": "image",
    "_audio_media_job_tasks": "audio",
    "_video_media_job_tasks": "video",
    "_identity_job_tasks": "identity",
    "_declared_operation_job_tasks": "declared_operation",
    "_workflow_run_tasks": "workflow_run",
}
# Short notes of the gateway itself. Nobody waits for a result of theirs.
NOT_JOBS = {"_STT_INCIDENT_TASKS"}


@pytest.mark.parametrize("tasks, counter", sorted(JOB_TASKS.items()))
def test_a_restart_waits_while_a_job_of_this_kind_runs(monkeypatch, tasks, counter):
    for name in JOB_TASKS:
        monkeypatch.setattr(proxy, name, set())
    monkeypatch.setattr(proxy, "_video_job_records", {})
    before = proxy.DRAIN_STATE.snapshot()["active"]["async_media_jobs_total"]
    monkeypatch.setattr(proxy, tasks, {object()})
    snapshot = proxy.DRAIN_STATE.snapshot()
    assert before == 0
    assert snapshot["active"]["async_media_jobs"][counter] == 1
    assert snapshot["active"]["async_media_jobs_total"] == 1  # each job counts once
    assert snapshot["idle"] is False


def test_every_set_of_job_tasks_is_known_here():
    tree = ast.parse(Path(proxy.__file__).read_text(encoding="utf-8"))
    found = {node.target.id for node in tree.body
             if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name)
             and ast.unparse(node.annotation) == "set[asyncio.Task]"}
    assert found == set(JOB_TASKS) | NOT_JOBS, "Count the new kind of job in DRAIN_STATE, then add it here."
