"""A newly added chat engine: its thinking levels are read or ticked, and what an app asks then reaches the engine."""

from __future__ import annotations

import copy
import json
from typing import Any

import pytest

import proxy
from gateway import receipt_store
from gateway.alias_policy import ResolvedRequestTarget, request_adjustments
from gateway.reasoning_efforts import reported_levels
from gateway.transforms import REGISTRY, TransformContext, run_request_pipeline
from tests.support.fake_upstream import fake_upstreams, scenario_from_data  # noqa: F401 - fixture
from tests.support.fake_upstream.scenario import SCENARIO_DIR
from tests.support.gateway import register_litellm
from tests.test_added_speech_engine_serves_speech import _app_key
from tests.test_engine_admin_routes import (  # noqa: F401 - fixtures
    TOKEN,
    _create,
    _edit,
    _record,
    csrf_for,
    fake_engine_dns,
    fixed_baseline,
    gateway,
    owner_and_admin,
)

START = ["reasoning-effort-final-chat"]  # what registry/engine_definitions.json gives a new chat engine
FOUR = ["none", "low", "high", "xhigh"]


def _sent(body: dict[str, Any], levels: Any = (), policy: Any = None) -> dict[str, Any]:
    """What leaves the gateway: the real order of steps, twice, as a request that comes back from LiteLLM goes."""
    once = _pass(body, levels, policy)
    assert _pass(once, levels, policy) == once, "a second pass changes nothing"
    return once


def _pass(body: dict[str, Any], levels: Any, policy: Any) -> dict[str, Any]:
    target = ResolvedRequestTarget("m", "eng", "m", (), (), reasoning_efforts=tuple(levels))
    context = TransformContext({"request_path": "/v1/chat/completions", "reasoning_efforts": tuple(levels),
                                **({"reasoning": policy} if policy else {})})
    return run_request_pipeline(request_adjustments(target, START), copy.deepcopy(body), context, REGISTRY)


@pytest.mark.parametrize("level", ["none", "low", "high", "xhigh", "max"])
def test_a_model_with_levels_gets_the_level_and_the_limit_others_get_the_limit_alone(level):
    known = level if level != "max" else "xhigh"  # the limits have no row of their own for max
    alone = _sent({"reasoning_effort": known})
    assert "reasoning_effort" not in alone and "thinking_budget_tokens" in alone
    both = _sent({"reasoning_effort": level}, [*FOUR, "max"])
    assert both == {**alone, "reasoning_effort": level}


def test_no_level_asked_sends_none_unless_the_owner_set_a_default():
    assert _sent({}, FOUR) == {}
    assert _sent({"thinking_budget_tokens": 7}, FOUR, {"default_effort": "medium"}) == {"thinking_budget_tokens": 7}
    owner = _sent({}, FOUR, {"default_effort": "medium"})
    assert owner == _sent({"reasoning_effort": "high"}, FOUR), "the default becomes a level the model has"


def test_only_none_turns_thinking_off():
    no_limit_left = _sent({"reasoning_effort": "high"}, FOUR, {"effort_budgets": {"high": 0}})
    assert no_limit_left == {"reasoning_effort": "high", "thinking_budget_tokens": 0}
    contrary = _sent({"chat_template_kwargs": {"enable_thinking": True}}, FOUR, {"default_effort": "none"})
    assert contrary["reasoning_effort"] == "none" and contrary["chat_template_kwargs"] == {"enable_thinking": False}


@pytest.mark.parametrize("reported, levels", [
    (["low", "high", "xhigh"], FOUR), (["xhigh", "low", "own-word", 3], ["none", "low", "xhigh"]),
    ([], []), (["none"], []), (["own-word"], []), (None, []), ("high", []), ({"high": 1}, []),
])
def test_only_levels_an_engine_names_are_taken(reported, levels):
    assert reported_levels(reported, ["none"]) == levels


def _engine(fakes, host: str, *, props: Any = None, models: tuple[str, ...] = ("house-model",)):
    """A chat server that lists ``models`` and answers /props with ``props``, or 404 as most servers do."""
    data = json.loads((SCENARIO_DIR / "engine-probe/chat-answers-real-test.json").read_text())
    for exchange in data["exchanges"]:
        if exchange["id"] == "models":
            exchange["response"]["json"]["data"] = [{"id": model} for model in models]
        if exchange["id"] == "server-properties" and props is not None:
            exchange["response"] = {"status": 200, "json": props}
    return fakes.asgi(scenario_from_data(data, token=TOKEN, chat_status=400,
                                         chat_reply={"error": {"message": "'messages' is required"}}), host=host)


def _reports(*levels: str) -> dict[str, Any]:
    return {"chat_template_caps": {"reasoning_effort_levels": list(levels)}}


@pytest.mark.parametrize("props, models, found", [
    (_reports("low", "high", "xhigh"), ("house-model",), [FOUR]),
    (_reports("low", "high"), ("one", "two"), [None, None]),  # whose levels they are is not said
    (None, ("house-model",), [None]),
    ({"chat_template_caps": None}, ("house-model",), [None]),
    (["odd"], ("house-model",), [None]),
])
def test_the_check_reads_the_levels_a_server_reports(gateway, fake_upstreams, props, models, found):  # noqa: F811
    owner, *_ = owner_and_admin(gateway)
    fake = _engine(fake_upstreams, "reports.fk.test", props=props, models=models)
    checked = owner.post("/admin/api/engines/check", headers=csrf_for(owner),
                         json={"definition": "openai-compatible", "values": {"address": f"{fake.base_url}/v1"}})
    assert checked.status_code == 200, checked.text
    assert [model.get("reasoning_efforts") for model in checked.json()["check"]["models"]] == found


@pytest.mark.parametrize("with_levels", [True, False])
def test_an_engine_added_in_the_console_gets_what_apps_ask(gateway, fake_upstreams, monkeypatch, with_levels):  # noqa: F811
    receipt_store.init_db()
    chat = json.loads((SCENARIO_DIR / "openai-compatible/chat-text.json").read_text())
    chat["exchanges"][0]["repeat"] = True
    litellm = fake_upstreams.asgi(scenario_from_data(chat, model="house-model", content="Hello"), host="litellm.fk.test")
    register_litellm(monkeypatch, gateway.path, litellm.base_url)
    owner, owner_id, *_ = owner_and_admin(gateway)
    app = {"authorization": f"Bearer {_app_key(gateway, owner_id)}"}
    fake = _engine(fake_upstreams, "new.fk.test", props=_reports("low", "high", "xhigh") if with_levels else None)
    values = {"address": f"{fake.base_url}/v1"}
    check = owner.post("/admin/api/engines/check", headers=csrf_for(owner),
                       json={"definition": "openai-compatible", "values": values}).json()["check"]
    # The page sends back the models it was shown.
    models = [{"id": m["id"], "public_name": m["id"], "kind": "chat", "reasoning_efforts": m.get("reasoning_efforts", [])}
              for m in check["models"]]
    created = _create(owner, {"definition": "openai-compatible", "name": "new-engine", "values": values, "models": models,
                              "acknowledge_warnings": True})
    assert created.status_code == 201, created.text
    config = _record(gateway, "new-engine")["config"]
    assert config["transforms"] == START
    assert config["models"][0].get("reasoning_efforts") == (FOUR if with_levels else None)

    async def loaded(*_a, **_kw):
        return None

    monkeypatch.setattr(proxy, "_activate_prepared_litellm_local_target", loaded)
    for asked, used in (("low", "low"), ("medium", "high"), ("high", "high"), ("none", "none")):
        answer = owner.post("/v1/chat/completions", headers=app, json={
            "model": "house-model", "messages": [{"role": "user", "content": "hi"}], "reasoning_effort": asked})
        assert answer.status_code == 200, answer.text
        sent = litellm.calls("chat")[-1].json
        assert sent.get("reasoning_effort") == (used if with_levels else None)
        assert sent["thinking_budget_tokens"] == _sent({"reasoning_effort": used if with_levels else asked})["thinking_budget_tokens"]


def test_levels_can_be_ticked_on_an_engine_that_reports_none(gateway, fake_upstreams):  # noqa: F811
    owner, *_ = owner_and_admin(gateway)
    fake = _engine(fake_upstreams, "ticked.fk.test")
    row = {"id": "house-model", "public_name": "house-model", "kind": "chat"}
    created = _create(owner, {"definition": "openai-compatible", "name": "ticked", "values": {"address": f"{fake.base_url}/v1"},
                              "models": [{**row, "reasoning_efforts": []}], "acknowledge_warnings": True})
    assert created.status_code == 201, created.text
    saved = _edit(owner, "ticked", {"definition": "openai-compatible", "values": {},
                                    "models": [{**row, "reasoning_efforts": ["high", "none"]}]})
    assert saved.status_code == 200, saved.text
    config = _record(gateway, "ticked")["config"]
    assert config["models"][0]["reasoning_efforts"] == ["none", "high"] and config["transforms"] == START
