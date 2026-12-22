"""Which fields a paid model request may carry is data: registry/paid_request_fields.yml."""
from __future__ import annotations

import asyncio
import json
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
import yaml

import proxy
from gateway import paid_request_fields, provider_execution, providers
from gateway.reasoning_efforts import EFFORTS
from tests.support.access import identity as identity_of, plan_for

ROOT = Path(__file__).resolve().parents[1]
BODY = {"model": "openrouter/m", "messages": [{"role": "user", "content": "hi"}]}


def provider(**config):
    price = {"input_usd_per_million_tokens": "1", "output_usd_per_million_tokens": "10"}
    return providers.ProviderRef(
        id="openrouter", base_url="https://openrouter.ai/api/v1", protocols=("openai",), api_key_env="OPENROUTER_API_KEY",
        cost_class="paid-remote", price=price,
        config={"credential_origin": "https://openrouter.ai", "models": [{"id": "m"}], "price": price, **config})


def outbound(**fields):
    return provider_execution._paid_priced_outbound_payload({**BODY, "max_tokens": 100, **fields}, provider=provider())


def refusal(answer):
    assert answer.status_code == 400
    error = json.loads(answer.body)["error"]
    assert error["code"] == "paid_option_unsupported"
    return error


def test_a_paid_model_accepts_ordinary_settings():
    asked = {"reasoning_effort": "high", "verbosity": "low", "prompt_cache_key": "k", "safety_identifier": "s",
             "service_tier": "default", "store": False}
    sent = outbound(**asked)
    assert {key: sent[key] for key in asked} == asked


@pytest.mark.parametrize("field,value", [
    ("service_tier", "priority"), ("service_tier", "auto"), ("store", True), ("store", 0), ("reasoning_effort", "max"),
    ("reasoning_effort", {"effort": "high"}), ("prediction", {"type": "content", "content": "x"}),
    ("web_search_options", {}), ("speed", "fast"), ("inference_geo", "us"), ("prompt_cache_options", {"mode": "explicit"}),
    ("moderation", {"model": "m"}), ("plugins", [{"id": "web"}]), ("models", ["other"]),
])
def test_a_field_that_can_change_the_price_is_refused_with_its_reason(field, value):
    error = refusal(outbound(**{field: value}))
    assert error["param"] == field
    assert error["message"].endswith(paid_request_fields.reason("chat", field))


def test_an_unknown_field_stays_refused():
    assert refusal(outbound(some_new_option=1))["param"] == "some_new_option"
    assert paid_request_fields.reason("chat", "some_new_option") is None


def test_an_unset_effort_is_not_sent():
    assert "reasoning_effort" not in outbound(reasoning_effort=None)


def test_the_effort_words_are_the_gateways_own():
    assert tuple(paid_request_fields.fields("chat")["reasoning_effort"]["values"]) == EFFORTS


def test_the_priced_fields_change_the_reserved_amount():
    """Each rule the data names is one the estimator applies."""
    def cost(**fields):
        return providers.estimate_chat_cost(provider(), {**BODY, "max_tokens": 100, **fields}).usd
    base = cost()
    priced = {name: row["rule"] for name, row in paid_request_fields.fields("chat").items() if row["class"] == "priced"}
    assert {name for name, rule in priced.items() if rule == "candidates"} == {"n", "best_of"}
    two_more_replies = Decimal(2 * 100 * 10) / 1_000_000
    assert cost(n=3) - cost(n=1) == cost(best_of=3) - cost(best_of=1) == two_more_replies
    assert {name for name, rule in priced.items() if rule == "output_cap"} == {"max_tokens", "max_completion_tokens"}
    assert cost(max_tokens=200) > base
    for name in (name for name, rule in priced.items() if rule == "input_tokens"):
        assert cost(**{name: "word " * 50}) > base, name


@pytest.mark.parametrize("document,wrong", [
    ({"class": "passes", "source": "https://example.test", "rule": "candidates"}, "rule"),
    ({"class": "refused", "source": "https://example.test"}, "reason"),
    ({"class": "priced", "source": "https://example.test"}, "rule"),
    ({"class": "allowed", "source": "https://example.test"}, "class"),
])
def test_a_malformed_row_stops_the_gateway(tmp_path, document, wrong):
    shipped = yaml.safe_load((ROOT / "registry/paid_request_fields.yml").read_text(encoding="utf-8"))
    shipped["chat"]["temperature"] = document
    path = tmp_path / "fields.yml"
    path.write_text(yaml.safe_dump(shipped), encoding="utf-8")
    with pytest.raises(ValueError, match="paid request fields"):
        paid_request_fields.load(path)


def execute(tmp_path, monkeypatch, body, **plan):
    from gateway import litellm_content, provider_reconciliation, receipt_store
    from gateway.backends.llm_execution import LiteLlmRuntimeConfig
    from tests.support.fake_upstream.route_dispatch import paid_sender, request_for
    monkeypatch.setenv("OPENROUTER_API_KEY", "synthetic-key")

    async def nothing(*_args, **_kwargs):
        return None
    monkeypatch.setattr(litellm_content, "execution_refusal", nothing)
    monkeypatch.setattr(litellm_content, "wait_while_starting", nothing)
    monkeypatch.setattr(provider_reconciliation, "reconcile_pending_generations", nothing)
    for name in ("begin", "finalize", "update_phases", "touch"):
        monkeypatch.setattr(receipt_store, name, lambda *_a, **_k: True)
    calls: list = []
    monkeypatch.setattr(provider_execution, "send_llm_execution_request", paid_sender(calls))

    async def run():
        return await provider_execution.execute_paid_litellm(
            request_for(body, surface="chat"), request_path="/v1/chat/completions", body=body, provider=provider(),
            identity=identity_of(plan_for("p", paid=["openrouter"], **plan), name="app", app_id="app",
                                 accountable_person_id="usr"),
            runtime=LiteLlmRuntimeConfig(enabled=True, base_url="http://127.0.0.1:18444", api_key="k", service_id="r"),
            ledger_path=tmp_path / "ledger.db")
    return asyncio.run(run()), calls


def test_raised_effort_without_an_output_cap_never_spends_from_a_capped_budget(tmp_path, monkeypatch):
    """Reasoning tokens are output tokens, so only an output cap bounds them; without one the amount is unknown."""
    answer, calls = execute(tmp_path, monkeypatch, {**BODY, "reasoning_effort": "xhigh"}, usd_per_day="5.00")
    assert answer.status_code >= 400 and calls == []
    answer, calls = execute(tmp_path, monkeypatch, {**BODY, "reasoning_effort": "xhigh", "max_tokens": 50}, usd_per_day="5.00")
    assert answer.status_code == 200 and len(calls) == 1


@pytest.mark.parametrize("asked,trusted,sent", [
    (False, True, None), (True, True, "minimal"), (False, False, "minimal"),
])
def test_an_app_that_asked_for_no_thinking_starts_none_on_a_paid_model(asked, trusted, sent):
    """Only the gateway's own frontends may say that nobody asked; a caller's header is not believed."""
    headers = {} if asked else {proxy._THINKING_NOT_REQUESTED_HEADER: "1"}
    execute_paid = AsyncMock(return_value="paid")
    request = SimpleNamespace(headers=headers, state=SimpleNamespace(), client=None)
    with patch.object(proxy.provider_execution, "provider_for_model", return_value=provider()), \
            patch.object(proxy, "_dispatch_admission_response", return_value=None), \
            patch.object(proxy, "_is_internal_protocol_forward", return_value=trusted), \
            patch.object(proxy.provider_execution, "execute_paid_litellm", execute_paid):
        asyncio.run(proxy._forward_litellm_proxy_request(
            request, request_path="/v1/chat/completions", auth_context=SimpleNamespace(identity=None),
            body_json={**BODY, "reasoning_effort": "minimal"}, runtime_config=None))
    assert execute_paid.await_args.kwargs["body"].get("reasoning_effort") == sent
