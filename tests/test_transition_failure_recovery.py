"""Restart recovery keeps each effect's identity (S8b ship check): a reset is not a restore, and a dirty engine never
reopens. Crash states are built on the real operation store; a restart is the real startup reconcile."""

from __future__ import annotations

import asyncio
import threading
from pathlib import Path
from typing import Any

import pytest

from gateway.transition_ops import StepIntent
from tests.test_transition_declared_snapshot_ops import FakeInvoke, adapter_for, intent, run, snapshot_profile
from tests.test_transition_admin import Reply
from tests.test_transition_failure_semantics import _restart, attesting, wire


def _crashed_wake_at(runtime: Any, engine: Any, *, effect: str, recorded: Any = None) -> str:
    """A wake that stopped at its restore step, the target loaded. ``effect`` is ``restore`` or ``reset``: the effect whose
    outcome was not recorded (the reset's durable intent carries the step name ``restore``)."""
    executor = runtime.executor()
    begun = executor.store.begin(domain="dom", kind="wake", idempotency_key="wake-crash", target="alpha",
                                 incarnation="inc-1", config_revision=1)
    op_id = begun.operation.op_id
    executor.store.write_intent(op_id, StepIntent(step="restore", effect_key=f"{op_id}:{effect}",
                                                  expected_incarnation="inc-1"))
    engine.resident = "alpha"
    return op_id


# -- the adapter keeps the reset's identity ---------------------------------------------------------------------------


def reset_intent() -> StepIntent:
    return StepIntent(step="restore", effect_key="op-1:reset", expected_incarnation="inc-1")


@pytest.mark.parametrize(("restore", "reset", "reported"), [("unknown", "no_change", "no_change"),
                                                            ("no_change", "unknown", "partial")])
def test_a_query_of_a_reset_uses_the_resets_semantics_not_the_restores(tmp_path: Path, restore: str, reset: str,
                                                                        reported: str) -> None:
    invoke = FakeInvoke({"transition.query": Reply(200, {"outcome": "failed"})})
    adapter = adapter_for(attesting(restore=restore, reset=reset), invoke, tmp_path)
    assert run(adapter.query("dom", reset_intent())).outcome == reported
    assert run(adapter.query("dom", intent("restore"))).outcome == ("no_change" if restore == "no_change" else "partial")


# -- a crash at the reset: both attestation directions, and a dirty engine never reopens ----------------------------------


def test_a_reset_that_failed_unchanged_before_a_crash_verifies_clean_and_serves_cold(tmp_path, monkeypatch) -> None:
    gates, engine, runtime, store = wire(tmp_path, monkeypatch, verify=True, restore="unknown", reset="no_change")
    engine.query_outcome, engine.clean = "failed", True
    op_id = _crashed_wake_at(runtime, engine, effect="reset")
    done = _restart(runtime, op_id)
    assert (done.state, gates.state("dom")) == ("succeeded", "open"), (done.state, done.step, done.step_outcome)


def test_a_reset_that_failed_unchanged_but_left_a_dirty_target_never_reopens(tmp_path, monkeypatch) -> None:
    gates, engine, runtime, store = wire(tmp_path, monkeypatch, verify=True, restore="unknown", reset="no_change")
    engine.query_outcome, engine.clean = "failed", False
    op_id = _crashed_wake_at(runtime, engine, effect="reset")
    done = _restart(runtime, op_id)
    assert (done.state, gates.state("dom")) == ("failed_closed", "failed_closed")


def test_a_failed_reset_is_judged_by_the_reset_attestation_even_when_the_restore_attests_no_change(tmp_path, monkeypatch) -> None:
    gates, engine, runtime, store = wire(tmp_path, monkeypatch, verify=True, restore="no_change", reset="unknown")
    engine.query_outcome, engine.clean, engine.servable = "failed", True, True
    op_id = _crashed_wake_at(runtime, engine, effect="reset")
    done = _restart(runtime, op_id)
    assert (done.state, gates.state("dom")) == ("failed_closed", "failed_closed"), "resident is not clean"


@pytest.mark.parametrize(("clean", "state"), [(True, "succeeded"), (False, "failed_closed"), (None, "reconciling")])
def test_a_reset_that_succeeded_before_a_crash_reopens_only_on_the_clean_verification(tmp_path, monkeypatch, clean, state) -> None:
    gates, engine, runtime, store = wire(tmp_path, monkeypatch, verify=True)
    engine.query_outcome, engine.clean = "success", clean
    op_id = _crashed_wake_at(runtime, engine, effect="reset")
    done = _restart(runtime, op_id)
    assert done.state == state and gates.state("dom") == {"succeeded": "open"}.get(state, state)


def test_a_reset_that_failed_with_unknown_semantics_stays_held_after_the_restart(tmp_path, monkeypatch) -> None:
    gates, engine, runtime, store = wire(tmp_path, monkeypatch, verify=True)
    engine.query_outcome, engine.clean = "failed", True
    op_id = _crashed_wake_at(runtime, engine, effect="reset")
    done = _restart(runtime, op_id)
    assert (done.state, gates.state("dom")) == ("failed_closed", "failed_closed")


# -- a recorded no_change whose check is unreadable reconciles; it never becomes a terminal failure ---------------------

from gateway.transition_ops import EffectResult  # noqa: E402


def _crashed_recorded(runtime: Any, engine: Any, *, kind: str, step: str, effect: str, outcome: str,
                      evidence: str, target: Any = None) -> str:
    """An operation that stopped after ``step`` recorded ``outcome`` and before its gate verdict was written."""
    executor = runtime.executor()
    begun = executor.store.begin(domain="dom", kind=kind, idempotency_key="crash-recorded", target=target,
                                 incarnation="inc-1", config_revision=1)
    op_id = begun.operation.op_id
    executor.store.write_intent(op_id, StepIntent(step=step, effect_key=f"{op_id}:{effect}",
                                                  expected_incarnation="inc-1"))
    executor.store.write_outcome(op_id, step, EffectResult(outcome=outcome, evidence_ref=evidence))
    return op_id


def _unreadable(engine: Any, how: str) -> dict[str, Any]:
    """Make the servable observation absent, foreign, stale (by the profile's bound) or too slow."""
    if how == "absent":
        engine.servable = None
    elif how == "foreign":
        engine.servable_incarnation = "inc-other"
    elif how == "slow":
        engine.servable_delay = 5.0
    return {"fresh_within_s": 1e-9} if how == "stale" else {}


UNREADABLE = ["absent", "foreign", "stale", "slow"]


@pytest.mark.parametrize("how", UNREADABLE)
@pytest.mark.parametrize("recorded", [False, True])
def test_a_required_checkpoint_refusal_with_an_unreadable_servable_check_reconciles_after_the_restart(
        tmp_path, monkeypatch, recorded, how) -> None:
    from tests.test_transition_failure_semantics import _crashed_checkpoint
    holder: dict[str, Any] = {}
    wired = wire(tmp_path, monkeypatch, policy="required", checkpoint="no_change", **_unreadable_args(holder, how))
    gates, engine, runtime, store = wired
    _unreadable(engine, how)
    engine.query_outcome = "failed"
    op_id = _crashed_checkpoint(runtime, recorded=recorded)
    done = _restart(runtime, op_id)
    assert (done.state, gates.state("dom")) == ("reconciling", "reconciling"), (done.state, done.step_outcome)


def _unreadable_args(holder: dict[str, Any], how: str) -> dict[str, Any]:
    return {"fresh_within_s": 1e-9} if how == "stale" else {}


@pytest.mark.parametrize("how", UNREADABLE)
def test_a_recorded_unchanged_load_with_an_unreadable_servable_check_reconciles_after_the_restart(
        tmp_path, monkeypatch, how) -> None:
    gates, engine, runtime, store = wire(tmp_path, monkeypatch, load="no_change", **_unreadable_args({}, how))
    _unreadable(engine, how)
    op_id = _crashed_recorded(runtime, engine, kind="select", step="load", effect="load", outcome="no_change",
                              evidence="load_refused", target="beta")
    done = _restart(runtime, op_id)
    assert (done.state, gates.state("dom")) == ("reconciling", "reconciling")


def test_a_revalidation_hold_settles_when_the_evidence_returns(tmp_path, monkeypatch) -> None:
    gates, engine, runtime, store = wire(tmp_path, monkeypatch, policy="required", checkpoint="no_change")
    engine.servable = None
    from tests.test_transition_failure_semantics import _crashed_checkpoint
    op_id = _crashed_checkpoint(runtime, recorded=True)
    assert _restart(runtime, op_id).state == "reconciling"
    engine.servable = True
    again = _restart(runtime, op_id)
    assert (again.state, gates.state("dom")) == ("aborted", "open")


# -- a verified cold restore or reset survives a crash --------------------------------------------------------------------

COLD = ["restore:reset:clean:serving_cold", "restore:declined:serving_cold"]


@pytest.mark.parametrize("evidence", COLD)
def test_a_verified_cold_start_recorded_before_a_crash_goes_on_to_open_with_the_shipped_policy(tmp_path, monkeypatch, evidence) -> None:
    gates, engine, runtime, store = wire(tmp_path, monkeypatch)
    op_id = _crashed_recorded(runtime, engine, kind="wake", step="restore", effect="reset", outcome="no_change",
                              evidence=evidence, target="alpha")
    engine.resident = "alpha"
    done = _restart(runtime, op_id)
    assert (done.state, gates.state("dom")) == ("succeeded", "open"), (done.state, done.step, done.evidence_ref)


@pytest.mark.parametrize(("verify", "resident", "clean", "state"), [
    (True, "alpha", False, "failed_closed"), (True, "alpha", None, "reconciling"),
    (True, "beta", True, "reconciling"),   # clean, but the load is no longer the target: the open check holds it
    (False, "beta", True, "failed_closed"),  # the shipped policy checks the target by name
])
def test_a_recorded_cold_start_refreshes_the_clean_evidence_before_it_continues(
        tmp_path, monkeypatch, verify, resident, clean, state) -> None:
    gates, engine, runtime, store = wire(tmp_path, monkeypatch, verify=verify)
    op_id = _crashed_recorded(runtime, engine, kind="wake", step="restore", effect="reset", outcome="no_change",
                              evidence="restore:reset:clean:serving_cold", target="alpha")
    engine.resident, engine.clean = resident, clean
    done = _restart(runtime, op_id)
    assert done.state == state and gates.state("dom") == state


def test_a_restore_recorded_partial_before_a_crash_still_runs_its_declared_reset(tmp_path, monkeypatch) -> None:
    gates, engine, runtime, store = wire(tmp_path, monkeypatch, verify=True, reset="no_change")
    engine.reset_outcome, engine.clean = "failed", True
    op_id = _crashed_recorded(runtime, engine, kind="wake", step="restore", effect="restore", outcome="partial",
                              evidence="restore:failed:state_not_known_clean", target="alpha")
    engine.resident = "alpha"
    done = _restart(runtime, op_id)
    assert engine.resets == 1, "the declared reset runs after the restart"
    assert (done.state, gates.state("dom")) == ("succeeded", "open")


# -- the matrix: every effect, every declared word, every attestation, direct and by query ----------------------------------

import itertools  # noqa: E402

from tests.test_transition_failure_semantics import EFFECTS, _invoke_op  # noqa: E402

WORDS = {"failed": None, "partial": "partial", "no_change": "no_change", "success": "success",
         "succeeded": "unknown", "missing": "unknown"}  # an unlisted word and a missing one read as unknown
ATTEST = ["absent", "unknown", "no_change"]
# Compatibility coverage, not regression proof: most of these cells (168 of 180 on the base) already passed before S8b.
# They pin the whole mapping so a later change cannot move a cell unseen.
CELLS = list(itertools.product(EFFECTS, WORDS, ATTEST, ["direct", "query"]))


def _expected(word: str, attest: str) -> str:
    if word == "failed":
        return "no_change" if attest == "no_change" else "partial"
    return WORDS[word]  # type: ignore[return-value]


@pytest.mark.parametrize(("op", "word", "attest", "via"), CELLS,
                         ids=[f"{op}-{word}-{attest}-{via}" for op, word, attest, via in CELLS])
def test_the_adapter_maps_every_declared_word_by_the_profile_for_every_effect(tmp_path, op, word, attest, via) -> None:
    body: dict[str, Any] = {"bytes": 1, "evidence_ref": "e"}
    if word != "missing":
        body["outcome"] = word
    key = "transition.query" if via == "query" else f"transition.{op}"
    profile = snapshot_profile() if attest == "absent" else attesting(**{op: attest})
    adapter = adapter_for(profile, FakeInvoke({key: Reply(200, body)}), tmp_path)
    if via == "direct":
        got = run(_invoke_op(adapter, op))
    else:
        got = run(adapter.query("dom", reset_intent() if op == "reset" else intent(op)))
    assert got.outcome == _expected(word, attest)


# -- a recovery that goes on to open the gate re-checks the load first (G14), by every continuation -----------------------

def _crash_for(runtime: Any, engine: Any, kind: str, case: str) -> str:
    """The three recoveries that continue to the open step: a query-settled restore, a query-settled reset, and a recorded
    cold settlement."""
    if case == "restore":
        engine.query_outcome = "success"
        executor = runtime.executor()
        begun = executor.store.begin(domain="dom", kind=kind, idempotency_key="g14", target="alpha",
                                     incarnation="inc-1", config_revision=1)
        op_id = begun.operation.op_id
        executor.store.write_intent(op_id, StepIntent(step="restore", effect_key=f"{op_id}:restore",
                                                      expected_incarnation="inc-1"))
        engine.resident = "alpha"
        return op_id
    if case == "reset":
        engine.query_outcome, engine.clean = "success", True
        executor = runtime.executor()
        begun = executor.store.begin(domain="dom", kind=kind, idempotency_key="g14", target="alpha",
                                     incarnation="inc-1", config_revision=1)
        op_id = begun.operation.op_id
        executor.store.write_intent(op_id, StepIntent(step="restore", effect_key=f"{op_id}:reset",
                                                      expected_incarnation="inc-1"))
        engine.resident = "alpha"
        return op_id
    op_id = _crashed_recorded(runtime, engine, kind=kind, step="restore", effect="reset", outcome="no_change",
                              evidence=case, target="alpha")
    engine.resident, engine.clean = "alpha", None  # the first restart cannot read the clean evidence
    return op_id


def _held_open(done: Any, gates: Any) -> None:
    assert (done.state, gates.state("dom")) == ("reconciling", "reconciling"), (done.state, done.step, done.evidence_ref)
    assert (done.step, done.step_outcome, done.evidence_ref) == ("open", "unknown", "load_unverified_at_resume")


G14_CASES = ["restore", "reset", *COLD]


@pytest.mark.parametrize("case", G14_CASES)
@pytest.mark.parametrize("kind", ["select", "wake"])
@pytest.mark.parametrize(("ready", "offering"), [(False, None), (True, "beta")])
def test_a_recovery_never_opens_the_gate_on_a_target_that_is_not_ready_or_not_the_offering(
        tmp_path, monkeypatch, kind, case, ready, offering) -> None:
    gates, engine, runtime, store = wire(tmp_path, monkeypatch, verify=True)
    op_id = _crash_for(runtime, engine, kind, case)
    cold = case in COLD
    engine.ready, engine.offering = ready, offering
    done = _restart(runtime, op_id)
    if cold:
        assert done.state == "reconciling" and gates.state("dom") == "reconciling"  # the clean evidence is unreadable
        engine.clean = True
        done = _restart(runtime, op_id)
    _held_open(done, gates)


@pytest.mark.parametrize("how", ["absent", "stale"])
@pytest.mark.parametrize("case", G14_CASES)
def test_a_recovery_never_opens_the_gate_when_the_resident_evidence_is_absent_or_stale(tmp_path, monkeypatch, case, how) -> None:
    gates, engine, runtime, store = wire(tmp_path, monkeypatch, verify=True,
                                         fresh_within_s=1e-9 if how == "stale" else None)
    op_id = _crash_for(runtime, engine, "wake", case)
    if how == "absent":
        engine.resident = None
    done = _restart(runtime, op_id)
    if case in COLD:
        engine.clean = True
        done = _restart(runtime, op_id)
    assert gates.state("dom") != "open" and done.state != "succeeded", (done.state, done.step, done.evidence_ref)


@pytest.mark.parametrize("case", G14_CASES)
@pytest.mark.parametrize("kind", ["select", "wake"])
def test_a_recovery_opens_the_gate_when_the_target_is_resident_and_ready(tmp_path, monkeypatch, case, kind) -> None:
    gates, engine, runtime, store = wire(tmp_path, monkeypatch, verify=True)
    op_id = _crash_for(runtime, engine, kind, case)
    done = _restart(runtime, op_id)
    if case in COLD:
        engine.clean = True
        done = _restart(runtime, op_id)
    assert (done.state, gates.state("dom")) == ("succeeded", "open"), (done.state, done.step, done.evidence_ref)


# -- the revalidation hold is one write, an old intent row still decodes, and the hold shows on the owner routes ------------

import json  # noqa: E402

from gateway.transition_store import _intent_from  # noqa: E402


def test_the_revalidation_hold_is_one_write_so_a_crash_between_intent_and_outcome_cannot_lose_the_recorded_evidence(
        tmp_path, monkeypatch) -> None:
    gates, engine, runtime, store = wire(tmp_path, monkeypatch, verify=True)
    op_id = _crashed_recorded(runtime, engine, kind="wake", step="restore", effect="reset", outcome="no_change",
                              evidence=COLD[0], target="alpha")
    engine.resident, engine.clean = "alpha", None  # unreadable: the restart holds a revalidation
    executor = runtime.executor()

    def crash(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("the process died between the intent and the outcome")

    monkeypatch.setattr(executor.store, "write_outcome", crash)

    async def go() -> None:
        try:
            await executor.reconcile_startup()
        except RuntimeError:
            pass
        await asyncio.sleep(0.2)

    run(go())
    held = executor.store.get(op_id)
    assert (held.evidence_ref or "").endswith(COLD[0]), "the hold carries the recorded evidence from its first write"
    monkeypatch.undo()
    engine.clean = True
    done = _restart(runtime, op_id)
    assert (done.state, gates.state("dom")) == ("succeeded", "open"), (done.state, done.evidence_ref)


@pytest.mark.parametrize("effect", ["restore", "reset", "revalidate"])
def test_a_step_intent_row_written_by_the_previous_release_still_decodes(effect) -> None:
    # The previous release stored exactly these three keys; the effect and block are derived, never stored.
    old = json.dumps({"step": "restore", "effect_key": f"op-1:{effect}", "expected_incarnation": "inc-1"}, sort_keys=True)
    decoded = _intent_from(old)
    assert (decoded.step, decoded.effect_key, decoded.expected_incarnation) == ("restore", f"op-1:{effect}", "inc-1")
    assert decoded.effect == ("reset" if effect == "reset" else "restore")


def test_the_hold_shows_on_the_owner_routes_without_a_retry_loop(tmp_path, monkeypatch) -> None:
    """GET gate reports ``reconciling`` and the operation id; GET the operation reports the step, the unknown outcome and
    the ``revalidate:`` evidence. Nothing retries on a timer: the next restart or the owner's resolve settles it."""
    import httpx
    from fastapi import APIRouter, FastAPI
    from types import SimpleNamespace
    from gateway.transition_admin import register_transition_routes

    gates, engine, runtime, store = wire(tmp_path, monkeypatch, verify=True)
    op_id = _crashed_recorded(runtime, engine, kind="wake", step="restore", effect="reset", outcome="no_change",
                              evidence=COLD[0], target="alpha")
    engine.resident, engine.clean = "alpha", None
    _restart(runtime, op_id)
    router = APIRouter(prefix="/admin/api")

    async def read_json(request: Any) -> Any:
        return await request.json()

    register_transition_routes(router, runtime=lambda: runtime, guard=lambda _r: SimpleNamespace(roles=("owner",)),
                               read_json=read_json)
    app = FastAPI()
    app.include_router(router)

    async def go() -> tuple[Any, Any]:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            gate = (await client.get("/admin/api/engines/domains/dom/gate")).json()
            op = (await client.get(f"/admin/api/engines/domains/dom/transitions/{op_id}")).json()["operation"]
            return gate, op

    gate, op = run(go())
    assert (gate["gate"], gate["op_id"]) == ("reconciling", op_id)
    assert (op["state"], op["step_outcome"]) == ("reconciling", "unknown")
    assert op["evidence_ref"] == f"revalidate:no_change:{COLD[0]}"


# -- the owner's continuation, a skipped restore and a crash after a settled hold (dot recheck 2299) --------------------------


def _resolve(runtime: Any, op_id: str, step: str) -> Any:
    """Resolve and wait for the resumed task in one loop (a task dies with the loop that started it)."""
    async def go() -> Any:
        executor = runtime.executor()
        await executor.resolve(op_id, step=step, outcome="success", evidence_ref="owner")
        # A settled row can precede task finalization. wait() joins that task and then re-reads the row.
        done = await asyncio.wait_for(executor.wait(op_id), timeout=10.0)
        assert done.state != "running", "the executor stopped without settling or holding the operation"
        return done

    return run(go())


def _held_at(runtime: Any, engine: Any, kind: str, step: str) -> str:
    """An operation held ``reconciling`` at a restore (its query is unknown) or at the open step (the load is unready)."""
    if step == "restore":
        op_id = _crash_for(runtime, engine, kind, "restore")
        engine.query_outcome = "unknown"
        done = _restart(runtime, op_id)
        assert (done.state, done.step) == ("reconciling", "restore")
    else:
        op_id = _crash_for(runtime, engine, kind, "restore")
        engine.ready = False
        done = _restart(runtime, op_id)
        assert (done.state, done.step) == ("reconciling", "open")
    return op_id


@pytest.mark.parametrize("step", ["restore", "open"])
@pytest.mark.parametrize("kind", ["select", "wake"])
def test_an_owner_resolution_never_opens_the_gate_on_a_target_that_is_not_ready(tmp_path, monkeypatch, kind, step) -> None:
    gates, engine, runtime, store = wire(tmp_path, monkeypatch, verify=True)
    op_id = _held_at(runtime, engine, kind, step)
    engine.ready = False
    done = _resolve(runtime, op_id, step)
    assert (done.state, gates.state("dom")) == ("reconciling", "reconciling"), (done.state, done.step, done.evidence_ref)
    assert (done.step, done.evidence_ref) == ("open", "load_unverified_at_resume")
    engine.ready = True
    done = _resolve(runtime, op_id, "open")
    assert (done.state, gates.state("dom")) == ("succeeded", "open"), (done.state, done.step, done.evidence_ref)


def _crashed_after_load(runtime: Any, engine: Any, kind: str) -> str:
    executor = runtime.executor()
    begun = executor.store.begin(domain="dom", kind=kind, idempotency_key="skip", target="alpha",
                                 incarnation="inc-1", config_revision=1)
    op_id = begun.operation.op_id
    executor.store.write_intent(op_id, StepIntent(step="load", effect_key=f"{op_id}:load", expected_incarnation=None))
    executor.store.write_outcome(op_id, "load", EffectResult(outcome="success", evidence_ref="loaded"))
    engine.resident = "alpha"
    return op_id


@pytest.mark.parametrize("kind", ["select", "wake"])
@pytest.mark.parametrize(("ready", "state"), [(False, "reconciling"), (True, "succeeded")])
def test_a_restore_that_is_skipped_on_recovery_still_checks_the_load_before_open(tmp_path, monkeypatch, kind, ready, state) -> None:
    gates, engine, runtime, store = wire(tmp_path, monkeypatch, verify=True)
    op_id = _crashed_after_load(runtime, engine, kind)
    engine.ready = ready
    done = _restart(runtime, op_id)
    assert done.state == state and gates.state("dom") == {"succeeded": "open"}.get(state, state), (done.state, done.step)
    if not ready:
        assert (done.step, done.evidence_ref) == ("open", "load_unverified_at_resume")


class Crash(BaseException):
    """The process died: nothing in the executor catches it."""


def _die_in(executor: Any, monkeypatch: Any, name: str) -> None:
    def crash(*_a: Any, **_k: Any) -> Any:
        raise Crash(name)

    monkeypatch.setattr(executor.store, name, crash)


def _restart_dying(runtime: Any) -> None:
    async def go() -> None:
        try:
            await runtime.executor().reconcile_startup()
        except Crash:
            pass

    run(go())


@pytest.mark.parametrize("kind", ["select", "wake"])
def test_a_crash_after_the_owner_settled_a_hold_recovers_on_the_next_start_without_another_owner_action(
        tmp_path, monkeypatch, kind) -> None:
    gates, engine, runtime, store = wire(tmp_path, monkeypatch, verify=True)
    op_id = _held_at(runtime, engine, kind, "restore")
    restores = engine.restores[:]
    executor = runtime.executor()
    with monkeypatch.context() as patch:
        _die_in(executor, patch, "resume")
        with pytest.raises(Crash):
            run(executor.resolve(op_id, step="restore", outcome="success", evidence_ref="owner"))
    row = executor.store.get(op_id)
    assert (row.state, row.step_outcome) == ("reconciling", "success"), "the settled outcome is committed, the resume is not"
    done = _restart(runtime, op_id)
    assert (done.state, gates.state("dom")) == ("succeeded", "open"), (done.state, done.step, done.evidence_ref)
    assert engine.restores == restores and engine.resets == 0, "the effect was not replayed"


@pytest.mark.parametrize("kind", ["select", "wake"])
def test_a_crash_after_a_revalidation_settled_recovers_on_the_next_start(tmp_path, monkeypatch, kind) -> None:
    gates, engine, runtime, store = wire(tmp_path, monkeypatch, verify=True)
    op_id = _crashed_recorded(runtime, engine, kind=kind, step="restore", effect="reset", outcome="no_change",
                              evidence=COLD[0], target="alpha")
    engine.resident, engine.clean = "alpha", None
    done = _restart(runtime, op_id)
    assert done.state == "reconciling"
    engine.clean = True
    executor = runtime.executor()
    with monkeypatch.context() as patch:
        _die_in(executor, patch, "resume")
        _restart_dying(runtime)
    row = executor.store.get(op_id)
    assert (row.state, row.step_outcome) == ("reconciling", "no_change"), (row.state, row.step_outcome)
    done = _restart(runtime, op_id)
    assert (done.state, gates.state("dom")) == ("succeeded", "open"), (done.state, done.step, done.evidence_ref)


# -- a revalidation keeps the recorded outcome (recheck 3) ---------------------------------------------------------------


def test_revalidation_keeps_a_recorded_partial_restore(tmp_path, monkeypatch) -> None:
    gates, engine, runtime, store = wire(tmp_path, monkeypatch, verify=True, reset="no_change")
    engine.reset_outcome, engine.clean = "failed", None  # the declared reset runs, but its clean check cannot be read
    op_id = _crashed_recorded(runtime, engine, kind="wake", step="restore", effect="restore", outcome="partial",
                              evidence="restore:failed:state_not_known_clean", target="alpha")
    engine.resident = "alpha"
    first = _restart(runtime, op_id)
    assert (first.state, gates.state("dom")) == ("reconciling", "reconciling"), (first.state, first.step)
    assert (first.evidence_ref or "").startswith("revalidate:"), first.evidence_ref
    assert engine.resets == 1
    engine.clean = True
    done = _restart(runtime, op_id)
    assert engine.resets == 1, "the declared reset ran exactly once across both restarts"
    assert (done.state, gates.state("dom")) == ("succeeded", "open"), (done.state, done.step, done.evidence_ref)


def test_a_revalidation_hold_carries_the_recorded_outcome_not_no_change(tmp_path, monkeypatch) -> None:
    gates, engine, runtime, store = wire(tmp_path, monkeypatch, verify=True, reset="no_change")
    engine.reset_outcome, engine.clean = "failed", None
    op_id = _crashed_recorded(runtime, engine, kind="wake", step="restore", effect="restore", outcome="partial",
                              evidence="restore:failed:state_not_known_clean", target="alpha")
    engine.resident = "alpha"
    first = _restart(runtime, op_id)
    # The first restart left a revalidation hold, with the reset run exactly once.
    assert (first.state, gates.state("dom")) == ("reconciling", "reconciling")
    assert (first.evidence_ref or "").startswith("revalidate:") and engine.resets == 1, (first.evidence_ref, engine.resets)
    executor = runtime.executor()
    seen: list[tuple[str, str | None]] = []
    real = executor.store.write_outcome

    def spy(op: str, step: Any, result: Any) -> Any:
        seen.append((result.outcome, result.evidence_ref))
        return real(op, step, result)

    monkeypatch.setattr(executor.store, "write_outcome", spy)
    engine.clean = True
    done = _restart(runtime, op_id)
    # The second restart settled the hold: something was written, and it is the reset's cold settlement, never a no_change
    # that replaced the engine's word.
    assert seen, "the revalidation settled nothing (a test that skips the settlement must fail here)"
    assert all(outcome != "no_change" or (evidence or "").startswith("restore:reset") for outcome, evidence in seen), seen
    assert (done.state, gates.state("dom")) == ("succeeded", "open"), (done.state, done.step, done.evidence_ref)
    assert engine.resets == 1, "the reset count did not change"


# -- an unknown reset is not run again; a hold from the previous format still re-reads the clean check (review 2327) -------


@pytest.mark.parametrize("crash_before_finish", [False, True])
def test_a_reset_whose_outcome_is_unknown_is_never_run_again_by_the_next_restart(tmp_path, monkeypatch, crash_before_finish) -> None:
    gates, engine, runtime, store = wire(tmp_path, monkeypatch, verify=True, reset="no_change")
    engine.reset_outcome, engine.query_outcome, engine.clean = "unknown", "unknown", True
    op_id = _crashed_recorded(runtime, engine, kind="wake", step="restore", effect="restore", outcome="partial",
                              evidence="restore:failed:state_not_known_clean", target="alpha")
    engine.resident = "alpha"
    executor = runtime.executor()
    if crash_before_finish:  # the process dies after the hold is written and before the operation is finished
        with monkeypatch.context() as patch:
            _die_in(executor, patch, "finish")
            _restart_dying(runtime)
    else:
        first = _restart(runtime, op_id)
        assert (first.state, gates.state("dom")) == ("reconciling", "reconciling")
    assert engine.resets == 1
    row = executor.store.get(op_id)
    second = _restart(runtime, op_id)
    assert engine.resets == 1, "the second restart queries the dispatched reset; it does not run it again"
    assert (second.state, gates.state("dom")) == ("reconciling", "reconciling")
    assert not (row.evidence_ref or "").startswith("revalidate:"), "the held reset is not rewritten into the stale partial"


@pytest.mark.parametrize("evidence", ["restore:failed:state_not_known_clean", "reset:target_not_verified_clean"])
@pytest.mark.parametrize("clean", [True, False])
def test_a_hold_written_in_the_previous_format_re_reads_the_clean_check(tmp_path, monkeypatch, evidence, clean) -> None:
    gates, engine, runtime, store = wire(tmp_path, monkeypatch, verify=True, reset="no_change")
    engine.clean = clean
    executor = runtime.executor()
    begun = executor.store.begin(domain="dom", kind="wake", idempotency_key="old-hold", target="alpha",
                                 incarnation="inc-1", config_revision=1)
    op_id = begun.operation.op_id
    executor.store.write_intent(op_id, StepIntent(step="restore", effect_key=f"{op_id}:restore:revalidate",
                                                  expected_incarnation="inc-1"),
                                EffectResult(outcome="unknown", evidence_ref=f"revalidate:{evidence}"))
    executor.store.finish(op_id, "reconciling", "reconciling")
    engine.resident = "alpha"
    done = _restart(runtime, op_id)
    want = ("succeeded", "open") if clean else ("failed_closed", "failed_closed")
    assert (done.state, gates.state("dom")) == want, (done.state, done.step, done.evidence_ref)
    assert engine.resets == 0, "the reset already ran; it is not run again"
    cleans = [call for call in engine.calls if call[0] == "transition.clean"]
    assert len(cleans) == 1, "the clean check was read once, not skipped"


def test_cancelling_after_a_successful_finish_keeps_the_gate_open(tmp_path, monkeypatch) -> None:
    """Cancellation after the durable success and cache publication cannot re-hold the gate."""
    _cancel_at_finish(tmp_path, monkeypatch, finished=True)


def test_cancelling_before_finish_reholds_the_gate(tmp_path, monkeypatch) -> None:
    """Cancellation before the finish commit must still hold the running operation for recovery."""
    _cancel_at_finish(tmp_path, monkeypatch, finished=False)


def test_a_stalled_cancellation_read_still_holds_the_gate_and_releases_the_lock(tmp_path, monkeypatch) -> None:
    """The cancellation reads the row to keep a finished gate open; a read that does not return in time holds instead."""
    _cancel_at_finish(tmp_path, monkeypatch, finished=False, stall_read=True)


def _cancel_at_finish(tmp_path, monkeypatch, *, finished: bool, stall_read: bool = False) -> None:
    gates, engine, runtime, store = wire(tmp_path, monkeypatch, verify=True, reset="no_change")
    engine.clean, engine.resident = True, "alpha"
    executor = runtime.executor()
    begun = executor.store.begin(domain="dom", kind="wake", idempotency_key="finish-cancellation", target="alpha",
                                 incarnation="inc-1", config_revision=1)
    op_id = begun.operation.op_id
    executor.store.write_intent(op_id, StepIntent(step="restore", effect_key=f"{op_id}:restore:revalidate",
                                                  expected_incarnation="inc-1"),
                                EffectResult(outcome="unknown",
                                             evidence_ref="revalidate:restore:failed:state_not_known_clean"))
    executor.store.finish(op_id, "reconciling", "reconciling")

    async def go() -> None:
        loop = asyncio.get_running_loop()
        paused = asyncio.Event()
        worker_returned = asyncio.Event()
        release_worker = threading.Event()
        real_finish = executor.store.finish
        task = None

        def finish(op: str, state: str, gate: str) -> Any:
            if (op, state, gate) != (op_id, "succeeded", "open"):
                return real_finish(op, state, gate)
            try:
                if finished:
                    done = real_finish(op, state, gate)
                # Stop either before the commit or after the real commit AND note_write.
                loop.call_soon_threadsafe(paused.set)
                assert release_worker.wait(timeout=10.0), "the finish worker was not released"
                return done if finished else real_finish(op, state, gate)
            finally:
                loop.call_soon_threadsafe(worker_returned.set)

        real_get = executor.store.get
        stalled = threading.Event()  # set after the cancel: the handler's read then blocks until released

        def get(op: str) -> Any:
            if stalled.is_set() and op == op_id:
                assert release_worker.wait(timeout=10.0), "the stalled read was not released"
            return real_get(op)

        monkeypatch.setattr(executor.store, "finish", finish)
        if stall_read:
            monkeypatch.setattr("gateway.transition_executor.CANCEL_READ_DEADLINE_S", 0.2)
            monkeypatch.setattr(executor.store, "get", get)
        try:
            await asyncio.wait_for(executor.reconcile_startup(), timeout=10.0)
            task = executor._tasks[op_id]
            await asyncio.wait_for(paused.wait(), timeout=10.0)
            before = await asyncio.to_thread(executor.store.get, op_id)
            assert before is not None
            expected_before = ("succeeded", "open") if finished else ("running", "closed")
            assert (before.state, gates.state("dom")) == expected_before
            assert not task.done(), "the finish worker must still be blocked"
            if stall_read:
                stalled.set()
            assert task.cancel(), "cancel the captured executor task, not the observer"
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(asyncio.shield(task), timeout=2.0 if stall_read else 10.0)
            after = await asyncio.to_thread(real_get, op_id)
            assert after is not None
            expected_after = ("succeeded", "open") if finished else ("running", "reconciling")
            assert (after.state, gates.state("dom")) == expected_after
            assert executor._recovery_pending is (not finished)
            assert not executor._lock_for("dom").locked()
            # Inspect the cancellation result before allowing the worker to commit or return.
            release_worker.set()
            await asyncio.wait_for(worker_returned.wait(), timeout=10.0)
            settled = await asyncio.to_thread(executor.store.get, op_id)
            assert settled is not None
            assert (settled.state, gates.state("dom")) == ("succeeded", "open")
        finally:
            # A failed assertion/watchdog must not strand a worker or let loop shutdown do the cancellation.
            release_worker.set()
            if task is None:
                task = executor._tasks.get(op_id)
            if task is not None:
                if not task.done():
                    task.cancel()
                await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), timeout=10.0)

    run(go())


# -- a failed durable finalization marks recovery pending (dot review of 51faf1338) -------------------------------------


def test_a_finish_that_fails_twice_leaves_no_wedged_domain_after_storage_recovers(tmp_path, monkeypatch) -> None:
    """An effect settles unknown; the normal finish and the hold's finish both fail transiently (a real SQLite store).
    The mutex is released, the gate stays held in memory, the next admission recovers the row to a durable reconciling
    state, and the owner resolves it without a process restart."""
    gates, engine, runtime, store = wire(tmp_path, monkeypatch)
    engine.release_outcome = "unknown"
    executor = runtime.executor()
    real = executor.store.finish
    calls = {"n": 0}

    def flaky(*args: Any, **kwargs: Any) -> Any:
        calls["n"] += 1
        if calls["n"] <= 2:
            raise OSError("database is locked")
        return real(*args, **kwargs)

    async def go() -> None:
        await executor.reconcile_startup()
        monkeypatch.setattr(executor.store, "finish", flaky)
        began = await executor.submit(domain="dom", kind="select", idempotency_key="wedge", target="beta")
        op_id = began.operation.op_id
        for _ in range(100):
            if op_id not in executor._tasks:
                break
            await asyncio.sleep(0.02)
        assert calls["n"] == 2, "the normal finish and the hold's finish both failed"
        assert not executor._lock_for("dom").locked(), "the mutex is released"
        row = await asyncio.to_thread(executor.store.get, op_id)
        assert row.state == "running", "storage never took the hold"
        assert gates.state("dom") == "reconciling", "the hold is kept in memory"
        # Storage works again. The next admission recovers the row before it accepts work.
        again = await executor.submit(domain="dom", kind="select", idempotency_key="after", target="beta")
        row = await asyncio.to_thread(executor.store.get, op_id)
        assert (row.state, gates.state("dom")) == ("reconciling", "reconciling"), (row.state, type(again).__name__)
        assert type(again).__name__ == "Conflict", "no new work begins while the row is held"
        await executor.resolve(op_id, step="release", outcome="unknown", evidence_ref="owner")  # accepted, not StaleOutcome

    run(go())


# -- committed publications are ordered, including cancelled finish workers ------------------------------------------


def _durable_gate(gates: Any, domain: str = "dom") -> tuple[Any, ...]:
    import sqlite3

    with sqlite3.connect(gates.path) as connection:
        return connection.execute(
            "SELECT state, op_id, generation FROM transition_gate WHERE domain = ?", (domain,)).fetchone()


class _FinishPublicationBarrier:
    """Pause one finish both before its real transaction and after COMMIT, before note_write."""

    def __init__(self, monkeypatch: Any, store: Any, *, state: str, gate: str,
                 op_id: Any = None, allow_commit: bool = False) -> None:
        self.precommit = asyncio.Event()
        self.committed = asyncio.Event()
        self.returned = asyncio.Event()
        self.entered = threading.Event()
        self.allow_commit = threading.Event()
        self.allow_publish = threading.Event()
        self.errors: list[BaseException] = []
        if allow_commit:
            self.allow_commit.set()
        loop = asyncio.get_running_loop()
        selected = threading.local()
        real_finish, real_transaction = store.finish, store._transaction

        def finish(op: str, final: str, held: str) -> Any:
            if (final, held) != (state, gate) or (op_id is not None and op != op_id):
                return real_finish(op, final, held)
            selected.active = True
            self.entered.set()
            try:
                return real_finish(op, final, held)
            except BaseException as exc:
                self.errors.append(exc)
                raise
            finally:
                selected.active = False
                loop.call_soon_threadsafe(self.returned.set)

        def transaction(work: Any) -> Any:
            if not getattr(selected, "active", False):
                return real_transaction(work)
            loop.call_soon_threadsafe(self.precommit.set)
            assert self.allow_commit.wait(10), "finish did not get its commit release"
            done = real_transaction(work)
            loop.call_soon_threadsafe(self.committed.set)
            assert self.allow_publish.wait(10), "finish did not get its publication release"
            return done

        monkeypatch.setattr(store, "finish", finish)
        monkeypatch.setattr(store, "_transaction", transaction)

    async def wait(self, event: asyncio.Event) -> None:
        await asyncio.wait_for(event.wait(), timeout=10)

    async def drain(self, executor: Any) -> None:
        self.allow_commit.set()
        self.allow_publish.set()
        tasks = list(executor._tasks.values())
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=10)
        if self.entered.is_set():
            await self.wait(self.returned)
        assert not self.errors, self.errors


async def _cancel_publication_task(executor: Any, task: Any) -> None:
    assert task.cancel(), "cancel the executor task, not its observer"
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(asyncio.shield(task), timeout=10)
    assert not executor._lock_for("dom").locked()


class _PublicationVerdictStep:
    def __init__(self, outcome: str, verdict: str) -> None:
        self.outcome, self.verdict = outcome, verdict

    def applies(self, operation: Any, adapter: Any) -> bool:
        return True

    async def run(self, ctx: Any) -> str:
        op = ctx.operation
        step = StepIntent(step="release", effect_key=f"{op.op_id}:release",
                          expected_incarnation=op.incarnation)
        held = EffectResult(outcome="unknown") if self.outcome == "unknown" else None
        await asyncio.to_thread(ctx.store.write_intent, op.op_id, step, held)
        if held is None:
            await asyncio.to_thread(ctx.store.write_outcome, op.op_id, "release",
                                    EffectResult(outcome=self.outcome))
        return self.verdict


def _publication_wake(executor: Any) -> str:
    begun = executor.store.begin(domain="dom", kind="wake", idempotency_key="publication-a", target="alpha",
                                 incarnation="inc-1", config_revision=1)
    op_id = begun.operation.op_id
    executor.store.write_intent(
        op_id, StepIntent(step="restore", effect_key=f"{op_id}:restore:revalidate", expected_incarnation="inc-1"),
        EffectResult(outcome="unknown", evidence_ref="revalidate:restore:failed:state_not_known_clean"))
    executor.store.finish(op_id, "reconciling", "reconciling")
    return op_id


def test_cancel_before_finish_reopens_only_after_commit(tmp_path, monkeypatch) -> None:
    _successful_publication_window(tmp_path, monkeypatch, before_commit=True, newer_hold=False)


def test_cancel_between_commit_and_publish_preserves_terminal_row(tmp_path, monkeypatch) -> None:
    _successful_publication_window(tmp_path, monkeypatch, before_commit=False, newer_hold=False)


def test_old_finish_publication_cannot_open_over_newer_reconciling_operation(tmp_path, monkeypatch) -> None:
    _successful_publication_window(tmp_path, monkeypatch, before_commit=False, newer_hold=True)


def _successful_publication_window(tmp_path: Any, monkeypatch: Any, *,
                                   before_commit: bool, newer_hold: bool) -> None:
    from gateway.transition_gate import TransitionPolicy, TransitionUnavailable, admit

    gates, engine, runtime, _ = wire(tmp_path, monkeypatch, verify=True, reset="no_change")
    engine.clean, engine.resident = True, "alpha"
    executor = runtime.executor()
    a_id = _publication_wake(executor)
    real_get = executor.store.get

    async def go() -> None:
        barrier = _FinishPublicationBarrier(monkeypatch, executor.store, op_id=a_id,
                                            state="succeeded", gate="open", allow_commit=not before_commit)
        try:
            await asyncio.wait_for(executor.reconcile_startup(), timeout=10)
            task = executor._tasks[a_id]
            await barrier.wait(barrier.precommit if before_commit else barrier.committed)
            a = await asyncio.to_thread(real_get, a_id)
            assert a.state == ("running" if before_commit else "succeeded")
            assert _durable_gate(gates)[:2] == (("closed" if before_commit else "open"), a_id)
            assert gates.state("dom") == "closed"
            assert executor._lock_for("dom").locked()
            assert not task.done()
            await _cancel_publication_task(executor, task)
            assert executor._recovery_pending is before_commit
            assert (await asyncio.to_thread(real_get, a_id)).state == a.state
            assert _durable_gate(gates)[:2] == (("closed" if before_commit else "open"), a_id)
            assert gates.state("dom") == ("reconciling" if before_commit else "closed")
            if before_commit:
                barrier.allow_commit.set()
                await barrier.wait(barrier.committed)
                assert (await asyncio.to_thread(real_get, a_id)).state == "succeeded"
                assert _durable_gate(gates)[:2] == ("open", a_id)
                assert gates.state("dom") == "reconciling"
            assert not barrier.returned.is_set()
            b_id = None
            if newer_hold:
                monkeypatch.setattr(executor, "_steps", {"release": _PublicationVerdictStep("unknown", "reconcile")})
                begun = await executor.submit(domain="dom", kind="select", idempotency_key="publication-b", target="beta")
                b_id = begun.operation.op_id
                b = await asyncio.wait_for(executor.wait(b_id), timeout=10)
                assert (b.state, b.step_outcome) == ("reconciling", "unknown")
                assert _durable_gate(gates)[:2] == ("reconciling", b_id)
                assert gates.state("dom") == "reconciling" and gates.parked("dom") is None
                assert not executor._lock_for("dom").locked()
                assert not executor._recovery_pending
                with pytest.raises(TransitionUnavailable) as refused:
                    admit(TransitionPolicy(domain="dom", enabled=True), gates.state("dom"), {}, parked=False)
                assert refused.value.reason == "gate_reconciling"
            durable = _durable_gate(gates)
            barrier.allow_publish.set()
            await barrier.wait(barrier.returned)
            assert not barrier.errors
            assert (await asyncio.to_thread(real_get, a_id)).state == "succeeded"
            assert _durable_gate(gates) == durable
            assert gates.state("dom") == ("reconciling" if newer_hold else "open")
            assert gates.parked("dom") is None
            assert not executor._lock_for("dom").locked()
            if newer_hold:
                b = await asyncio.to_thread(real_get, b_id)
                assert (b.state, b.step_outcome) == ("reconciling", "unknown")
                assert executor.reconciled()
                with pytest.raises(TransitionUnavailable) as refused:
                    admit(TransitionPolicy(domain="dom", enabled=True), gates.state("dom"), {}, parked=False)
                assert refused.value.reason == "gate_reconciling"
            await executor.ensure_reconciled()
            await asyncio.to_thread(gates.refresh_if_due)
            assert gates.state("dom") == ("reconciling" if newer_hold else "open")
            assert not executor._recovery_pending
        finally:
            await barrier.drain(executor)

    run(go())


def test_old_closed_publication_cannot_reclose_newer_success(tmp_path, monkeypatch) -> None:
    from gateway.transition_gate import TransitionPolicy, admit

    gates, engine, runtime, _ = wire(tmp_path, monkeypatch)
    executor = runtime.executor()

    async def go() -> None:
        await executor.reconcile_startup()
        original_steps = executor._steps
        monkeypatch.setattr(executor, "_steps", {"release": _PublicationVerdictStep("partial", "fail_closed")})
        barrier = _FinishPublicationBarrier(monkeypatch, executor.store, state="failed_closed",
                                            gate="failed_closed", allow_commit=True)
        try:
            begun = await executor.submit(domain="dom", kind="select", idempotency_key="closed-a", target="beta")
            a_id = begun.operation.op_id
            task = executor._tasks[a_id]
            await barrier.wait(barrier.committed)
            assert (await asyncio.to_thread(executor.store.get, a_id)).state == "failed_closed"
            assert _durable_gate(gates)[:2] == ("failed_closed", a_id)
            assert gates.state("dom") == "closed"
            await _cancel_publication_task(executor, task)
            assert not executor._recovery_pending
            monkeypatch.setattr(executor, "_steps", original_steps)
            begun = await executor.submit(domain="dom", kind="select", idempotency_key="open-b", target="beta")
            b_id = begun.operation.op_id
            b = await asyncio.wait_for(executor.wait(b_id), timeout=10)
            assert b.state == "succeeded"
            durable = _durable_gate(gates)
            assert durable[:2] == ("open", b_id)
            assert gates.state("dom") == "open" and gates.parked("dom") is None
            assert not executor._lock_for("dom").locked()
            assert not executor._recovery_pending
            barrier.allow_publish.set()
            await barrier.wait(barrier.returned)
            assert not barrier.errors
            assert (await asyncio.to_thread(executor.store.get, a_id)).state == "failed_closed"
            assert (await asyncio.to_thread(executor.store.get, b_id)).state == "succeeded"
            assert _durable_gate(gates) == durable
            assert gates.state("dom") == "open" and gates.parked("dom") is None
            assert not executor._lock_for("dom").locked()
            admit(TransitionPolicy(domain="dom", enabled=True), gates.state("dom"), {}, parked=False)
            await executor.ensure_reconciled()
            await asyncio.to_thread(gates.refresh_if_due)
            assert gates.state("dom") == "open"
        finally:
            await barrier.drain(executor)

    run(go())


def _publication_record(store: Any, key: str, *, kind: str = "select") -> Any:
    return store.begin(domain="dom", kind=kind, idempotency_key=key, target="alpha",
                       incarnation="inc-1", config_revision=1).operation


def test_gate_generations_cover_begin_resume_finish_and_duplicate_holds(tmp_path, monkeypatch) -> None:
    gates, _, runtime, _ = wire(tmp_path, monkeypatch)
    store = runtime.executor().store
    a = _publication_record(store, "generation-a")
    assert _durable_gate(gates) == ("closed", a.op_id, 1)
    store.write_intent(a.op_id, StepIntent(step="release", effect_key=f"{a.op_id}:release",
                                         expected_incarnation=a.incarnation),
                       EffectResult(outcome="unknown"))
    store.finish(a.op_id, "reconciling", "reconciling")
    assert _durable_gate(gates) == ("reconciling", a.op_id, 2)
    store.write_outcome(a.op_id, "release", EffectResult(outcome="success"))
    store.resume(a.op_id)
    assert _durable_gate(gates) == ("closed", a.op_id, 3)
    store.finish(a.op_id, "succeeded", "open")
    assert _durable_gate(gates) == ("open", a.op_id, 4)
    gates.force("dom", "reconciling")
    gates.note_write("dom", "open", clears_park=True, generation=4)
    gates.load()
    assert gates.state("dom") == "reconciling", "neither duplicate nor equal-version load removes a hold"
    b = _publication_record(store, "generation-b")
    assert _durable_gate(gates) == ("closed", b.op_id, 5)
    gates.note_write("dom", "reconciling", generation=2)
    gates.note_write("dom", "closed", generation=3)
    gates.note_write("dom", "open", clears_park=True, generation=4)
    assert gates.state("dom") == "closed"
    store.finish(b.op_id, "succeeded", "open")
    assert _durable_gate(gates) == ("open", b.op_id, 6)
    assert gates.state("dom") == "open"


@pytest.mark.parametrize("generation", [4, 5])
@pytest.mark.parametrize("clear", [False, True])
def test_rejected_publications_preserve_state_and_park_metadata(tmp_path, monkeypatch, generation, clear) -> None:
    gates, _, _, _ = wire(tmp_path, monkeypatch)
    gates.note_write("dom", "open", "newer-park", generation=5)
    gates.force("dom", "reconciling")
    gates.note_write("dom", "open", None if clear else "older-park",
                     clears_park=clear, generation=generation)
    assert (gates.state("dom"), gates.parked("dom")) == ("reconciling", "newer-park")


def test_newer_begin_carries_the_park_from_an_unpublished_finish(tmp_path, monkeypatch) -> None:
    gates, _, runtime, _ = wire(tmp_path, monkeypatch)
    store = runtime.executor().store
    a = _publication_record(store, "park-a", kind="park")
    real_note = gates.note_write
    delayed: list[tuple[Any, Any]] = []

    def note(*args: Any, **kwargs: Any) -> None:
        if kwargs["generation"] == 2:
            delayed.append((args, kwargs))
        else:
            real_note(*args, **kwargs)

    monkeypatch.setattr(gates, "note_write", note)
    store.finish(a.op_id, "succeeded", "open")
    assert gates.parked("dom") is None
    b = _publication_record(store, "park-b")
    assert _durable_gate(gates) == ("closed", b.op_id, 3)
    assert (gates.state("dom"), gates.parked("dom")) == ("closed", a.op_id)
    assert len(delayed) == 1
    args, kwargs = delayed[0]
    real_note(*args, **kwargs)
    assert (gates.state("dom"), gates.parked("dom")) == ("closed", a.op_id)


def test_existing_gate_database_migrates_generation_without_reopening(tmp_path) -> None:
    import sqlite3
    from gateway.transition_gate import GateStore
    from gateway.transition_store import SqliteOperationStore

    path = tmp_path / "legacy-transition.db"
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE transition_gate (domain TEXT PRIMARY KEY, state TEXT NOT NULL, "
                           "op_id TEXT, updated REAL NOT NULL)")
        connection.execute("INSERT INTO transition_gate VALUES ('dom', 'failed_closed', NULL, 0)")
    gates = GateStore(path)
    gates.load()
    assert gates.readable() and gates.state("dom") == "failed_closed"
    assert _durable_gate(gates) == ("failed_closed", None, 0)
    store = SqliteOperationStore(gates)
    a = _publication_record(store, "after-migration")
    assert _durable_gate(gates) == ("closed", a.op_id, 1)
    store.finish(a.op_id, "succeeded", "open")
    assert _durable_gate(gates) == ("open", a.op_id, 2)
    gates.load()
    assert gates.state("dom") == "open"


def _pause_gate_snapshot(monkeypatch: Any, gates: Any) -> tuple[Any, Any, Any]:
    """Stop after reading gate rows but before reading park rows in that same load."""
    from concurrent.futures import ThreadPoolExecutor

    read = threading.Event()
    release = threading.Event()
    real_connect = gates._connect

    class Cursor:
        def __init__(self, cursor: Any) -> None:
            self.cursor = cursor

        def fetchall(self) -> Any:
            rows = self.cursor.fetchall()
            read.set()
            assert release.wait(10), "load snapshot was not released"
            return rows

    class Connection:
        def __init__(self) -> None:
            self.connection = real_connect()

        def __enter__(self) -> Any:
            self.connection.__enter__()
            return self

        def __exit__(self, *args: Any) -> Any:
            try:
                return self.connection.__exit__(*args)
            finally:
                self.connection.close()

        def __getattr__(self, name: str) -> Any:
            return getattr(self.connection, name)

        def execute(self, sql: str, *args: Any) -> Any:
            cursor = self.connection.execute(sql, *args)
            if sql == "SELECT domain, state, generation FROM transition_gate":
                return Cursor(cursor)
            return cursor

    monkeypatch.setattr(gates, "_connect", Connection)
    pool = ThreadPoolExecutor(max_workers=1)
    future = pool.submit(gates.load)
    return read, release, (pool, future)


@pytest.mark.parametrize("prior_kind", [None, "select", "park"])
def test_delayed_load_cannot_replace_newer_publication_or_park(tmp_path, monkeypatch, prior_kind) -> None:
    gates, _, runtime, _ = wire(tmp_path, monkeypatch)
    store = runtime.executor().store
    gates.load()
    if prior_kind is not None:
        a = _publication_record(store, "load-a", kind=prior_kind)
        store.finish(a.op_id, "succeeded", "open")
    read, release, (pool, future) = _pause_gate_snapshot(monkeypatch, gates)
    try:
        assert read.wait(10), "load did not reach its snapshot barrier"
        b = _publication_record(store, "load-b", kind="park" if prior_kind != "park" else "select")
        store.finish(b.op_id, "succeeded", "open")
        expected_park = None if prior_kind == "park" else b.op_id
        durable = _durable_gate(gates)
        assert (gates.state("dom"), gates.parked("dom")) == ("open", expected_park)
        release.set()
        future.result(timeout=10)
        assert _durable_gate(gates) == durable
        assert (gates.state("dom"), gates.parked("dom")) == ("open", expected_park)
    finally:
        release.set()
        try:
            future.result(timeout=10)
        finally:
            pool.shutdown(wait=True)


def test_load_reads_gate_and_park_from_one_snapshot(tmp_path, monkeypatch) -> None:
    from gateway.transition_gate import GateStore

    gates, _, runtime, _ = wire(tmp_path, monkeypatch)
    store = runtime.executor().store
    a = _publication_record(store, "snapshot-a", kind="park")
    store.finish(a.op_id, "succeeded", "open")
    reader = GateStore(gates.path)
    read, release, (pool, future) = _pause_gate_snapshot(monkeypatch, reader)
    try:
        assert read.wait(10), "reader did not reach its snapshot barrier"
        b = _publication_record(store, "snapshot-b")
        store.finish(b.op_id, "succeeded", "open")
        release.set()
        future.result(timeout=10)
        assert (reader.state("dom"), reader.parked("dom")) == ("open", a.op_id)
        assert (gates.state("dom"), gates.parked("dom")) == ("open", None)
        reader.load()
        assert (reader.state("dom"), reader.parked("dom")) == ("open", None)
    finally:
        release.set()
        try:
            future.result(timeout=10)
        finally:
            pool.shutdown(wait=True)


def _autotile_cli_runtime() -> dict[str, Any]:
    import runpy

    script = Path(__file__).resolve().parents[1] / "skills/autotile-edge-stitch/scripts/runtime.py"
    return runpy.run_path(str(script))


def test_autotile_comfy_worker_args_round_trip_operator_values(tmp_path: Path) -> None:
    import argparse

    runtime = _autotile_cli_runtime()
    parser = argparse.ArgumentParser()
    runtime["add_comfy_args"](parser)
    args = parser.parse_args([
        "--comfy-url", "http://localhost:8188",
        "--comfy-input-dir", str(tmp_path / "input tiles"),
        "--comfy-output-dir", str(tmp_path / "output tiles"),
        "--inpaint-model-file", "tile model.gguf",
        "--unet-loader-node", "FixtureUNet",
        "--text-encoder-1", "text-one.safetensors",
        "--text-encoder-2", "text-two.safetensors",
        "--dual-clip-type", "fixture",
        "--dual-clip-loader-node", "FixtureCLIP",
        "--vae-file", "vae.safetensors",
        "--vae-loader-node", "FixtureVAE",
        "--inpaint-crop-node", "FixtureCrop",
        "--inpaint-stitch-node", "FixtureStitch",
    ])
    forwarded = runtime["comfy_cli_args"](args)
    assert parser.parse_args(forwarded) == args
    assert forwarded[forwarded.index("--comfy-output-dir") + 1] == str(tmp_path / "output tiles")
    assert len(forwarded) == 26


def test_autotile_comfy_worker_args_refuse_missing_operator_selection() -> None:
    from argparse import Namespace

    runtime = _autotile_cli_runtime()
    args = Namespace(
        comfy_url="http://localhost:8188", comfy_input_dir=Path("in"),
        comfy_output_dir=Path("out"), inpaint_model_file=" ",
        unet_loader_node="FixtureUNet", text_encoder_1="one", text_encoder_2="two",
        dual_clip_type="fixture", dual_clip_loader_node="FixtureCLIP",
        vae_file="vae", vae_loader_node="FixtureVAE",
        inpaint_crop_node="FixtureCrop", inpaint_stitch_node="FixtureStitch",
    )
    with pytest.raises(ValueError, match="--inpaint-model-file is required"):
        runtime["comfy_cli_args"](args)


def test_autotile_validator_refuses_oversize_tile_with_correct_quadrants(tmp_path: Path) -> None:
    import json
    import subprocess
    import sys

    image_module = pytest.importorskip("PIL.Image")
    pytest.importorskip("numpy")
    script = Path(__file__).resolve().parents[1] / "skills/autotile-edge-stitch/scripts/validate_tileset.py"
    (tmp_path / "detail").mkdir()
    (tmp_path / "manifest.json").write_text(
        json.dumps({"size": 8, "layers": [{"id": "detail"}]}), encoding="utf-8"
    )
    boxes = ((0, 0, 4, 4), (4, 0, 8, 4), (0, 4, 4, 8), (4, 4, 8, 8))
    for bits in range(16):
        image = image_module.new("RGBA", (12, 12) if bits == 1 else (8, 8))
        for index, box in enumerate(boxes):
            if bits & (1 << index):
                image.paste((10, 20, 30, 255), box)
        image.save(tmp_path / "detail" / f"tile_{bits:02d}.png")

    out = tmp_path / "reports"
    result = subprocess.run(
        [sys.executable, str(script), "--tileset", str(tmp_path), "--out", str(out)],
        capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    rows = json.loads((out / "validation_gate1.json").read_text(encoding="utf-8"))["detail"]
    assert rows[1] == {"bits": 1, "error": "expected 8x8 tile, got 12x12"}
    assert all(row["ok"] for index, row in enumerate(rows) if index != 1)
