"""Modes without the web server: the rule, the overlay, the sentence, and the keeper that stops engines once."""
from __future__ import annotations

import asyncio
import time
from datetime import datetime
from types import SimpleNamespace

import pytest

from gateway import (
    admin_store, availability, config_fold, engine_modes, engine_work, lifecycle_drivers, media_jobs, workflow_runtime_types,
)
from gateway import config_layers as layers
from gateway.admin_api import AdminContext
from gateway.engine_lifecycle import EngineLifecycle
from gateway.engine_modes import CurrentMode, ModeKeeper, Running

MODE = {"name": "Training", "engines": ["one", "two"], "reason": "Reserved for training"}
OWNER = AdminContext(subject="owner-1", roles=frozenset({"owner"}), actor_id="owner-1")


@pytest.fixture
def store(tmp_path):
    path = tmp_path / "admin.db"
    admin_store.init_db(path)
    return path


def save(path, *, active=None, modes=None):
    active = dict(active) if active else None
    switch_back = active["run_id"] if active and active.pop("switch_back", False) else None
    config_fold.change_engine_modes(path, lambda _document: {"modes": modes or {"training": MODE}, "active": active,
                                                             "switch_back": switch_back}, OWNER,
                                    action="engine_mode.start", target_id="training")


def active(run_id="run-1", **facts):
    return {"mode": "training", "run_id": run_id, "started_at": int(time.time()), "ends_at": None, **facts}


def running(engines=("one", "two"), reason="Reserved for training", **facts):
    facts = {"kinds": {"one": ("chat",)}, **facts}
    return Running("training", "Training", reason, tuple(engines), "run-1", int(time.time()), **facts)


# -- the owner's data ---------------------------------------------------------------------------------------------------


def test_no_mode_runs_until_the_owner_starts_one(store):
    assert CurrentMode(lambda: store).read() is None
    save(store)
    assert CurrentMode(lambda: store).read() is None
    save(store, active=active())
    assert CurrentMode(lambda: store).read().engines == ("one", "two")


def test_the_running_mode_must_exist():
    context: dict = {}
    assert engine_modes.mode_problems({"modes": {"training": MODE}, "active": active()}, context) == []
    (problem,) = engine_modes.mode_problems({"modes": {}, "active": active()}, context)
    assert (problem.code, problem.severity) == ("unknown_mode", layers.INVALID)


def test_a_store_that_cannot_be_read_does_not_hand_the_engines_out(store, monkeypatch):
    save(store, active=active())
    current = CurrentMode(lambda: store)
    assert current.get().mode_id == "training"

    def broken(_path):
        raise OSError("busy")
    monkeypatch.setattr(config_fold, "engine_modes", broken)
    assert current.get().mode_id == "training"


@pytest.mark.parametrize("reason,ending", [
    ("Reserved for training", ": Reserved for training."), ("Reserved for training. ", ": Reserved for training."),
    ("Back soon!", ": Back soon!"), ("", ": Training.")])
def test_the_sentence_says_why_and_since_when(reason, ending):
    sentence = running(reason=reason).sentence
    assert sentence.startswith("Chat has been paused since ") and sentence.endswith(f"{ending} No end time is set.")


def test_a_planned_end_is_said_and_given_to_programs_until_it_has_passed():
    ends_at = int(time.time()) + 2 * 3600
    mark = running(ends_at=ends_at, switch_back=True).mark("one")
    assert mark["reason"].startswith("Chat is paused until about ") and mark["reason"].endswith(": Reserved for training.")
    assert mark["retry_after_seconds"] == 3600
    assert datetime.fromisoformat(mark["resumes_at"]).timestamp() == ends_at and mark["resumes_at"].endswith("Z")
    late = running(ends_at=int(time.time()) - 60, switch_back=True).mark("one")
    assert "resumes_at" not in late and "until" not in late["reason"] and "It was planned to end by " in late["reason"]
    # An engine whose work is not known is still told truly, without a wrong name.
    assert running().mark("two")["reason"].startswith("This has been paused since ")


def test_a_reminder_is_private_to_the_owner():
    reminder = running(ends_at=int(time.time()) + 7200)
    mark = reminder.mark("one")
    assert mark["reason"] == reminder.sentence and mark["reason"].endswith("No end time is set.")
    assert "resumes_at" not in mark and mark["retry_after_seconds"] == 30


def test_a_mode_lies_over_the_owners_marks_and_never_changes_them():
    marks = {"one": {"state": "disabled", "reason": "a private note"}, "three": {"state": "degraded"}}
    laid = engine_modes.overlay(marks, running())
    assert marks == {"one": {"state": "disabled", "reason": "a private note"}, "three": {"state": "degraded"}}
    assert laid["one"] == marks["one"] and laid["three"] == marks["three"]
    assert (laid["two"]["state"], laid["two"]["public"]) == ("maintenance", True)
    assert engine_modes.overlay(marks, None) == marks


# -- what people and apps read --------------------------------------------------------------------------------------------


def _projected(mark):
    evidence = availability.with_holds({"one": {"status": "up"}}, {"one": mark} if mark else {})
    return availability.project_service("one", service_records={"services": {"one": {"enabled": True, "config": {}}}}, evidence=evidence)


def test_status_and_the_catalogs_say_the_same_sentence():
    mode = running(ends_at=int(time.time()) + 7200, switch_back=True)
    held = _projected(mode.mark("one"))
    assert (held.status, held.held, held.message) == ("unavailable", True, mode.sentence)
    said = {"message": mode.sentence, "resumes_at": mode.mark("one")["resumes_at"]}
    assert held.pause == said and said.items() <= held.to_public_dict().items()
    assert said.items() <= availability.not_usable("unavailable", held).items()
    # The model list reads this code; a service row names no composed engine.
    assert held.to_public_dict()["reason_code"] == "unavailable_held"
    back = _projected(None)
    assert (back.held, back.message) == (False, None)


def test_an_ordinary_mark_keeps_the_owners_note_private():
    assert engine_modes.availability_reasons.public_sentence({"state": "maintenance", "reason": "a private note"}) is None


def test_a_cached_hold_is_gone_as_soon_as_the_mode_is():
    cached = availability.with_holds({"one": {"status": "up"}}, {"one": running().mark("one"), "two": running().mark("two")})
    assert availability.with_holds(cached, {}) == {"one": {"status": "up"}}


# -- stopping -------------------------------------------------------------------------------------------------------------


class Engines:
    """The lifecycle layer and the work counters, scripted."""

    def __init__(self, store, names=("one", "two")):
        self.store, self.names = store, dict.fromkeys(names, True)
        self.marks: dict = {}
        self.work = dict.fromkeys(names, 0)
        self.answers = dict.fromkeys(names, ("done", ""))
        self.seen = dict.fromkeys(names, "stopped")
        self.stops: list[str] = []
        self.releases: list[str] = []
        self.release_answers = dict.fromkeys(names, True)
        self.after_stop = lambda: None
        self.before_stop = lambda: None
        self.current = CurrentMode(lambda: store)
        self.told = 0
        self.tell_fails = False

    def keeper(self) -> ModeKeeper:
        return ModeKeeper(current=self.current, path=lambda: self.store, base_marks=lambda: self.marks,
                          engines=lambda: self.names, work=self.work.__getitem__, stop=self.stop, observe=self.observe, release=self.release,
                          changed=self.changed)

    def changed(self):
        if self.tell_fails:
            raise RuntimeError("the settings could not be read")
        self.told += 1

    async def stop(self, engine, wanted):
        self.before_stop()
        if not wanted():
            return SimpleNamespace(result="busy", why="")
        self.stops.append(engine)
        result, why = self.answers[engine]
        if result == "raises":
            raise RuntimeError("the driver broke")
        self.after_stop()
        return SimpleNamespace(result=result, why=why)

    async def release(self, engine):
        assert not self.work[engine]
        self.releases.append(engine)
        answer = self.release_answers[engine]
        if answer == "raises":
            raise RuntimeError("the release failed")
        return answer

    async def observe(self, engine):
        return self.seen[engine]

    def states(self, keeper):
        return {row["id"]: row["state"] for row in keeper.engines_view(self.current.read())}


@pytest.fixture
def engines(store):
    save(store, active=active())
    return Engines(store)


def look(keeper, times=1):
    async def passes():
        for _ in range(times):
            await keeper.look()
    asyncio.run(passes())


def test_an_engine_finishes_its_work_and_is_stopped_once(engines):
    keeper = engines.keeper()
    engines.work["one"] = 2
    look(keeper, 4)
    assert engines.stops == ["two"]
    (one, two) = keeper.engines_view(engines.current.read())
    assert (one["state"], one["work"], two["state"]) == ("finishing", 2, "off")
    assert abs(two["at"] - time.time()) < 5
    engines.work["one"] = 0
    look(keeper, 6)
    assert sorted(engines.stops) == ["one", "two"]
    assert engines.states(keeper) == {"one": "off", "two": "off"}


def test_a_short_gap_between_two_steps_of_one_job_is_not_the_end_of_it(engines):
    keeper = engines.keeper()
    for work in (1, 0, 1, 0, 1):
        engines.work["one"] = work
        look(keeper)
    assert "one" not in engines.stops


def test_an_engine_another_program_starts_again_is_shown_and_left_alone(engines):
    keeper = engines.keeper()
    look(keeper, 3)
    engines.seen["one"] = "running"
    look(keeper, 5)
    assert engines.stops.count("one") == 1
    assert engines.states(keeper) == {"one": "running_again", "two": "off"}
    engines.seen["one"] = "stopped"
    look(keeper)
    assert engines.states(keeper)["one"] == "off"


@pytest.mark.parametrize("answer", ["unverified", "raises"])
def test_an_engine_that_will_not_stop_is_tried_three_times_and_said_so(engines, answer):
    engines.answers["one"] = (answer, "The engine still answers.")
    engines.seen["one"] = "running"
    keeper = engines.keeper()
    look(keeper, 12)
    assert engines.stops.count("one") == engine_modes.STOP_TRIES
    row = keeper.engines_view(engines.current.read())[0]
    assert row["state"] == "still_running" and row["why"]


def test_an_engine_azizam_cannot_stop_is_asked_once(engines):
    engines.answers["one"] = ("not_managed", "")
    keeper = engines.keeper()
    engines.work["one"] = 1
    look(keeper, 4)
    assert engines.releases == []
    engines.work["one"] = 0
    look(keeper, 6)
    assert engines.stops.count("one") == 1 and engines.states(keeper)["one"] == "not_managed"
    assert engines.releases == ["one"]
    assert keeper.engines_view(engines.current.read())[0]["memory"] == "given_back"


def test_memory_refusal_is_retried_only_three_times(engines):
    engines.answers["one"] = ("not_managed", "")
    engines.release_answers["one"] = False
    keeper = engines.keeper()
    look(keeper, 2)
    assert engines.states(keeper)["one"] == "releasing_memory"
    look(keeper, 8)
    assert engines.stops.count("one") == 1
    assert engines.releases == ["one"] * engine_modes.STOP_TRIES
    assert keeper.engines_view(engines.current.read())[0]["memory"] == "kept"


def test_memory_release_exception_does_not_end_other_engines(engines):
    engines.answers["one"] = ("not_managed", "")
    engines.release_answers["one"] = "raises"
    keeper = engines.keeper()
    look(keeper, 8)
    assert engines.states(keeper) == {"one": "not_managed", "two": "off"}
    assert engines.releases == ["one"] * engine_modes.STOP_TRIES


def test_memory_release_is_not_asked_for_a_managed_stop(engines):
    keeper = engines.keeper()
    look(keeper, 5)
    assert engines.states(keeper) == {"one": "off", "two": "off"}
    assert not engines.releases


def test_memory_release_is_not_asked_after_going_back_to_normal(engines, store):
    engines.answers["one"] = ("not_managed", "")
    engines.after_stop = lambda: save(store, active=None)
    keeper = engines.keeper()
    look(keeper, 3)
    assert not engines.releases


def test_memory_release_results_survive_restart_in_the_same_mode(engines):
    engines.answers["one"] = ("not_managed", "")
    keeper = engines.keeper()
    look(keeper, 4)
    after = engines.keeper()
    look(after, 4)
    assert engines.releases == ["one"]
    assert after.engines_view(engines.current.read())[0]["memory"] == "given_back"


def test_memory_retry_count_survives_restart(engines):
    engines.answers["one"] = ("not_managed", "")
    engines.release_answers["one"] = False
    keeper = engines.keeper()
    look(keeper, 2)
    assert engines.releases == ["one"]
    after = engines.keeper()
    look(after, 8)
    assert engines.releases == ["one"] * engine_modes.STOP_TRIES
    assert engines.stops.count("one") == 1
    assert after.engines_view(engines.current.read())[0]["memory"] == "kept"


def test_work_that_arrives_at_the_last_moment_is_waited_for(engines):
    engines.answers["one"] = ("busy", "It is answering a request.")
    keeper = engines.keeper()
    look(keeper, 2)
    assert engines.states(keeper)["one"] == "finishing"
    engines.answers["one"] = ("done", "")
    look(keeper, 3)
    assert engines.states(keeper)["one"] == "off"


def test_a_restart_in_the_middle_of_a_mode_goes_on_and_stops_nothing_twice(engines):
    engines.work["one"] = 1
    look(engines.keeper(), 3)
    assert engines.stops == ["two"]
    after = engines.keeper()  # a new process
    look(after)
    assert engines.states(after)["two"] == "off"
    engines.work["one"] = 0
    look(after, 4)
    assert engines.stops == ["two", "one"]


def test_starting_the_mode_again_later_stops_the_engines_again(engines, store):
    keeper = engines.keeper()
    look(keeper, 3)
    save(store, active=None)
    look(keeper)
    save(store, active=active("run-2"))
    look(keeper, 3)
    assert engines.stops.count("one") == 2


@pytest.mark.parametrize("now", [None, active("run-2")])
def test_a_stop_that_waited_is_dropped_when_the_owner_went_back_to_normal(engines, store, now):
    keeper = engines.keeper()
    engines.before_stop = lambda: save(store, active=now)
    look(keeper, 2)
    assert engines.stops == []


# -- a mode that ends itself ----------------------------------------------------------------------------------------------


@pytest.fixture
def clock(monkeypatch):
    now = SimpleNamespace(at=time.time())
    monkeypatch.setattr(engine_modes, "time", SimpleNamespace(time=lambda: now.at))
    return now


def test_a_mode_ends_itself_at_its_time_and_not_before(engines, store, clock):
    ends_at = int(clock.at) + 100
    save(store, active=active(ends_at=ends_at, switch_back=True))
    keeper = engines.keeper()
    clock.at = ends_at - 5
    look(keeper, 3)
    assert engines.current.read() is not None and engines.stops == ["one", "two"]
    assert asyncio.run(keeper.look()) == 5  # the next look is at the end time, not a whole pause later
    clock.at = ends_at
    look(keeper)
    assert engines.current.read() is None and engines.told == 1
    look(keeper, 2)
    assert engines.told == 1 and engines.stops == ["one", "two"]
    assert [entry["actor_kind"] for entry in admin_store.list_audit(path=store, action_prefix="engine_mode.normal")] == ["system"]


def test_a_reminder_ends_nothing(engines, store, clock):
    save(store, active=active(ends_at=int(clock.at) + 1))
    clock.at += 3600
    look(engines.keeper(), 3)
    assert engines.current.read().ends_at is not None and engines.told == 0


def test_a_mode_whose_time_came_while_the_gateway_was_off_ends_before_it_stops_anything(engines, store, clock):
    save(store, active=active(ends_at=int(clock.at) + 1, switch_back=True))
    clock.at += 3600
    look(engines.keeper(), 3)
    assert engines.current.read() is None and engines.stops == []


@pytest.mark.parametrize("now_stored", [
    {"ends_at": 3600, "switch_back": True},  # a later time
    {"ends_at": 0},  # only a reminder now
    {"ends_at": 0, "switch_back": True, "run_id": "run-2"}])  # another start
def test_what_the_owner_changed_at_the_last_moment_stays(engines, store, clock, monkeypatch, now_stored):
    ends_at = int(clock.at)
    save(store, active=active(ends_at=ends_at, switch_back=True))
    change, moved = config_fold.change_engine_modes, []

    def owner_first(*args, **kwargs):
        if not moved:
            moved.append(True)
            save(store, active=active(**{**now_stored, "ends_at": ends_at + now_stored["ends_at"]}))
        return change(*args, **kwargs)
    keeper = engines.keeper()
    monkeypatch.setattr(config_fold, "change_engine_modes", owner_first)
    keeper._end(engines.current.read())
    assert engines.current.read().run_id == now_stored.get("run_id", "run-1") and engines.told == 0


def test_no_engine_is_stopped_once_the_time_has_come(engines, store, clock):
    ends_at = int(clock.at) + 10
    save(store, active=active(ends_at=ends_at, switch_back=True))

    def time_passes():
        clock.at = ends_at
    engines.before_stop = time_passes
    look(engines.keeper(), 3)
    assert engines.stops == []


def test_a_release_that_does_not_know_the_switch_back_keeps_the_mode_as_a_reminder(store):
    save(store, active=active(ends_at=int(time.time()) + 100, switch_back=True))
    document = config_fold.engine_modes(store).effective
    assert set(document["active"]) == {"mode", "run_id", "started_at", "ends_at"} and document["switch_back"] == "run-1"


@pytest.mark.parametrize("broken", ["save", "tell"])
def test_an_end_that_fails_once_is_tried_again(engines, store, clock, monkeypatch, broken):
    save(store, active=active(ends_at=int(clock.at), switch_back=True))
    keeper = engines.keeper()
    with monkeypatch.context() as patch:
        if broken == "save":
            patch.setattr(config_fold, "change_engine_modes", lambda *_a, **_k: 1 / 0)
        engines.tell_fails = broken == "tell"
        with pytest.raises((ZeroDivisionError, RuntimeError)):
            look(keeper)
    engines.tell_fails = False
    look(keeper)
    assert engines.current.read() is None and engines.told == 1


def test_nothing_is_stopped_while_the_mode_cannot_be_read(engines, monkeypatch):
    keeper = engines.keeper()
    real = config_fold.engine_modes

    def broken(_path):
        raise OSError("busy")
    engines.before_stop = lambda: monkeypatch.setattr(config_fold, "engine_modes", broken)
    look(keeper, 2)
    assert engines.stops == []
    monkeypatch.setattr(config_fold, "engine_modes", real)
    engines.before_stop = lambda: None
    look(keeper, 2)
    assert sorted(engines.stops) == ["one", "two"]


def test_an_engine_that_is_already_out_of_use_or_gone_is_left_alone(engines):
    engines.marks["one"] = {"state": "disabled"}
    del engines.names["two"]
    keeper = engines.keeper()
    look(keeper, 4)
    assert engines.stops == [] and engines.states(keeper) == {"one": "already_off", "two": "missing"}


def test_one_bad_look_does_not_end_the_follow_up(engines, monkeypatch):
    monkeypatch.setattr(engine_modes, "BUSY_S", 0.001)
    keeper, real, failures = engines.keeper(), engines.current.read, [OSError("busy")]

    def read():
        if failures:
            raise failures.pop()
        return real()
    monkeypatch.setattr(engines.current, "read", read)

    async def follow():
        task = asyncio.create_task(keeper.run())
        for _ in range(500):
            if len(engines.stops) == 2:
                break
            await asyncio.sleep(0.005)
        task.cancel()
    asyncio.run(follow())
    assert sorted(engines.stops) == ["one", "two"]


# -- what counts as work ----------------------------------------------------------------------------------------------------


def test_a_request_counts_from_the_check_that_let_it_through_until_its_answer_is_sent():
    async def one():
        with engine_work.request():
            assert engine_work.open_requests("one") == 0
            engine_work.allowed("one")
            assert (engine_work.open_requests("one"), engine_work.was_allowed("one")) == (1, True)
            assert not engine_work.was_allowed("two")
        assert (engine_work.open_requests("one"), engine_work.was_allowed("one")) == (0, False)
    asyncio.run(one())


def test_a_job_worker_that_was_let_through_keeps_its_engine_and_another_does_not():
    async def worker(ask):
        if ask:
            engine_work.allowed("one")
        await asyncio.sleep(0)
        return engine_work.was_allowed("one")

    async def both():
        return await asyncio.gather(asyncio.create_task(worker(True)), asyncio.create_task(worker(False)))
    assert asyncio.run(both()) == [True, False]


def test_running_jobs_are_counted_by_their_engine(tmp_path):
    path = tmp_path / "media_jobs.db"
    media_jobs.init_db(path)
    for number, (backend, status) in enumerate([("one", "running"), ("one", "queued"), ("two", "running")]):
        job = media_jobs.create(media_jobs.MediaJob(intent="image.generate", backend=backend, request_id=f"r{number}"), path=path)
        if status == "running":
            media_jobs.update_status(job.job_id, media_jobs.STATUS_RUNNING, path=path)
    assert (media_jobs.running_on("one", path=path), media_jobs.running_on("two", path=path)) == (1, 1)


def test_an_engine_a_mode_keeps_out_of_use_is_not_started_by_hand(monkeypatch):
    started = []

    class Driver:
        owns_process = True

        async def ensure_ready(self, *_a, **_kw):
            started.append("one")
            return True

        async def status(self, _svc):
            return lifecycle_drivers.ProcessState.STOPPED
    monkeypatch.setattr("gateway.engine_lifecycle.driver_for_service", lambda *_a, **_kw: Driver())
    lifecycle = EngineLifecycle(backends=lambda: {"one": {}}, in_flight=lambda _id: 0, commands_allowed=lambda: True,
                                kept_off=lambda _id: "Training")
    for action in ("start", "restart"):
        answer = asyncio.run(lifecycle.apply("one", action))
        assert answer.result == "refused" and "Training" in answer.why
    assert started == []


def test_a_stop_asks_again_after_it_waited_for_the_engine(monkeypatch):
    stopped = []

    class Driver:
        owns_process = True

        async def stop_async(self, _svc):
            stopped.append("one")

        async def status(self, _svc):
            return lifecycle_drivers.ProcessState.RUNNING
    monkeypatch.setattr("gateway.engine_lifecycle.driver_for_service", lambda *_a, **_kw: Driver())

    async def stop_while(wanted_after_the_wait):
        lock, wanted = asyncio.Lock(), [True]
        lifecycle = EngineLifecycle(backends=lambda: {"one": {}}, in_flight=lambda _id: 0, lock_for=lambda _id: lock)
        async with lock:
            stop = asyncio.create_task(lifecycle.apply("one", "stop", wanted=lambda: wanted[0]))
            await asyncio.sleep(0.01)
            wanted[0] = wanted_after_the_wait
        return await stop
    assert asyncio.run(stop_while(False)).result == "busy" and stopped == []
    asyncio.run(stop_while(True))
    assert stopped == ["one"]


def test_a_held_binding_is_a_service_reason():
    assert {workflow_runtime_types.SERVICE_NOT_ADMITTING} <= workflow_runtime_types.SERVICE_REASONS


def test_stopping_an_engine_for_a_mode_is_not_shown_as_a_model_swap():
    import threading
    from types import SimpleNamespace

    import status_endpoint

    locks = {name: threading.Lock() for name in ("chat-a", "chat-b")}
    for lock in locks.values():
        lock.acquire()
    on = running()
    kept = on.engines[0]
    locks[kept] = locks.pop("chat-a")
    shown = status_endpoint._swap_state(SimpleNamespace(
        _service_swap_locks=locks, CURRENT_MODE=SimpleNamespace(known=lambda: on)))
    assert shown["swap_in_progress"] == ["chat-b"]
