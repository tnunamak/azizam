"""The card rule joined to the gateway: the plan follows the records, and each kind of engine is emptied its own way."""

from __future__ import annotations

import asyncio

import httpx
import pytest

from gateway import card_host, card_plan, engine_egress
from gateway.arbitration.store import read_cards
from tests.support.fake_upstream import HandlerTransport

SERVICES = {
    "pictures": {"enabled": True, "base_url": "http://127.0.0.1:9401", "capabilities": ["images"], "resources": {"gpu": {"devices": [0]}}},
    "voice": {"enabled": True, "base_url": "http://127.0.0.1:9402", "resources": {"gpu": {"devices": [0]}}, "residency": {"unload": {"op": "free"}}},
    "mesh": {"enabled": True, "base_url": "http://127.0.0.1:9403", "resources": {"gpu": {"devices": [0]}}},
}


class Calls:
    def __init__(self, begins: bool = True) -> None:
        self.seen: list[tuple[str, str]] = []
        self.begins = begins

    def host(self) -> card_host.CardHost:
        async def declared(service_id):
            self.seen.append(("declared", service_id))
            return True

        async def graph(capability):
            self.seen.append(("graph", capability))
            return True

        def begin(service_id):
            return self.begins and engine_egress.begin_unload(service_id)

        host = card_host.CardHost(owners=dict, release_declared=declared, release_graph=graph, begin_unload=begin, stored=lambda: SERVICES)
        engine_egress.install(engine_egress.project(SERVICES))
        host.adopt(SERVICES, {"pictures": "images"})
        return host


def test_each_engine_is_emptied_the_way_its_record_says() -> None:
    calls = Calls()
    host = calls.host()

    async def go():
        return [await host._release(engine) for engine in ("voice", "pictures", "mesh")]

    assert asyncio.run(go()) == [True, True, False]
    assert calls.seen == [("declared", "voice"), ("graph", "images")]
    assert {name: engine.can_unload for name, engine in host.rules.plan.engines.items()} == {"pictures": True, "voice": True, "mesh": False}


def test_release_service_uses_the_card_plan_and_rejects_unknown_or_unloadable_services() -> None:
    calls = Calls()
    host = calls.host()

    async def go():
        return [await host.release_service(service) for service in ("unknown", "mesh", "voice", "pictures")]

    assert asyncio.run(go()) == [False, False, True, True]
    assert calls.seen == [("declared", "voice"), ("graph", "images")]


def test_a_graph_engine_that_serves_is_left_alone() -> None:
    calls = Calls(begins=False)
    host = calls.host()
    assert asyncio.run(host._release("pictures")) is False
    assert calls.seen == []


@pytest.mark.parametrize("answer,empty", [
    ({"queue_running": [], "queue_pending": []}, True), ({"queue_running": [1], "queue_pending": []}, False),
    ({"queue_running": []}, False), ([], False),
])
def test_only_a_queue_that_reads_empty_ends_the_work(monkeypatch: pytest.MonkeyPatch, answer, empty: bool) -> None:
    host = Calls().host()
    real, asked = engine_egress.async_client, []

    async def queue(request):
        asked.append((request.method, request.url.path))
        assert engine_egress.in_flight("pictures") == 0  # the look itself is not work
        return httpx.Response(200, json=answer)

    monkeypatch.setattr(engine_egress, "async_client", lambda **kwargs: real(transport=HandlerTransport(queue), **kwargs))
    assert asyncio.run(host._queue_is_empty("pictures")) is empty
    assert asked == [("GET", "/queue")]


def test_records_that_cannot_be_planned_leave_the_last_plan(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    host = Calls().host()
    before = host.rules.plan
    monkeypatch.setattr(card_plan, "build", lambda *_a, **_k: 1 / 0)
    host.adopt({}, {})
    assert host.rules.plan is before
    assert "the last one stays" in caplog.text


def test_the_record_goes_to_the_ledger(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.setenv("AZIZAM_ARBITRATION_DB", str(tmp_path / "ledger.db"))
    host = Calls().host()
    asyncio.run(host.rules.flush())
    kept = read_cards(tmp_path / "ledger.db")
    assert kept["plan"]["uncovered"] == dict.fromkeys(SERVICES, card_plan.NO_AMOUNT)
    assert kept["plan"]["decides"] is False


def test_the_gateway_checks_its_sends_with_this_rule_and_a_reload_moves_the_plan(monkeypatch: pytest.MonkeyPatch) -> None:
    import proxy

    assert engine_egress._cards is proxy.CARDS.rules
    monkeypatch.setattr(proxy, "config", {**proxy.config, "backends": SERVICES})
    before = proxy.CARDS.rules.plan
    try:
        proxy._adopt_card_plan()
        assert set(proxy.CARDS.rules.plan.engines) == set(SERVICES)
    finally:
        proxy.CARDS.rules.install(before)
