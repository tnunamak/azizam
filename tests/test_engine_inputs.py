"""The engine's copies of input files: whose they are, and when they go."""

import asyncio
import json
import os
import time
from types import SimpleNamespace

import httpx
import pytest

import proxy
from gateway import engine_inputs, host_memory_admission
from gateway.engine_protocol import node_graph
from gateway.engine_protocol.types import Connection

IDLE = '{"queue_running": [], "queue_pending": []}'


@pytest.fixture(autouse=True)
def _no_notes(monkeypatch):
    for notes in ("_OF_JOB", "_FREE", "_USED"):
        monkeypatch.setattr(engine_inputs, notes, {})


def _copy(folder, filename="photo.PNG", *, age_s=0.0):
    path = folder / engine_inputs.own_name(filename)
    path.write_bytes(b"x")
    os.utime(path, (time.time() - age_s,) * 2)
    return path


def test_two_uploads_of_one_picture_get_two_names_that_keep_the_ending():
    first, second = engine_inputs.own_name("photo.PNG"), engine_inputs.own_name("photo.PNG")
    assert first != second and first.endswith(".png")
    for odd in ("no-ending", "x.../../etc", "a.p ng", None):
        assert "/" not in engine_inputs.own_name(odd) and " " not in engine_inputs.own_name(odd)


def test_the_copies_of_a_job_go_when_it_is_over_and_no_other_job_loses_its_own(tmp_path):
    mine, other = _copy(tmp_path), _copy(tmp_path)
    engine_inputs.keep_for("a", [mine.name])
    engine_inputs.keep_for("b", [other.name])
    assert engine_inputs.remove_unused(tmp_path, IDLE) == []
    assert engine_inputs.let_go("a") and not engine_inputs.let_go("a")
    assert engine_inputs.remove_unused(tmp_path, IDLE) == [mine.name]
    assert not mine.exists() and other.exists()


def test_a_copy_a_prompt_in_the_queue_names_stays_until_the_prompt_is_gone(tmp_path):
    copy = _copy(tmp_path, age_s=engine_inputs.IDLE_S * 2)
    engine_inputs.keep_for("a", [copy.name])
    engine_inputs.let_go("a")
    queue = {"queue_running": [[1, "p", {"4": {"class_type": "L", "inputs": {"image": copy.name}}}, {}, []]], "queue_pending": []}
    assert engine_inputs.remove_unused(tmp_path, json.dumps(queue)) == []
    assert engine_inputs.remove_unused(tmp_path, IDLE) == [copy.name]


def test_after_a_restart_a_copy_nobody_used_for_long_goes_and_a_fresh_or_used_one_stays(tmp_path):
    old, used, fresh = _copy(tmp_path, age_s=engine_inputs.IDLE_S + 60), _copy(tmp_path, age_s=engine_inputs.IDLE_S + 60), _copy(tmp_path)
    engine_inputs.used(json.dumps({"prompt": {"1": {"inputs": {"image": used.name}}}}))
    assert engine_inputs.remove_unused(tmp_path, IDLE) == [old.name]
    assert used.exists() and fresh.exists()


def test_only_a_plain_file_with_a_name_of_ours_ever_goes(tmp_path):
    ours = engine_inputs.own_name("a.png")
    theirs = ["photo.png", "input_reference.png", "x" + ours, ours + ".bak", ours.replace(".png", " (1).png"), ours.upper()]
    for name in theirs:
        (tmp_path / name).write_bytes(b"x")
        os.utime(tmp_path / name, (0, 0))
    (tmp_path / engine_inputs.own_name("a.png")).mkdir()
    link = tmp_path / engine_inputs.own_name("a.png")
    link.symlink_to(tmp_path / "photo.png")
    before = sorted(p.name for p in tmp_path.iterdir())
    assert engine_inputs.remove_unused(tmp_path, IDLE, now=time.time() + 10 * engine_inputs.IDLE_S) == []
    assert sorted(p.name for p in tmp_path.iterdir()) == before
    away = tmp_path / "away"
    away.symlink_to(tmp_path)
    assert engine_inputs.remove_unused(away, IDLE) == []


def test_every_upload_through_the_session_is_named_by_the_gateway():
    seen = []

    async def call():
        def answer(request):
            seen.append(request.content)
            return httpx.Response(200, json={"name": "n"})
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
            await node_graph.GraphSession(Connection(address="http://127.0.0.1:9"), client).upload(
                {node_graph.UPLOAD_FIELD: ("holiday.jpg", b"bytes", "image/jpeg")})

    asyncio.run(call())
    names = engine_inputs.names_in(seen[0].decode())
    assert len(names) == 1 and names.pop().endswith(".jpg") and b"holiday" not in seen[0] and b"bytes" in seen[0]


@pytest.mark.parametrize("status,queue,goes", [
    (200, {"queue_running": [], "queue_pending": []}, True), (500, {}, False), (200, {}, False), (200, ["?"], False)])
def test_the_gateway_removes_a_finished_jobs_copy_only_when_the_queue_was_read(tmp_path, monkeypatch, status, queue, goes):
    copy = _copy(tmp_path)

    class Session:
        async def queue(self):
            return SimpleNamespace(status=status, json=lambda: queue)

    monkeypatch.setattr(proxy, "_graph", lambda *_a, **_k: Session())
    monkeypatch.setattr(proxy, "_adapter_engine_local", lambda: True)
    monkeypatch.setattr(host_memory_admission, "engine_inputs_dir", lambda: tmp_path)
    engine_inputs.keep_for("job", [copy.name])
    asyncio.run(proxy._WORKFLOW_RUN_PORT.release_inputs("job"))
    assert copy.exists() is not goes


def test_an_engine_on_another_computer_is_left_alone(monkeypatch):
    monkeypatch.setattr(proxy, "_adapter_engine_local", lambda: False)
    assert asyncio.run(proxy._remove_unused_engine_inputs()) == []


def test_the_input_folder_is_named_by_the_registry(tmp_path):
    assert host_memory_admission.engine_inputs_dir({}) is None
    assert host_memory_admission.engine_inputs_dir({"AZIZAM_COMFY_DIR": str(tmp_path)}) is None
    (tmp_path / "input").mkdir()
    assert host_memory_admission.engine_inputs_dir({"AZIZAM_COMFY_DIR": str(tmp_path)}) == tmp_path / "input"
