"""The run core, the job service and the request spool (CODE_TO_DATA_S4_S8 sections 5 and 7; builder C).

Every test goes through ``WorkflowRunCore`` / ``WorkflowJobService`` over a real job store, with a fake port whose engine
counter proves "no engine call". The four contract tests of section 7.2 are the first block.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import sys
import threading
from dataclasses import dataclass, replace
from pathlib import Path
from types import MappingProxyType
from typing import Any

import pytest

from gateway import adapter_choices, generated_defaults, job_times, media_jobs, request_source, result_bundle
from gateway.job_envelope import build_job_envelope
from gateway.ownership import stored_owner_key
from gateway.public_failure import PublicFailure
from gateway.request_spool import FileRequestSpool, JobSpool
from gateway.result_bundle import Reader, ResultLimits
from gateway.workflow_kernel import run_identity
from gateway.workflow_run import (
    AdapterIdentity, BindingAvailability, RetryPolicy, RunContext, WorkflowJobService, WorkflowRunCore,
    queued_jobs_without_v2_envelope, retry_policy,
)
from gateway.workflow_runtime_types import (
    ExecutionProfile, JobNotFound, MediaAccept, MediaRef, ResultUnavailable, RunJobView, RunRefused, RunRequest,
)
from tests.workflow_runtime_fakes import FACTS, FakeSnapshot, entry


def test_workflow_scheduling_release_defaults():
    from gateway import workflow_run as runtime

    assert runtime.CLAIM_LEASE_S == 120.0
    assert runtime.CLAIM_WAIT_S == 2.0
    assert runtime.CLAIM_POLL_S == 0.05
    assert runtime.SUBMIT_POLL_S == 0.02
    assert runtime.RETRY_AFTER_S == 2
    assert runtime.RETRY_MAX_ATTEMPTS == 3
    assert runtime.RETRY_BASE_S == 5.0
    assert runtime.RETRY_MAX_S == 30.0
    assert runtime.GPU_WAIT_S == 1800.0
    assert runtime.retry_policy({}) == RetryPolicy(3, 5.0, 30.0, 1800.0)


def test_workflow_scheduling_reads_changed_release_data(tmp_path):
    from gateway import workflow_run as runtime

    altered = tmp_path / "workflow_scheduling.yml"
    altered.write_text(runtime._WORKFLOW_SCHEDULING_PATH.read_text(encoding="utf-8").replace(
        "claim_wait_s: 2.0", "claim_wait_s: 4.5"
    ), encoding="utf-8")
    assert runtime._load_workflow_scheduling(altered)["claim_wait_s"] == 4.5


def test_the_runtime_module_takes_its_scheduling_values_from_the_data_file(tmp_path, monkeypatch):
    """A copy of the module beside a changed data file exposes the changed values, so no value is a code constant."""
    import importlib.util
    from pathlib import Path

    from gateway import workflow_run as runtime

    root = Path(runtime.__file__).resolve().parents[1]
    (tmp_path / "gateway").mkdir()
    (tmp_path / "registry").mkdir()
    (tmp_path / "gateway" / "workflow_run.py").write_text((root / "gateway" / "workflow_run.py").read_text(encoding="utf-8"), encoding="utf-8")
    data = (root / "registry" / "workflow_scheduling.yml").read_text(encoding="utf-8")
    for old, new in (("claim_wait_s: 2.0", "claim_wait_s: 4.5"), ("retry_max_attempts: 3", "retry_max_attempts: 7"),
                     ("gpu_wait_s: 1800.0", "gpu_wait_s: 900.0")):
        assert old in data
        data = data.replace(old, new)
    (tmp_path / "registry" / "workflow_scheduling.yml").write_text(data, encoding="utf-8")
    spec = importlib.util.spec_from_file_location("workflow_run_copy", tmp_path / "gateway" / "workflow_run.py")
    copy = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, copy)  # dataclasses look the module up while the class is built
    spec.loader.exec_module(copy)
    assert copy.CLAIM_WAIT_S == 4.5
    assert copy.retry_policy({}).max_attempts == 7
    assert copy.retry_policy({}).gpu_wait_s == 900.0


@pytest.mark.parametrize("replacement", ["", "claim_wait_s: true", "claim_wait_s: -1"])
def test_workflow_scheduling_rejects_missing_wrong_or_out_of_range_row(tmp_path, replacement):
    from gateway import workflow_run as runtime

    altered = tmp_path / "workflow_scheduling.yml"
    altered.write_text(runtime._WORKFLOW_SCHEDULING_PATH.read_text(encoding="utf-8").replace(
        "claim_wait_s: 2.0", replacement
    ), encoding="utf-8")
    with pytest.raises(ValueError, match=r"workflow_scheduling\.yml: claim_wait_s"):
        runtime._load_workflow_scheduling(altered)


@pytest.mark.parametrize("value", [2.5, float("inf"), float("nan"), True, 0, 1025, 10**400])
def test_retry_policy_rejects_invalid_attempt_counts(value):
    assert retry_policy({"retry": {"max_attempts": value}}) == RetryPolicy()


@pytest.mark.parametrize("name", ["base_s", "max_s", "gpu_wait_s"])
@pytest.mark.parametrize("value", [float("inf"), float("nan"), -1, False, 10**400])
def test_retry_policy_rejects_invalid_durations(name, value):
    assert retry_policy({"retry": {name: value}}) == RetryPolicy()


def test_retry_policy_keeps_whole_attempts_and_finite_fractional_durations():
    binding = {"retry": {"max_attempts": 4.0, "base_s": 0.25, "max_s": 1.5, "gpu_wait_s": 0}}
    assert retry_policy(binding) == RetryPolicy(max_attempts=4, base_s=0.25, max_s=1.5, gpu_wait_s=0.0)
    assert retry_policy({"retry": {"max_attempts": 1024}}).max_attempts == 1024


CONTRACT = {
    "schema_version": 2, "id": "demo.run", "version": "1", "intent": "demo.make",
    "inputs": {"prompt": {"type": "string", "required": True},
               "seed": {"type": "integer", "minimum": 0, "maximum": 1000,
                        "generate": {"generator": "random_integer", "minimum": 0, "maximum": 1000}},
               "photo": {"type": "asset", "accepts": ["image/png"]}},
    "outputs": {"result": {"media_type": "application/json"}},
    "bindings": {"fake": {}, "other": {}},
}


@dataclass(frozen=True)
class Caller:
    scope: str = "app-1"
    person: str = "person-1"
    owner: bool = False
    gone: bool = False


class Provider:
    def __init__(self, snap: FakeSnapshot) -> None:
        self.snap = snap

    def current(self) -> FakeSnapshot:
        return self.snap


class Projections:
    """A test double of I3: the two functions the core calls, over the entry's bindings."""

    def entry_problems(self, e, available, *, binding_key=None):
        if e.facts is None:
            return ("needs_policy",)
        key = binding_key or next(iter(e.bindings))
        if key not in e.bindings:
            return ("binding_unknown",)
        problem = available.binding_problem(e.bindings[key])
        return (problem,) if problem else ()

    def binding_problems(self, binding, available):
        problem = available.binding_problem(binding)
        return (problem,) if problem else ()

    def execution_profile(self, e, binding_key, *, limits):
        return ExecutionProfile(adapter_id=binding_key, adapter_facet="", resource_class="fake-class",
                                accepts={"photo": MediaAccept(("image/png",), max_bytes=1000, min_items=0, max_items=1)})


class Port:
    """The main-module side, in memory. ``engine_calls`` counts every call that would reach an engine."""

    def __init__(self, db: Path) -> None:
        self.db = db
        self.blocked: list[str] = []
        self.problem: str | None = None
        self.refusal: RunRefused | None = None
        self.target: RunRefused | None = None
        self.dispatch_denied: str | None = None
        self.caller_gone = False
        self.scheduled: list[str] = []
        self.schedule_error: Exception | None = None
        self.payloads: dict[str, dict] = {}
        self.engine_calls = 0
        self.resume = True
        self.ran: list[RunContext] = []
        self.available = BindingAvailability(lambda binding: self.problem)

    def owner_scope(self, caller): return caller.scope
    def maker(self, caller): return caller.person
    def is_owner(self, caller): return caller.owner
    def audience(self, caller): return "client"
    def reader(self, caller): return Reader(stored_owner_key("hash-1", app_id=caller.scope), caller.person)
    def can_read(self, job, caller): return job.get("app_id") == caller.scope
    def can_cancel(self, job, caller): return self.can_read(job, caller) and (caller.owner or True)
    def job_owner(self, caller): return "hash-1", caller.scope, "key-1"
    def target_refusal(self, e, caller): return self.target
    def input_refusal(self, e, inputs): return None
    def dispatch_target_problem(self, e, caller): return self.dispatch_denied
    def result_limits(self): return ResultLimits()
    def resume_on_start(self): return self.resume

    def admission_refusal(self, resource_class, caller, *, count_queue): return self.refusal

    def adapter_identity(self, e, binding_key, binding):
        return AdapterIdentity("proto", 1, "adapter", 1, "svc", "http://engine.test:1")

    def template_bytes(self, binding): return b"{}"
    def caller_payload(self, caller): return {"scope": caller.scope, "person": caller.person}
    def save_payload(self, job_id, payload, caller): self.payloads[job_id] = dict(payload)
    def load_payload(self, job_id): return self.payloads.get(job_id)
    def drop_payload(self, job_id): self.payloads.pop(job_id, None)

    def caller_from_payload(self, payload):
        return None if self.caller_gone else Caller(payload["auth"]["scope"], payload["auth"]["person"])

    def schedule(self, job_id):
        if self.schedule_error is not None:
            raise self.schedule_error
        self.scheduled.append(job_id)

    async def run_adapter(self, ctx):
        self.engine_calls += 1
        self.ran.append(ctx)
        limits = ResultLimits()
        result_bundle.complete_job(
            ctx.job_id, lambda conn, attempt: result_bundle.stage_json_in(
                conn, ctx.job_id, attempt, "result", b'{"ok": true}', limits=limits),
            limits=limits, path=self.db)

    def read_asset(self, asset_id, caller): return b"asset-bytes" if asset_id == "asset-1" else None


async def _no_wait(seconds: float) -> None:
    """A retry between two attempts waits for no one in a test."""


def make_core(db: Path, tmp_path: Path, snap: FakeSnapshot, port: Port | None = None, **kwargs):
    kwargs.setdefault("sleep", _no_wait)
    port = port or Port(db)
    draws: list[int] = []

    def generate(inputs, given, **kw):
        draws.append(1)
        return generated_defaults.resolve_generated(inputs, given, source=lambda low, high: 7, **kw)

    core = WorkflowRunCore(snapshots=Provider(snap), projections=Projections(), port=port, spool=JobSpool(tmp_path),
                           path=db, generate=generate, **kwargs)
    return core, port, draws


def snapshot(**kw) -> FakeSnapshot:
    return FakeSnapshot(1, MappingProxyType({"demo.run": entry(CONTRACT, **kw)}))


@pytest.fixture
def db(tmp_path: Path) -> Path:
    path = tmp_path / "media_jobs.db"
    media_jobs.init_db(path)
    return path


def request(**kw) -> RunRequest:
    base = dict(workflow_id="demo.run", inputs={"prompt": "hello"}, idempotency_key="key-1")
    return RunRequest(**{**base, **kw})


def run(coro):
    with request_source.acting_as(app_id="app-1", person_id="person-1"):
        return asyncio.run(coro)


def job_rows(db: Path) -> list[tuple]:
    with sqlite3.connect(db) as conn:
        return conn.execute("SELECT job_id, status FROM media_jobs").fetchall()


def claim_rows(db: Path) -> list[tuple]:
    with sqlite3.connect(db) as conn:
        return conn.execute("SELECT idem_key, holder, job_id FROM workflow_run_claim").fetchall()


# -------------------------------------------------------------------------------- contract tests (section 7.2)


def test_two_real_submits_racing_on_one_key_make_one_job_and_one_draw(db, tmp_path):
    core, port, draws = make_core(db, tmp_path, snapshot())

    async def both():
        return await asyncio.gather(core.submit_run(request(), Caller(), snapshot=core._snapshots.current()),
                                    core.submit_run(request(), Caller(), snapshot=core._snapshots.current()))

    first, second = run(both())
    assert isinstance(first, RunJobView) and isinstance(second, RunJobView)
    assert first.job_id == second.job_id
    assert sorted([first.disposition, second.disposition]) == ["new", "replay"]
    assert len(job_rows(db)) == 1 and len(draws) == 1
    assert port.scheduled == [first.job_id]


def test_a_holder_paused_past_the_lease_is_taken_over_and_its_create_draws_nothing(db):
    claim = dict(owner_scope="app-1", maker="person-1", key="key-1", identity="id-1", lease_s=0.2, path=db)
    fence_a = media_jobs.RunClaimFence("app-1", "person-1", "key-1", "holder-a")
    assert media_jobs.claim_run_key(holder="holder-a", now=100.0, **claim).outcome == "held"
    assert media_jobs.claim_run_key(holder="holder-b", now=100.1, **claim).outcome == "busy"     # inside the lease
    assert media_jobs.claim_run_key(holder="holder-b", now=101.0, **claim).outcome == "held"     # taken over
    drawn: list[str] = []
    with pytest.raises(media_jobs.ClaimLost):
        media_jobs.create(media_jobs.MediaJob(intent="workflow.run"), path=db, claim=fence_a,
                          prepare=lambda record: drawn.append("draw"))
    assert drawn == [] and job_rows(db) == []
    assert claim_rows(db) == [("key-1", "holder-b", None)]


def test_a_holder_that_lost_its_claim_through_the_core_creates_nothing_and_answers_the_new_holders_job(db, tmp_path):
    snap = snapshot()
    core, port, draws = make_core(db, tmp_path, snap, claim_lease_s=0.0, claim_wait_s=0.0)
    seen = {}

    async def scenario():
        # Holder A is inside ``_decide_and_create`` when holder B takes the key over and creates the job.
        original = core._decide_and_create

        async def paused(req, caller, snapshot_, fence):
            seen["fence"] = fence
            other = WorkflowRunCore(snapshots=core._snapshots, projections=Projections(), port=port, spool=JobSpool(tmp_path),
                                    path=db, generate=core._generate, claim_lease_s=0.0, claim_wait_s=0.0)
            await asyncio.sleep(0.01)
            seen["b"] = await other.submit_run(request(), Caller(), snapshot=snap)
            return await original(req, caller, snapshot_, fence)

        core._decide_and_create = paused
        return await core.submit_run(request(), Caller(), snapshot=snap)

    answer = run(scenario())
    assert isinstance(answer, RunJobView) and answer.disposition == "replay"
    assert answer.job_id == seen["b"].job_id
    assert len(job_rows(db)) == 1 and len(draws) == 1


def test_that_holders_release_leaves_the_new_holders_claim(db, tmp_path):
    media_jobs.claim_run_key(owner_scope="s", maker="m", key="k", identity="i", holder="old", lease_s=1, now=0.0, path=db)
    media_jobs.claim_run_key(owner_scope="s", maker="m", key="k", identity="i", holder="new", lease_s=1, now=5.0, path=db)
    assert media_jobs.release_run_claim(media_jobs.RunClaimFence("s", "m", "k", "old"), path=db) is False
    assert claim_rows(db) == [("k", "new", None)]
    assert media_jobs.release_run_claim(media_jobs.RunClaimFence("s", "m", "k", "new"), path=db) is True
    assert claim_rows(db) == []


def test_a_scheduling_error_after_commit_keeps_the_job_and_the_claim_and_a_retry_replays(db, tmp_path):
    core, port, draws = make_core(db, tmp_path, snapshot())
    port.schedule_error = RuntimeError("scheduler down")
    first = run(core.submit_run(request(), Caller(), snapshot=core._snapshots.current()))
    assert isinstance(first, RunJobView) and first.disposition == "new" and first.status == "queued"
    assert len(job_rows(db)) == 1 and claim_rows(db)[0][2] == first.job_id
    port.schedule_error = None
    retry = run(core.submit_run(request(), Caller(), snapshot=core._snapshots.current()))
    assert retry.disposition == "replay" and retry.job_id == first.job_id
    assert len(draws) == 1 and len(job_rows(db)) == 1
    report = core.recover_runs(0)
    assert report.counts == {"resume": 1} and port.scheduled == [first.job_id]


# ------------------------------------------------------------------------------------------------ submit order


def test_the_same_key_with_another_request_is_a_conflict_and_the_same_request_replays_without_checks(db, tmp_path):
    snap = snapshot()
    core, port, draws = make_core(db, tmp_path, snap)
    first = run(core.submit_run(request(), Caller(), snapshot=snap))
    other = run(core.submit_run(request(inputs={"prompt": "different"}), Caller(), snapshot=snap))
    assert isinstance(other, RunRefused) and (other.http_status, other.code) == (409, "idempotency_conflict")
    # The workflow is disabled and the port would refuse: a replay is still the job, with nothing drawn or checked.
    disabled = FakeSnapshot(2, MappingProxyType({"demo.run": entry(CONTRACT, state="disabled")}))
    port.refusal = RunRefused(503, "busy", "busy")
    again = run(core.submit_run(request(), Caller(), snapshot=disabled))
    assert again.disposition == "replay" and again.job_id == first.job_id and len(draws) == 1


def test_a_second_request_while_the_first_is_undecided_answers_in_progress(db, tmp_path):
    media_jobs.claim_run_key(owner_scope="app-1", maker="person-1", key="key-1", identity="x", holder="other",
                             lease_s=1000, path=db)
    core, port, draws = make_core(db, tmp_path, snapshot(), claim_wait_s=0.1)
    media_jobs_identity = run_identity("app-1", "person-1", request())
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE workflow_run_claim SET identity=?", (media_jobs_identity,))
    answer = run(core.submit_run(request(), Caller(), snapshot=core._snapshots.current()))
    assert isinstance(answer, RunRefused) and (answer.http_status, answer.code) == (409, "idempotency_in_progress")
    assert answer.retry_after_s and draws == [] and len(job_rows(db)) == 0


@pytest.mark.parametrize("make,status,code", [
    (lambda: dict(snap=FakeSnapshot(1, MappingProxyType({}))), 404, "workflow_not_found"),
    (lambda: dict(snap=snapshot(state="disabled")), 409, "workflow_disabled"),
    (lambda: dict(snap=snapshot(published=False)), 404, "workflow_not_found"),
    (lambda: dict(snap=snapshot(facts=None)), 409, "needs_policy"),
    (lambda: dict(snap=snapshot(), req=request(binding_key="nope")), 422, "binding_unknown"),
    (lambda: dict(snap=snapshot(), problem="adapter_missing"), 503, "adapter_missing"),
    (lambda: dict(snap=snapshot(), target=RunRefused(403, "policy_denied", "no")), 403, "policy_denied"),
    (lambda: dict(snap=snapshot(), refusal=RunRefused(503, "queue_full", "full")), 503, "queue_full"),
])
def test_a_refusal_is_a_run_refused_and_releases_the_claim(db, tmp_path, make, status, code):
    spec = make()
    core, port, draws = make_core(db, tmp_path, spec["snap"])
    port.problem, port.target, port.refusal = spec.get("problem"), spec.get("target"), spec.get("refusal")
    answer = run(core.submit_run(spec.get("req") or request(), Caller(), snapshot=spec["snap"]))
    assert isinstance(answer, RunRefused) and (answer.http_status, answer.code) == (status, code)
    assert claim_rows(db) == [] and job_rows(db) == [] and draws == [] and port.scheduled == []


def test_every_input_and_media_problem_is_reported_at_once(db, tmp_path):
    core, port, _ = make_core(db, tmp_path, snapshot())
    photo = MediaRef("sha256:" + "a" * 64, "audio/wav", 5000, spool_key="x-y")
    answer = run(core.submit_run(
        request(inputs={"seed": "not-an-int", "stray": 1}, media={"photo": (photo,)}), Caller(),
        snapshot=core._snapshots.current()))
    assert isinstance(answer, RunRefused) and (answer.http_status, answer.code) == (422, "invalid_inputs")
    codes = {(p.path, p.code) for p in answer.problems}
    assert (("inputs", "prompt"), "required_missing") in codes
    assert (("inputs", "stray"), "input_unknown") in codes
    assert (("media", "photo", 0), "media_type") in codes and (("media", "photo", 0), "media_size") in codes
    assert claim_rows(db) == [] and job_rows(db) == []


def test_a_new_job_pins_its_definitions_and_records_the_registry_facts(db, tmp_path):
    snap = snapshot(revision=4, incarnation="inc-9")
    core, port, draws = make_core(db, tmp_path, snap)
    view = run(core.submit_run(request(binding_key="other"), Caller(), snapshot=snap))
    assert (view.status, view.disposition, view.workflow_id) == ("queued", "new", "demo.run")
    assert (view.record_revision, view.binding_key) == (4, "other")
    job = media_jobs.get(view.job_id, audience="internal", path=db)
    assert job["intent"] == "workflow.run" and job["metadata"]["resource_class"] == "fake-class"
    with sqlite3.connect(db) as conn:
        stored = json.loads(conn.execute("SELECT envelope_json FROM job_envelope WHERE job_id=?", (view.job_id,)).fetchone()[0])
    assert stored["envelope_version"] == 2
    assert stored["source"]["incarnation"] == "inc-9" and stored["source"]["binding_key"] == "other"
    assert stored["generated"]["seed"]["value"] == 7
    assert port.payloads[view.job_id]["body"] == {"inputs": {"prompt": "hello"}}


PNG_HEAD = b"\x89PNG\r\n\x1a\n"


def test_staged_files_are_adopted_by_a_new_job_and_deleted_when_the_job_does_not_commit(db, tmp_path):
    snap = snapshot()
    core, port, _ = make_core(db, tmp_path, snap)

    async def stage_one():
        spool = FileRequestSpool(tmp_path, max_bytes=1000, request_id="req1")

        async def chunks():
            yield PNG_HEAD + b"abcdef"

        ref = await spool.stage("photo", chunks(), filename="a.png", wire_media_type="image/png")
        return spool, ref

    spool, ref = asyncio.run(stage_one())
    view = run(core.submit_run(request(media={"photo": (ref,)}), Caller(), snapshot=snap))
    assert (tmp_path / "jobs" / view.job_id).is_dir()
    adopted = port.payloads[view.job_id]["media"]["photo"][0]
    assert (tmp_path / "jobs" / view.job_id / adopted["spool_key"]).read_bytes() == PNG_HEAD + b"abcdef"
    spool.release()
    assert not (tmp_path / "staging" / "req1").exists()
    assert (tmp_path / "jobs" / view.job_id / adopted["spool_key"]).exists()   # release never touches an adopted file

    # A create that does not commit leaves no job spool and no payload.
    core2, port2, _ = make_core(db, tmp_path, snap)
    spool2, ref2 = asyncio.run(stage_one())
    port2.save_payload = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("disk full"))
    with pytest.raises(RuntimeError):
        run(core2.submit_run(request(idempotency_key="key-2", media={"photo": (ref2,)}), Caller(), snapshot=snap))
    assert len(job_rows(db)) == 1 and claim_rows(db)[0][0] == "key-1"
    assert [p.name for p in (tmp_path / "jobs").iterdir()] == [view.job_id]
    spool2.release()


def test_the_request_spool_refuses_oversize_and_unknown_types_and_keeps_no_bytes(tmp_path):
    spool = FileRequestSpool(tmp_path, max_bytes=10, request_id="r")

    async def chunks(data):
        yield data

    big = asyncio.run(spool.stage("a", chunks(b"x" * 11), filename=None, wire_media_type="image/png"))
    unknown = asyncio.run(spool.stage("a", chunks(b"xx"), filename=None, wire_media_type="image/png"))
    ok = asyncio.run(spool.stage("a", chunks(PNG_HEAD), filename="f", wire_media_type="image/jpeg; charset=x"))
    assert isinstance(big, RunRefused) and big.http_status == 413
    # The type is measured from the bytes: bytes of no known type are the unidentified type whatever the caller says,
    # and a picture is a picture whatever the caller says. The declared type is only kept for the wire.
    assert isinstance(unknown, MediaRef) and unknown.media_type == "application/octet-stream"
    assert unknown.wire_media_type == "image/png"
    assert isinstance(ok, MediaRef) and ok.media_type == "image/png" and ok.size == 8 and ok.digest.startswith("sha256:")
    assert ok.wire_media_type == "image/jpeg; charset=x"
    assert len(list((tmp_path / "staging" / "r").iterdir())) == 2
    spool.release()
    spool.release()
    assert not (tmp_path / "staging" / "r").exists()


# ---------------------------------------------------------------------------------------------------- dispatch


def submitted(db, tmp_path, snap=None, **kw):
    snap = snap or snapshot()
    core, port, draws = make_core(db, tmp_path, snap, **kw)
    view = run(core.submit_run(request(), Caller(), snapshot=snap))
    return core, port, view, snap


def test_a_job_that_waits_when_its_engine_goes_out_of_use_ends_with_the_owners_sentence(db, tmp_path):
    core, port, view, _snap = submitted(db, tmp_path)
    port.problem = "service_not_admitting"
    port.available = BindingAvailability(lambda binding: port.problem, held=lambda binding: "Kept off since 21:40: training.")
    run(core.execute_run(view.job_id))
    done = WorkflowJobService(port=port, path=db).get(view.job_id, Caller())
    assert (done.status, port.engine_calls) == ("failed", 0)
    assert media_jobs.get(view.job_id, path=db)["error"] == "Kept off since 21:40: training."


def test_a_queued_job_runs_from_its_pin_and_succeeds_with_references_only(db, tmp_path):
    core, port, view, snap = submitted(db, tmp_path)
    # The live workflow changes after accept: the run uses what the job pinned.
    core._snapshots.snap = FakeSnapshot(2, MappingProxyType({"demo.run": entry({**CONTRACT, "inputs": {}}, revision=2)}))
    run(core.execute_run(view.job_id))
    assert port.engine_calls == 1
    ctx = port.ran[0]
    assert "prompt" in ctx.pin.contract["inputs"] and ctx.inputs == {"prompt": "hello"} and ctx.generated == {"seed": 7}
    done = WorkflowJobService(port=port, path=db).get(view.job_id, Caller())
    assert done.status == "succeeded" and done.results[0].output == "result"
    assert not hasattr(done.results[0], "value")
    assert view.job_id not in port.payloads        # the execution payload ends with the job


@pytest.mark.parametrize("change,code", [
    (lambda core, port: setattr(port, "caller_gone", True), "caller_unavailable"),
    (lambda core, port: setattr(core._snapshots, "snap", FakeSnapshot(2, MappingProxyType({}))), "workflow_deleted"),
    (lambda core, port: setattr(core._snapshots, "snap", FakeSnapshot(2, MappingProxyType(
        {"demo.run": entry(CONTRACT, incarnation="inc-other")}))), "workflow_deleted"),
    (lambda core, port: setattr(core._snapshots, "snap", FakeSnapshot(2, MappingProxyType(
        {"demo.run": entry(CONTRACT, state="disabled")}))), "workflow_disabled"),
    (lambda core, port: setattr(core._snapshots, "snap", FakeSnapshot(2, MappingProxyType(
        {"demo.run": entry(CONTRACT, facts=None)}))), "needs_policy"),
    (lambda core, port: setattr(port, "dispatch_denied", "policy_denied"), "policy_denied"),
    (lambda core, port: setattr(port, "problem", "adapter_missing"), "adapter_missing"),
    (lambda core, port: setattr(port, "refusal", RunRefused(503, "queue_full", "full")), "queue_full"),
])
def test_each_dispatch_check_fails_the_job_with_its_code_and_makes_no_engine_call(db, tmp_path, change, code):
    core, port, view, _ = submitted(db, tmp_path)
    change(core, port)
    run(core.execute_run(view.job_id))
    job = media_jobs.get(view.job_id, audience="internal", path=db)
    assert (job["status"], job["error_code"]) == ("failed", code)
    assert port.engine_calls == 0


def test_published_is_not_asked_again_at_dispatch(db, tmp_path):
    core, port, view, _ = submitted(db, tmp_path)
    core._snapshots.snap = FakeSnapshot(2, MappingProxyType({"demo.run": entry(CONTRACT, published=False)}))
    run(core.execute_run(view.job_id))
    assert port.engine_calls == 1


def test_a_binding_removed_from_the_live_entry_does_not_stop_a_pinned_job(db, tmp_path):
    core, port, view, _ = submitted(db, tmp_path)
    live = {**CONTRACT, "bindings": {"unrelated": {}}}
    core._snapshots.snap = FakeSnapshot(2, MappingProxyType({"demo.run": entry(live)}))
    run(core.execute_run(view.job_id))
    assert port.engine_calls == 1


def test_a_failing_adapter_settles_the_job_failed_with_a_token_code_and_no_raw_text(db, tmp_path):
    core, port, view, _ = submitted(db, tmp_path)

    class Boom(Exception):
        code, category = "upstream_job_failed", "upstream"

    async def failing(ctx):
        raise Boom("secret prompt text")

    port.run_adapter = failing
    run(core.execute_run(view.job_id))
    job = media_jobs.get(view.job_id, audience="internal", path=db)
    assert (job["status"], job["error_code"], job["error_category"]) == ("failed", "upstream_job_failed", "upstream")
    assert "secret" not in json.dumps(job)


def test_an_unexpected_adapter_error_leaves_one_log_record_with_the_job_id(db, tmp_path, caplog):
    core, port, view, _ = submitted(db, tmp_path)

    async def failing(ctx):
        raise RuntimeError("something broke in our own code")

    port.run_adapter = failing
    with caplog.at_level(logging.ERROR, logger="gateway.workflow_run"):
        run(core.execute_run(view.job_id))
    records = [record for record in caplog.records if view.job_id in record.getMessage()]
    assert len(records) == 1
    assert "RuntimeError" in records[0].getMessage()
    assert "test_workflow_run.py" in records[0].getMessage()      # the frames of the traceback stay
    job = media_jobs.get(view.job_id, audience="internal", path=db)
    assert (job["status"], job["error_category"]) == ("failed", "internal")


def test_a_failure_with_a_public_sentence_is_told_and_is_no_fault_of_our_code(db, tmp_path, caplog):
    core, port, view, _ = submitted(db, tmp_path)
    away = PublicFailure("library_storage_unreachable", 503, retry_after=30)

    async def failing(ctx):
        raise away

    port.run_adapter = failing
    with caplog.at_level(logging.ERROR, logger="gateway.workflow_run"):
        run(core.execute_run(view.job_id))
    assert [record for record in caplog.records if view.job_id in record.getMessage()] == []
    job = media_jobs.get(view.job_id, audience="internal", path=db)
    assert (job["status"], job["error_code"], job["error"]) == ("failed", "library_storage_unreachable", away.message)
    assert job["retryable"]


def test_an_ordinary_engine_refusal_leaves_no_log_record(db, tmp_path, caplog):
    core, port, view, _ = submitted(db, tmp_path)

    class Refused(Exception):
        code, category = "upstream_job_failed", "upstream"

    async def failing(ctx):
        raise Refused("the engine refused the job")

    port.run_adapter = failing
    with caplog.at_level(logging.ERROR, logger="gateway.workflow_run"):
        run(core.execute_run(view.job_id))
    assert [record for record in caplog.records if view.job_id in record.getMessage()] == []
    job = media_jobs.get(view.job_id, audience="internal", path=db)
    assert (job["status"], job["error_category"]) == ("failed", "upstream")


def test_an_adapter_error_holding_the_prompt_leaves_a_log_record_without_it(db, tmp_path, caplog):
    prompt = "a purple lighthouse over a frozen harbour at dawn"
    snap = snapshot()
    core, port, _ = make_core(db, tmp_path, snap)
    view = run(core.submit_run(request(inputs={"prompt": prompt}), Caller(), snapshot=snap))

    async def failing(ctx):
        try:
            raise ValueError(prompt)
        except ValueError as cause:
            raise RuntimeError(prompt) from cause

    port.run_adapter = failing
    with caplog.at_level(logging.ERROR, logger="gateway.workflow_run"):
        run(core.execute_run(view.job_id))
    records = [record for record in caplog.records if view.job_id in record.getMessage()]
    assert len(records) == 1
    assert "RuntimeError" in records[0].getMessage() and "ValueError" in records[0].getMessage()
    assert prompt not in records[0].getMessage()
    assert prompt not in caplog.text      # the formatted record, traceback and all, holds no prompt either


def test_a_job_cancelled_between_the_two_reads_never_reaches_the_adapter(db, tmp_path, monkeypatch):
    core, port, view, _ = submitted(db, tmp_path)
    released: list[str] = []
    monkeypatch.setattr(adapter_choices, "release", released.append)
    real_get = media_jobs.get
    reads: list[str] = []

    def cancelling_get(job_id, **kwargs):
        job = real_get(job_id, **kwargs)
        if job_id == view.job_id and not reads:
            reads.append(job["status"])      # the first read saw it queued; it is cancelled before the second
            media_jobs.update_status(view.job_id, media_jobs.STATUS_CANCELED, error="Canceled by requester", path=db)
        return job

    monkeypatch.setattr(media_jobs, "get", cancelling_get)
    run(core.execute_run(view.job_id))
    monkeypatch.undo()
    assert reads == ["queued"]
    assert port.engine_calls == 0
    assert media_jobs.get(view.job_id, audience="internal", path=db)["status"] == "canceled"
    assert released == [view.job_id]      # the held adapter choice is given back on the way out


def _fail_with(db, tmp_path, error, healthy=None):
    core, port, view, _ = submitted(db, tmp_path)
    if healthy is not None:
        port.engine_last_healthy_at = lambda job: healthy

    async def failing(ctx):
        raise error

    port.run_adapter = failing
    run(core.execute_run(view.job_id))
    return core, port, view


def test_a_refused_engine_fails_the_job_engine_unavailable_retryable_with_last_healthy_at(db, tmp_path):
    from gateway.engine_protocol.errors import TransportFailure

    core, port, view = _fail_with(db, tmp_path, TransportFailure("unreachable", "refused"), healthy=1_700_000_000)
    job = media_jobs.get(view.job_id, audience="client", path=db)
    assert (job["status"], job["error_code"], job["error_category"], job["retryable"]) == (
        "failed", "engine_unavailable", "upstream", True)
    assert job["last_healthy_at"] == 1_700_000_000
    failed = WorkflowJobService(port=port, path=db).get(view.job_id, Caller())
    assert failed.failure.code == "engine_unavailable" and failed.failure.last_healthy_at == 1_700_000_000


def test_an_engine_with_no_health_record_fails_without_last_healthy_at(db, tmp_path):
    from gateway.engine_protocol.errors import TransportFailure

    _, _, view = _fail_with(db, tmp_path, TransportFailure("unreachable", "refused"))
    job = media_jobs.get(view.job_id, audience="client", path=db)
    assert job["error_code"] == "engine_unavailable" and job["last_healthy_at"] is None


def test_an_unresolvable_engine_name_is_engine_unavailable_but_not_retryable(db, tmp_path):
    from gateway.engine_protocol.errors import TransportFailure

    _, _, view = _fail_with(db, tmp_path, TransportFailure("dns", "no such host"))
    job = media_jobs.get(view.job_id, audience="client", path=db)
    assert (job["error_code"], job["retryable"]) == ("engine_unavailable", False)


def test_a_proxy_502_is_engine_unavailable(db, tmp_path):
    from gateway.engine_protocol.errors import UpstreamError

    _, _, view = _fail_with(db, tmp_path, UpstreamError(502, "The engine answered 502.", body=b"<html>Bad Gateway</html>"))
    assert media_jobs.get(view.job_id, audience="client", path=db)["error_code"] == "engine_unavailable"


def test_an_engine_own_500_is_not_engine_unavailable(db, tmp_path):
    from gateway.engine_protocol.errors import UpstreamError

    _, _, view = _fail_with(db, tmp_path, UpstreamError(500, "The engine answered 500.", body=b'{"error":"model crashed"}'))
    assert media_jobs.get(view.job_id, audience="client", path=db)["error_code"] != "engine_unavailable"


def test_a_timeout_stays_a_timeout(db, tmp_path):
    from gateway.engine_unavailable import classify
    from gateway.engine_protocol.errors import TransportFailure

    assert classify(TransportFailure("timeout", "slow")) is None


# ---------------------------------------------------------------------------------------------------- recovery


def _stamp(db: Path, job_id: str, **metadata: Any) -> None:
    media_jobs.update_status(job_id, "running", metadata_patch=metadata, path=db)


def test_recovery_decides_each_row_of_the_table(db, tmp_path):
    snap = snapshot()
    core, port, _ = make_core(db, tmp_path, snap)
    ids = {}
    for name in ("resume", "poll", "submitting", "interrupted"):
        view = run(core.submit_run(request(idempotency_key=name), Caller(), snapshot=snap))
        ids[name] = view.job_id
    _stamp(db, ids["poll"], protocol_job="up-1")
    _stamp(db, ids["submitting"], protocol_submitting=True)
    port.payloads.pop(ids["interrupted"])
    port.scheduled.clear()
    report = core.recover_runs(0)
    assert report.counts == {"resume": 1, "poll": 1, "submission_unknown": 1, "interrupted_before_submit": 1}
    assert set(port.scheduled) == {ids["resume"], ids["poll"]}
    assert set(report.failed_job_ids) == {ids["submitting"], ids["interrupted"]}
    codes = {name: media_jobs.get(job_id, audience="internal", path=db)["error_code"]
             for name, job_id in ids.items() if name in ("submitting", "interrupted")}
    assert codes == {"submitting": "submission_unknown", "interrupted": "spool_missing"}
    assert port.engine_calls == 0


@pytest.mark.parametrize("poll", [False, True])
def test_a_schedule_failure_at_recovery_fails_the_job_and_closes_its_receipt(db, tmp_path, poll):
    """Recovery without a scheduled execution must settle both the job and its open receipt."""
    from gateway.workflow_run import INTERNAL_ERROR

    snap = snapshot()
    core, port, _ = make_core(db, tmp_path, snap)
    receipts = {"request-recovery": ("open", "")}
    port.close_recovered_receipt = lambda rid, status, reason: receipts.update({rid: (status, reason)})
    view = run(core.submit_run(request(request_id="request-recovery"), Caller(), snapshot=snap))
    if poll:
        _stamp(db, view.job_id, protocol_job="up-1")
    port.scheduled.clear()
    port.schedule_error = RuntimeError("scheduler down")
    report = core.recover_runs(0)
    assert report.counts == {"poll" if poll else "resume": 1}
    assert report.failed_job_ids == (view.job_id,)
    job = media_jobs.get(view.job_id, audience="internal", path=db)
    assert (job["status"], job["error_code"]) == ("failed", INTERNAL_ERROR)
    assert receipts["request-recovery"] == ("failed", INTERNAL_ERROR)
    assert port.scheduled == [] and port.engine_calls == 0


def test_a_poll_skips_the_dispatch_checks_and_a_replay_makes_no_engine_call(db, tmp_path):
    snap = snapshot()
    core, port, _ = make_core(db, tmp_path, snap)
    view = run(core.submit_run(request(), Caller(), snapshot=snap))
    _stamp(db, view.job_id, protocol_job="up-1")
    core._snapshots.snap = FakeSnapshot(2, MappingProxyType({}))      # the workflow is gone: checks 2 to 6 would fail it
    port.caller_gone = True
    run(core.execute_run(view.job_id))
    assert port.engine_calls == 1                                      # polled through the pinned upstream identity

    other = run(core.submit_run(request(idempotency_key="k2"), Caller(), snapshot=snap))
    limits = ResultLimits()
    with media_jobs.connection(db) as conn:
        conn.execute("BEGIN IMMEDIATE")
        result_bundle.stage_json_in(conn, other.job_id, 1, "result", b"{}", limits=limits)
        result_bundle.publish_in(conn, other.job_id, 1, limits=limits)
        conn.commit()
    port.engine_calls = 0
    assert core.recover_runs(0).counts["replay"] == 1
    assert media_jobs.get(other.job_id, audience="internal", path=db)["status"] == "succeeded"
    assert port.engine_calls == 0


def test_a_job_with_no_envelope_or_an_unknown_version_fails_at_recovery(db, tmp_path):
    bare = media_jobs.create(media_jobs.MediaJob(intent="workflow.run", workflow="demo.run"), path=db)
    odd = media_jobs.create(media_jobs.MediaJob(intent="workflow.run", workflow="demo.run"), path=db)
    with sqlite3.connect(db) as conn:
        conn.execute("INSERT INTO job_envelope (job_id, envelope_json, created) VALUES (?, ?, 0)",
                     (odd.job_id, json.dumps({"envelope_version": 9})))
    core, port, _ = make_core(db, tmp_path, snapshot())
    report = core.recover_runs(0)
    assert report.counts == {"pin_not_recorded": 1, "envelope_version_unsupported": 1}
    codes = {j: media_jobs.get(j, audience="internal", path=db)["error_code"] for j in (bare.job_id, odd.job_id)}
    assert codes == {bare.job_id: "pin_not_recorded", odd.job_id: "envelope_version_unsupported"}


def _damage_the_pin(db: Path, job_id: str, how: str) -> None:
    """Break one definition blob the job's envelope names, leaving the envelope row in place."""
    with sqlite3.connect(db) as conn:
        sha = json.loads(conn.execute("SELECT envelope_json FROM job_envelope WHERE job_id=?", (job_id,)).fetchone()[0])["definitions"]["contract"]
        if how == "deleted":
            conn.execute("DELETE FROM definition_blob WHERE sha=?", (sha,))
        else:
            conn.execute("UPDATE definition_blob SET body=? WHERE sha=?", (b'{"tampered": true}', sha))


@pytest.mark.parametrize("how", ["deleted", "tampered"])
@pytest.mark.parametrize("where", ["direct", "after_recovery"])
def test_an_unreadable_pin_fails_definition_unavailable_not_pin_not_recorded(db, tmp_path, how, where):
    """A job that DID record an envelope, whose blob is gone or changed, is not a job that recorded nothing: it settles
    failed, nonretryable, definition_unavailable, with no engine call and no use of the live definition."""
    core, port, view, snap = submitted(db, tmp_path)
    _damage_the_pin(db, view.job_id, how)
    if where == "after_recovery":
        report = core.recover_runs(0)
        assert "pin_not_recorded" not in report.counts
        port.scheduled.clear()
    run(core.execute_run(view.job_id))
    failed = media_jobs.get(view.job_id, audience="internal", path=db)
    assert failed["status"] == "failed"
    assert failed["error_code"] == "definition_unavailable" and failed["retryable"] is False
    assert port.engine_calls == 0


@pytest.mark.parametrize("where", ["direct", "after_recovery"])
def test_a_supported_envelope_that_does_not_parse_fails_definition_unavailable(db, tmp_path, where):
    core, port, view, snap = submitted(db, tmp_path)
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE job_envelope SET envelope_json=? WHERE job_id=?",
                     (json.dumps({"envelope_version": 2}), view.job_id))
    if where == "after_recovery":
        assert "pin_not_recorded" not in core.recover_runs(0).counts
    run(core.execute_run(view.job_id))
    failed = media_jobs.get(view.job_id, audience="internal", path=db)
    assert failed["status"] == "failed" and failed["error_code"] == "definition_unavailable" and failed["retryable"] is False
    assert port.engine_calls == 0


def _run_a_bare_job(db, tmp_path, envelope_json=None):
    job = media_jobs.create(media_jobs.MediaJob(intent="workflow.run", workflow="demo.run"), path=db)
    if envelope_json is not None:
        with sqlite3.connect(db) as conn:
            conn.execute("INSERT INTO job_envelope (job_id, envelope_json, created) VALUES (?, ?, 0)", (job.job_id, envelope_json))
    core, port, _ = make_core(db, tmp_path, snapshot())
    port.payloads[job.job_id] = {"auth": {"scope": "app-1", "person": "person-1"}, "body": {}, "media": {}}
    run(core.execute_run(job.job_id))
    assert port.engine_calls == 0
    return media_jobs.get(job.job_id, audience="internal", path=db)


def test_a_job_with_no_envelope_row_is_pin_not_recorded_when_it_runs(db, tmp_path):
    """The control: absence of any envelope row stays pin_not_recorded on the direct path."""
    assert _run_a_bare_job(db, tmp_path)["error_code"] == "pin_not_recorded"


def test_a_job_with_an_unknown_envelope_version_is_envelope_version_unsupported_when_it_runs(db, tmp_path):
    """The version case has its own code on the direct path, as it has at recovery."""
    assert _run_a_bare_job(db, tmp_path, json.dumps({"envelope_version": 9}))["error_code"] == "envelope_version_unsupported"


def test_a_version_one_job_is_listed_by_the_pre_deploy_check_and_shows_unknown_facts(db, tmp_path):
    v1 = build_job_envelope(source_kind="workflow", source_id="demo.run", contract={"a": 1}, binding={"b": 1}, template=None,
                            protocol_id="p", adapter_id="a", interface_version=1, service_id="s", origin="http://e")
    old = json.loads(json.dumps(v1.envelope.to_json()))
    old["envelope_version"] = 1
    old["source"] = {k: old["source"][k] for k in ("kind", "id", "revision")}
    job = media_jobs.create(media_jobs.MediaJob(intent="image.generate", workflow="demo.run"), path=db)
    with sqlite3.connect(db) as conn:
        conn.execute("INSERT INTO job_envelope (job_id, envelope_json, created) VALUES (?, ?, 0)", (job.job_id, json.dumps(old)))
    current = media_jobs.create(media_jobs.MediaJob(intent="workflow.run"), path=db, envelope=v1)
    listed = queued_jobs_without_v2_envelope(db)
    assert [item["job_id"] for item in listed] == [job.job_id] and current.job_id not in {i["job_id"] for i in listed}
    assert listed[0]["record_revision"] is None and listed[0]["binding_key"] is None


# ---------------------------------------------------------------------------------------------- job service


def test_the_job_service_reads_waits_cancels_and_opens_results_for_its_caller(db, tmp_path):
    core, port, view, _ = submitted(db, tmp_path)
    service = WorkflowJobService(port=port, path=db)
    stranger = Caller(scope="app-2")
    assert service.get(view.job_id, stranger) is None and service.get("nope", Caller()) is None
    with pytest.raises(JobNotFound):
        service.cancel(view.job_id, stranger)
    with pytest.raises(JobNotFound):
        run(service.wait(view.job_id, stranger, 0))
    waited = run(service.wait(view.job_id, Caller(), 0.05))
    assert waited.status == "queued"
    run(core.execute_run(view.job_id))
    finished = run(service.wait(view.job_id, Caller(), 1))
    assert finished.status == "succeeded"
    content = service.open_result(view.job_id, finished.results[0], Caller())
    assert content.value == {"ok": True} and content.media_type == "application/json"
    forged = replace(finished.results[0], output="other")
    with pytest.raises(ResultUnavailable):
        service.open_result(view.job_id, forged, Caller())
    assert service.cancel(view.job_id, Caller()).status == "succeeded"      # a finished job is answered unchanged
    assert [e.type for e in service.events(view.job_id, Caller(), limit=10)][0] == "queued"


def test_receipt_cancellation_still_attempts_adapter_copy_release():
    calls = []

    class Lifecycle:
        async def _execute(self, job_id):
            calls.append(("execute", job_id))

        async def close_receipt(self, job_id):
            calls.append(("close", job_id))
            raise asyncio.CancelledError

        def _release_adapter_copies(self, job_id):
            calls.append(("release", job_id))

        async def _release_inputs(self, job_id):
            calls.append(("inputs", job_id))

    with pytest.raises(asyncio.CancelledError):
        run(WorkflowRunCore.execute_run(Lifecycle(), "synthetic-job"))
    assert calls == [(phase, "synthetic-job") for phase in ("execute", "close", "release", "inputs")]


def test_a_hold_that_waits_for_a_copy_does_not_stop_the_gateway(db, tmp_path, monkeypatch):
    """A hold waits while another request copies a large file. It waits on a thread, so everything else goes on."""
    waited_on = []

    class Uploads:
        def hold_copies(self, key, names, *, ttl_s):
            waited_on.append(("hold", threading.current_thread() is threading.main_thread()))

        def release(self, key):
            waited_on.append(("release", threading.current_thread() is threading.main_thread()))

    core, port, view, _ = submitted(db, tmp_path)
    monkeypatch.setattr(adapter_choices, "UPLOADS", Uploads())
    port.payloads[view.job_id]["body"]["inputs"][adapter_choices.LORAS_INPUT] = [{"name": "a.safetensors"}]
    run(core.execute_run(view.job_id))
    assert {what for what, _ in waited_on} == {"hold", "release"} and not any(on_loop for _, on_loop in waited_on), waited_on


def test_a_job_that_ends_while_its_hold_waits_lets_go_only_after_the_hold(db, tmp_path, monkeypatch):
    """A thread cannot be stopped: a hold that comes after its release would keep a deleted file for hours."""
    calls, copying, copied = [], threading.Event(), threading.Event()

    class Uploads:
        def hold_copies(self, key, names, *, ttl_s):
            copying.set()
            copied.wait(10)
            calls.append("hold")

        def release(self, key):
            calls.append("release")

    core, port, view, _ = submitted(db, tmp_path)
    monkeypatch.setattr(adapter_choices, "UPLOADS", Uploads())
    port.payloads[view.job_id]["body"]["inputs"][adapter_choices.LORAS_INPUT] = [{"name": "a.safetensors"}]

    async def cancelled_while_it_waits():
        job = asyncio.ensure_future(core.execute_run(view.job_id))
        assert await asyncio.to_thread(copying.wait, 10)
        core._settle_crash(view.job_id)  # the job is over, and its worker is told to stop
        job.cancel()
        await asyncio.sleep(0)
        copied.set()
        with pytest.raises(asyncio.CancelledError):
            await job

    run(cancelled_while_it_waits())
    assert calls == ["hold", "release"]


def test_cancel_stops_a_queued_job_before_it_runs(db, tmp_path):
    core, port, view, _ = submitted(db, tmp_path)
    service = WorkflowJobService(port=port, path=db)
    assert service.cancel(view.job_id, Caller()).status == "canceled"
    run(core.execute_run(view.job_id))
    assert port.engine_calls == 0
    assert view.job_id not in port.payloads


def test_a_result_the_reader_may_not_read_is_unavailable(db, tmp_path):
    core, port, view, _ = submitted(db, tmp_path)
    run(core.execute_run(view.job_id))
    service = WorkflowJobService(port=port, path=db)
    ref = service.get(view.job_id, Caller()).results[0]
    port.reader = lambda caller: Reader("another-scope", "person-1")
    with pytest.raises(ResultUnavailable):
        service.open_result(view.job_id, ref, Caller())


# ----------------------------------------------------------------------------------------------------- I7 limits


def test_run_limits_lower_the_code_ceiling_and_ignore_values_that_raise_it_or_are_not_numbers():
    from gateway.workflow_run import CONFIG_SECTION, RUN_CEILINGS, run_limits_from_config

    ceiling = run_limits_from_config({})
    assert (ceiling.max_wait_s, ceiling.history_depth) == (RUN_CEILINGS["max_wait_s"], RUN_CEILINGS["history_depth"])
    lowered = run_limits_from_config({CONFIG_SECTION: {"max_wait_s": 5, "history_depth": 3, "bounds": {"max_nodes": 10}}})
    assert (lowered.max_wait_s, lowered.history_depth, lowered.max_nodes) == (5, 3, 10)
    raised = run_limits_from_config({CONFIG_SECTION: {"max_wait_s": 10**6, "bounds": {"max_depth": 10**6}}})
    assert raised == ceiling
    garbage = {CONFIG_SECTION: {"max_wait_s": "9", "history_depth": True, "bounds": [1, 2]}}
    assert run_limits_from_config(garbage) == ceiling
    assert run_limits_from_config({CONFIG_SECTION: {"max_wait_s": -1, "history_depth": 0}}) == ceiling


# ---------------------------------------------------------------------------------------------- job service: list (S7 M7)


def listed_jobs(db, tmp_path, count, *, intent="demo.listing", scope="app-1"):
    """``count`` jobs filed under ``intent``, with created times 100, 200, ... so the order is the test's, not the clock's."""
    snap = snapshot()
    core, port, _ = make_core(db, tmp_path, snap)
    ids = []
    for index in range(count):
        view = run(core.submit_run(request(idempotency_key=f"{intent}-{scope}-{index}", intent=intent), Caller(scope=scope), snapshot=snap))
        ids.append(view.job_id)
        with sqlite3.connect(db) as conn:
            conn.execute("UPDATE media_jobs SET created_at = ? WHERE job_id = ?", (100 * (index + 1), view.job_id))
    return port, ids


def test_list_pages_newest_first_by_default_and_oldest_first_on_request(db, tmp_path):
    port, ids = listed_jobs(db, tmp_path, 5)
    service = WorkflowJobService(port=port, path=db)
    views, more = service.list(Caller(), intents=("demo.listing",), limit=2)
    assert [v.job_id for v in views] == [ids[4], ids[3]] and more is True
    views, more = service.list(Caller(), intents=("demo.listing",), limit=2, after_id=ids[3])
    assert [v.job_id for v in views] == [ids[2], ids[1]] and more is True
    views, more = service.list(Caller(), intents=("demo.listing",), limit=2, after_id=ids[1])
    assert [v.job_id for v in views] == [ids[0]] and more is False
    views, more = service.list(Caller(), intents=("demo.listing",), limit=10, order="asc")
    assert [v.job_id for v in views] == ids and more is False
    assert all(v.disposition == "replay" for v in views)


def test_list_shows_only_the_intent_and_the_jobs_the_caller_may_read(db, tmp_path):
    port, mine = listed_jobs(db, tmp_path, 2)
    _, others = listed_jobs(db, tmp_path, 1, scope="app-2")
    _, elsewhere = listed_jobs(db, tmp_path, 1, intent="demo.other")
    service = WorkflowJobService(port=port, path=db)
    views, more = service.list(Caller(), intents=("demo.listing",), limit=10)
    assert {v.job_id for v in views} == set(mine) and more is False
    stranger, _ = service.list(Caller(scope="app-2"), intents=("demo.listing",), limit=10)
    assert {v.job_id for v in stranger} == set(others)
    assert {v.job_id for v in service.list(Caller(), intents=("demo.other",), limit=10)[0]} == set(elsewhere)
    assert not set(elsewhere) & {v.job_id for v in views}


def test_list_leaves_out_a_deleted_job_at_once_and_after_a_restart(db, tmp_path):
    port, ids = listed_jobs(db, tmp_path, 3)
    service = WorkflowJobService(port=port, path=db)
    service.cancel(ids[1], Caller())
    service.delete(ids[1], Caller())
    for fresh in (service, WorkflowJobService(port=port, path=db)):
        views, _ = fresh.list(Caller(), intents=("demo.listing",), limit=10, order="asc")
        assert [v.job_id for v in views] == [ids[0], ids[2]]


def test_list_refuses_a_cursor_that_is_not_one_of_the_callers_listed_jobs(db, tmp_path):
    port, ids = listed_jobs(db, tmp_path, 2)
    _, theirs = listed_jobs(db, tmp_path, 1, scope="app-2")
    service = WorkflowJobService(port=port, path=db)
    service.cancel(ids[0], Caller())
    service.delete(ids[0], Caller())
    for cursor in ("no-such-job", theirs[0], ids[0]):
        with pytest.raises(JobNotFound):
            service.list(Caller(), intents=("demo.listing",), limit=10, after_id=cursor)


# ------------------------------------------------------- request facts, progress, list by intents and boundary (V5b)

STORED_FACTS = {"model": "m", "resolved_model": "m-t2v", "size": "640x480", "seconds": "4", "actual_seconds": 4.0,
                "frame_rate": 24, "audio": False, "warnings": ["w"], "provenance": {"seed": 7}}


def submit_one(db, tmp_path, **kw):
    snap = snapshot()
    core, port, _ = make_core(db, tmp_path, snap)
    view = run(core.submit_run(request(**kw), Caller(), snapshot=snap))
    return core, port, view


def test_request_facts_are_written_with_the_job_and_read_back_whole(db, tmp_path):
    _, port, view = submit_one(db, tmp_path, facts=STORED_FACTS)
    got = WorkflowJobService(port=port, path=db).request_facts(view.job_id, Caller())
    assert dict(got) == STORED_FACTS
    assert media_jobs.get(view.job_id, audience="client", path=db) is not None
    assert "request_facts" not in json.dumps(media_jobs.get(view.job_id, audience="client", path=db))


def test_the_audio_fact_survives_the_job_stores_key_guard(db, tmp_path):
    """The job store refuses the key name ``audio`` inside metadata (it can hold media bytes); the fact is kept under
    another stored name and read back under its own."""
    _, port, view = submit_one(db, tmp_path, facts={"audio": False})
    assert dict(WorkflowJobService(port=port, path=db).request_facts(view.job_id, Caller())) == {"audio": False}
    stored = media_jobs.get(view.job_id, audience="internal", path=db)["metadata"]["request_facts"]
    assert "audio" not in stored


def test_a_job_that_recorded_no_facts_has_an_empty_mapping_and_an_unreadable_job_has_none(db, tmp_path):
    _, port, view = submit_one(db, tmp_path)
    service = WorkflowJobService(port=port, path=db)
    assert dict(service.request_facts(view.job_id, Caller())) == {}
    assert service.request_facts(view.job_id, Caller(scope="app-2")) is None
    assert service.request_facts("mj_absent", Caller()) is None


def test_a_fact_outside_the_table_is_refused_before_any_claim_or_job(db, tmp_path):
    snap = snapshot()
    core, _, _ = make_core(db, tmp_path, snap)
    with pytest.raises(ValueError, match="prompt"):
        run(core.submit_run(request(facts={"model": "m", "prompt": "secret words"}), Caller(), snapshot=snap))
    assert job_rows(db) == [] and claim_rows(db) == []


def test_facts_are_immutable_after_the_job_finishes(db, tmp_path):
    core, port, view = submit_one(db, tmp_path, facts=STORED_FACTS)
    run(core.execute_run(view.job_id))
    assert dict(WorkflowJobService(port=port, path=db).request_facts(view.job_id, Caller())) == STORED_FACTS


def test_the_maker_alone_sees_the_person_id_and_the_kept_prompt(db, tmp_path):
    _, port, view = submit_one(db, tmp_path, facts=STORED_FACTS)
    with sqlite3.connect(db) as conn:
        stored = json.loads(conn.execute("SELECT job_json FROM media_jobs WHERE job_id = ?", (view.job_id,)).fetchone()[0])
        stored["maker_person_id"] = "person-1"
        conn.execute("UPDATE media_jobs SET job_json = ? WHERE job_id = ?", (json.dumps(stored), view.job_id))
    asked: list[tuple[str, str]] = []

    def lookup(job_id, person):
        asked.append((job_id, person))
        return "a kept prompt"

    service = WorkflowJobService(port=port, path=db, prompt_lookup=lookup)
    own = service.request_facts(view.job_id, Caller())
    assert (own.maker_person_id, own.prompt) == ("person-1", "a kept prompt") and asked == [(view.job_id, "person-1")]
    other = service.request_facts(view.job_id, Caller(person="person-2"))
    assert (other.maker_person_id, other.prompt) == (None, None) and asked == [(view.job_id, "person-1")]
    assert dict(other) == STORED_FACTS
    without_lookup = WorkflowJobService(port=port, path=db).request_facts(view.job_id, Caller())
    assert without_lookup.prompt is None and without_lookup.maker_person_id == "person-1"


def test_a_job_view_carries_the_progress_column_and_a_succeeded_job_shows_100(db, tmp_path):
    core, port, view = submit_one(db, tmp_path)
    service = WorkflowJobService(port=port, path=db)
    assert service.get(view.job_id, Caller()).progress == 0
    run(core.execute_run(view.job_id))
    assert service.get(view.job_id, Caller()).progress == 100


class ProgressPort(Port):
    """An adapter that reports engine progress and looks at the job between reports."""

    def __init__(self, db, reports):
        super().__init__(db)
        self.reports = reports
        self.seen: list[int] = []

    async def run_adapter(self, ctx):
        for percent in self.reports:
            ctx.record_progress(percent)
            self.seen.append(media_jobs.get(ctx.job_id, audience="internal", path=self.db)["progress"])
        await super().run_adapter(ctx)


def test_progress_reported_by_the_adapter_reaches_the_job_and_never_goes_down(db, tmp_path):
    snap = snapshot()
    port = ProgressPort(db, [25, 50, 30, 999, -4, 70])
    core, _, _ = make_core(db, tmp_path, snap, port)
    view = run(core.submit_run(request(), Caller(), snapshot=snap))
    run(core.execute_run(view.job_id))
    assert port.seen == [25, 50, 50, 99, 99, 99]       # capped below 100: only success shows 100
    assert WorkflowJobService(port=port, path=db).get(view.job_id, Caller()).progress == 100


def test_waiting_to_retry_shows_no_reading_from_the_previous_try(db, tmp_path):
    seen = []

    async def waiting(_seconds):
        job = media_jobs.get(view.job_id, audience="internal", path=db)
        seen.append(job_times.progress_reading(job))

    snap = snapshot()
    core, port, _ = make_core(db, tmp_path, snap, sleep=waiting)
    view = run(core.submit_run(request(), Caller(), snapshot=snap))
    media_jobs.update_status(view.job_id, media_jobs.STATUS_RUNNING, path=db)
    media_jobs.record_reading(view.job_id, 48, path=db)
    assert job_times.progress_reading(media_jobs.get(view.job_id, audience="internal", path=db)) == 48

    run(core._before_retry(view.job_id, RuntimeError("temporary failure"), 1, 1.0, RetryPolicy()))

    assert seen == [None]
    assert port.engine_calls == 0


def test_list_takes_several_intents_in_one_order(db, tmp_path):
    port, first = listed_jobs(db, tmp_path, 2, intent="demo.listing")
    _, second = listed_jobs(db, tmp_path, 1, intent="demo.listing-two")
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE media_jobs SET created_at = 150 WHERE job_id = ?", (second[0],))
    service = WorkflowJobService(port=port, path=db)
    views, more = service.list(Caller(), intents=("demo.listing", "demo.listing-two"), limit=10, order="asc")
    assert [v.job_id for v in views] == [first[0], second[0], first[1]] and more is False
    only_second, _ = service.list(Caller(), intents=("demo.listing-two",), limit=10)
    assert [v.job_id for v in only_second] == second
    assert service.list(Caller(), intents=(), limit=10) == ((), False)


@pytest.mark.parametrize("order", ["asc", "desc"])
def test_list_after_key_starts_strictly_after_a_position_no_job_holds(db, tmp_path, order):
    port, ids = listed_jobs(db, tmp_path, 4)         # created 100, 200, 300, 400
    service = WorkflowJobService(port=port, path=db)
    boundary = (250, "mj_between")
    views, more = service.list(Caller(), intents=("demo.listing",), limit=10, after_key=boundary, order=order)
    assert [v.job_id for v in views] == ([ids[2], ids[3]] if order == "asc" else [ids[1], ids[0]]) and more is False
    views, more = service.list(Caller(), intents=("demo.listing",), limit=1, after_key=boundary, order=order)
    assert len(views) == 1 and more is True


def test_list_after_key_breaks_a_time_tie_by_job_id(db, tmp_path):
    port, ids = listed_jobs(db, tmp_path, 3)
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE media_jobs SET created_at = 500 WHERE job_id IN (?, ?, ?)", tuple(ids))
    service = WorkflowJobService(port=port, path=db)
    ordered = sorted(ids)
    views, _ = service.list(Caller(), intents=("demo.listing",), limit=10, after_key=(500, ordered[0]), order="asc")
    assert [v.job_id for v in views] == ordered[1:]
    views, _ = service.list(Caller(), intents=("demo.listing",), limit=10, after_key=(500, ordered[2]), order="desc")
    assert [v.job_id for v in views] == [ordered[1], ordered[0]]


def test_list_refuses_both_cursors_at_once(db, tmp_path):
    port, ids = listed_jobs(db, tmp_path, 1)
    with pytest.raises(ValueError):
        WorkflowJobService(port=port, path=db).list(Caller(), intents=("demo.listing",), limit=1, after_id=ids[0], after_key=(1, "x"))


def test_a_job_view_carries_the_intent_it_is_filed_under(db, tmp_path):
    core, port, view = submit_one(db, tmp_path)
    shown = WorkflowJobService(port=port, path=db).get(view.job_id, Caller())
    assert shown.intent == media_jobs.get(view.job_id, audience="internal", path=db)["intent"]


def test_the_finish_time_is_set_once_and_a_later_write_to_a_finished_job_does_not_move_it(db, tmp_path):
    core, port, view = submit_one(db, tmp_path)
    service = WorkflowJobService(port=port, path=db)
    assert service.get(view.job_id, Caller()).finished_at_s is None
    run(core.execute_run(view.job_id))
    done = service.get(view.job_id, Caller())
    assert done.status == "succeeded" and done.finished_at_s is not None
    later = done.updated_at_s + 500
    media_jobs.update_status(view.job_id, "succeeded", metadata_patch={"bookkeeping": 1}, now=later, path=db)
    again = service.get(view.job_id, Caller())
    assert (again.finished_at_s, again.updated_at_s) == (done.finished_at_s, later)
def test_a_waiter_wakes_on_the_terminal_write_without_a_poll_sleep(db, tmp_path, monkeypatch):
    """I2 decision 2: the writer that ends a job wakes its waiters; the wait holds no 0.1 s poll."""
    core, port, view, _ = submitted(db, tmp_path)
    service = WorkflowJobService(port=port, path=db)
    slept: list[float] = []
    real_sleep = asyncio.sleep

    async def spy(delay=0, result=None):
        slept.append(float(delay))
        return await real_sleep(delay, result)

    monkeypatch.setattr(asyncio, "sleep", spy)

    async def scenario():
        waiter = asyncio.ensure_future(service.wait(view.job_id, Caller(), 30))
        for _ in range(5):
            await real_sleep(0)                      # the waiter is parked
        assert not waiter.done()
        media_jobs.update_status(view.job_id, media_jobs.STATUS_RUNNING, path=db)
        media_jobs.update_status(view.job_id, media_jobs.STATUS_FAILED, error="x", path=db)
        for _ in range(3):                           # a few loop turns, far below any poll interval
            await real_sleep(0)
        return waiter.done(), (await waiter).status

    done_quickly, status = run(scenario())
    assert done_quickly and status == "failed"
    assert slept == [0.0] * len(slept) and all(d == 0.0 for d in slept), slept     # only the test's own turns
