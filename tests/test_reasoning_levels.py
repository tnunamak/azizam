"""A local model that lists its reasoning levels gets one of them, under every name and on both ways to its engine."""

from __future__ import annotations

import asyncio
import copy
import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
from starlette.requests import Request

import proxy
from gateway import engine_admin, engine_check, model_fallbacks, model_metadata, model_routes, receipt_store, registry_snapshot, service_registry
from gateway.alias_policy import ResolvedRequestTarget, request_adjustments, resolve_request_target
from gateway.engine_definitions import load_engine_catalog
from gateway.reasoning_efforts import LEVELS, capped_effort, level_problem, settled_effort
from gateway.transforms import REGISTRY, TransformContext, TransformRequestError, _validate_pack_spec, run_request_pipeline, run_response_pipeline
from tests.registry_test_helpers import write_service_registry_for_test
from tests.support.config_snapshot import publish_config
from tests.support.fake_upstream import fake_upstreams, load_scenario  # noqa: F401 - fixture
from tests.support.gateway import ResponseTap, gateway_client, register_litellm, use_admin_db

FOUR = ["none", "low", "high", "xhigh"]
OFF = {"chat_template_kwargs": {"enable_thinking": False}}
FAST = {"kind": "default-params", "set": {"reasoning_effort": "none"}}


def budget(level: str, tokens: int, **more: Any) -> dict[str, Any]:
    return {"kind": "default-params", "when": [{"field": "reasoning_effort", "op": "equals", "value": level}],
            "set": {"thinking_budget_tokens": tokens}, **more}


# -- the rule

@pytest.mark.parametrize("asked, levels, used", [
    ("none", FOUR, "none"), ("minimal", FOUR, "low"), ("low", FOUR, "low"), ("medium", FOUR, "high"),
    ("high", FOUR, "high"), ("xhigh", FOUR, "xhigh"), ("max", FOUR, "xhigh"),
    ("none", ["high", "low"], "low"),    # cannot be off: its lowest level, whatever the order of the list
    ("low", ["none", "high"], "high"),   # off is nearer or not, it was not asked
    ("minimal", ["none", "max"], "max"),
])
def test_a_level_is_kept_or_becomes_the_nearest(asked, levels, used):
    assert settled_effort(asked, levels) == used
    assert settled_effort(used, levels) == used


@pytest.mark.parametrize("word", ["banana", "", 3, None, ["low"]])
def test_a_word_that_is_no_level_is_refused_with_the_levels_there_are(word):
    with pytest.raises(ValueError, match="none, low, high, xhigh"):
        settled_effort(word, FOUR)


def test_the_words_are_ordered_weakest_first():
    assert LEVELS == ("none", "minimal", "low", "medium", "high", "xhigh", "max")
    assert capped_effort("max", ["low", "high", "max"], "high") == "high"


# -- what may be saved

def record_with(levels: Any, *, model: Any = (), service: Any = (), overlay: Any = (), **config: Any) -> dict[str, Any]:
    return {"eng": {"config": {"models": [
        {"id": "base", "transforms": list(model), "reasoning_efforts": levels},
        {"id": "quick", "base_model_id": "base", "policy_overlay": list(overlay)},
    ], "transforms": list(service), **config}}}


def test_a_good_list_and_no_list_can_be_saved():
    for levels in (FOUR, ["high"], None):
        service_registry._validate_model_policy_graphs(record_with(levels, service=[budget("low", 5, phase="final")]))


@pytest.mark.parametrize("levels", [[], ["none"], ["low", "low"], ["low", "banana"], "low", [["low"]], {"low": 1}])
def test_a_bad_list_cannot_be_saved(levels):
    assert level_problem(levels, ())
    with pytest.raises(ValueError, match="'base'.*reasoning_efforts"):
        service_registry._validate_model_policy_graphs(record_with(levels))


@pytest.mark.parametrize("place", ["model", "service", "overlay"])
def test_levels_and_an_adjustment_that_removes_the_level_cannot_be_saved_together(place):
    with pytest.raises(ValueError, match="'reasoning-effort'.*reasoning-effort-final-chat"):
        service_registry._validate_model_policy_graphs(record_with(FOUR, **{place: ["reasoning-effort"]}))
    service_registry._validate_model_policy_graphs(record_with(FOUR, **{place: ["reasoning-effort-final-chat"]}))


def test_a_name_cannot_bring_its_own_levels():
    services = record_with(FOUR)
    services["eng"]["config"]["models"][1]["reasoning_efforts"] = ["high"]
    with pytest.raises(ValueError, match="'quick'.*base model"):
        service_registry._validate_model_policy_graphs(services)


@pytest.mark.parametrize("remote", [{"remote_provider": True}, {"credential_source": {"kind": "connection", "connection_id": "c"}}])
def test_a_provider_keeps_the_words_of_its_own_api(remote):
    services = record_with(["ultra"], **remote)
    service_registry._validate_model_policy_graphs(services)
    target = resolve_request_target("base", runtime_config={"backends": {"eng": services["eng"]["config"]}})
    assert target.reasoning_efforts == ()


# -- which list counts, and the order of the adjustments

def backends(**base: Any) -> dict[str, Any]:
    return {"backends": {"eng": {"models": [
        {"id": "base", "model_group": "base-group", "transforms": [{"kind": "drop-params", "drop": ["user"]}], **base},
        {"id": "quick", "model_group": "quick-group", "base_model_id": "base", "policy_overlay": [FAST], "reasoning_efforts": ["max"]},
    ]}}}


@pytest.mark.parametrize("name", ["base", "base-group", "quick", "quick-group", "eng/base"])
def test_every_name_uses_the_list_of_its_base_model(name):
    target = resolve_request_target(name, runtime_config=backends(reasoning_efforts=FOUR))
    if target is None:
        pytest.skip("this service has no pinned name")
    assert target.reasoning_efforts == tuple(FOUR)
    assert resolve_request_target(name, runtime_config=backends()).reasoning_efforts == ()


def test_the_engine_page_saves_shows_and_removes_the_levels():
    stored = [{"id": "base", "upstream_model": "up", "model_group": "base", "reasoning_efforts": FOUR},
              {"id": "quick", "upstream_model": "up2", "model_group": "quick", "base_model_id": "base"}]

    def save(row: dict[str, Any], transforms: Any = ()):
        [saved] = engine_admin._models_config({}, {"transforms": list(transforms)}, [{"id": "up", "public_name": "base", **row}], stored)
        return saved.get("reasoning_efforts")

    assert save({}) == FOUR                                       # a page that does not know the field keeps it
    assert save({"reasoning_efforts": ["high", "none"]}) == ["none", "high"]
    assert save({"reasoning_efforts": []}) is None
    for bad, transforms, words in ((["none"], [], "besides Off"), (["banana"], [], "thinking levels"),
                                   (False, [], "thinking levels"), ("", [], "thinking levels"), ({}, [], "thinking levels"),
                                   (FOUR, ["reasoning-effort"], "reasoning-effort-final-chat")):
        with pytest.raises(engine_check.DraftError, match=words):
            save({"reasoning_efforts": bad}, transforms)
    view = engine_admin.engine_view(load_engine_catalog(), {
        "id": "eng", "name": "Eng", "kind": "provider", "source": "ui", "enabled": True, "capabilities": ["chat"], "editable": True,
        "config": {"address": "http://engine.invalid", "protocol": "openai-compatible", "models": stored}}, db_path=Path("/nonexistent/admin.db"))
    base, quick = view["models"]
    assert base["reasoning_efforts"] == FOUR and "reasoning_efforts" not in quick


def settle(body: dict[str, Any], *specs: Any, levels: Any = FOUR, overlay: Any = (), path: str = "/v1/chat/completions", **note: Any):
    target = ResolvedRequestTarget("m", "eng", "m", (), tuple(overlay), reasoning_efforts=tuple(levels))
    context = TransformContext({"request_path": path, "reasoning_efforts": tuple(levels), **note})
    out = run_request_pipeline(request_adjustments(target, specs), copy.deepcopy(body), context, REGISTRY)
    return out, context.settled_effort


def test_a_final_adjustment_sees_the_level_the_name_set_and_an_ordinary_one_does_not():
    out, seen = settle({}, budget("none", 0, phase="final"), overlay=[FAST])
    assert out == {"reasoning_effort": "none", "thinking_budget_tokens": 0} and seen == ("none", "none")
    assert settle({}, budget("none", 0), overlay=[FAST])[0] == {"reasoning_effort": "none"}


def test_a_final_adjustment_sees_the_settled_word():
    assert settle({"reasoning_effort": "medium"}, budget("high", 9, phase="final"))[0]["thinking_budget_tokens"] == 9


def test_without_levels_the_list_and_the_body_are_as_before():
    target = ResolvedRequestTarget("m", "eng", "m", ("b",), ("c",))
    assert request_adjustments(target, ["a"]) == ["a", "b", "c"]
    body = {"reasoning_effort": "banana", **OFF}
    assert settle(body, levels=()) == (body, None)


def test_no_level_asked_adds_nothing():
    for body in ({"messages": []}, {"reasoning_effort": None}, {"chat_template_kwargs": {"enable_thinking": True}}, {"chat_template_kwargs": "x"}):
        assert settle(body) == (body, None)


@pytest.mark.parametrize("body, note", [
    ({"reasoning_effort": "none"}, {}), (OFF, {}), ({"reasoning_effort": "high", **OFF}, {}),
    ({"reasoning_effort": "minimal"}, {"thinking_off": True}),
])
def test_off_is_off_however_it_is_said(body, note):
    out, seen = settle(body, **note)
    assert out == {**body, "reasoning_effort": "none"} and seen == ("none", "none")


def test_off_makes_a_contrary_switch_agree():
    out, _ = settle({"reasoning_effort": "none", "chat_template_kwargs": {"enable_thinking": True, "x": 1}})
    assert out["chat_template_kwargs"] == {"enable_thinking": False, "x": 1}


def test_a_model_that_cannot_be_off_gets_its_lowest_level_and_no_contrary_switch():
    assert settle(OFF, levels=["low", "high"]) == ({"reasoning_effort": "low"}, ("none", "low"))
    out, _ = settle({"chat_template_kwargs": {"enable_thinking": False, "x": 1}}, levels=["low"])
    assert out == {"reasoning_effort": "low", "chat_template_kwargs": {"x": 1}}


def test_only_the_callers_own_none_is_refused_when_a_model_cannot_be_off():
    # The owner's switch on a model or a name is not the caller's wish: the lowest level answers, as at the other doors.
    assert settle(OFF, levels=["low", "high"], responses_off=False) == ({"reasoning_effort": "low"}, ("none", "low"))
    with pytest.raises(TransformRequestError) as refused:
        settle(OFF, levels=["low", "high"], responses_off=True)
    assert refused.value.code == "unsupported_reasoning_effort"


def test_the_callers_none_holds_when_an_owners_switch_turned_thinking_on():
    on = {"chat_template_kwargs": {"enable_thinking": True}}
    with pytest.raises(TransformRequestError):
        settle({}, levels=["low", "high"], responses_off=True)
    out, seen = settle(on, responses_off=True)
    assert out == {"reasoning_effort": "none", **OFF} and seen == ("none", "none")


def test_the_owners_level_for_a_step_counts_whatever_the_app_asked():
    out, seen = settle({"reasoning_effort": "high", **OFF}, owner_level=True, thinking_off=True)
    assert out == {"reasoning_effort": "high"} and seen == ("high", "high")


def test_a_responses_request_keeps_its_level_in_its_own_place():
    out, _ = settle({"reasoning": {"effort": "max", "summary": "auto"}}, path="/v1/responses")
    assert out == {"reasoning": {"effort": "xhigh", "summary": "auto"}}
    with pytest.raises(TransformRequestError) as refused:
        settle({"reasoning": {"effort": "banana"}}, path="/v1/responses")
    assert refused.value.param == "reasoning.effort"


@pytest.mark.parametrize("levels", [FOUR, ["low", "high"]])
@pytest.mark.parametrize("body", [{"reasoning_effort": level} for level in LEVELS] + [OFF, {"reasoning_effort": "high", **OFF}])
def test_twice_is_the_same_as_once(levels, body):
    once, _ = settle(body, levels=levels)
    assert settle(once, levels=levels)[0] == once


def test_a_final_adjustment_is_for_requests_only():
    spec = {"kind": "default-params", "phase": "final", "set": {"x": 1}}
    _validate_pack_spec(spec)
    assert run_response_pipeline([spec], {}) == {}


# -- through the gateway

SCHEMA = service_registry.MODEL_POLICY_SCHEMA_VERSION


@pytest.fixture
def engine(monkeypatch, tmp_path):
    """The gateway with one local engine whose model lists its levels; returns that engine's model records."""
    use_admin_db(monkeypatch, tmp_path)
    receipt_store.init_db()
    models = [
        {"id": "base", "model_group": "base", "upstream_model": "served", "reasoning_efforts": list(FOUR)},
        {"id": "quick", "model_group": "quick", "base_model_id": "base", "policy_overlay": [FAST]},
    ]
    names = (proxy.config.get("backends") or {})
    publish_config(monkeypatch, {**proxy.config, "backends": {**names, "eng": {
        "host": "127.0.0.1", "port": 5099, "capabilities": ["chat"], "enabled": True, "models": models,
        "model_policy_schema_version": SCHEMA, "transforms": [budget("none", 0, phase="final"), budget("high", 9, phase="final")]}}})
    return models


def prepared(body: dict[str, Any], *, note: dict[str, Any] | None = None):
    return asyncio.run(proxy._prepare_litellm_local_llm_request(
        proxy.NO_AUTH_CONTEXT, request_path="/v1/chat/completions", body_json=body, activate_target=False, level_note=note))


def test_the_routed_way_settles_every_name(engine):
    note: dict[str, Any] = {}
    error, body = prepared({"model": "base", "messages": [], "reasoning_effort": "medium"}, note=note)
    assert error is None and body["reasoning_effort"] == "high" and body["thinking_budget_tokens"] == 9
    assert note["settled"] == ("medium", "high")
    error, body = prepared({"model": "quick", "messages": []}, note=note)
    assert body["reasoning_effort"] == "none" and body["thinking_budget_tokens"] == 0
    error, _ = prepared({"model": "base", "messages": [], "reasoning_effort": "banana"}, note=note)
    assert error.status_code == 400 and b"none, low, high, xhigh" in error.body and note.get("settled") is None


def test_the_model_list_shows_the_levels_under_every_name(engine):
    sources = proxy._model_metadata_sources()
    rows = [{"id": name} for name in ("base", "quick", "alias", "unknown")]
    rows[2]["azizam_resolves_to"] = {"chat": "quick"}
    model_metadata.annotate_entries(rows, sources)
    assert [row.get("reasoning_efforts") for row in rows] == [FOUR, FOUR, FOUR, None]
    registry = {"services": {"eng": {"id": "eng", "name": "Eng", "kind": "provider", "enabled": True, "capabilities": ["chat"], "config": {
        "address": "http://127.0.0.1:5099", "protocol": "openai-compatible", "models": engine}}}}
    records = proxy.litellm_public_model_records(registry)
    assert "quick" in records                  # the live way: the index holds the registry's service, not its config
    rows = [{"id": name} for name in ("base", "quick")]
    model_metadata.annotate_entries(rows, proxy._model_metadata_sources(registry=registry))
    assert [row.get("reasoning_efforts") for row in rows] == [FOUR, FOUR]
    declared = model_metadata.MetadataSources(
        declared=lambda name: {"type": "language"}, reasoning_efforts=lambda name: FOUR if name != "odd" else ["high"])
    assert model_metadata.loaded_model_metadata(["a", "b"], declared).to_fields()["reasoning_efforts"] == FOUR
    assert "reasoning_efforts" not in model_metadata.loaded_model_metadata(["a", "odd"], declared).to_fields()


@pytest.mark.parametrize("served, levels", [("served", tuple(FOUR)), ("other", ())])
def test_the_loaded_models_list_counts_for_the_name_of_whatever_is_loaded(engine, monkeypatch, served, levels):
    monkeypatch.setattr(proxy, "_backend_reports_loaded_model_as_path", lambda _backend: False)
    found = asyncio.run(proxy._levels_of_loaded_model(SimpleNamespace(backend="eng", model=served)))
    assert found == levels


def test_records_of_one_loaded_model_that_disagree_settle_nothing(engine, monkeypatch):
    engine.append({"id": "twin", "model_group": "twin", "upstream_model": "served", "reasoning_efforts": ["high"]})
    monkeypatch.setattr(proxy, "_declarations_served_by", AsyncMock(return_value={"base", "twin"}))
    monkeypatch.setitem(proxy.config["backends"]["eng"], "models", engine)
    assert asyncio.run(proxy._levels_of_loaded_model(SimpleNamespace(backend="eng", model="served"))) == ()


def test_a_service_without_levels_is_not_asked_what_it_has_loaded(monkeypatch):
    asked = AsyncMock()
    monkeypatch.setattr(proxy, "_declarations_served_by", asked)
    publish_config(monkeypatch, {**proxy.config, "backends": {"eng": {"models": [{"id": "base"}]}}})
    assert asyncio.run(proxy._levels_of_loaded_model(SimpleNamespace(backend="eng", model="served"))) == ()
    asked.assert_not_called()


def test_a_failed_lookup_of_the_loaded_model_settles_nothing_and_stops_nothing(engine, monkeypatch):
    monkeypatch.setattr(proxy, "_declarations_served_by", AsyncMock(return_value={"base"}))
    monkeypatch.setattr(proxy, "_resolve_request_target", Mock(side_effect=proxy.AliasPolicyResolutionError("two records")))
    assert asyncio.run(proxy._levels_of_loaded_model(SimpleNamespace(backend="eng", model="served"))) == ()


def test_every_step_of_a_backup_list_has_its_own_note():
    """The state of a step that failed goes on to the next one; the level it settled and whose level it was must not."""
    def step(number, effort):
        return model_fallbacks._attempt.set(model_fallbacks.Attempt("list", f"m{number}", number, 2, effort))
    first = Request({"type": "http", "headers": [], "state": {}})
    token = step(1, None)
    note = proxy._level_note(first)
    note["settled"] = ("medium", "high")
    assert note is proxy._level_note(first) and note["owner_level"] is False
    model_fallbacks._attempt.reset(token)
    second = model_fallbacks._step_request(first, {})
    token = step(2, "high")
    try:
        receipt = SimpleNamespace(metadata={})
        assert proxy._disclose_level(second, receipt) == {} and receipt.metadata == {}
        assert proxy._level_note(second)["owner_level"] is True
    finally:
        model_fallbacks._attempt.reset(token)


async def _post(body: dict[str, Any], path: str = "/v1/chat/completions"):
    async with gateway_client() as client:
        return await client.post(path, json=body)


def routed_engine(monkeypatch, fake_upstreams, *, stream: bool = False, optional: bool = False):  # noqa: F811
    scenario = load_scenario(f"openai-compatible/chat-{'stream' if stream else 'text'}", model="base", **(
        {} if stream else {"content": "Hello"}))
    if optional:
        scenario = replace(scenario, exchanges=tuple(replace(exchange, required=False) for exchange in scenario.exchanges))
    fake = fake_upstreams.asgi(scenario, host="litellm.fk.test")
    register_litellm(monkeypatch, proxy.ADMIN_DB_PATH, fake.base_url)
    monkeypatch.setattr(proxy, "_activate_prepared_litellm_local_target", AsyncMock(return_value=None))
    return fake


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("asked, used", [("medium", "high"), ("high", "high")])
def test_a_routed_request_sends_and_reports_the_level_used(engine, monkeypatch, fake_upstreams, asked, used, stream):  # noqa: F811
    fake = routed_engine(monkeypatch, fake_upstreams, stream=stream)
    response = asyncio.run(_post({"model": "base", "messages": [{"role": "user", "content": "hi"}],
                                  "reasoning_effort": asked, "stream": stream}))
    assert response.status_code == 200, response.text
    [sent] = fake.calls("chat")
    assert sent.json["reasoning_effort"] == used
    _check_disclosure(response, asked, used)


@pytest.mark.parametrize("path, off", [
    ("/v1/messages", {"max_tokens": 16, "thinking": {"type": "disabled"}}), ("/api/chat", {"think": False, "stream": False})])
def test_no_thinking_at_another_door_is_no_thinking_at_the_engine(engine, monkeypatch, fake_upstreams, path, off):  # noqa: F811
    fake_upstreams.router.add(f"127.0.0.1:{proxy.PROXY_PORT}", ResponseTap(proxy.app))
    fake = routed_engine(monkeypatch, fake_upstreams)
    response = asyncio.run(_post({"model": "base", "messages": [{"role": "user", "content": "hi"}], **off}, path))
    assert response.status_code == 200, response.text
    [sent] = fake.calls("chat")
    assert sent.json["reasoning_effort"] == "none" and sent.json["thinking_budget_tokens"] == 0


@pytest.mark.parametrize("declared, asked, used", [
    (["none", "minimal", "high"], "minimal", "minimal"),
    (FOUR, "minimal", "low"),
    (None, "minimal", None),
    (FOUR, "none", "none"),
])
def test_responses_minimal_uses_the_selected_engines_levels(engine, monkeypatch, fake_upstreams, declared, asked, used):  # noqa: F811
    models = [{**engine[0], "reasoning_efforts": declared}, engine[1]]
    monkeypatch.setitem(proxy.config["backends"]["eng"], "models", models)
    fake_upstreams.router.add(f"127.0.0.1:{proxy.PROXY_PORT}", ResponseTap(proxy.app))
    fake = routed_engine(monkeypatch, fake_upstreams)
    response = asyncio.run(_post({"model": "base", "input": "hi", "reasoning": {"effort": asked}}, "/v1/responses"))
    assert response.status_code == 200, response.text
    [sent] = fake.calls("chat")
    assert sent.json.get("reasoning_effort") == used
    assert (sent.json.get("chat_template_kwargs", {}).get("enable_thinking") is False) == (used in (None, "none"))
    if used == "low":
        assert response.headers["x-azizam-reasoning-effort-asked"] == "minimal"
        assert response.headers["x-azizam-reasoning-effort-used"] == "low"


def test_responses_none_refuses_a_model_that_cannot_turn_reasoning_off(engine, monkeypatch, fake_upstreams):  # noqa: F811
    models = [{**engine[0], "reasoning_efforts": ["low", "high"]}, engine[1]]
    monkeypatch.setitem(proxy.config["backends"]["eng"], "models", models)
    fake_upstreams.router.add(f"127.0.0.1:{proxy.PROXY_PORT}", ResponseTap(proxy.app))
    fake = routed_engine(monkeypatch, fake_upstreams, optional=True)
    response = asyncio.run(_post({"model": "base", "input": "hi", "reasoning": {"effort": "none"}}, "/v1/responses"))
    assert response.status_code == 400, response.text
    error = response.json()["error"]
    assert (error["code"], error["message"]) == (
        "unsupported_reasoning_effort", "The model does not support the requested reasoning effort.")
    assert fake.calls("chat") == []


@pytest.mark.parametrize("asks", [{}, {"reasoning": {"effort": "high"}}])
def test_a_responses_request_that_never_asked_for_none_is_not_refused(engine, monkeypatch, fake_upstreams, asks):  # noqa: F811
    switch = {"kind": "default-params", "set": copy.deepcopy(OFF)}
    models = [{**engine[0], "reasoning_efforts": ["low", "high"]}, engine[1]]
    monkeypatch.setitem(proxy.config["backends"]["eng"], "models", models)
    monkeypatch.setattr(proxy, "_per_backend_transform_specs", lambda *a, **k: [switch])
    fake_upstreams.router.add(f"127.0.0.1:{proxy.PROXY_PORT}", ResponseTap(proxy.app))
    routed_engine(monkeypatch, fake_upstreams)
    response = asyncio.run(_post({"model": "base", "input": "hi", **asks}, "/v1/responses"))
    assert response.status_code == 200, response.text


@pytest.mark.parametrize("declared, asked, used", [
    (None, "minimal", None),
    (None, "none", None),
    (FOUR, "minimal", "low"),
    (FOUR, "none", "none"),
])
def test_responses_for_a_declared_local_route_use_its_thinking_controls(
    engine, monkeypatch, fake_upstreams, declared, asked, used,  # noqa: F811
):
    edge = model_routes.RouteEdge("eng/base", "eng", "base")
    fake = fake_upstreams.asgi(load_scenario("openai-compatible/chat-text", model=edge.deployment_id, content="Hello"),
                               host="litellm.fk.test")
    register_litellm(monkeypatch, proxy.ADMIN_DB_PATH, fake.base_url)
    registry = proxy.ADMIN_STORE.get_service_registry()
    model = {**engine[0], "reasoning_efforts": declared,
             "routes": [{"id": edge.id, "service_id": edge.service_id, "model_id": edge.model_id}]}
    registry["services"]["eng"] = {
        "id": "eng", "kind": "engine", "enabled": True, "capabilities": ["chat"],
        "config": {"protocol": "openai-compatible", "address": "http://engine.fk.test/v1",
                   "model_policy_schema_version": SCHEMA, "models": [model]},
    }
    write_service_registry_for_test(registry, path=proxy.ADMIN_DB_PATH)
    snapshot = registry_snapshot.build(registry, registry_snapshot.BundledRelease({}), generation=1)
    monkeypatch.setattr(proxy, "GATEWAY_REGISTRY_PROVIDER", registry_snapshot.Provider(snapshot))
    monkeypatch.setattr(proxy, "_ensure_litellm_local_backend_target", AsyncMock(return_value=None))

    response = asyncio.run(_post({"model": "base", "input": "hi", "reasoning": {"effort": asked}}, "/v1/responses"))
    assert response.status_code == 200, response.text
    assert response.headers["x-azizam-route"] == edge.id
    [sent] = fake.calls("chat")
    assert sent.json.get("reasoning_effort") == used
    assert (sent.json.get("chat_template_kwargs", {}).get("enable_thinking") is False) == (used in (None, "none"))


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("path, asks", [
    ("/v1/messages", {"max_tokens": 16, "output_config": {"effort": "medium"}, "thinking": {"type": "adaptive"}}),
    ("/api/chat", {"think": "medium"}),
    ("/v1/responses", {"reasoning": {"effort": "medium"}, "input": "hi"})])
def test_every_door_says_that_another_level_was_used(engine, monkeypatch, fake_upstreams, path, asks, stream):  # noqa: F811
    fake_upstreams.router.add(f"127.0.0.1:{proxy.PROXY_PORT}", ResponseTap(proxy.app))
    fake = routed_engine(monkeypatch, fake_upstreams, stream=stream)
    response = asyncio.run(_post({"model": "base", "messages": [{"role": "user", "content": "hi"}], "stream": stream, **asks}, path))
    assert response.status_code == 200, response.text
    [sent] = fake.calls("chat")
    assert sent.json["reasoning_effort"] == "high"
    assert [response.headers.get(f"x-azizam-reasoning-effort-{word}") for word in ("asked", "used")] == ["medium", "high"]


def _check_disclosure(response, asked: str, used: str) -> None:
    said = tuple(response.headers.get(f"x-azizam-reasoning-effort-{word}") for word in ("asked", "used"))
    assert said == ((asked, used) if asked != used else (None, None))
    for audience in ("client", "admin"):
        receipt = receipt_store.get(response.headers["x-azizam-request-id"], audience=audience)
        assert (receipt["reasoning_effort_asked"], receipt["reasoning_effort_used"]) == (asked, used)


class _Reply:
    status_code = 200
    headers = {"content-type": "application/json"}

    async def aclose(self) -> None: ...


@pytest.mark.parametrize("name, asked, used", [
    (proxy.USE_LOADED_MODEL_ALIAS, "medium", "high"), (proxy.USE_LOADED_MODEL_ALIAS, "none", "none")])
def test_the_loaded_model_gets_its_own_levels_under_the_name_current(engine, monkeypatch, name, asked, used):
    sent: list[dict[str, Any]] = []

    async def send(request, **_kw):
        sent.append(json.loads(request.body))
        return _Reply(), _Reply()

    monkeypatch.setattr(proxy, "send_llm_execution_request", send)
    monkeypatch.setattr(proxy, "read_llm_response_body", AsyncMock(return_value=b'{"choices": []}'))
    monkeypatch.setattr(proxy, "current_llm_model_for_backend", AsyncMock(return_value="served"))
    monkeypatch.setattr(proxy, "_backend_reports_loaded_model_as_path", lambda _backend: False)
    monkeypatch.setattr(proxy, "_current_loaded_llm_target", AsyncMock(return_value=(
        SimpleNamespace(backend="eng", model="served", host="http://127.0.0.1:5099"), None)))
    response = asyncio.run(_post({"model": name, "messages": [{"role": "user", "content": "hi"}], "reasoning_effort": asked}))
    assert response.status_code == 200, response.text
    assert sent[0]["reasoning_effort"] == used and sent[0]["thinking_budget_tokens"] == {"high": 9, "none": 0}[used]
    _check_disclosure(response, asked, used)


# -- models without the field: the bytes stay

LIVE_SHAPED = json.loads((Path(__file__).parent / "fixtures/live_shaped_registry.json").read_text())


def live_shaped_backends() -> dict[str, Any]:
    return {sid: row["config"] for sid, row in LIVE_SHAPED["services"].items() if isinstance(row.get("config"), dict)}


def test_a_model_without_levels_sends_the_same_bytes_as_before():
    runtime = {"backends": live_shaped_backends()}
    seen = 0
    for sid, service in runtime["backends"].items():
        for record in service.get("models") or []:
            if not isinstance(record, dict) or record.get("reasoning_efforts"):
                continue
            target = resolve_request_target(record.get("id"), runtime_config=runtime, service_id=sid)
            if target is None:
                continue
            for body in ({}, {"reasoning_effort": "medium"}, {"reasoning_effort": "none", **OFF}, dict(OFF)):
                body = {"model": record["id"], "messages": [], **body}
                old_order = [*proxy._per_backend_transform_specs(sid, runtime_config=runtime),
                             *target.base_transform_specs, *target.alias_overlay_specs]
                try:
                    before = run_request_pipeline(old_order, copy.deepcopy(body), TransformContext(
                        {"request_path": "/v1/chat/completions", "reasoning": {}}), REGISTRY)
                except TransformRequestError:
                    before = None
                note: dict[str, Any] = {"thinking_off": True}
                error, after, _ = proxy._prepare_resolved_openai_request(
                    body, request_path="/v1/chat/completions", target=target, execution_service_id=sid,
                    runtime_config=runtime, level_note=note)
                assert (json.dumps(before) if before is not None else None) == (json.dumps(after) if error is None else None)
                assert note.get("settled") is None
                seen += 1
    assert seen >= 12
