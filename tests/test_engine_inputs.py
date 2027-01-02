"""The engine's copies of input files: whose they are, and when they go."""

import asyncio
import json
import os
import time
from types import SimpleNamespace

import pytest

import proxy
from gateway import engine_inputs, host_memory_admission
from gateway.engine_protocol import node_graph
from gateway.engine_protocol.types import Connection

IDLE = '{"queue_running": [], "queue_pending": []}'


@pytest.fixture(autouse=True)
def _no_notes(monkeypatch):
    for notes in ("_OF_JOB", "_FREE", "_USED", "_SENT"):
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
    assert engine_inputs.remove_unused(tmp_path, IDLE, now=time.time() + 2 * engine_inputs.IDLE_S) == [mine.name]
    assert not mine.exists() and other.exists()


def test_a_job_that_ended_without_letting_go_loses_its_copies_at_the_next_pass(tmp_path):
    copy = _copy(tmp_path)
    engine_inputs.keep_for("cancelled", [copy.name])
    assert engine_inputs.holders() == {"cancelled"} and engine_inputs.remove_unused(tmp_path, IDLE) == []
    assert engine_inputs.remove_unused(tmp_path, IDLE, engine_inputs.holders()) == [copy.name] and engine_inputs._OF_JOB == {}


def test_a_name_a_job_stores_is_the_same_for_the_same_picture_and_only_ours_to_give(tmp_path):
    name = engine_inputs.shared_name("a.png", b"one")
    assert name == engine_inputs.shared_name("b.png", b"one") != engine_inputs.shared_name("a.png", b"two")
    assert engine_inputs.own_name(name) == name != engine_inputs.own_name(str.__str__(name) + "")
    path = tmp_path / name
    path.write_bytes(b"one")
    os.utime(path, (0, 0))
    assert engine_inputs.remove_unused(tmp_path, IDLE) == []          # a second request has just named it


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


def test_a_request_without_a_job_loses_its_copy_half_an_hour_after_the_engine_is_done(tmp_path):
    copy, never_sent = _copy(tmp_path), _copy(tmp_path)
    engine_inputs.sent(json.dumps({"prompt": {"1": {"inputs": {"image": copy.name}}}}))
    start, queue = time.time(), json.dumps({"queue_running": [[1, "p", {"1": {"inputs": {"image": copy.name}}}]], "queue_pending": []})
    long_run = start + 3 * engine_inputs.DONE_S
    assert engine_inputs.remove_unused(tmp_path, queue, now=long_run) == []
    assert engine_inputs.remove_unused(tmp_path, IDLE, now=long_run + engine_inputs.DONE_S - 5) == []     # its next prompt may follow
    assert engine_inputs.remove_unused(tmp_path, IDLE, now=long_run + engine_inputs.DONE_S + 5) == [copy.name]
    assert never_sent.exists()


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
    sent = []

    class Client:
        async def post(self, _url, *, files):
            sent.append(files[node_graph.UPLOAD_FIELD])
            return SimpleNamespace(status_code=200, headers={}, content=b"{}", text="{}", json=lambda: {})

    session = node_graph.GraphSession(Connection(address="http://127.0.0.1:9"), Client())
    asyncio.run(session.upload({node_graph.UPLOAD_FIELD: ("holiday.jpg", b"bytes", "image/jpeg")}))
    (name, content, media_type), = sent
    assert engine_inputs.names_in(name) == {name} and name.endswith(".jpg") and (content, media_type) == (b"bytes", "image/jpeg")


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
    waiting = _copy(tmp_path, age_s=engine_inputs.IDLE_S * 2)       # named only by the plan of a job that waits for its turn
    monkeypatch.setattr(proxy.media_jobs, "unfinished", lambda **_k: [{"job_id": "waits"}])
    monkeypatch.setattr(proxy, "_load_image_media_job_payload", lambda _id: {"body": {"options": {"chain_plan": {"f": waiting.name}}}})
    engine_inputs.keep_for("job", [copy.name])
    asyncio.run(proxy._WORKFLOW_RUN_PORT.release_inputs("job"))
    assert copy.exists() is not goes and waiting.exists()


def test_an_engine_on_another_computer_is_left_alone(monkeypatch):
    monkeypatch.setattr(proxy, "_adapter_engine_local", lambda: False)
    assert asyncio.run(proxy._remove_unused_engine_inputs()) == []


def test_the_input_folder_is_named_by_the_registry(tmp_path):
    assert host_memory_admission.engine_inputs_dir({}) is None
    assert host_memory_admission.engine_inputs_dir({"AZIZAM_COMFY_DIR": str(tmp_path)}) is None
    (tmp_path / "input").mkdir()
    assert host_memory_admission.engine_inputs_dir({"AZIZAM_COMFY_DIR": str(tmp_path)}) == tmp_path / "input"


class _Engine:
    """A session, an adapter and a request's context: what the two upload places touch. It keeps the name it is given."""

    label = "engine"

    def __init__(self):
        self.names = []

    async def upload(self, files, *, headers=None):
        self.names.append(engine_inputs.own_name(files[node_graph.UPLOAD_FIELD][0]))
        return SimpleNamespace(status=200, json=lambda: {"name": self.names[-1]})

    async def stage_input(self, _connection, *, filename, data, media_type):
        self.names.append(engine_inputs.own_name(filename))
        return self.names[-1]


def test_a_long_video_sent_twice_stores_the_same_picture_name(monkeypatch):
    """Its plan holds the name, and the plan is part of what an idempotency key is bound to."""
    engine = _Engine()
    monkeypatch.setattr(proxy, "_graph", lambda *_a, **_k: engine)
    names = [asyncio.run(proxy._upload_graph_input(data, engine_inputs.shared_name("start.png", data), "image/png", proxy.NO_AUTH_CONTEXT)) for data in (b"1", b"1", b"2")]
    assert names[0] == names[1] != names[2] and engine_inputs.names_in(" ".join(names)) == set(names)


def test_the_run_of_a_job_keeps_its_copies_under_the_job(monkeypatch):
    engine = _Engine()
    port, ref = proxy._WORKFLOW_RUN_PORT, SimpleNamespace(wire_media_type=None, media_type="image/png")

    async def read(_ctx, _ref):
        return b"x"

    monkeypatch.setattr(port, "_engine_media", lambda _ctx: [("image", ref, "a.png"), ("mask", ref, "b.png")])
    monkeypatch.setattr(port, "read_media", read)
    staged = asyncio.run(port._stage_media(SimpleNamespace(job_id="job"), engine, lambda: None))
    assert engine_inputs._OF_JOB == {"job": set(staged.values())} and len(set(staged.values())) == 2


def test_a_file_deleted_from_the_library_takes_its_copies_but_none_that_is_needed(tmp_path):
    folder, source = tmp_path / "input", tmp_path / "picture.png"
    folder.mkdir()
    source.write_bytes(b"x")
    done, on_its_way, of_a_job, old = _copy(folder), _copy(folder), _copy(folder), _copy(folder, age_s=engine_inputs.DONE_S * 2)
    other, by_hand = _copy(folder, age_s=engine_inputs.DONE_S * 2), folder / "picture.png"
    other.write_bytes(b"y")
    os.utime(other, (time.time() - engine_inputs.DONE_S * 2,) * 2)
    by_hand.write_bytes(b"x")
    for copy in (done, of_a_job):
        engine_inputs.sent(json.dumps({"image": copy.name}))
    engine_inputs.keep_for("a", [of_a_job.name])
    assert engine_inputs.remove_unused(folder, IDLE) == []
    assert engine_inputs.let_go_equal(folder, source)
    assert set(engine_inputs.remove_unused(folder, IDLE)) == {done.name, old.name}
    assert all(path.exists() for path in (on_its_way, of_a_job, other, by_hand, source))
    assert not engine_inputs.let_go_equal(folder, tmp_path / "gone.png")


def test_deleting_a_library_file_starts_a_pass_at_once(tmp_path, monkeypatch):
    folder, source = tmp_path / "input", tmp_path / "picture.png"
    folder.mkdir()
    source.write_bytes(b"x")
    copy = _copy(folder)
    engine_inputs.sent(json.dumps({"image": copy.name}))
    monkeypatch.setattr(proxy, "_adapter_engine_local", lambda: True)
    monkeypatch.setattr(host_memory_admission, "engine_inputs_dir", lambda: folder)
    monkeypatch.setattr(proxy, "asset_cache_path", lambda _asset_id: source)
    passed = []

    async def scenario():
        done = asyncio.Event()

        async def sweep():
            passed.append(engine_inputs.remove_unused(folder, IDLE))
            done.set()

        monkeypatch.setattr(proxy, "_remove_unused_engine_inputs", sweep)
        loop = asyncio.create_task(proxy._engine_input_sweep_loop())
        await asyncio.sleep(0)
        await asyncio.to_thread(proxy._forget_engine_copies, "img_x", {})
        await asyncio.wait_for(done.wait(), 5)
        loop.cancel()
        await asyncio.gather(loop, return_exceptions=True)

    asyncio.run(scenario())
    assert passed == [[copy.name]] and proxy._ENGINE_INPUT_SWEEP_WAKE is None
