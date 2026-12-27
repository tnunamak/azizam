"""A decision list with a hosted middle step: local engine, then a provider that must always get the owner's fields, then the CPU.

The gateway's own path runs. Stand-ins: the two engines' and the provider's HTTP answers, and the engine's start command.
"""
import asyncio
import json
import sqlite3
import sys
import time

import httpx
import pytest

import proxy
from gateway import admin_store, media_jobs, provider_execution, providers, service_registry
from tests.support.access import identity, plan_for
from tests.support.config_snapshot import publish_config
from tests.support.fake_upstream import HandlerTransport, HostRouter

MODEL = "hosted/maker/judge:free"
PRIVATE = {"provider": {"zdr": True, "data_collection": "deny"}}
FREE = {"input_usd_per_million_tokens": "0", "output_usd_per_million_tokens": "0"}
BODY = {"model": "decide-quality", "state": "Hello", "questions": {"q": {"type": "noul", "instructions": "Greeting?"}}}
ANSWER = {"model": "judge", "answers": {"q": {"type": "noul", "noul": .9}}, "usage": {"input_tokens": 9, "output_tokens": 1}}


def record(**config):
    return {"id": "hosted", "kind": "provider", "enabled": True, "capabilities": ["typesafe-systemone"], "config": {
        "remote_provider": True, "provider_id": "hosted", "protocol": "typesafe-systemone", "base_url": "https://hosted.test/api/v1",
        "api_key_env": "HOSTED_TEST_KEY", "credential_origin": "https://hosted.test", "models": [{"id": MODEL}],
        "price": {"models": {MODEL: FREE}}, "spend_caps_usd": {"daily": 0, "monthly": 0}, "request_fields": PRIVATE, **config}}


class Gateway:
    """One gateway in a temporary folder: ``gpu`` is down until its start command ran, ``cpu`` always answers."""

    def __init__(self, mp, tmp_path, *, hosted=None, wait=2.0):
        self.ledger, self.started = tmp_path / "provider_spend.db", tmp_path / "started"
        self.sent, self.asked, self.reply = [], [], lambda: httpx.Response(200, json=ANSWER)
        admin_store.init_db(tmp_path / "admin.db")
        media_jobs.init_db(tmp_path / "media_jobs.db")
        mp.setenv("HOSTED_TEST_KEY", "synthetic")
        mp.setattr(proxy, "ADMIN_DB_PATH", tmp_path / "admin.db")
        mp.setattr(proxy.media_jobs, "DB_PATH", tmp_path / "media_jobs.db")
        mp.setattr(proxy.ADMIN_STORE, "path", tmp_path / "admin.db", raising=False)
        mp.setattr(proxy.ADMIN_STORE, "get_service_registry", lambda: {"services": {"hosted": hosted or record()}})
        mp.setattr("gateway.host_commands.commands_allowed", lambda: True)
        start = [sys.executable, "-c", f"import time, pathlib; time.sleep(1.5); pathlib.Path({str(self.started)!r}).touch()"]
        publish_config(mp, {
            "backends": {
                "cpu": {"host": "127.0.0.1", "port": 18091, "enabled": True},
                "gpu": {"host": "127.0.0.1", "port": 18092, "enabled": True, "health_endpoint": "/health",
                        "lifecycle": {"driver": "command", "driver_config": {"start": start, "health_timeout_s": 30}}},
            },
            "model_aliases": {"decisions": {
                "engines": {"cpu": {"service": "cpu", "model": "cpu-v1"}, "gpu": {"service": "gpu", "model": "gpu-v1"}},
                "stable": {"decide": ["cpu"], "decide-quality": [
                    {"model": "gpu", "move_on_after_seconds": .3}, {"model": MODEL, "move_on_after_seconds": wait}, "cpu"]},
            }},
        })
        mp.setattr(proxy.DECISION_RUNTIME, "authorize", lambda *a: True)
        router = HostRouter(mp)
        for host in ("hosted.test", "127.0.0.1:18091", "127.0.0.1:18092"):
            router.add_transport(host, HandlerTransport(self.answer))

    async def answer(self, request):
        if request.url.host == "hosted.test":
            self.sent.append((str(request.url), json.loads(request.content)))
            reply = self.reply()
            return await reply if asyncio.iscoroutine(reply) else reply
        name = {18091: "cpu", 18092: "gpu"}[request.url.port]
        if name == "gpu" and not self.started.exists():
            raise httpx.ConnectError("not started", request=request)
        if request.method == "GET":
            return httpx.Response(200)
        self.asked.append(name)
        return httpx.Response(200, json={**ANSWER, "model": f"{name}-v1"})

    async def ask(self, *, paid=("hosted",), **changes):
        who = identity(plan_for("p", paid=list(paid), fallback=True), app_id="app")
        return await proxy._dispatch_decision(proxy.AuthContext(identity=who), who.access, {**BODY, **changes}, "r")

    def rows(self):
        with sqlite3.connect(self.ledger) as conn:
            return conn.execute("SELECT status, CAST(actual_usd AS REAL) FROM provider_spend ORDER BY id").fetchall()


def test_a_cold_first_engine_goes_on_starting_while_the_provider_answers(monkeypatch, tmp_path):
    gateway = Gateway(monkeypatch, tmp_path)

    async def scenario():
        begin = time.monotonic()
        first = await gateway.ask()
        took, cold = time.monotonic() - begin, not gateway.started.exists()
        while not gateway.started.exists() and time.monotonic() < begin + 20:
            await asyncio.sleep(.05)
        return first, took, cold, await gateway.ask()
    first, took, cold, second = asyncio.run(scenario())
    assert (first.status_code, first.backend, cold) == (200, "hosted", True) and took < 1.5
    assert first.fallback_reasons == ("gpu:deadline_exceeded",)
    assert (second.status_code, second.backend, gateway.asked) == (200, "gpu", ["gpu"])
    assert len(gateway.sent) == 1


def test_the_owners_fields_reach_the_provider_at_both_addresses_and_no_app_can_change_them(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient
    from tests.test_decisions_provider_integration import AUTH_HEADERS, _authenticated
    gateway = Gateway(monkeypatch, tmp_path)
    with _authenticated(plan_for("p", paid=["hosted"], fallback=True)):
        client = TestClient(proxy.app)
        for path in ("/v1/systemone", "/typesafe/v1/systemone"):
            assert client.post(path, json={**BODY, "model": MODEL}, headers=AUTH_HEADERS).status_code == 200
            refused = client.post(path, json={**BODY, "model": MODEL, "provider": {"zdr": False}}, headers=AUTH_HEADERS)
            assert refused.status_code == 422
    expected = {**BODY, "model": "maker/judge:free", **PRIVATE}
    assert gateway.sent == [("https://hosted.test/api/v1/systemone", expected)] * 2
    # Even a body that got past that check keeps the owner's fields.
    ref = providers.provider_lookup({"services": {"hosted": record()}}, "hosted")
    assert providers._vendor_typesafe_body(ref, {**BODY, "model": MODEL, "provider": {"zdr": False}}) == expected


def test_without_the_right_the_provider_is_passed_over_and_the_cpu_answers(monkeypatch, tmp_path):
    gateway = Gateway(monkeypatch, tmp_path)
    result = asyncio.run(gateway.ask(paid=()))
    assert (result.status_code, result.backend, gateway.sent) == (200, "cpu", [])


def test_the_local_name_never_leaves_this_computer(monkeypatch, tmp_path):
    gateway = Gateway(monkeypatch, tmp_path)
    assert asyncio.run(gateway.ask(model="decide")).backend == "cpu"
    monkeypatch.setattr(proxy.DECISION_RUNTIME, "ensure_ready", lambda service: asyncio.sleep(0, "down"))
    assert asyncio.run(gateway.ask(model="decide")).status_code == 503
    assert gateway.sent == []


@pytest.mark.parametrize("model, price", [
    (MODEL, {"input_usd_per_million_tokens": "0", "output_usd_per_million_tokens": "0.1"}),  # the estimate leaves this out
    (MODEL, {"input_usd_per_million_tokens": "0.1", "output_usd_per_million_tokens": "0"}),
    (MODEL, {"input_usd_per_million_tokens": "0"}), (MODEL, {}),
    ("hosted/maker/other", FREE)])
def test_a_model_that_costs_or_has_no_known_price_or_is_not_listed_is_refused(monkeypatch, tmp_path, model, price):
    gateway = Gateway(monkeypatch, tmp_path, hosted=record(price={"models": {MODEL: price}}))
    result = asyncio.run(gateway.ask(model=model))
    assert result.status_code in {402, 403, 429} and gateway.sent == []


def test_a_free_request_that_got_no_answer_does_not_hold_back_the_next_one(monkeypatch, tmp_path):
    gateway = Gateway(monkeypatch, tmp_path, wait=.2)
    gateway.reply = lambda: asyncio.sleep(5, httpx.Response(200, json=ANSWER))
    assert asyncio.run(gateway.ask()).backend == "cpu"
    gateway.reply = lambda: httpx.Response(200, json={**ANSWER, "usage": {}})  # an answer that says nothing about its cost
    assert asyncio.run(gateway.ask(model=MODEL)).reconciliation_status == "settled"
    gateway.reply = lambda: httpx.Response(500)
    assert asyncio.run(gateway.ask(model=MODEL)).status_code >= 500
    assert gateway.rows() == [("settled", 0.0)] * 3


def test_a_provider_that_charges_for_a_free_model_is_not_asked_again(monkeypatch, tmp_path):
    gateway = Gateway(monkeypatch, tmp_path)
    gateway.reply = lambda: httpx.Response(200, json={**ANSWER, "usage": {**ANSWER["usage"], "cost": "0.002"}})
    assert asyncio.run(gateway.ask(model=MODEL)).status_code == 200
    assert asyncio.run(gateway.ask(model=MODEL)).status_code >= 400
    assert len(gateway.sent) == 1 and gateway.rows() == [("settled", .002)]


@pytest.mark.parametrize("source, status", [(providers.FREE, "settled"), ("price-table", "needs_reconciliation")])
def test_only_a_free_request_is_settled_after_a_restart(monkeypatch, tmp_path, source, status):
    monkeypatch.setenv("HOSTED_TEST_KEY", "synthetic")
    ref = providers.provider_lookup({"services": {"hosted": record(spend_caps_usd={})}}, "hosted")
    who = identity(plan_for("p", paid=["hosted"]), app_id="app")
    ledger = tmp_path / "ledger.db"
    providers.reserve_provider_spend(who, ref, providers.Cost(providers.Decimal(0), source, "hosted"), path=ledger)
    monkeypatch.setattr(providers, "_PROCESS_UUID", "the next process")
    providers.recover_provider_spend(path=ledger)
    with sqlite3.connect(ledger) as conn:
        assert conn.execute("SELECT status FROM provider_spend").fetchall() == [(status,)]


@pytest.mark.parametrize("cap, spent, source, admitted", [
    ("1", "1", providers.FREE, True), ("1", "1", "price-table", False), ("1", "1.01", providers.FREE, False), ("1", "0.99", "price-table", True)])
def test_a_reached_limit_admits_only_what_costs_nothing(monkeypatch, tmp_path, cap, spent, source, admitted):
    monkeypatch.setenv("HOSTED_TEST_KEY", "synthetic")
    ledger, who = tmp_path / "ledger.db", identity(plan_for("p", paid=["hosted"]), app_id="app")
    free, limited = (providers.provider_lookup({"services": {"hosted": record(spend_caps_usd=caps)}}, "hosted") for caps in ({}, {"daily": cap}))
    before = providers.reserve_provider_spend(who, free, providers.Cost(providers.Decimal(spent), "price-table", "hosted"), path=ledger)
    providers.settle_provider_spend(before, providers.Cost(providers.Decimal(spent), "provider-reported", "hosted"), path=ledger)
    ask = lambda cost_source, usd: providers.reserve_provider_spend(  # noqa: E731
        who, limited, providers.Cost(usd, cost_source, "hosted"), path=ledger)
    if admitted:
        ask(source, providers.Decimal(0))
    else:
        with pytest.raises(providers.BudgetExceeded):
            ask(source, providers.Decimal(0))
    # A request whose cost cannot be told is refused under every limit, reached or not, and passes without one.
    with pytest.raises(providers.BudgetExceeded):
        ask("unknown", None)
    providers.reserve_provider_spend(who, free, providers.Cost(None, "unknown", "hosted"), path=ledger)


@pytest.mark.parametrize("change, fault", [
    ({"request_fields": {}}, "at least one field"), ({"request_fields": ["zdr"]}, "must be an object"),
    ({"request_fields": {"model": "x"}}, "cannot replace model"), ({"protocols": ["typesafe-systemone", "openai-chat"]}, "only protocol"),
    ({"protocol": "openai-chat"}, "only protocol"), ({"remote_provider": False}, "only for a remote provider")])
def test_fields_are_refused_where_a_route_would_leave_them_out(change, fault):
    service_registry.normalize_service_registry({"services": {"hosted": record()}})
    with pytest.raises(ValueError, match=fault):
        service_registry.normalize_service_registry({"services": {"hosted": record(**change)}})
    with pytest.raises(ValueError, match="only protocol"):
        service_registry.normalize_service_registry({"services": {"hosted": {**record(), "capabilities": ["typesafe-systemone", "openai"]}}})


def test_the_routes_that_do_not_add_the_fields_refuse_the_provider(monkeypatch, tmp_path):
    monkeypatch.setenv("HOSTED_TEST_KEY", "synthetic")
    ref = providers.provider_lookup({"services": {"hosted": record()}}, "hosted")
    with pytest.raises(providers.RemoteProviderNotAllowed, match="decision requests only"):
        asyncio.run(providers.call_openai_json(ref, "/v1/decisions", {}))
    from fastapi.testclient import TestClient
    from tests.test_decisions_provider_integration import AUTH_HEADERS, _authenticated
    gateway = Gateway(monkeypatch, tmp_path)
    with _authenticated(plan_for("p", paid=["hosted"], fallback=True)):
        client = TestClient(proxy.app)
        for path, body in (("/v1/chat/completions", {"messages": [{"role": "user", "content": "hi"}], "max_tokens": 5}), ("/v1/embeddings", {"input": "hi"})):
            assert client.post(path, json={"model": MODEL, **body}, headers=AUTH_HEADERS).status_code >= 400
    assert gateway.sent == []
    # The chat and embeddings route again, for a model that a saved route record vouches for.
    who = identity(plan_for("p", paid=["hosted"]), app_id="app")
    refused = asyncio.run(provider_execution.execute_paid_litellm(
        None, request_path="/v1/chat/completions", body={"model": MODEL, "messages": []}, provider=ref, identity=who, runtime=None,
        ledger_path=gateway.ledger, route_record={"upstream_model": "maker/judge:free"}))
    assert refused.status_code == 403 and b"decision requests only" in refused.body
