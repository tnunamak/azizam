"""The one check before work starts on a graphics card: who passes, who waits, who is asked to leave (gateway/card_rules.py).

The cards are a small stand-in: a total, what each engine holds, and what programs outside the gateway hold.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from dataclasses import replace

import httpx
import pytest

from gateway import card_rules, engine_egress
from gateway.card_rules import CardBusy, CardWaitCancelled, Engine
from tests.support.fake_upstream import HandlerTransport
from tests.support.graphics_cards import (
    CHAT, DECISIONS, MESH, PICTURES, SPEECH, UNSAID, Cards, plan_of, run, settled, through_egress,
)

# ---- who passes ----------------------------------------------------------------------------------------------------------


def test_work_that_fits_starts_at_once_and_asks_nobody() -> None:
    cards = Cards(DECISIONS, SPEECH)
    cards.held = {"speech": {0: 700}}

    async def go():
        hold = await cards.rules.enter(DECISIONS)
        assert cards.rules.state()["held"] == {"decisions": 1}
        hold.leave()
        hold.leave()  # the end of an answer may be told twice
        assert cards.rules.state()["held"] == {}

    run(go())
    assert cards.asked == []
    assert cards.outcomes() == [("decisions", "passed")]


def test_a_picture_that_needs_the_card_asks_one_idle_engine_to_leave_and_starts() -> None:
    """The always-warm speech engine stays: the one large idle engine covers the shortage alone."""
    cards = Cards(PICTURES, DECISIONS, SPEECH)
    cards.held = {"decisions": {0: 5800}, "speech": {0: 700}}

    async def go():
        (await cards.rules.enter(PICTURES)).leave()

    run(go())
    assert cards.asked == ["decisions"]
    assert cards.outcomes() == [("pictures", "made_room")]


def test_no_engine_is_unloaded_when_there_is_room() -> None:
    cards = Cards(PICTURES, SPEECH)
    cards.held = {"speech": {0: 700}}
    run(cards.rules.enter(PICTURES))
    assert cards.asked == []


def test_nobody_is_unloaded_when_that_cannot_make_enough_room() -> None:
    cards = Cards(PICTURES, SPEECH, wait_s=0.05)
    cards.held, cards.outside = {"speech": {0: 700}}, 12000
    with pytest.raises(CardBusy) as refused:
        run(cards.rules.enter(PICTURES))
    assert (refused.value.reason, refused.value.retry_after_s) == ("card_busy", card_rules.RETRY_AFTER_S)
    assert cards.asked == []


def test_an_engine_at_work_is_never_asked_for_its_memory() -> None:
    cards = Cards(PICTURES, DECISIONS, wait_s=0.05)
    cards.held = {"decisions": {0: 5800}}

    async def go():
        await cards.rules.enter(DECISIONS)
        with pytest.raises(CardBusy):
            await cards.rules.enter(PICTURES)

    run(go())
    assert cards.asked == []


def test_an_engine_whose_own_queue_has_work_is_not_asked() -> None:
    cards = Cards(PICTURES, MESH, wait_s=0.05)
    cards.held, cards.queue = {"pictures": {0: 18000}}, ["running"]

    async def go():
        with pytest.raises(CardBusy):
            await cards.rules.enter(MESH)
        assert cards.asked == []
        cards.queue = []
        (await cards.rules.enter(MESH)).leave()

    run(go())
    assert cards.asked == ["pictures"]


def test_work_on_the_other_card_is_not_in_the_same_line() -> None:
    cards = Cards(PICTURES, CHAT)

    async def go():
        await cards.rules.enter(PICTURES)
        await cards.rules.enter(CHAT)

    run(go())
    assert cards.outcomes() == [("pictures", "passed"), ("chat", "passed")]


def test_more_than_the_card_has_is_refused_at_once() -> None:
    cards = Cards(Engine("huge", frozenset({0}), 30000))
    with pytest.raises(CardBusy) as refused:
        run(cards.rules.enter(cards.rules.plan.engines["huge"]))
    assert refused.value.reason == "card_too_small"


# ---- what is not known ---------------------------------------------------------------------------------------------------


def test_an_engine_that_states_no_amount_passes_and_is_recorded_as_unknown() -> None:
    cards = Cards(UNSAID)
    cards.outside = 24000
    run(cards.rules.enter(UNSAID))
    [row] = cards.rules.take_record()["decisions"]
    assert (row["outcome"], row["why"]) == ("passed", "no_amount")


def test_room_beside_an_engine_that_states_no_amount_cannot_be_proven() -> None:
    cards = Cards(UNSAID, DECISIONS, wait_s=0.05)

    async def go():
        working = await cards.rules.enter(UNSAID)
        with pytest.raises(CardBusy):
            await cards.rules.enter(DECISIONS)
        working.leave()
        await cards.rules.enter(DECISIONS)

    run(go())


def test_cards_that_cannot_be_read_stop_no_work() -> None:
    cards = Cards(PICTURES)
    cards.readable = False
    run(cards.rules.enter(PICTURES))
    [row] = cards.rules.take_record()["decisions"]
    assert (row["outcome"], row["why"]) == ("passed", "no_reading")


# ---- the wait ------------------------------------------------------------------------------------------------------------


def test_a_waiting_request_starts_when_the_other_job_ends() -> None:
    cards = Cards(MESH, PICTURES)

    async def go():
        job = await cards.rules.enter(MESH)
        waiting = asyncio.create_task(cards.rules.enter(PICTURES))
        await settled(cards.rules, 1)
        await asyncio.sleep(0.02)
        assert not waiting.done()
        job.leave()
        (await waiting).leave()

    run(go())
    assert cards.outcomes() == [("mesh", "passed"), ("pictures", "waited")]


def test_a_decision_with_a_backup_neither_waits_nor_unloads_anything() -> None:
    cards = Cards(PICTURES, DECISIONS, SPEECH)
    cards.held = {"speech": {0: 700}}

    async def go():
        await cards.rules.enter(PICTURES)
        started = time.monotonic()
        with card_rules.no_wait(), pytest.raises(CardBusy):
            await cards.rules.enter(DECISIONS)
        assert time.monotonic() - started < 10  # waiting its turn would take two minutes

    run(go())
    assert cards.asked == []
    assert cards.outcomes() == [("pictures", "passed"), ("decisions", "sent_elsewhere")]


def test_a_request_whose_client_is_gone_gives_up_its_place() -> None:
    cards = Cards(MESH, PICTURES)
    gone = False

    async def is_gone() -> bool:
        return gone

    async def go():
        nonlocal gone
        await cards.rules.enter(MESH)

        async def ask():
            with card_rules.cancelled_by(is_gone):
                await cards.rules.enter(PICTURES)

        waiting = asyncio.create_task(ask())
        await settled(cards.rules, 1)
        gone = True
        with pytest.raises(CardWaitCancelled):
            await waiting
        assert cards.rules.state()["waiting"] == []

    run(go())


def test_a_cancelled_task_leaves_no_place_and_no_holding() -> None:
    cards = Cards(MESH, PICTURES)

    async def go():
        await cards.rules.enter(MESH)
        waiting = asyncio.create_task(cards.rules.enter(PICTURES))
        await settled(cards.rules, 1)
        waiting.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await waiting
        assert cards.rules.state() == {"held": {"mesh": 1}, "waiting": [], "unloading": []}

    run(go())


def test_a_later_request_does_not_overtake_one_that_waits_for_the_card() -> None:
    cards = Cards(MESH, PICTURES, DECISIONS)

    async def go():
        job = await cards.rules.enter(MESH)
        picture = asyncio.create_task(cards.rules.enter(PICTURES))
        await settled(cards.rules, 1)
        decision = asyncio.create_task(cards.rules.enter(DECISIONS))  # it would fit beside the job
        await settled(cards.rules, 2)
        await asyncio.sleep(0.02)
        assert not decision.done()
        job.leave()
        await picture
        decision.cancel()

    run(go())


def test_an_engine_that_has_its_memory_already_passes_the_line() -> None:
    cards = Cards(MESH, PICTURES, SPEECH)
    cards.held = {"speech": {0: 700}}

    async def go():
        await cards.rules.enter(MESH)
        picture = asyncio.create_task(cards.rules.enter(PICTURES))
        await settled(cards.rules, 1)
        await cards.rules.enter(SPEECH)
        picture.cancel()

    run(go())
    assert cards.asked == []


def test_a_request_waits_for_the_unload_of_its_own_engine() -> None:
    cards = Cards(DECISIONS)

    async def go():
        assert cards.rules.begin_unload("decisions")
        waiting = asyncio.create_task(cards.rules.enter(DECISIONS))
        await settled(cards.rules, 1)
        cards.rules.end_unload("decisions")
        await waiting
        assert not cards.rules.begin_unload("decisions"), "a request is on its way there"

    run(go())


def test_two_unloads_of_one_engine_both_have_to_end() -> None:
    cards = Cards(DECISIONS)
    cards.rules.begin_unload("decisions")
    cards.rules.begin_unload("decisions")
    cards.rules.end_unload("decisions")
    assert cards.rules.state()["unloading"] == ["decisions"]
    cards.rules.end_unload("decisions")
    assert cards.rules.state()["unloading"] == []


def test_an_engine_that_keeps_its_memory_is_asked_once_and_the_wait_is_bounded() -> None:
    cards = Cards(PICTURES, DECISIONS, wait_s=0.5)
    cards.held, cards.keeps = {"decisions": {0: 5800}}, {"decisions"}
    with pytest.raises(CardBusy):
        run(cards.rules.enter(PICTURES))
    assert cards.asked == ["decisions"]


def test_no_unload_begins_for_a_request_whose_time_is_up() -> None:
    cards = Cards(PICTURES, DECISIONS)
    cards.held = {"decisions": {0: 5800}}
    with pytest.raises(CardBusy):
        run(cards.rules.enter(PICTURES, wait_s=0.0))
    assert cards.asked == []


# ---- switching it on and off ---------------------------------------------------------------------------------------------


def test_work_that_started_before_the_rule_decided_keeps_others_out_but_nothing_joins_it() -> None:
    cards = Cards(MESH, PICTURES, enabled=False, wait_s=0.05)

    async def go():
        early = await cards.rules.enter(MESH)
        await cards.rules.enter(PICTURES)  # watched only: both run, as before the rule
        cards.enabled = True
        with pytest.raises(CardBusy):
            await cards.rules.enter(MESH)
        early.leave()

    run(go())


def test_after_a_restart_an_engine_with_its_own_queue_counts_as_at_work_until_the_queue_is_empty() -> None:
    cards = Cards(MESH, PICTURES, wait_s=0.05)
    cards.queue = ["left from before"]

    async def go():
        with pytest.raises(CardBusy):
            await cards.rules.enter(MESH)
        cards.queue = []
        await cards.rules.enter(MESH)

    run(go())


def test_a_waiting_request_goes_when_the_owner_switches_the_rule_off() -> None:
    cards = Cards(MESH, PICTURES)

    async def go():
        await cards.rules.enter(MESH)
        waiting = asyncio.create_task(cards.rules.enter(PICTURES))
        await settled(cards.rules, 1)
        cards.enabled = False
        await waiting

    run(go())


# ---- watching only -------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("held,others,impatient,outcome", [
    ({}, (), False, "would_pass"),
    ({"decisions": {0: 5800}}, (), False, "would_ask"),
    ({"mesh": {0: 9000}}, ("mesh",), False, "would_wait"),
    ({"mesh": {0: 9000}}, ("mesh",), True, "would_send_elsewhere"),
])
def test_the_shadow_records_what_it_would_do_and_does_nothing(held, others, impatient, outcome) -> None:
    cards = Cards(PICTURES, DECISIONS, MESH, enabled=False)
    cards.held = held

    async def go():
        for name in others:
            await cards.rules.enter(cards.rules.plan.engines[name])
        with card_rules.no_wait() if impatient else contextlib.nullcontext():
            await cards.rules.enter(PICTURES)
        while cards.rules._shadow:
            await asyncio.sleep(0.001)

    run(go())
    assert ("pictures", outcome) in cards.outcomes()
    assert cards.asked == []


def test_the_rule_can_decide_for_one_engine_and_only_watch_the_others() -> None:
    cards = Cards(PICTURES, DECISIONS, MESH)
    cards.only, cards.queue = ["pictures"], ["running"]

    async def go():
        mesh = await cards.rules.enter(MESH)
        picture = asyncio.create_task(cards.rules.enter(PICTURES))  # named: it waits for the work that was only watched
        await settled(cards.rules, 1)
        (await cards.rules.enter(DECISIONS)).leave()  # not named: it goes at once, and past the one that waits
        mesh.leave()
        await picture
        before = await cards.rules.enter(MESH)  # not named: no room beside the picture, and it goes all the same
        cards.only = ["mesh"]
        late = asyncio.create_task(cards.rules.enter(MESH))  # named now: it does not join what was never checked
        await settled(cards.rules, 1)
        cards.only = ["pictures"]
        (await late).leave()
        before.leave()

    run(go())


def test_the_shadow_lets_an_unload_go_ahead_as_before() -> None:
    cards = Cards(DECISIONS, enabled=False)

    async def go():
        await cards.rules.enter(DECISIONS)
        assert cards.rules.begin_unload("decisions")

    run(go())


def test_a_fault_in_the_shadow_never_reaches_a_request(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    cards = Cards(DECISIONS, enabled=False)
    monkeypatch.setattr(cards.rules, "_judge", lambda *_a: 1 / 0)

    async def go():
        (await cards.rules.enter(DECISIONS)).leave()
        while cards.rules._shadow:
            await asyncio.sleep(0.001)

    run(go())
    assert "could not work out a verdict" in caplog.text


# ---- the way in ----------------------------------------------------------------------------------------------------------


class Open(httpx.AsyncByteStream):
    async def __aiter__(self):
        yield b"abc"

    async def aclose(self) -> None:
        pass


def test_a_streamed_answer_holds_the_card_until_it_is_closed() -> None:
    cards = Cards(DECISIONS)

    async def answer(_request):
        return httpx.Response(200, stream=Open())

    async def go():
        async with engine_egress.async_client(transport=HandlerTransport(answer)) as client:
            async with client.stream("POST", "http://127.0.0.1:9202/v1/x"):
                assert cards.rules.state()["held"] == {"decisions": 1}
            assert cards.rules.state()["held"] == {}

    with through_egress(cards):
        run(go())


@pytest.mark.parametrize("method,url", [
    ("GET", "http://127.0.0.1:9202/health"), ("POST", "http://127.0.0.1:9202/unload"),
    ("POST", "http://127.0.0.1:9201/free"), ("POST", "http://127.0.0.1:9201/upload/image"), ("POST", "http://127.0.0.1:9999/other"),
])
def test_a_read_a_control_call_and_another_address_are_no_work(method: str, url: str) -> None:
    cards = Cards(PICTURES, DECISIONS)

    async def go():
        async with engine_egress.async_client(transport=HandlerTransport(answer)) as client:
            await client.request(method, url)

    async def answer(_request):
        assert cards.rules.state()["held"].get("decisions") is None
        assert cards.rules.state()["held"].get("pictures") == 0
        return httpx.Response(200, json={})

    with through_egress(cards):
        run(go())
    assert cards.outcomes() == []


@pytest.mark.parametrize("fails", [True, False])
def test_a_request_that_fails_or_is_dropped_gives_the_card_back(fails: bool) -> None:
    cards = Cards(DECISIONS)

    async def answer(_request):
        if fails:
            raise httpx.ConnectError("refused")
        return httpx.Response(200, stream=Open())

    async def go():
        async with engine_egress.async_client(transport=HandlerTransport(answer)) as client:
            request = client.build_request("POST", "http://127.0.0.1:9202/v1/x")
            if fails:
                with pytest.raises(httpx.ConnectError):
                    await client.send(request, stream=True)
            else:
                await client.send(request, stream=True)  # nobody keeps or closes the answer
        import gc
        gc.collect()
        engine_egress.settle_dropped()
        assert cards.rules.state()["held"] == {}

    with through_egress(cards):
        run(go())


def test_an_adapter_with_its_own_socket_holds_the_card_too() -> None:
    cards = Cards(SPEECH)

    async def go():
        async with engine_egress.count_request("127.0.0.1", 9203):
            assert cards.rules.state()["held"] == {"speech": 1}
        assert cards.rules.state()["held"] == {}

    with through_egress(cards):
        run(go())


def test_an_unload_is_refused_while_a_request_that_passed_waits_to_be_sent() -> None:
    cards = Cards(DECISIONS)

    async def go():
        async with cards.rules.hold("decisions"):
            assert not engine_egress.begin_unload("decisions")
        assert engine_egress.begin_unload("decisions")
        engine_egress.end_unload("decisions")
        assert cards.rules.state()["unloading"] == []

    with through_egress(cards):
        run(go())


# ---- one amount for each kind of job -------------------------------------------------------------------------------------

STUDIO = replace(PICTURES, job_mb={"song": 7000})


def studio_job(cards: Cards, kind: str | None):
    return cards.rules.hold_for_job("pictures", kind=kind, cancelled=lambda: False, on_wait=lambda _s: None)


@pytest.mark.parametrize("kind,starts", [("song", True), ("picture", False), (None, False)])
def test_speech_starts_beside_a_song_and_waits_beside_a_job_that_states_no_amount(kind, starts) -> None:
    cards = Cards(STUDIO, DECISIONS, wait_s=0.05)

    async def go():
        async with studio_job(cards, kind):
            cards.queue = ["the job"]
            with contextlib.nullcontext() if starts else pytest.raises(CardBusy):
                (await cards.rules.enter(DECISIONS)).leave()

    run(go())


def test_a_large_job_does_not_join_the_place_of_a_small_one() -> None:
    """The model's ``CardRules-broken-small-join``: the picture would take the memory that the decision was promised."""
    cards = Cards(STUDIO, DECISIONS)

    async def picture():
        async with studio_job(cards, "picture"):
            pass

    async def go():
        async with studio_job(cards, "song"):
            deciding = await cards.rules.enter(DECISIONS)
            waiting = asyncio.create_task(picture())
            await settled(cards.rules, 1)
            (await cards.rules.enter(PICTURES, need_mb=6000)).leave()  # as much as was granted, or less, joins
            deciding.leave()
            await waiting
            with pytest.raises(CardBusy):  # the holding has the picture's amount now
                with card_rules.no_wait():
                    await cards.rules.enter(DECISIONS)

    run(go())


def test_what_a_large_job_left_counts_beside_a_small_one_until_a_new_reading_shows_it() -> None:
    """The model found this order: a reading, a picture that takes memory and ends, then a song."""
    cards = Cards(STUDIO, DECISIONS, wait_s=0.05)

    async def go():
        await cards.rules._fresh_reading()
        async with studio_job(cards, "picture"):
            cards.held = {"pictures": {0: 20000}}
        await cards.rules._settle(DECISIONS)
        async with studio_job(cards, "song"):
            old = cards.rules._reading
            assert cards.rules._judge(DECISIONS, old, None).kind == card_rules.SHORT

    run(go())


@pytest.mark.parametrize("queue,amount", [([], 7000), (["the picture"], None)])
def test_a_song_after_a_picture_counts_as_a_song_once_the_picture_is_done(queue, amount) -> None:
    cards = Cards(STUDIO)

    async def go():
        async with studio_job(cards, "picture"):
            pass
        cards.queue = queue
        async with studio_job(cards, "song"):
            assert cards.rules._held["pictures"].need_mb == amount

    run(go())


def test_the_requests_of_a_job_belong_to_its_place() -> None:
    cards = Cards(STUDIO, DECISIONS, wait_s=0.05)

    async def go():
        async with studio_job(cards, "song"):
            deciding = await cards.rules.enter(DECISIONS)
            own = await cards.rules.enter(STUDIO)
            deciding.leave()
            own.leave()
            (await cards.rules.enter(DECISIONS)).leave()
        await cards.rules.enter(DECISIONS)
        with pytest.raises(CardBusy):  # the same request outside the job counts whole
            await cards.rules.enter(STUDIO)

    run(go())


def test_only_the_job_itself_uses_its_place_and_only_while_it_lasts() -> None:
    cards = Cards(STUDIO, DECISIONS, wait_s=0.05)
    cards.rules._job_wait_s = lambda: 0.05

    async def go():
        ended = asyncio.Event()

        async def outlives():
            await ended.wait()
            await cards.rules.enter(STUDIO)

        async with studio_job(cards, "song"):
            cards.queue = ["the song"]
            await cards.rules.enter(DECISIONS)
            task = asyncio.create_task(outlives())
            with pytest.raises(CardBusy):  # another job, started inside this one, states its own amount
                async with studio_job(cards, "picture"):
                    pass
            (await cards.rules.enter(STUDIO)).leave()
        ended.set()
        with pytest.raises(CardBusy):
            await task

    run(go())


def test_a_job_that_is_closed_from_another_job_takes_nothing_from_it() -> None:
    cards = Cards(STUDIO, SPEECH, DECISIONS, wait_s=0.05)

    async def go():
        early = cards.rules.hold_for_job("speech", cancelled=lambda: False, on_wait=lambda _s: None)
        await asyncio.create_task(early.__aenter__())
        async with studio_job(cards, "song"):
            await cards.rules.enter(DECISIONS)
            await early.__aexit__(None, None, None)
            (await cards.rules.enter(STUDIO)).leave()

    run(go())


def test_the_shadow_also_looks_at_a_large_job_beside_a_small_one() -> None:
    cards = Cards(STUDIO, DECISIONS, enabled=False)

    async def go():
        async with studio_job(cards, "song"):
            cards.queue = ["the song"]
            await cards.rules.enter(DECISIONS)
            await asyncio.gather(*cards.rules._shadow)
            async with studio_job(cards, "picture"):
                await asyncio.gather(*cards.rules._shadow)

    run(go())
    assert cards.outcomes() == [("pictures", "would_pass"), ("decisions", "would_pass"), ("pictures", "would_wait")]


# ---- the cost ------------------------------------------------------------------------------------------------------------


def test_a_request_without_a_conflict_makes_no_reading_and_waits_for_nothing() -> None:
    """The time a request gains is the time of a few dictionary reads: with a recent reading it never leaves the event loop."""
    cards = Cards(SPEECH, DECISIONS)
    reads = 0
    read = cards.rules._read

    def counted():
        nonlocal reads
        reads += 1
        return read()

    cards.rules._read = counted

    async def go():
        await cards.rules._fresh_reading()
        for _ in range(50):
            entering = cards.rules.enter(SPEECH)
            with pytest.raises(StopIteration) as finished:  # it ends without giving up the loop once
                entering.send(None)
            finished.value.value.leave()

    run(go())
    assert reads == 1


# ---- the record ----------------------------------------------------------------------------------------------------------


def test_the_record_is_kept_counted_and_read_back(tmp_path) -> None:
    from gateway import card_report
    from gateway.arbitration.store import ArbitrationStore

    path = tmp_path / "ledger.db"
    cards = Cards(SPEECH, UNSAID)
    cards.held = {"speech": {0: 640}}

    async def go():
        for _ in range(2):
            for engine in (SPEECH, UNSAID):
                (await cards.rules.enter(engine)).leave()
            await cards.rules.flush()

    run(go())
    store = ArbitrationStore(path)
    for record in cards.kept:
        store.record_cards(record, now=time.time())
    store.close()
    report = card_report.build_report(path)
    assert report["totals"] == {"passed": 4}
    assert report["decides"] is True
    cards.enabled = False  # with no request since: the record still says what is set now
    assert cards.rules.take_record()["plan"]["decides"] is False
    assert report["engines"]["speech"]["peak_mb"] == {"0": 640}
    assert {row["engine"]: row["count"] for row in report["decisions"]} == {"speech": 2, "unsaid": 2}


def test_rows_of_the_record_end_after_their_time(tmp_path) -> None:
    from gateway.arbitration.store import CARD_RECORD_DAYS, ArbitrationStore, read_cards

    row = {"engine": "speech", "outcome": "passed", "why": "", "others": "", "asked": "", "count": 1, "max_short_mb": 0, "max_ms": 0.1, "sum_ms": 0.1}
    store = ArbitrationStore(tmp_path / "ledger.db")
    now = 1_900_000_000.0
    day = time.strftime("%Y-%m-%d", time.gmtime(now))
    store.record_cards({"decisions": [{**row, "day": day}], "waits": [{**row, "hour": f"{day}T10", "beside": ""}], "peaks": [], "plan": {}}, now=now)
    store.record_cards({"decisions": [], "waits": [], "peaks": [], "plan": {}}, now=now + (CARD_RECORD_DAYS + 1) * 86400)
    store.close()
    seen = read_cards(tmp_path / "ledger.db")
    assert (seen["decisions"], seen["waits"]) == ([], [])


def test_the_record_tells_the_hour_of_a_wait_and_the_size_of_the_job_beside_it(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    from gateway import card_report
    from gateway.arbitration.store import ArbitrationStore

    cards = Cards(STUDIO, DECISIONS, enabled=False)
    cards.outside = 14000
    store = ArbitrationStore(tmp_path / "ledger.db")

    async def decide_beside(job: str, times: int) -> None:
        async with studio_job(cards, job):
            for _ in range(times):
                (await cards.rules.enter(DECISIONS)).leave()
                await asyncio.gather(*cards.rules._shadow)

    for hour, job, times in (("2030-01-01T10", "song", 1), ("2030-01-01T10", "picture", 2), ("2030-01-01T11", "picture", 1)):
        monkeypatch.setattr(card_rules, "_hour", lambda hour=hour: hour)
        run(decide_beside(job, times))
        store.record_cards(cards.rules.take_record(), now=time.time())
    store.close()
    waits = card_report.build_report(tmp_path / "ledger.db")["waits"]
    assert {(row["hour"][-2:], row["beside"]): row["count"] for row in waits if row["engine"] == "decisions"} == {
        ("10", "pictures=7000"): 1, ("10", "pictures=all"): 2, ("11", "pictures=all"): 1}
    assert {row["outcome"] for row in waits} == {"would_wait"}


def test_the_report_of_a_ledger_without_a_record_is_a_plain_error(tmp_path, capsys: pytest.CaptureFixture[str]) -> None:
    from gateway import card_report

    assert card_report.main(["--db", str(tmp_path / "none.db")]) == 1
    assert "no ledger" in capsys.readouterr().err


# ---- what an unload may leave behind ---------------------------------------------------------------------------------------


def evicting() -> Cards:
    """A picture has room only after the idle decision engine gives its memory back."""
    cards = Cards(PICTURES, DECISIONS)
    cards.held["decisions"] = {0: 6000}
    return cards


def test_a_request_cancelled_before_its_unload_began_leaves_no_engine_marked_as_unloading() -> None:
    cards = evicting()
    choose = cards.rules._choose

    async def go():
        def choose_and_cancel(*args):
            chosen = choose(*args)
            if chosen:  # queued before the first step of the unload's own task
                asyncio.get_running_loop().call_soon(asking.cancel)
            return chosen

        cards.rules._choose = choose_and_cancel
        asking = asyncio.create_task(cards.rules.enter(PICTURES))
        with pytest.raises(asyncio.CancelledError):
            await asking
        assert cards.asked == [], "the case of this test: the unload never ran"
        assert cards.rules.state() == {"held": {}, "waiting": [], "unloading": []}

    run(go())


def test_a_caller_that_leaves_during_the_unload_is_not_served() -> None:
    cards = evicting()

    async def go():
        with pytest.raises(CardWaitCancelled):
            await cards.rules.enter(PICTURES, cancelled=lambda: bool(cards.asked))
        assert cards.rules.state() == {"held": {}, "waiting": [], "unloading": []}

    run(go())
    assert cards.outcomes() == [("pictures", "cancelled")]


def test_an_unload_ends_for_the_engine_it_claimed_when_the_records_change_meanwhile() -> None:
    cards = Cards(DECISIONS)
    assert cards.rules.begin_unload("decisions")
    cards.rules.install(plan_of(replace(DECISIONS, id="renamed")))
    cards.rules.end_unload("decisions")
    assert cards.rules.state()["unloading"] == []


def test_an_unload_follows_the_switch_as_it_is_now() -> None:
    cards = Cards(DECISIONS)

    async def go():
        await cards.rules.enter(DECISIONS)
        assert not cards.rules.begin_unload("decisions")
        cards.enabled = False  # no request has come since
        assert cards.rules.begin_unload("decisions")

    run(go())


def test_a_decision_goes_elsewhere_soon_when_the_other_engine_does_not_answer_about_its_queue() -> None:
    cards = Cards(PICTURES, DECISIONS)

    async def silent(_engine_id):
        await asyncio.Event().wait()

    cards.rules._queue_is_empty = silent

    async def go():
        (await cards.rules.enter(PICTURES)).leave()  # it answered, and its queue is not known to be empty
        started = time.monotonic()
        with card_rules.no_wait(), pytest.raises(CardBusy):
            await cards.rules.enter(DECISIONS)
        assert time.monotonic() - started < 10  # the queue never answers

    run(go())
