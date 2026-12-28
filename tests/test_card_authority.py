"""The card rule with authority, at the places where work comes in: jobs, routes, the owner's switch and a caller that leaves."""

from __future__ import annotations

import asyncio
import contextlib
import json
from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest
from starlette.applications import Starlette
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse
from starlette.routing import Route

from gateway import card_jobs, card_rules, engine_egress, gpu_admission, job_retry_hint, media_jobs
from gateway.caller_watch import CallerWatchMiddleware
from gateway.card_rules import CardBusy, CardWaitCancelled
from gateway.engine_protocol import graph_round
from gateway.engine_protocol import jobs as protocol_jobs
from gateway.engine_protocol.types import JobRef, JobState, JobStatus
from gateway.node_graph_runner import GraphHost, NodeGraphRunner
from tests.support.graphics_cards import DECISIONS, MESH, PICTURES, SPEECH, Cards, run, settled, through_egress


def full(*engines, **options) -> Cards:
    """A card with no room beside the 3D engine's job."""
    cards = Cards(*engines, MESH, **options)
    cards.outside = 13800
    return cards


# ---- jobs ----------------------------------------------------------------------------------------------------------------


@pytest.fixture
def job(tmp_path, monkeypatch) -> str:
    monkeypatch.setattr(media_jobs, "DB_PATH", tmp_path / "jobs.db")
    media_jobs.init_db(media_jobs.DB_PATH)
    made = media_jobs.create(media_jobs.MediaJob(request_id="req-1", intent="image.generate", status=media_jobs.STATUS_RUNNING),
                             path=media_jobs.DB_PATH)
    return made.job_id


def stored(job_id: str) -> dict:
    return media_jobs.get(job_id, audience="internal", path=media_jobs.DB_PATH)


def asked_to_cancel(job_id: str) -> bool:
    return bool((stored(job_id).get("metadata") or {}).get("cancel_requested_at"))


def kinds(job_id: str) -> list[str]:
    return [event["event_type"] for event in media_jobs.events(job_id, audience="internal", path=media_jobs.DB_PATH)
            if event["event_type"] in (job_retry_hint.WAITING, job_retry_hint.READY)]


def test_a_job_whose_kind_cannot_be_read_counts_whole_and_runs(job, monkeypatch) -> None:
    cards = Cards(replace(PICTURES, job_mb={"song": 7000}))

    def broken(*_args, **_more):
        raise OSError("no store")

    async def go():
        monkeypatch.setattr(media_jobs, "get", broken)
        async with card_jobs.hold("pictures", job, cancelled=lambda: False, path=media_jobs.DB_PATH):
            assert cards.rules._held["pictures"].need_mb is None

    with through_egress(cards):
        run(go())


def test_a_job_counts_as_what_its_workflow_takes(job) -> None:
    song = media_jobs.create(media_jobs.MediaJob(request_id="req-2", intent="audio.generate", workflow="song",
                                                 status=media_jobs.STATUS_RUNNING), path=media_jobs.DB_PATH).job_id
    cards = Cards(replace(PICTURES, job_mb={"song": 7000}), DECISIONS)
    amounts = []

    async def go():
        for job_id in (song, job):
            async with card_jobs.hold("pictures", job_id, cancelled=lambda: False, path=media_jobs.DB_PATH):
                amounts.append(cards.rules._held["pictures"].need_mb)
            await cards.rules._settle(DECISIONS)

    with through_egress(cards):
        run(go())
    assert amounts == [7000, None]


def test_a_job_that_waits_says_so_and_says_when_it_goes_on(job) -> None:
    cards = full(DECISIONS)

    async def work():
        async with card_jobs.hold("decisions", job, cancelled=lambda: asked_to_cancel(job), path=media_jobs.DB_PATH):
            assert cards.rules.state()["held"] == {"decisions": 1}

    async def go():
        async with cards.rules.hold("mesh"):
            waiting = asyncio.create_task(work())
            await settled(cards.rules, 1)
            while not kinds(job):
                await asyncio.sleep(0.001)
            assert kinds(job) == [job_retry_hint.WAITING]
        cards.outside = 0
        await waiting

    with through_egress(cards):
        run(go())
    assert kinds(job) == [job_retry_hint.WAITING, job_retry_hint.READY]
    assert cards.rules.state()["held"] == {}


def test_two_jobs_that_need_the_same_pool_and_the_card_never_wait_for_each_other(job) -> None:
    """A 3D job gets its pool and then the card. A picture job of the same pool must take both in that order too."""
    cards = full(PICTURES)
    pool = asyncio.Lock()

    @contextlib.asynccontextmanager
    async def grant():
        async with pool:
            assert cards.rules.state()["held"].get("pictures") is None, "it holds the card while it waits for the pool"
            yield object()

    async def picture():
        async with gpu_admission.AdmissionScope(SimpleNamespace(grant=grant)):
            async with card_jobs.hold("pictures", job, cancelled=lambda: False, path=media_jobs.DB_PATH):
                pass

    async def go():
        await pool.acquire()
        drawing = asyncio.create_task(picture())
        await asyncio.sleep(0.02)
        async with card_jobs.hold("mesh", job, cancelled=lambda: False, path=media_jobs.DB_PATH):
            cards.outside = 0
        pool.release()
        await asyncio.wait_for(drawing, 5)

    with through_egress(cards):
        run(go())
    assert not any(cards.rules.state()["held"].values())


def test_a_job_that_need_not_wait_writes_no_event(job) -> None:
    cards = Cards(DECISIONS)

    async def go():
        async with card_jobs.hold("decisions", job, cancelled=lambda: False, path=media_jobs.DB_PATH):
            pass

    with through_egress(cards):
        run(go())
    assert kinds(job) == []


def test_a_cancelled_job_ends_its_wait_as_cancelled_and_leaves_no_place(job) -> None:
    cards = full(DECISIONS)

    async def work():
        async with card_jobs.hold("decisions", job, cancelled=lambda: asked_to_cancel(job), path=media_jobs.DB_PATH):
            raise AssertionError("the job went on")

    async def go():
        async with cards.rules.hold("mesh"):
            waiting = asyncio.create_task(work())
            await settled(cards.rules, 1)
            media_jobs.update_status(job, media_jobs.STATUS_RUNNING, metadata_patch={"cancel_requested_at": 1}, path=media_jobs.DB_PATH)
            with pytest.raises(media_jobs.CancellationPending):
                await waiting
            assert cards.rules.state()["waiting"] == []

    with through_egress(cards):
        run(go())


class OneJob:
    """An adapter with a submit, one poll and a refused result, that notes who holds the card at each step."""

    interface_version = 1

    def __init__(self, cards: Cards, job_id: str, refuse: bool = False) -> None:
        self.cards, self.job_id, self.refuse, self.seen = cards, job_id, refuse, []

    def note(self, step: str) -> None:
        self.seen.append((step, self.cards.rules.state()["held"].get("decisions", 0)))

    async def submit(self, conn, op, request):
        self.note("submit")
        if self.refuse:
            raise CardBusy("decisions")
        return JobRef(op, "up-1")

    async def poll(self, conn, ref):
        self.note("poll")
        return JobStatus(ref, JobState.failed)


def runtime_of(adapter):
    return SimpleNamespace(adapter=adapter, service_id="decisions", connection_for=lambda _op: None, poll_timing=lambda _op: (0.001, 5),
                           request=lambda _op, body: dict(body), result_context=lambda: None)


@pytest.mark.parametrize("saved,steps", [({}, ["submit", "poll"]), ({"protocol_job": "up-1"}, ["poll"])])
def test_a_job_holds_its_engine_from_before_the_submit_until_it_ends_also_after_a_restart(job, saved, steps) -> None:
    cards = Cards(DECISIONS)
    adapter = OneJob(cards, job)
    if saved:
        media_jobs.update_status(job, media_jobs.STATUS_RUNNING, metadata_patch=saved, path=media_jobs.DB_PATH)

    async def go():
        with pytest.raises(protocol_jobs.ProtocolError):
            await protocol_jobs.run(runtime_of(adapter), "x", {}, job_id=job)

    with through_egress(cards):
        run(go())
    assert adapter.seen == [(step, 1) for step in steps]
    assert cards.rules.state()["held"] == {}


def test_a_job_that_finds_no_room_leaves_no_sign_that_it_was_sent(job) -> None:
    """A mark would make the next run say that the engine may have the job."""
    cards = full(DECISIONS)
    cards.rules._job_wait_s = lambda: 0.05
    adapter = OneJob(cards, job)

    async def go():
        async with cards.rules.hold("mesh"):
            with pytest.raises(CardBusy) as refused:
                await protocol_jobs.run(runtime_of(adapter), "x", {}, job_id=job)
        return refused.value

    with through_egress(cards):
        error = run(go())
    assert adapter.seen == []
    assert not stored(job)["metadata"].get("protocol_submitting")
    assert (error.code, error.category, error.retryable, error.before_send) == ("resource_unavailable", "capacity", True, True)


def test_a_submit_that_the_gateway_refused_to_send_takes_its_mark_away(job) -> None:
    cards = Cards(DECISIONS)

    async def go():
        with pytest.raises(CardBusy):
            await protocol_jobs.run(runtime_of(OneJob(cards, job, refuse=True)), "x", {}, job_id=job)

    with through_egress(cards):
        run(go())
    assert stored(job)["metadata"]["protocol_submitting"] is False


def one_round(ctx, adapter, *, batching=None):
    host = GraphHost(engine=None, identity=None, problem=None, adapter=None, connection=None, limits=None,
                     control_timeout=lambda: 1, headers=None, batching=None, stages={})
    return NodeGraphRunner("binding", "adapter", host)._one_round(
        ctx=ctx, adapter=adapter, session=None, runtime=SimpleNamespace(wait_s=1, service_id="pictures"), op="generate",
        template_request=SimpleNamespace(params={}), manifest_inputs={}, offset=0, batching=batching, plan=None, target=1, probe=None,
        headers={}, binding={}, outputs={"result": {"media_type": "image/png"}}, limits=None, poll=None, label="test",
        failure_binding="binding", conn=None, retry_freed=lambda: False, staged={})


def round_context(job_id: str):
    return SimpleNamespace(job_id=job_id, inputs={}, generated={}, record_result_metadata=lambda _value: None,
                           record_progress=lambda _value: None, record_waiting=lambda _ahead=None: None, record_making=lambda _since=None: None)


GRAPH_ADAPTER = SimpleNamespace(label="Engine", compile=lambda *_args, **_kwargs: ({}, {}))


def test_a_picture_holds_the_card_for_its_round_and_frees_it_before_the_engine_is_asked_to_free_its_models(job, monkeypatch) -> None:
    cards = Cards(PICTURES)
    seen = []

    async def out_of_memory(*_args, **_kwargs):
        seen.append(("round", cards.rules.state()["held"]["pictures"], engine_egress.begin_unload("pictures")))
        raise graph_round.RoundFailure(graph_round.EXECUTION_FAILED, excerpt="torch.OutOfMemoryError: CUDA out of memory")

    async def free(_plan, _session):
        seen.append(("free", cards.rules.state()["held"]["pictures"], engine_egress.begin_unload("pictures")))
        engine_egress.end_unload("pictures")
        return True

    monkeypatch.setattr(graph_round, "run_round", out_of_memory)
    batching = SimpleNamespace(round_inputs=lambda _plan, _target: {}, free_after_refusal=free)
    with through_egress(cards):
        assert run(one_round(round_context(job), GRAPH_ADAPTER, batching=batching)) is None
    assert seen == [("round", 1, False), ("free", 0, True)]


def test_a_picture_that_finds_no_room_leaves_no_sign_that_it_was_sent(job, monkeypatch) -> None:
    cards = full(PICTURES)
    cards.rules._job_wait_s = lambda: 0.05

    async def never(*_args, **_kwargs):
        raise AssertionError("sent")

    monkeypatch.setattr(graph_round, "run_round", never)

    async def go():
        async with cards.rules.hold("mesh"):
            with pytest.raises(CardBusy):
                await one_round(round_context(job), GRAPH_ADAPTER)

    with through_egress(cards):
        run(go())
    assert not stored(job)["metadata"].get("protocol_submitting")


# ---- a caller that leaves --------------------------------------------------------------------------------------------------


def test_only_the_task_of_the_request_looks_whether_its_caller_is_gone() -> None:
    """Work that a request starts beside itself goes on when the caller leaves."""
    cards = full(DECISIONS, SPEECH)

    async def gone() -> bool:
        return True

    async def go():
        async with cards.rules.hold("mesh"):
            with card_rules.cancelled_by(gone):
                beside = asyncio.create_task(cards.rules.enter(DECISIONS))
                await settled(cards.rules, 1)
                with pytest.raises(CardWaitCancelled):
                    await cards.rules.enter(SPEECH)
        cards.outside = 0
        (await beside).leave()

    run(go())


@pytest.mark.parametrize("enabled", [True, False])
def test_a_request_that_waits_gives_up_its_place_when_its_client_goes(enabled: bool) -> None:
    """Behind two layers that run the handler in other tasks, as in the gateway."""
    cards = full(DECISIONS, wait_s=0.6)
    ended = []

    async def handler(request):
        await request.body()
        try:
            (await cards.rules.enter(DECISIONS)).leave()
        except CardBusy as error:
            ended.append(type(error))
            raise
        return JSONResponse({})

    class Layer(BaseHTTPMiddleware):
        async def dispatch(self, request, call_next):
            return await call_next(request)

    app = Starlette(routes=[Route("/x", handler, methods=["POST"])])
    app.add_middleware(CallerWatchMiddleware, enabled=lambda: enabled)
    app.add_middleware(Layer)
    app.add_middleware(Layer)

    async def go():
        left = asyncio.Event()
        messages = [{"type": "http.request", "body": b"{", "more_body": True}, {"type": "http.request", "body": b"}", "more_body": False}]

        async def receive():
            if messages:
                return messages.pop(0)
            await left.wait()
            return {"type": "http.disconnect"}

        async def send(_message):
            pass

        scope = {"type": "http", "method": "POST", "path": "/x", "raw_path": b"/x", "query_string": b"", "headers": [], "http_version": "1.1",
                 "scheme": "http", "server": ("t", 80), "client": ("t", 1), "root_path": "", "asgi": {"version": "3.0"}}
        async with cards.rules.hold("mesh"):
            request = asyncio.create_task(app(scope, receive, send))
            await settled(cards.rules, 1)
            left.set()
            await asyncio.gather(request, return_exceptions=True)
            assert cards.rules.state()["waiting"] == []

    run(go())
    assert ended == [CardWaitCancelled if enabled else CardBusy]


def test_a_streamed_answer_still_ends_and_sees_a_client_that_leaves() -> None:
    """The layer shares the one stream of messages with the answer's own look for a disconnect."""
    from starlette.responses import StreamingResponse

    async def handler(request):
        await request.body()

        async def parts():
            yield b"a"
            yield b"b"

        return StreamingResponse(parts())

    app = Starlette(routes=[Route("/x", handler, methods=["POST"])])
    app.add_middleware(CallerWatchMiddleware, enabled=lambda: True)

    async def go():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
            return (await client.post("/x", json={})).content

    assert run(go()) == b"ab"


# ---- one clear answer --------------------------------------------------------------------------------------------------------


def body_of(response) -> dict:
    return json.loads(response.body)["error"]


@pytest.mark.parametrize("reason,words,again", [
    ("card_busy", "The graphics card is busy with other work. Try again soon.", str(card_rules.RETRY_AFTER_S)),
    ("card_too_small", "This work needs more memory than the graphics card has.", None),
])
def test_every_route_answers_a_full_card_the_same_way(reason, words, again) -> None:
    import proxy

    refused = CardBusy("decisions", reason=reason)
    receipt = SimpleNamespace(metadata={}, request_id="r")
    answers = [proxy._transition_unavailable_response(refused), proxy._graph_failure_response(refused, "images"),
               proxy._stt_edge_answer(refused, None, receipt)[0]]
    for answer in answers:
        assert answer.status_code == 503
        assert (body_of(answer)["message"], body_of(answer)["code"]) == (words, "resource_unavailable")
        assert answer.headers.get("retry-after") == again


def test_an_adapter_never_calls_a_full_card_a_broken_connection() -> None:
    from pathlib import Path

    from gateway import stt_chunking, stt_failure
    from gateway.engine_protocol.executor import HttpV1Executor
    from gateway.engine_protocol.inline_tts import InlineTtsAdapter
    from gateway.engine_protocol.types import Connection

    cards = full(DECISIONS, wait_s=0.02)
    conn = Connection(address="http://127.0.0.1:9202")

    class Full:
        async def send(self, _wire, _timeouts):
            raise CardBusy("decisions")

    executor = object.__new__(HttpV1Executor)
    executor._remote_capability, executor._transport = None, Full()

    async def post_file(_path, _name):
        raise CardBusy("decisions")

    async def go():
        async with cards.rules.hold("mesh"):
            timeout = httpx.Timeout(5)
            for sending in (
                    lambda: InlineTtsAdapter._buffered("http://127.0.0.1:9202/v1/x", {}, b"", timeout, conn),
                    lambda: InlineTtsAdapter._streamed("http://127.0.0.1:9202/v1/x", {}, b"", timeout, conn),
                    lambda: executor._send(None, conn, []),
                    lambda: stt_chunking._send_part(post_file, Path("x"), "x", stt_failure.RunSite())):
                with pytest.raises(CardBusy):
                    await sending()

    with through_egress(cards):
        run(go())


# ---- the owner's switch --------------------------------------------------------------------------------------------------------


def test_the_gateway_only_watches_until_the_owner_switches_the_rule_on(monkeypatch) -> None:
    import proxy

    assert proxy.CARDS.rules._enabled() is False
    published = {**proxy.CONFIG_HOME.holder.current().config, "resource_admission": {
        "media_jobs": {}, "card_rules": {"enabled": True, "wait_s": 7, "job_wait_s": 9}}}
    monkeypatch.setattr(proxy.CONFIG_HOME, "holder", SimpleNamespace(current=lambda: SimpleNamespace(config=published)))
    rules = proxy.CARDS.rules
    assert (rules._enabled(), rules.wait_s(), rules._job_wait_s()) == (True, 7.0, 9)


def test_the_owner_switches_the_rule_on_and_off_through_the_configuration_api(tmp_path, monkeypatch) -> None:
    """The calls of docs/ops/CARD_RULES.md, with the shipped sections. The older limits of the same section keep the switch."""
    import proxy
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from gateway import admin_store, config_api, config_fold, config_runtime
    from gateway.admin_api import AdminContext

    db = tmp_path / "admin.db"
    admin_store.init_db(db)
    home = config_runtime.ConfigHome(config_runtime.load_sections())
    owner = AdminContext(subject="fixture-owner", roles=frozenset({"owner"}), auth_method="admin_key")

    def reload() -> None:
        layer = home.layer({}, path=db, registry={})
        home.publish(home.snapshot(home.attach(dict(layer.config), layer), layer=layer))

    reload()
    monkeypatch.setattr(proxy, "CONFIG_HOME", home)
    app = FastAPI()
    app.include_router(config_api.create_config_router(auth=lambda _request: owner, admin_path=db, home=lambda: home,
                                                       registry=lambda: {}, reload=reload))
    client, api = TestClient(app), "/admin/api/config"

    def revision() -> str:
        return client.get(f"{api}/sections/resource_admission").json()["revision"]

    def switch(query: str = "", value: object = True):
        return client.patch(f"{api}/changes{query}", json={
            "items": [{"section": "resource_admission", "pointer": "/card_rules/enabled", "op": "set", "value": value}],
            "if_match": {"resource_admission": revision()}, "note": "The card check decides"})

    enabled = proxy.CARDS.rules._enabled
    assert switch("?dry_run=1").status_code == 200 and enabled() is False
    assert switch(value="yes").status_code == 422 and enabled() is False
    changed = switch()
    assert changed.status_code == 200 and enabled() is True

    config_fold.put_media_job_admission(db, {"max_queue_depth": 3}, owner, expected_revision=revision())
    reload()
    assert enabled() is True and home.holder.current().config["resource_admission"]["media_jobs"]["max_queue_depth"] == 3

    reverted = client.post(f"{api}/changes/{changed.json()['change_id']}/revert",
                           json={"if_match": {"resource_admission": revision()}})
    assert reverted.status_code == 200, reverted.text
    assert enabled() is False
