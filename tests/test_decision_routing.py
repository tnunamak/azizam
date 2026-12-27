"""Decision routing tests at the alias, policy, lifecycle and receipt boundaries."""
import asyncio
import copy
import json
import time
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fastapi.testclient import TestClient

from gateway.capabilities import summarize_capability
from tests.support.access import plan_for, access  # noqa: E402
from tests.support.config_snapshot import publish_config
from gateway.decision_routing import DecisionRuntime, ask_in_order
from gateway.decisions_api import DecisionDispatchResult, DecisionModel, DecisionsError
from gateway.receipts import RouteReceipt
from gateway.stable_aliases import ModelStep, decision_steps, describe_aliases, resolve_alias, validate_aliases


@pytest.fixture(autouse=True)
def _isolated_decision_observations(monkeypatch):
    """A successful dispatch through the process runtime caches the answering
    engine; tests that read the discovery tags must start from an empty cache."""
    import proxy

    monkeypatch.setattr(proxy.DECISION_RUNTIME, "observed", {})


def config():
    return {
        "backends": {
            "small": {"host": "127.0.0.1", "port": 18091, "enabled": True},
            "large": {"host": "127.0.0.1", "port": 18092, "enabled": True},
        },
        "model_aliases": {"decisions": {
            "engines": {
                "small": {"service": "small", "model": "small-v1", "calibrated": True, "max_options": 255},
                "large": {"service": "large", "model": "large-v1"},
            },
            "stable": {"decide": ["small"], "decide-quality": ["large", "small"]},
            "openai": [{"match": "jev-*", "to": "decide", "names": ["jev-latest", "jev-preview"]}, {"match": "*/*", "passthrough": True}],
        }},
    }


BODY = {"model": "decide", "state": "Hello", "questions": {"q": {"type": "noul", "instructions": "Greeting?"}}}


def test_aliases_and_no_implicit_remote():
    cfg = config()["model_aliases"]
    assert validate_aliases(cfg) == []
    assert resolve_alias(cfg, "decisions", "jev-latest").upstream_model == "small-v1"
    assert resolve_alias(cfg, "decisions", "decide-quality").fallbacks == (("small", "small"),)
    assert resolve_alias(cfg, "decisions", "typesafe/jev-latest") is None


LOCAL = access(plan_for("local"))  # may load models, as an App on a plan that allows it


def runtime(cfg=None, authorize=None, ensure=None):
    cfg = cfg or config()
    obj = DecisionRuntime(lambda: cfg, authorize or (lambda *args: True), ensure or AsyncMock(return_value=None))
    obj.observed = {key: (__import__('time').monotonic(), "cpu") for key in cfg["backends"]}
    return obj


def test_policy_denied_before_start():
    ensure = AsyncMock(return_value=None)
    rt = runtime(authorize=lambda *args: False, ensure=ensure)
    with pytest.raises(DecisionsError) as error:
        asyncio.run(rt.dispatch(None, LOCAL, BODY, "r"))
    assert error.value.status == 403
    ensure.assert_not_called()


def test_free_fallback_observes_engine_and_model():
    rt = runtime()
    real = httpx.AsyncClient
    calls = []
    def handler(request):
        calls.append(json.loads(request.content))
        if request.url.port == 18092:
            return httpx.Response(529, json={"error": {"message": "Busy"}})
        return httpx.Response(200, json={"model": "small-v1", "answers": {"q": {"type": "noul", "noul": .9}}, "usage": {"input_tokens": 9, "output_tokens": 0}}, headers={"x-decision-engine": "cpu"})
    with patch("gateway.decision_routing.httpx.AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler))):
        result = asyncio.run(rt.dispatch(None, LOCAL, {**BODY, "model": "decide-quality"}, "r"))
    assert [call["model"] for call in calls] == ["large-v1", "small-v1"]
    assert result.engine == "cpu" and result.cost_usd == 0
    assert result.fallback_reasons == ("large:overloaded",)


def test_configured_fallback_discloses_skipped_primary_in_http_and_receipt(monkeypatch):
    import proxy
    cfg = config()
    cfg["backends"]["large"]["enabled"] = False
    publish_config(monkeypatch, cfg)
    monkeypatch.setattr(proxy, "authenticate_request", lambda *a: proxy.AuthContext())
    monkeypatch.setattr(proxy.DECISION_RUNTIME, "authorize", lambda *a: True)
    monkeypatch.setattr(proxy.DECISION_RUNTIME, "ensure_ready", AsyncMock(return_value=None))
    records = []
    monkeypatch.setattr(proxy.receipt_store, "record", records.append)
    real = httpx.AsyncClient
    with patch("gateway.decision_routing.httpx.AsyncClient", lambda **kw: real(transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"model": "small-v1", "answers": {"q": {"type": "noul", "noul": .9}}, "usage": {"input_tokens": 9, "output_tokens": 0}})))):
        response = TestClient(proxy.app).post("/v1/systemone", json={**BODY, "model": "decide-quality"})
    assert response.status_code == 200, response.text
    assert response.headers["x-azizam-fallback"] == "large:not_deployed"
    receipt = records[0].to_dict(audience="client")
    assert receipt["requested_model"] == "decide-quality"
    assert receipt["resolved_model"] == "small-v1"
    assert receipt["fallback_reasons"] == ["large:not_deployed"]


@pytest.mark.parametrize("model", ["decide", "small", "small-v1"])
def test_unavailable_single_target_returns_503_without_substitution(model):
    rt = runtime(ensure=AsyncMock(return_value=False))
    result = asyncio.run(rt.dispatch(None, LOCAL, {**BODY, "model": model}, "r"))
    assert result.status_code == 503
    assert result.body["error"]["code"] == "model_not_deployed"
    assert "No fallback is configured" in result.body["error"]["message"]
    assert result.resolved_model is None
    assert "x-azizam-fallback" not in result.headers


def test_missing_single_target_is_503():
    cfg = config()
    cfg["backends"]["small"]["enabled"] = False
    with pytest.raises(DecisionsError) as error:
        runtime(cfg=cfg).resolve("decide")
    assert error.value.status == 503


def test_backend_cannot_substitute_undeclared_decision_model():
    rt = runtime()
    real = httpx.AsyncClient
    with patch("gateway.decision_routing.httpx.AsyncClient", lambda **kw: real(transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"model": "different-v1", "answers": {"q": {"type": "noul", "noul": .9}}})))):
        with pytest.raises(DecisionsError) as error:
            asyncio.run(rt.dispatch(None, LOCAL, BODY, "r"))
    assert error.value.status == 503
    assert error.value.code == "model_not_deployed"


def test_malformed_backend_rejected():
    rt = runtime()
    real = httpx.AsyncClient
    with patch("gateway.decision_routing.httpx.AsyncClient", lambda **kw: real(transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"model": "x", "answers": {}})))):
        with pytest.raises(DecisionsError) as error:
            asyncio.run(rt.dispatch(None, LOCAL, BODY, "r"))
    assert error.value.status == 502


def test_model_catalog_and_capabilities_follow_policy_actual_engine():
    rt = runtime(authorize=lambda auth, model, backend: backend == "small")
    models = rt.models_for(None)
    assert "decide-quality" not in [m.id for m in models]
    assert {"decide", "jev-latest", "jev-preview"} <= {m.id for m in models}
    cap = summarize_capability(rt.capabilities()[0], audience="client")
    assert cap["engine"] == "cpu" and cap["cost_class"] == "free-local"
    assert cap["limits"]["max_options"] == 255


def test_receipt_metadata_visible_and_scrubbed():
    receipt = RouteReceipt(protocol="typesafe.systemone", path="/v1/systemone", intent="decision.systemone")
    receipt.metadata["decisions"] = {"question_count": 2, "engine": "cpu", "remote": False, "cost_usd": 0, "secret": "never expose"}
    for audience in ("client", "admin"):
        assert receipt.to_dict(audience=audience)["decisions"] == {"question_count": 2, "engine": "cpu", "remote": False, "cost_usd": 0.0}


def test_mounted_gateway_path_and_owned_receipt(monkeypatch):
    import proxy
    from gateway.runtime_auth import RuntimeIdentity
    cfg = config()
    rt = proxy.DECISION_RUNTIME
    publish_config(monkeypatch, cfg)
    monkeypatch.setattr(proxy, "authenticate_request", lambda *a: proxy.AuthContext(RuntimeIdentity("test", "hash", app_id="app-test")))
    monkeypatch.setattr(rt, "authorize", lambda *a: True)
    monkeypatch.setattr(rt, "ensure_ready", AsyncMock(return_value=None))
    records = []
    monkeypatch.setattr(proxy.receipt_store, "record", records.append)
    real = httpx.AsyncClient
    with patch("gateway.decision_routing.httpx.AsyncClient", lambda **kw: real(transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"model": "small-v1", "answers": {"q": {"type": "noul", "noul": .9}}, "usage": {"input_tokens": 9, "output_tokens": 0}}, headers={"x-decision-engine": "cpu"})))):
        response = TestClient(proxy.app).post("/typesafe/v1/systemone", json=BODY)
    assert response.status_code == 200, response.text
    assert response.headers["x-azizam-engine"] == "cpu"
    assert records[0].app_id == "app-test"
    assert records[0].requested_model == "decide"
    assert records[0].resolved_model == "small-v1"
    assert records[0].metadata["decisions"]["question_count"] == 1


def test_existing_only_plan_never_starts_service():
    ensure = AsyncMock(return_value=None)
    rt = runtime(ensure=ensure)
    real = httpx.AsyncClient
    cannot_load = access(plan_for("existing", load=False))
    with patch("gateway.decision_routing.httpx.AsyncClient", lambda **kw: real(transport=httpx.MockTransport(lambda req: httpx.Response(503, json={})))):
        result = asyncio.run(rt.dispatch(None, cannot_load, BODY, "r"))
    assert result.status_code == 503 and result.headers["retry-after"] == "5"
    assert result.fallback_reasons == ("small:overloaded",)
    ensure.assert_not_called()


def test_receipt_usage_rejects_untrusted_fields():
    receipt = RouteReceipt(protocol="typesafe.systemone", path="/v1/systemone", intent="decision.systemone")
    receipt.metadata["decisions"] = {"question_count": 1, "engine": "cpu", "remote": False, "cost_usd": 0,
                                     "usage": {"input_tokens": 8, "output_tokens": 0, "key": "untrusted"}}
    assert receipt.to_dict(audience="client")["decisions"]["usage"] == {"input_tokens": 8, "output_tokens": 0}


def test_persisted_receipt_client_reads_cost_and_usage(tmp_path):
    from gateway import receipt_store
    db = tmp_path / "receipts.db"
    receipt_store.init_db(path=db)
    receipt = RouteReceipt(protocol="typesafe.systemone", path="/v1/systemone", intent="decision.systemone", app_id="owner")
    receipt.metadata["decisions"] = {"question_count": 1, "engine": "cpu", "remote": False, "cost_usd": 0,
                                     "usage": {"input_tokens": 9, "output_tokens": 0}}
    receipt.finish("ok")
    receipt_store.record(receipt, path=db)
    stored = receipt_store.get(receipt.request_id, path=db, audience="client")
    assert stored["decisions"]["cost_usd"] == 0
    assert stored["decisions"]["usage"]["input_tokens"] == 9


def test_default_bootstrap_aliases_use_cpu_on_demand():
    from pathlib import Path
    import yaml
    cfg = yaml.safe_load((Path(__file__).resolve().parents[1] / "tests/fixtures/config_homes/deployment_config.yml").read_text())
    assert validate_aliases(cfg["model_aliases"]) == []
    for alias in ("decide", "decide-quality", "jev-latest"):
        resolved = resolve_alias(cfg["model_aliases"], "decisions", alias)
        assert resolved.engine_spec["placement"] == "cpu"
        assert resolved.engine_spec["residency"] == "on_demand"
        assert resolved.engine_spec["max_state_tokens"] <= resolved.engine_spec["context_tokens"] == 4096
        assert cfg["backends"][resolved.service]["lifecycle"]["driver"] == "systemd"


def test_exhausted_fallback_retains_attempt_receipt_context():
    rt = runtime()
    real = httpx.AsyncClient
    with patch("gateway.decision_routing.httpx.AsyncClient", lambda **kw: real(transport=httpx.MockTransport(lambda req: httpx.Response(529, json={"error": {"message": "Busy"}})))):
        result = asyncio.run(rt.dispatch(None, LOCAL, {**BODY, "model": "decide-quality"}, "r"))
    assert result.status_code == 529
    assert result.fallback_reasons == ("large:overloaded", "small:overloaded")
    assert result.headers["x-azizam-fallback"] == "large:overloaded,small:overloaded"
    assert result.backend == "small"
    assert result.engine is None and result.resolved_model is None


def test_cold_catalog_never_connects_to_configured_engines():
    rt = DecisionRuntime(lambda: config(), lambda *args: True, AsyncMock())
    with patch("gateway.decision_routing.httpx.Client", side_effect=AssertionError("catalog must not connect")):
        assert rt.models_for(None)
        assert all(model.engine is None for model in rt.models_for(None))
        assert all(cap.engine is None for cap in rt.capabilities())


def test_all_alias_candidates_unavailable_have_retry_hint():
    cfg = config()
    for service in cfg["backends"].values():
        service["enabled"] = False
    rt = runtime(cfg=cfg)
    with pytest.raises(DecisionsError) as error:
        rt.resolve("decide-quality")
    assert error.value.status == 529
    assert error.value.headers["retry-after"] == "5"


@pytest.mark.parametrize("model", ["decide", "small", "small-v1", "jev-latest"])
def test_dispatch_and_discovery_share_plan_restrictions(monkeypatch, model):
    import proxy
    from gateway.runtime_auth import RuntimeIdentity
    cfg = config()
    publish_config(monkeypatch, cfg)
    auth = proxy.AuthContext(RuntimeIdentity(
        "restricted", "hash", access=access(plan_for("restricted", caps=("chat",))),
    ))
    cap = proxy.DECISION_RUNTIME.capabilities()[0]
    assert proxy._capability_for_access(cap, auth).policy_available is False
    ensure = AsyncMock(return_value=None)
    monkeypatch.setattr(proxy.DECISION_RUNTIME, "ensure_ready", ensure)
    assert proxy._decision_authorized(auth, model, "small") is False
    assert proxy.DECISION_RUNTIME.models_for(auth, auth.identity.access) == []
    with pytest.raises(DecisionsError) as error:
        asyncio.run(proxy.DECISION_RUNTIME.dispatch(auth, auth.identity.access, {**BODY, "model": model}, "r"))
    assert error.value.status == 403
    ensure.assert_not_called()


def test_existing_only_denied_profile_does_not_probe_decision_health(monkeypatch):
    import proxy
    from gateway.runtime_auth import RuntimeIdentity

    cfg = config()
    publish_config(monkeypatch, cfg)
    monkeypatch.setattr(proxy.DECISION_RUNTIME, "observed", {})

    auth = proxy.AuthContext(RuntimeIdentity(
        "restricted",
        "hash",
        access=access(plan_for("restricted", caps=("chat",), load=False)),
    ))
    def observed(_service, *, fresh=False):
        if fresh:
            raise AssertionError("denied profile must not probe engine health")
        return None

    monkeypatch.setattr(proxy.DECISION_RUNTIME, "observed_engine", observed)

    assert proxy._decision_authorized(auth, "decide", "small") is False
    assert proxy.DECISION_RUNTIME.models_for(auth, auth.identity.access) == []


def test_existing_only_catalog_uses_cached_engine_without_fresh_probe(monkeypatch):
    import proxy
    from gateway.runtime_auth import RuntimeIdentity

    cfg = config()
    publish_config(monkeypatch, cfg)
    monkeypatch.setattr(proxy.DECISION_RUNTIME, "observed", {})

    auth = proxy.AuthContext(RuntimeIdentity(
        "cpu",
        "hash",
        access=access(plan_for("cpu", load=False)),
    ))

    def observed(_service, *, fresh=False):
        if fresh:
            raise AssertionError("catalog must not perform fresh decision health probes")
        return "cpu"

    monkeypatch.setattr(proxy.DECISION_RUNTIME, "observed_engine", observed)

    models = proxy.DECISION_RUNTIME.models_for(auth, auth.identity.access)

    assert {model.id for model in models} >= {"decide", "small", "small-v1", "jev-latest"}
    assert all(model.engine == "cpu" for model in models)


def test_existing_only_dispatch_rechecks_policy_after_fresh_engine_tags(monkeypatch):
    import time
    import proxy
    from gateway.runtime_auth import RuntimeIdentity

    cfg = config()
    publish_config(monkeypatch, cfg)
    monkeypatch.setattr(proxy.DECISION_RUNTIME, "observed", {})

    auth = proxy.AuthContext(RuntimeIdentity(
        "gpu",
        "hash",
        access=access(plan_for("gpu", load=False)),
    ))
    def observed(service, *, fresh=False):
        if fresh:
            proxy.DECISION_RUNTIME.observed[service] = (time.monotonic(), "gpu")
            return "gpu"
        cached = proxy.DECISION_RUNTIME.observed.get(service)
        return cached[1] if cached else None

    monkeypatch.setattr(proxy.DECISION_RUNTIME, "observed_engine", observed)
    monkeypatch.setattr(proxy.DECISION_RUNTIME, "ensure_ready", AsyncMock(return_value=AssertionError("must not activate")))
    real = httpx.AsyncClient
    with patch("gateway.decision_routing.httpx.AsyncClient", lambda **kw: real(transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"model": "small-v1", "answers": {"q": {"type": "noul", "noul": .9}}, "usage": {"input_tokens": 1, "output_tokens": 1}}, headers={"x-decision-engine": "gpu"})))):
        result = asyncio.run(proxy.DECISION_RUNTIME.dispatch(auth, auth.identity.access, BODY, "r"))

    assert result.status_code == 200
    assert result.engine == "gpu"


def test_dispatch_propagates_remaining_deadline_to_engine():
    rt = runtime()
    real = httpx.AsyncClient
    captured = []
    def handler(request):
        captured.append(float(request.headers.get("x-decision-deadline-ms", "0")))
        return httpx.Response(200, json={"model": "small-v1", "answers": {"q": {"type": "noul", "noul": .9}}, "usage": {"input_tokens": 1, "output_tokens": 1}})
    with patch("gateway.decision_routing.httpx.AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler))):
        result = asyncio.run(rt.dispatch(None, LOCAL, BODY, "r"))
    assert result.status_code == 200
    assert 0 < captured[0] <= 15000


def test_dispatch_deadline_bounds_total_response_time(monkeypatch):
    import gateway.decision_routing as routing
    # The deadline must outlast a stalled host's start-up, or the request
    # expires before the handler runs; the handler then never finishes.
    monkeypatch.setattr(routing, "ROUTING_TIMEOUT_SECONDS", .25, raising=False)
    rt = runtime()
    real = httpx.AsyncClient
    cancelled = []
    async def handler(request):
        try:
            await asyncio.sleep(30)  # outlasts the deadline; only a missing bound lets it finish
            return httpx.Response(200, json={"model": "small-v1", "answers": {"q": {"type": "noul", "noul": .9}}, "usage": {"input_tokens": 1, "output_tokens": 1}})
        except asyncio.CancelledError:
            cancelled.append(True)
            raise
    with patch("gateway.decision_routing.httpx.AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler))):
        result = asyncio.run(rt.dispatch(None, LOCAL, BODY, "r"))
    assert result.status_code == 503
    assert cancelled == [True]


def test_dispatch_deadline_includes_lifecycle_health_timeout(monkeypatch):
    import gateway.decision_routing as routing

    monkeypatch.setattr(routing, "ROUTING_TIMEOUT_SECONDS", .01, raising=False)
    cfg = config()
    cfg["backends"]["small"]["lifecycle"] = {
        "driver": "systemd",
        # Large next to the 40 ms start, so a stalled host cannot spend it.
        "driver_config": {"health_timeout_s": 30},
    }
    started = []

    async def ensure(_service):
        started.append(True)
        await asyncio.sleep(.04)
        return None

    rt = runtime(cfg=cfg, ensure=ensure)
    real = httpx.AsyncClient

    def handler(_request):
        return httpx.Response(
            200,
            json={
                "model": "small-v1",
                "answers": {"q": {"type": "noul", "noul": .9}},
                "usage": {"input_tokens": 1, "output_tokens": 0},
            },
        )

    with patch(
        "gateway.decision_routing.httpx.AsyncClient",
        lambda **kw: real(transport=httpx.MockTransport(handler)),
    ):
        result = asyncio.run(rt.dispatch(None, LOCAL, BODY, "r"))

    assert result.status_code == 200
    assert started == [True]


def test_configured_timeout_allows_on_demand_start_for_an_app_key(monkeypatch):
    import gateway.decision_routing as routing
    import gateway.lifecycle_drivers as lifecycle
    import proxy
    from gateway.runtime_auth import RuntimeIdentity

    # Scale seconds down: startup exceeds the default routing deadline, but
    # fits the operator's explicit service timeout and lifecycle health budget.
    monkeypatch.setattr(routing, "ROUTING_TIMEOUT_SECONDS", .03)
    cfg = config()
    # The budgets are large next to the 60 ms start, so a stalled host cannot
    # spend them; the start only has to outlast the 30 ms default.
    cfg["backends"]["large"].update(timeout=60, lifecycle={
        "driver": "systemd", "driver_config": {"health_timeout_s": 30},
    })
    publish_config(monkeypatch, cfg)
    monkeypatch.setattr(proxy, "HEALTH_CHECK_TIMEOUT", .01)
    monkeypatch.setattr(proxy.DECISION_RUNTIME, "observed", {})

    monkeypatch.setattr(lifecycle, "_poll_health", AsyncMock(return_value=False))
    starts = []

    class Driver:
        async def ensure_ready(self, service, timeout_s):
            starts.append(timeout_s)
            await asyncio.sleep(.06)
            return True

    monkeypatch.setattr(lifecycle, "driver_for_service", lambda *args: Driver())
    profile = plan_for("local")
    auth = proxy.AuthContext(RuntimeIdentity("test-app", "hash", access=access(profile)))
    real = httpx.AsyncClient
    with patch("gateway.decision_routing.httpx.AsyncClient", lambda **kw: real(transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"model": "large-v1", "answers": {"q": {"type": "noul", "noul": .9}}, "usage": {"input_tokens": 1, "output_tokens": 0}})))):
        result = asyncio.run(proxy.DECISION_RUNTIME.dispatch(auth, access(profile), {**BODY, "model": "decide-quality"}, "r"))
    assert result.status_code == 200
    assert starts == [30]


@pytest.mark.parametrize("timeout", [.03, None, "invalid", float("inf"), float("nan"), 0, -1])
def test_configured_decision_timeout_still_bounds_startup(monkeypatch, timeout):
    import gateway.decision_routing as routing
    monkeypatch.setattr(routing, "ROUTING_TIMEOUT_SECONDS", .25)
    cfg = config()
    cfg["backends"]["large"]["timeout"] = .25 if timeout == .03 else timeout
    started, cancelled, finished = [], [], []

    async def ensure(service):
        started.append(service)
        try:
            await asyncio.sleep(30)  # outlasts the deadline; only a missing bound lets it finish
        except asyncio.CancelledError:
            cancelled.append(service)
            raise
        finished.append(service)

    rt = runtime(cfg=cfg, ensure=ensure)
    began = time.monotonic()
    result = asyncio.run(rt.dispatch(None, LOCAL, {**BODY, "model": "decide-quality"}, "r"))
    elapsed = time.monotonic() - began
    # The deadline ended the call, whether or not the startup coroutine got to run first (under host load the
    # deadline can fire before it starts, and then there is nothing to cancel).
    assert finished == [], "the startup call ran to its end: nothing bounded it"
    assert result.status_code == 529
    assert result.fallback_reasons[-1].endswith(":deadline_exceeded")
    assert elapsed < 10, "dispatch waited for the 30 s startup call instead of the deadline"
    assert cancelled == started, "a startup call that began was cancelled by the deadline"


def test_explicit_timeout_bounds_lifecycle_and_fallback_budget(monkeypatch):
    import gateway.decision_routing as routing
    monkeypatch.setattr(routing, "ROUTING_TIMEOUT_SECONDS", 30)
    cfg = config()
    cfg["backends"]["large"].update(timeout=.25, lifecycle={
        "driver": "systemd", "driver_config": {"health_timeout_s": 20},
    })
    cfg["backends"]["small"]["timeout"] = 60
    async def start(service):
        await asyncio.sleep(30)  # outlasts the deadline; only a missing bound lets it finish

    ensure = AsyncMock(side_effect=start)
    rt = runtime(cfg=cfg, ensure=ensure)
    result = asyncio.run(rt.dispatch(None, LOCAL, {**BODY, "model": "decide-quality"}, "r"))
    assert result.status_code == 529
    assert result.fallback_reasons[-1].endswith(":deadline_exceeded")
    assert ensure.await_args_list[0].args == ("large",)


def test_an_engine_that_does_not_start_leaves_time_for_its_backup():
    cfg = config()
    cfg["backends"]["large"]["timeout"] = 2
    cancelled = []

    async def ensure(service):
        if service == "large":
            try:
                await asyncio.sleep(30)  # it never starts in time
            except asyncio.CancelledError:
                cancelled.append(service)
                raise

    real = httpx.AsyncClient
    answer = {"model": "small-v1", "answers": {"q": {"type": "noul", "noul": .9}}, "usage": {"input_tokens": 1, "output_tokens": 0}}
    with patch("gateway.decision_routing.httpx.AsyncClient", lambda **kw: real(transport=httpx.MockTransport(lambda req: httpx.Response(200, json=answer)))):
        result = asyncio.run(runtime(cfg=cfg, ensure=ensure).dispatch(None, LOCAL, {**BODY, "model": "decide-quality"}, "r"))
    assert (result.status_code, result.backend) == (200, "small")
    assert result.fallback_reasons == ("large:unavailable",)
    assert cancelled == ["large"]


def test_engine_deadline_response_is_retryable_and_preserves_reason():
    rt = runtime()
    real = httpx.AsyncClient
    with patch("gateway.decision_routing.httpx.AsyncClient", lambda **kw: real(transport=httpx.MockTransport(lambda req: httpx.Response(504, json={"error": {"code": "deadline_exceeded"}})))):
        result = asyncio.run(rt.dispatch(None, LOCAL, BODY, "r"))
    assert result.status_code == 503
    assert result.fallback_reasons == ("small:deadline_exceeded",)


def test_allowed_local_tag_agrees_for_discovery_and_direct_dispatch(monkeypatch):
    import proxy
    from gateway.runtime_auth import RuntimeIdentity
    publish_config(monkeypatch, config())
    auth = proxy.AuthContext(RuntimeIdentity("local", "hash", access=access(plan_for("local"))))
    for name in ("decide", "small", "small-v1", "jev-latest"):
        cap = proxy.DECISION_RUNTIME.capability_for(name, "small")
        assert proxy._capability_for_access(cap, auth).policy_available is True
        assert proxy._decision_authorized(auth, name, "small") is True


def test_admission_rechecks_selected_fallback_before_backend_dispatch():
    from fastapi.responses import JSONResponse
    rt = runtime()
    admitted, sent = [], []
    def admit(auth, service):
        admitted.append(service)
        if service == 'small':
            return JSONResponse({'error': {'code': 'resource_admission_denied', 'decision': {'reasons': []}}}, status_code=503)
        return None
    rt.admit = admit
    real = httpx.AsyncClient
    def handler(request):
        sent.append(request.url.port)
        return httpx.Response(529, json={'error': {'message': 'Busy'}})
    with patch('gateway.decision_routing.httpx.AsyncClient', lambda **kw: real(transport=httpx.MockTransport(handler))):
        result = asyncio.run(rt.dispatch(None, LOCAL, {**BODY, 'model': 'decide-quality'}, 'r'))
    assert admitted == ['large', 'large', 'small']
    assert sent == [18092]
    assert result.status_code == 503
    assert result.body['error']['code'] == 'resource_admission_denied'


ORDER = [{"model": "large", "move_on_after_seconds": 0.1}, "small", "cloud/judge"]


def ordered(entries=ORDER):
    cfg = config()
    cfg["model_aliases"]["decisions"]["stable"]["decide"] = entries
    return cfg


def test_a_list_of_engine_ids_keeps_its_own_path_and_any_other_list_is_walked():
    assert decision_steps(config()["model_aliases"], "decide-quality") == ()
    assert decision_steps(ordered([{"model": "large"}, "small"])["model_aliases"], "decide") == ()
    steps = (ModelStep("large", move_on_after_seconds=0.1), ModelStep("small"), ModelStep("cloud/judge"))
    cfg = ordered()["model_aliases"]
    assert [decision_steps(cfg, name) for name in ("decide", "jev-latest", "small", "cloud/judge", "none")] == [steps, steps, (), (), ()]
    assert validate_aliases(cfg) == []
    # Whoever asks what the name is gets its first engine that is there.
    assert resolve_alias(cfg, "decisions", "decide").upstream_model == "large-v1"
    assert describe_aliases(cfg)["decisions"]["stable"][0]["candidates"] == ["large", "small", "cloud/judge"]


@pytest.mark.parametrize("entries, fault", [
    (["small", "SMALL"], "repeats"), ([{"model": "small", "reasoning_effort": "low"}], "step 1 must be"), ([{"model": "gone"}], "unknown engine"),
    (["small", {"model": "large", "move_on_after_seconds": 0}], "step 2 must be"), (["small", "cloud/"], "unknown engine"), ([3], "step 1 must be"),
    ([f"cloud/{number}" for number in range(7)], "at most 6"), ([], "must not be empty")])
def test_a_decision_list_that_cannot_work_is_refused(entries, fault):
    problems = validate_aliases(ordered(entries)["model_aliases"])
    assert any(fault in problem for problem in problems), problems


def walk(replies, entries=ORDER):
    asked, running = [], []

    async def ask(body, backup):
        assert running == []  # the model before it has stopped, so a paid one never works beside it
        asked.append((body["model"], backup))
        reply = replies[body["model"]]
        if reply == "slow":
            running.append(body["model"])
            try:
                await asyncio.sleep(0.3)
            finally:
                running.remove(body["model"])
            reply = 200
        if isinstance(reply, Exception):
            raise reply
        status, code = reply if isinstance(reply, tuple) else (reply, None)
        return DecisionDispatchResult({"error": {"code": code}} if status >= 400 else {"model": body["model"]}, status_code=status)
    steps = decision_steps(ordered(entries)["model_aliases"], "decide")
    try:
        return asked, asyncio.run(ask_in_order(steps, BODY, ask))
    except DecisionsError as error:
        return asked, error


def test_the_next_decision_model_is_asked_after_its_time_or_a_failure():
    asked, result = walk({"large": "slow", "small": (529, "overloaded"), "cloud/judge": 200})
    assert asked == [("large", False), ("small", True), ("cloud/judge", True)]
    assert result.body == {"model": "cloud/judge"}
    assert result.fallback_reasons == ("large:deadline_exceeded", "small:overloaded")
    assert result.headers["x-azizam-fallback"] == "large:deadline_exceeded,small:overloaded"
    # The last one has nobody after it, so its limit is not used.
    asked, result = walk({"small": 503, "large": "slow"}, ["small", ORDER[0]])
    assert result.status_code == 200 and [name for name, _ in asked] == ["small", "large"]


def test_a_fault_of_the_request_ends_the_list_and_a_step_nobody_serves_does_not():
    for reply in ((422, "invalid_request"), (403, "permission_denied"), DecisionsError(403, "permission_denied", "no")):
        asked, result = walk({"large": reply})
        assert asked == [("large", False)] and (result.status_code if hasattr(result, "status_code") else result.status) in {403, 422}
    asked, result = walk({"large": DecisionsError(422, "invalid_model", "gone"), "small": 200})
    assert result.status_code == 200 and result.fallback_reasons == ("large:model_not_deployed",)


def test_when_no_decision_model_answers_the_first_refusal_is_given():
    asked, result = walk({"large": (503, "a"), "small": (503, "b"), "cloud/judge": (403, "remote_provider_not_allowed")})
    assert len(asked) == 3 and result.body["error"]["code"] == "a"
    assert result.fallback_reasons == ("large:a", "small:b", "another model:remote_provider_not_allowed")


def test_when_the_first_decision_model_ran_out_of_time_its_error_says_what_was_tried():
    _, error = walk({"large": "slow", "small": (503, "down"), "cloud/judge": (429, "overloaded")})
    assert (error.status, error.code) == (504, "deadline_exceeded")
    assert error.headers["x-azizam-fallback-reasons"] == "large:deadline_exceeded,small:down,cloud/judge:overloaded"


def test_a_name_that_only_a_provider_can_answer_is_still_listed():
    cfg = ordered()
    for service in cfg["backends"].values():
        service["enabled"] = False
    rt = runtime(cfg)
    judge = DecisionModel(id="cloud/judge", root="judge", backend="cloud", remote=True)
    assert rt.models_for(None) == []
    assert [(row.id, row.backend) for row in rt.lists_with([], [judge])] == [("decide", "cloud"), ("jev-latest", "cloud"), ("jev-preview", "cloud")]
    assert rt.lists_with([], []) == []


@pytest.mark.parametrize("allowed", [True, False])
def test_a_paid_backup_is_asked_only_when_the_access_plan_allows_it(monkeypatch, tmp_path, allowed):
    """The real path from the public name to the provider call; only the network call is a stand-in."""
    from types import SimpleNamespace
    import proxy
    from gateway import decision_provider_execution, providers
    from tests.support.access import identity
    registry = {"services": {"cloud": {"id": "cloud", "kind": "provider", "enabled": True, "capabilities": ["typesafe-systemone"], "config": {
        "remote_provider": True, "provider_id": "cloud", "protocol": "typesafe-systemone", "base_url": "https://cloud.test/v1",
        "api_key_env": "CLOUD_TEST_KEY", "credential_origin": "https://cloud.test", "models": [{"id": "cloud/judge"}]}}}}
    monkeypatch.setenv("CLOUD_TEST_KEY", "synthetic")
    monkeypatch.setattr(proxy, "ADMIN_STORE", SimpleNamespace(get_service_registry=lambda: registry, get_provider_admin_state=lambda: {"providers": {}},
                                                           path=tmp_path / "admin.db"))
    monkeypatch.setattr(proxy, "ADMIN_DB_PATH", tmp_path / "admin.db")
    publish_config(monkeypatch, ordered(["small", "cloud/judge"]))
    monkeypatch.setattr(proxy.DECISION_RUNTIME, "authorize", lambda *a: True)
    monkeypatch.setattr(proxy.DECISION_RUNTIME, "ensure_ready", AsyncMock(return_value="down"))
    paid = []

    async def call(provider, who, body, **kwargs):
        providers.require_remote_allowed(who, provider, paid_fallback=kwargs["paid_fallback"])
        paid.append((body["model"], kwargs["paid_fallback"]))
        return ({"model": "judge", "answers": {"q": {"type": "noul", "noul": .9}}, "usage": {}}, providers.Cost(None, "unknown", "cloud"),
                providers.extract_usage({}), SimpleNamespace(id=1, reservation_id=1))
    monkeypatch.setattr(decision_provider_execution.providers, "call_typesafe_systemone", call)
    who = identity(plan_for("p", paid=["cloud"], fallback=allowed), app_id="app")
    result = asyncio.run(proxy._dispatch_decision(proxy.AuthContext(identity=who), who.access, BODY, "r"))
    if allowed:
        assert paid == [("cloud/judge", True)] and result.status_code == 200 and result.remote is True
        assert result.fallback_reasons == ("small:model_not_deployed",) or result.fallback_reasons == ("small:overloaded",)
    else:
        assert paid == [] and result.status_code == 503
