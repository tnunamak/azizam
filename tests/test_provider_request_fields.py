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

    def __init__(self, mp, tmp_path, *, hosted=None, wait=2.0, engines=None, everyone=True):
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
                **({"hosted": service_registry.normalize_service_registry({"services": {"hosted": hosted}})["services"]["hosted"]["config"]} if hosted else {}),
                "gpu": {"host": "127.0.0.1", "port": 18092, "enabled": True, "health_endpoint": "/health",
                        "lifecycle": {"driver": "command", "driver_config": {"start": start, "health_timeout_s": 30}}},
            },
            "model_aliases": {"decisions": {
                "engines": {"cpu": {"service": "cpu", "model": "cpu-v1"}, "gpu": {"service": "gpu", "model": "gpu-v1"}, **(engines or {})},
                "stable": {"decide": ["cpu"], "decide-quality": [
                    {"model": "gpu", "move_on_after_seconds": .3}, {"model": MODEL, "move_on_after_seconds": wait}, "cpu"]},
            }},
        })
        if everyone:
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


def test_a_decision_engine_that_names_the_provider_is_refused_with_the_real_rights(monkeypatch, tmp_path):
    """A provider's address with a port looks like an engine's, and that path adds no fields and counts no spend."""
    hosted = record(base_url="https://hosted.test:443/api/v1", host="hosted.test", port=443, scheme="https")
    gateway = Gateway(monkeypatch, tmp_path, hosted=hosted, engines={"free-judge": {"service": "hosted", "model": "maker/judge:free"}}, everyone=False)
    monkeypatch.setattr(proxy.DECISION_RUNTIME, "ensure_ready", lambda service: asyncio.sleep(0))
    assert asyncio.run(gateway.ask(model="cpu")).backend == "cpu"  # the real rights admit an engine
    with pytest.raises(proxy.decisions_api.DecisionsError, match="only serves configured local"):
        asyncio.run(gateway.ask(model="free-judge"))
    assert gateway.sent == []


@pytest.mark.parametrize("operation", ["speech", "transcriptions", "rerank"])
def test_no_other_kind_of_engine_may_be_the_provider(monkeypatch, tmp_path, operation):
    def alias(config):
        backend = service_registry.normalize_service_registry({"services": {"hosted": config}})["services"]["hosted"]["config"]
        publish_config(monkeypatch, {"backends": {"hosted": backend}, "model_aliases": {
            operation: {"engines": {"other": {"service": "hosted", "model": "m"}}, "stable": {"mine": ["other"]}}}})
        monkeypatch.setattr(proxy.ADMIN_STORE, "get_service_registry", lambda: {"services": {"hosted": config}})
        return lambda name: proxy.resolve_stable_alias(operation, name)
    plain = record()
    plain["config"].pop("request_fields")
    assert alias(plain)("mine").service == "hosted"
    for name in ("mine", "other"):
        with pytest.raises(proxy.stable_aliases.AliasUnavailableError):
            alias(record())(name)


def test_a_second_provider_with_the_same_id_is_refused(monkeypatch, tmp_path):
    second = {**record(), "id": "hosted-2"}
    second["config"].pop("request_fields")
    both = {"services": {"hosted": record(), "hosted-2": second}}
    with pytest.raises(ValueError, match="hosted-2.*which has request_fields; give it a provider_id of its own"):
        service_registry.normalize_service_registry(both)
    kept, excluded = service_registry.read_registry(both)
    assert list(kept["services"]) == ["hosted"] and "hosted-2" in str(excluded)
    with pytest.raises(ValueError, match="give it a provider_id of its own"):  # whatever kind the record says it is
        service_registry.normalize_service_registry({"services": {"hosted": {**record(), "kind": "engine"}, "hosted-2": second}})
    second["config"]["provider_id"] = "hosted-2"
    assert len(service_registry.normalize_service_registry(both)["services"]) == 2


def test_fields_are_checked_on_a_service_from_the_settings_form_too():
    with pytest.raises(ValueError, match="only protocol"):
        service_registry.service_from_backend_config("hosted", {**record()["config"], "capabilities": ["openai"]}, source="ui")


def test_only_the_owner_changes_the_fields():
    from types import SimpleNamespace
    from gateway.admin_runtime import AdminContext, AdminSQLiteStore
    before, after = (service_registry.normalize_service_registry({"services": {"hosted": record(request_fields=fields)}})
                     for fields in (PRIVATE, {"provider": {"zdr": False}}))
    store = SimpleNamespace(get_service_registry=lambda: before, _refuse_blocked_native_hosts=lambda *a: None)
    AdminSQLiteStore._settle_credential_bindings(store, before, AdminContext(subject="a", roles=frozenset({"admin"})))
    with pytest.raises(PermissionError, match="Only the owner can change service settings"):
        AdminSQLiteStore._settle_credential_bindings(store, after, AdminContext(subject="a", roles=frozenset({"admin"})))


def test_the_owner_sees_the_fields_in_the_saved_record():
    from gateway import projection
    shown = projection.project("ServiceRecord", record(), configured=lambda ref: True).tree
    assert shown["config"]["request_fields"] == PRIVATE


@pytest.mark.parametrize("price, free", [
    ({"models": {MODEL: FREE}}, True), (FREE, False),  # a price for every model says nothing about this one
    ({"models": {MODEL: {**FREE, "usd_per_request": "0.01"}}}, False),
    ({"models": {MODEL: FREE}, "usd_per_request": "0.01"}, False),
    ({"models": {MODEL: FREE, "maker/judge:free": {**FREE, "output_usd_per_million_tokens": "3"}}}, False)])
def test_a_model_is_free_only_by_a_price_of_its_own(monkeypatch, price, free):
    monkeypatch.setenv("HOSTED_TEST_KEY", "synthetic")
    ref = providers.provider_lookup({"services": {"hosted": record(price=price)}}, "hosted")
    assert (providers.estimate_typesafe_cost(ref, {**BODY, "model": MODEL}).source == providers.FREE) is free


def test_a_cost_that_cannot_be_read_waits_for_the_owner(monkeypatch, tmp_path):
    gateway = Gateway(monkeypatch, tmp_path)
    gateway.reply = lambda: httpx.Response(200, json={**ANSWER, "usage": {**ANSWER["usage"], "cost": "a little"}})
    asyncio.run(gateway.ask(model=MODEL))
    assert gateway.rows() == [("needs_reconciliation", None)]
    asyncio.run(gateway.ask(model=MODEL))
    assert len(gateway.sent) == 1


def _free_row(tmp_path, monkeypatch, now=None):
    monkeypatch.setenv("HOSTED_TEST_KEY", "synthetic")
    ref = providers.provider_lookup({"services": {"hosted": record()}}, "hosted")
    who, ledger = identity(plan_for("p", paid=["hosted"]), app_id="app"), tmp_path / "ledger.db"
    return ledger, providers.reserve_provider_spend(who, ref, providers.Cost(providers.Decimal(0), providers.FREE, "hosted"), path=ledger, now=now)


@pytest.mark.parametrize("by_owner", [False, True])
def test_a_real_cost_replaces_the_zero_of_a_free_request(monkeypatch, tmp_path, by_owner):
    ledger, row = _free_row(tmp_path, monkeypatch)
    assert providers.settle_provider_spend(row, None, path=ledger).usd == 0
    if by_owner:
        providers.reconcile_provider_spend(row.id, "0.5", provider_id="hosted", path=ledger)
    else:
        providers.settle_provider_spend(row, providers.Cost(providers.Decimal("0.5"), "provider-reported", "hosted"), path=ledger)
    # A cost that somebody named stays.
    kept = providers.settle_provider_spend(row, providers.Cost(providers.Decimal("0.1"), "provider-reported", "hosted"), path=ledger)
    assert kept.usd == providers.Decimal("0.5")


@pytest.mark.parametrize("scope", ["person or app", "gateway"])
def test_every_reached_limit_admits_a_free_request_and_no_other(monkeypatch, tmp_path, scope):
    monkeypatch.setenv("HOSTED_TEST_KEY", "synthetic")
    if scope == "gateway":
        monkeypatch.setattr(providers, "_provider_admin_snapshot", lambda path: {"global_caps": {"daily_usd": "0", "monthly_usd": "0"}})
    caps = {} if scope == "gateway" else {"usd_per_day": "0", "usd_per_month": "0"}
    ref = providers.provider_lookup({"services": {"hosted": record(spend_caps_usd={})}}, "hosted")
    who, ledger = identity(plan_for("p", paid=["hosted"], **caps), app_id="app"), tmp_path / "ledger.db"
    providers.reserve_provider_spend(who, ref, providers.Cost(providers.Decimal(0), providers.FREE, "hosted"), path=ledger)
    with pytest.raises(providers.BudgetExceeded):
        providers.reserve_provider_spend(who, ref, providers.Cost(providers.Decimal(0), "price-table", "hosted"), path=ledger)


def test_an_abandoned_free_request_does_not_hide_what_an_app_spent(monkeypatch, tmp_path):
    ledger, _ = _free_row(tmp_path, monkeypatch, now=1_900_000_000)
    monkeypatch.setattr(providers, "_PROCESS_UUID", "the next process")
    caps = plan_for("p", usd_per_day="1").caps
    spent = providers.counter_spend(caps, column="app_id", subject_id="app", path=ledger, now=1_900_000_100)
    assert [float(entry["spent_usd"]) for entry in spent] == [0.0]
