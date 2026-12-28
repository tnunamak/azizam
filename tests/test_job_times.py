"""What a job's record says about its time, and when a client is told to ask again."""

import pytest

from gateway import me_make, media_jobs
from gateway.engine_protocol.jobs import _Progress
from gateway.engine_protocol.types import JobState
from gateway.job_times import (
    ENGINE_QUEUE_KEY, MAKING_STARTED_KEY, POLL_MAX_S, POLL_MIN_S, POLL_S, PROGRESS_READING_KEY, ask_again_after_s, public_facts)


@pytest.mark.parametrize(("typical", "started", "now", "wait"), [
    (60, None, 1000, 60),                       # waiting: the whole usual time
    (60, 980, 1000, 40),                        # being made: what is left of it
    (60, 942, 1000, POLL_MIN_S),                # nearly done
    (60, 900, 1000, POLL_S),                    # longer than usual: no estimate left
    (900, 1000, 1000, POLL_MAX_S),
    (60, 1010, 1000, 60),                       # a clock that stepped back
    (None, 990, 1000, POLL_S), (0, 990, 1000, POLL_S), ("60", 990, 1000, POLL_S), (float("nan"), 990, 1000, POLL_S),
])
def test_ask_again_after(typical, started, now, wait):
    assert ask_again_after_s(typical, started, now) == wait


@pytest.mark.parametrize(("status", "began", "finished", "facts"), [
    ("queued", None, None, {"phase": "waiting"}),
    ("running", None, None, {"phase": "waiting"}),          # handed over, but the engine was not seen at work
    ("running", 970, None, {"phase": "making", "making_started_at": 970, "elapsed_seconds": 30}),
    ("running", 1005, None, {"phase": "making", "making_started_at": 1005, "elapsed_seconds": 0}),
    ("succeeded", 900, 950, {"making_started_at": 900, "elapsed_seconds": 50}),
    ("failed", None, 950, {}),
])
def test_only_what_was_seen_is_told(status, began, finished, facts):
    metadata = {} if began is None else {MAKING_STARTED_KEY: began}
    assert public_facts({"status": status, "metadata": metadata, "finished_at": finished}, 1000) == facts


@pytest.fixture
def running(tmp_path, monkeypatch):
    """A job handed over at 1000, its store, and a clock to move."""
    clock = {"now": 1000}
    monkeypatch.setattr(media_jobs, "_now", lambda: clock["now"])
    db = tmp_path / "jobs.db"
    media_jobs.init_db(db)
    job = media_jobs.create(media_jobs.MediaJob(intent="video.generate"), path=db)
    media_jobs.update_status(job.job_id, "running", progress=5, path=db)

    def shown():
        return media_jobs.get(job.job_id, audience="client", path=db)
    return job.job_id, db, clock, shown


def test_a_job_handed_over_shows_no_progress_until_the_engine_says_one(running):
    job_id, db, clock, shown = running
    assert shown()["phase"] == "waiting" and "progress" not in shown() and "elapsed_seconds" not in shown()

    media_jobs.mark_waiting(job_id, 2, path=db)
    assert shown()["queue_position"] == 2

    clock["now"] = 1040
    media_jobs.mark_making(job_id, path=db)
    clock["now"] = 1100
    media_jobs.mark_making(job_id, path=db)                  # the first sighting counts
    media_jobs.mark_waiting(job_id, 1, path=db)              # a late look at the queue says nothing
    now = shown()
    assert (now["phase"], now["making_started_at"], now["elapsed_seconds"], now["queue_position"]) == ("making", 1040, 60, None)
    assert "progress" not in now

    media_jobs.record_reading(job_id, 48, path=db)
    media_jobs.record_reading(job_id, 30, path=db)           # never lower
    assert shown()["progress"] == 48
    media_jobs.update_status(job_id, "succeeded", path=db)
    assert shown()["progress"] == 100 and "phase" not in shown()


def test_protocol_running_and_making_start_are_kept_together(running, monkeypatch):
    job_id, db, clock, shown = running
    monkeypatch.setattr(media_jobs, "DB_PATH", db)
    media_jobs.mark_waiting(job_id, 2, path=db)
    clock["now"] = 1040
    writes = []
    update = media_jobs.update_status

    def observe_write(*args, **kwargs):
        result = update(*args, **kwargs)
        writes.append(media_jobs.get(job_id, audience="internal", path=db)["metadata"])
        return result

    monkeypatch.setattr(media_jobs, "update_status", observe_write)
    _Progress(job_id).observe(JobState.running)
    assert len(writes) == 1
    assert writes[0]["protocol_state"] == "running"
    assert writes[0][MAKING_STARTED_KEY] == 1040
    assert ENGINE_QUEUE_KEY not in writes[0]
    clock["now"] = 1100
    _Progress(job_id).observe(JobState.running)
    assert shown()["making_started_at"] == 1040


def test_the_engines_own_start_corrects_a_later_sighting_but_never_leaves_the_attempt(running):
    job_id, db, clock, shown = running
    clock["now"] = 1060
    media_jobs.mark_making(job_id, path=db)
    media_jobs.mark_making(job_id, 1020.7, path=db)
    assert shown()["making_started_at"] == 1020
    media_jobs.mark_making(job_id, 1050, path=db)            # later than what is known
    assert shown()["making_started_at"] == 1020
    media_jobs.mark_making(job_id, 5, path=db)               # another machine's clock
    assert shown()["making_started_at"] == 1000


def test_a_new_attempt_starts_without_the_last_ones_times(running):
    job_id, db, clock, shown = running
    media_jobs.record_reading(job_id, 60, path=db)
    clock["now"] = 1200
    media_jobs.begin_attempt(job_id, path=db)
    assert shown()["phase"] == "waiting" and "progress" not in shown()
    metadata = media_jobs.get(job_id, audience="internal", path=db)["metadata"]
    assert not {MAKING_STARTED_KEY, PROGRESS_READING_KEY, ENGINE_QUEUE_KEY} & metadata.keys()


def test_an_ended_job_is_left_as_it_is(running):
    job_id, db, clock, shown = running
    media_jobs.update_status(job_id, "failed", error="It stopped.", path=db)
    before = shown()
    media_jobs.mark_making(job_id, path=db)
    media_jobs.mark_waiting(job_id, 1, path=db)
    media_jobs.record_reading(job_id, 50, path=db)
    assert shown() == before


def test_the_fixed_marks_of_the_gateways_own_steps_are_not_shown_as_progress(running):
    job_id, db, _clock, _shown = running
    media_jobs.append_event(job_id, "retry", {"phase": "retrying", "progress": 20}, path=db)
    media_jobs.append_event(job_id, "progress", {"phase": "sampling", "progress": 48}, path=db)
    payloads = [event["payload"] for event in media_jobs.events(job_id, audience="client", path=db)]
    assert payloads == [{"phase": "retrying"}, {"phase": "sampling", "progress": 48}]


def test_a_persons_own_jobs_say_how_long_the_work_usually_takes(running):
    job_id, db, _clock, _shown = running
    job = media_jobs.get(job_id, audience="internal", path=db)
    assert me_make._client_view(job, workflow_facts=lambda _workflow, length: {"typical_seconds": 90})["typical_seconds"] == 90
    assert "typical_seconds" not in me_make._client_view(job, workflow_facts=lambda _workflow, length: {})
