"""From a job to the words it was made from: its request's own history record (docs/design/JOB_TRUTH.md).

The first tests send a real request to each kind of job route and look at what the capture was told. The others follow one
job to its record, and check that whatever ends the record (forget, another person, an erasure, its age) ends the way to it.
"""
from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace

import pytest

import proxy
from gateway import job_times, me_make, media_jobs, request_history, request_history_capture, request_history_slot
from gateway.request_history_capture import IDENTITY_STATE_KEY, RequestHistoryMiddleware
from gateway.usual_times import KEPT_S, UsualTimes
from starlette.responses import JSONResponse
from tests.support.adapter_differential_rig import GatewayRig, comfy_exchanges, history_done, scenario
from tests.test_adapter_differential import BG, _capture_scheduling, _comfy, _png, _video_comfy, _wav
from tests.test_review_retention_s5a_probes import _identity, member_db  # noqa: F401 - fixture

ROUTES = {
    "song": ("/gateway/v1/media/jobs",
             {"intent": "audio.generate", "request": {"prompt": "a door creaks", "model": "sa3-small-sfx", "duration": 4}}),
    "picture": ("/gateway/v1/media/jobs/image-generations", {"prompt": "a green door", "response_format": "url", **BG}),
    "video": ("/v1/videos", {"prompt": "waves at dusk", "model": "ltx-2.5-t2v"}),
}


@pytest.mark.parametrize("kind", ROUTES)
def test_every_job_route_tells_the_capture_which_job_it_made(kind, tmp_path, monkeypatch):
    told: list[str | None] = []
    finish = request_history_capture._Capture.finish

    def spy(self, receipt_id, slot):
        told.append(slot.job_id if slot is not None else None)
        return finish(self, receipt_id, slot)

    monkeypatch.setattr(request_history_capture._Capture, "finish", spy)
    path, body = ROUTES[kind]

    async def submit(rig) -> str:
        made = await rig.call("POST", path, json_body=body, unordered_json=True)
        assert made.status_code in (200, 202), made.text
        answer = made.json()
        return (answer.get("job_id") or answer["id"]).removeprefix("video_")

    with GatewayRig(f"job-link-{kind}", tmp_path) as rig:
        if kind == "song":
            rig.set(proxy, "_schedule_audio_media_job", lambda job_id: True)
            engine = rig.engine("comfy", scenario("comfyui", "job-link", comfy_exchanges(
                history=history_done("audio", "tone.wav", node="8"), views=[(_wav(), "audio/wav")], strict=False)), host="comfy.fk.test")
            rig.set(proxy, "GRAPH_HOST", engine.base_url)
        elif kind == "picture":
            _capture_scheduling(rig)
            _comfy(rig, comfy_exchanges(views=[(_png(), "image/png")], strict=False))
        else:
            _video_comfy(rig, strict=False)
        job_id = asyncio.run(submit(rig))
        assert media_jobs.get(job_id, path=media_jobs.DB_PATH) is not None
    assert told == [job_id]


def _make(db, media, person, *, body: dict, job_id: str = "mj_1") -> None:
    """One captured request whose route makes a job in a worker thread, as the routes do."""
    async def route(scope, receive, send):
        scope["state"][IDENTITY_STATE_KEY] = _identity(person)
        await receive()
        await asyncio.to_thread(media_jobs.create, media_jobs.MediaJob(intent="audio.generate", job_id=job_id), path=media)
        await asyncio.to_thread(media_jobs.create, media_jobs.MediaJob(intent="audio.generate", job_id=f"{job_id}_part"), path=media)
        await JSONResponse({"job_id": job_id}, status_code=202)(scope, receive, send)

    messages = [{"type": "http.request", "body": json.dumps(body).encode(), "more_body": False}]

    async def receive():
        return messages.pop(0) if messages else {"type": "http.disconnect"}

    async def send(_message):
        return None

    middleware = RequestHistoryMiddleware(route, admin_path=lambda: db, media_path=lambda: media)
    asyncio.run(middleware({"type": "http", "method": "POST", "path": "/gateway/v1/media/jobs", "query_string": b"",
                            "headers": [(b"content-type", b"application/json")], "state": {}}, receive, send))


SONG = {"intent": "audio.generate", "request": {"model": "a-song-model", "prompt": "a song about the sea"}}


def test_a_job_leads_to_its_words_and_only_for_its_person(member_db):
    db, media, person = member_db
    _make(db, media, person, body=SONG)
    now = int(time.time())

    def found(who=person, after=0, at=now):
        return request_history.records_for_jobs(who, ["mj_1", "mj_1_part", "mj_unknown"], after=after, now=at, path=media)

    assert list(found()) == ["mj_1"]            # the job that was asked for, not one it made on the way
    row = request_history.get_row(found()["mj_1"], path=media)
    assert json.loads(row["parts_json"])["accepted"]["body"] == SONG
    summary = json.loads(row["summary_json"])
    assert (summary["model"], summary["preview"]) == ("a-song-model", "a song about the sea")
    assert found(who="somebody-else") == {}
    assert found(after=now + 1) == {}           # erased up to a later moment
    assert found(at=row["kept_until"]) == {}    # its time is over
    assert request_history.records_for_jobs(person, [], after=0, now=now, path=media) == {}


def test_a_request_with_forget_leaves_no_way_to_its_words(member_db):
    db, media, person = member_db
    _make(db, media, person, body={**SONG, "extensions": {"com.azizam.prompts": {"mode": "forget"}}})
    assert request_history.records_for_jobs(person, ["mj_1"], after=0, now=int(time.time()), path=media) == {}


def test_history_made_before_the_job_column_opens_and_keeps_its_rows(member_db):
    db, media, person = member_db
    _make(db, media, person, body=SONG)
    conn = request_history.connect(media)
    before = conn.execute("SELECT record_id, parts_kept, byte_size FROM kept_requests").fetchall()
    conn.execute("DROP INDEX kept_requests_job")
    conn.execute("ALTER TABLE kept_requests DROP COLUMN job_id")
    conn.commit()
    conn.close()
    assert request_history.records_for_jobs(person, ["mj_1"], after=0, now=int(time.time()), path=media) == {}
    conn = request_history.connect(media)
    assert conn.execute("SELECT record_id, parts_kept, byte_size FROM kept_requests").fetchall() == before
    conn.close()


def test_a_job_made_outside_a_captured_request_is_no_trouble():
    assert request_history_slot.current() is None
    request_history_slot.observe_job("mj_1")


# --------------------------------------------------------------------------------------- the usual time


@pytest.mark.parametrize(("runs", "usual"), [
    ([], None), ([30, 31], None),                       # too few to say
    ([30, 28, 33], 30), ([30, 28, 33, 31, 400], 31),     # one slow run does not change it
    ([10, 12, 60, 65, 200], None),                      # short and long ones: no number is true for most
    ([0, 0, 0], 1),
])
def test_the_usual_time_is_told_only_when_the_runs_agree(runs, usual):
    assert job_times.usual_from_runs(runs) == usual


def test_the_usual_time_comes_from_finished_runs_of_that_workflow_and_is_kept_for_a_while(tmp_path, monkeypatch):
    db = tmp_path / "jobs.db"
    media_jobs.init_db(db)
    clock = {"now": 1000, "look": 0.0}
    monkeypatch.setattr(media_jobs, "_now", lambda: clock["now"])

    def run(workflow: str, seconds: int, *, seen: bool = True, status: str = "succeeded") -> None:
        job = media_jobs.create(media_jobs.MediaJob(intent="audio.generate", workflow=workflow), path=db)
        media_jobs.update_status(job.job_id, "running", path=db)
        clock["now"] += 100                              # in the engine's queue: not a part of the making
        if seen:
            media_jobs.mark_making(job.job_id, path=db)
        clock["now"] += seconds
        media_jobs.update_status(job.job_id, status, path=db)

    times = UsualTimes(lambda: db, clock=lambda: clock["look"])
    for seconds in (40, 44):
        run("audio.generate.song", seconds)
    run("audio.generate.song", 5, status="failed")
    run("audio.generate.song", 5, seen=False)
    run("another", 5)
    assert times.of("song", "audio.generate.song") is None
    run("song", 42)                                      # the same workflow by its short name
    assert times.of("song", "audio.generate.song") is None, "asked a moment ago"
    clock["look"] = KEPT_S
    assert times.of("song", "audio.generate.song") == 42


def test_a_persons_job_list_names_the_kind_from_the_workflow(monkeypatch):
    """A song and a sound are both "audio.generate": only the workflow says which, whatever device or app sent it."""
    monkeypatch.setattr(proxy, "WORKFLOW_SNAPSHOTS", proxy.GATEWAY_REGISTRY_PROVIDER)
    workflows = proxy.GATEWAY_REGISTRY_PROVIDER.current().workflows
    song = next(name for name, entry in workflows.items() if entry.contract.get("capability") == "music")
    view = me_make._client_view({"job_id": "mj_1", "status": "queued", "intent": "audio.generate", "workflow": song},
                                workflow_facts=proxy._workflow_facts)
    assert view["capability"] == "music"
    gone = me_make._client_view({"job_id": "mj_1", "status": "queued", "intent": "audio.generate", "workflow": "gone"},
                                workflow_facts=proxy._workflow_facts)
    assert "capability" not in gone and "typical_seconds" not in gone


@pytest.mark.parametrize(("length", "lengths", "declared", "usual"), [
    (60, 60, 64, 20),        # three runs of this length: what they took, not the workflow's own word
    (60, None, 64, 64),      # only runs from before lengths were kept
    (60, None, None, 20),    # and a workflow that names no time: all its last runs, as before
    (600, 60, 64, 64),       # longer than every run: no guess
    (600, 60, None, None),   # and not the time of the short ones either
    (None, 60, 64, 64),
])
def test_a_job_shows_the_usual_time_of_its_own_length(tmp_path, monkeypatch, length, lengths, declared, usual):
    db = tmp_path / "jobs.db"
    media_jobs.init_db(db)
    clock = {"now": 1000}
    monkeypatch.setattr(media_jobs, "_now", lambda: clock["now"])
    for _run in range(3):
        done = media_jobs.create(media_jobs.MediaJob(intent="audio.generate", workflow="song"), path=db, requested_length_seconds=lengths)
        media_jobs.update_status(done.job_id, "running", path=db)
        media_jobs.mark_making(done.job_id, path=db)
        clock["now"] += 20
        media_jobs.update_status(done.job_id, "succeeded", path=db)
    contract = {} if declared is None else {"typical_seconds": declared}
    monkeypatch.setattr(proxy, "_snapshot_workflow", lambda _workflow: SimpleNamespace(id="song", contract=contract))
    monkeypatch.setattr(proxy, "_USUAL_TIMES", UsualTimes(lambda: db))
    job = {"job_id": "mj_1", "status": "running", "workflow": "song",
           "metadata": {} if length is None else {job_times.REQUESTED_LENGTH_KEY: length}}
    monkeypatch.setattr(media_jobs, "DB_PATH", db)
    assert me_make._client_view(job, workflow_facts=proxy._workflow_facts).get("typical_seconds") == usual
