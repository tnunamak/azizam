import asyncio
import json

import pytest

from gateway.backends.llm_execution import _strip_litellm_router_body_overrides
from tests.registry_test_helpers import write_service_registry_for_test
from tests.support.fake_upstream import fake_upstreams, load_scenario  # noqa: F401
from tests.support.gateway import gateway_client, register_litellm, use_admin_db


def test_local_role_and_sampler_fields_survive_the_router_filter():
    body = json.dumps({
        "model": "default-fast",
        "messages": [{"role": "user", "content": "hi"}],
        "chat_template_kwargs": {"enable_thinking": False},
        "top_k": 20,
        "min_p": 0.0,
        "repetition_penalty": 1.0,
        "dry_multiplier": 0.8,
        "fallbacks": ["openrouter/paid"],
        "router_settings_override": {"num_retries": 3},
    }).encode()
    out = json.loads(_strip_litellm_router_body_overrides(body, trusted_num_retries=None, trusted_max_retries=None))
    assert out["chat_template_kwargs"] == {"enable_thinking": False}
    assert out["top_k"] == 20 and out["min_p"] == 0.0 and out["repetition_penalty"] == 1.0
    assert out["dry_multiplier"] == 0.8
    assert "fallbacks" not in out and "router_settings_override" not in out


def test_an_adapter_field_set_by_a_model_row_survives_the_router_filter():
    """An alias row sets `lora` after the caller's own value is dropped; the filter must not remove it again."""
    body = json.dumps({
        "model": "default-jam",
        "messages": [{"role": "user", "content": "hi"}],
        "lora": "jam:1",
        "fallbacks": ["openrouter/paid"],
    }).encode()
    out = json.loads(_strip_litellm_router_body_overrides(body, trusted_num_retries=None, trusted_max_retries=None))
    assert out["lora"] == "jam:1"
    assert "fallbacks" not in out


@pytest.mark.parametrize("selected", ["fixture-model-a", "fixture-model-b"])
def test_extra_body_fields_are_scoped_to_the_selected_service(monkeypatch, tmp_path, fake_upstreams, selected):  # noqa: F811
    import proxy

    db = use_admin_db(monkeypatch, tmp_path)
    model_a, model_b = "fixture-model-a", "fixture-model-b"
    fake = fake_upstreams.asgi(load_scenario("openai-compatible/chat-text", model=selected, content="ok"),
                               host="litellm.fk.test")
    register_litellm(monkeypatch, db, fake.base_url)
    registry = proxy.ADMIN_STORE.get_service_registry()
    for name, fields in ((model_a, ["engine_sampling_mode"]), (model_b, [])):
        sid = f"engine-{name}"
        registry["services"][sid] = {
            "id": sid, "kind": "engine", "capabilities": ["openai", "chat"], "enabled": True,
            "config": {"protocol": "openai", "base_url": "http://engine.fk.test/v1",
                       "models": [{"id": name, "model_group": name, "upstream_model": name}],
                       "extra_request_fields": fields},
        }
    write_service_registry_for_test(registry, path=db)

    async def post(model):
        async with gateway_client() as client:
            return await client.post("/v1/chat/completions", json={
                "model": model, "messages": [{"role": "user", "content": "hi"}],
                "engine_sampling_mode": "balanced", "extra_body": {"unlisted_field": True},
                "metadata": {"test": True}, "unlisted_field": True,
            })

    assert asyncio.run(post(selected)).status_code == 200
    [sent] = fake.calls("chat")
    assert sent.json.get("extra_body") == ({"engine_sampling_mode": "balanced"} if selected == model_a else None)
    assert not {"metadata", "engine_sampling_mode", "unlisted_field"} & sent.json.keys()


@pytest.mark.parametrize("name", ["metadata", "api_base", "api_key", "model_list", "fallbacks", "extra_body",
                                  "context_window_fallback_dict", "default_headers", "verify", "timeout", "aws_region_name"])
def test_service_save_and_execution_both_refuse_router_fields(name):
    from gateway import service_registry

    with pytest.raises(ValueError, match=f"router's reserved fields: {name}$"):
        service_registry.upsert_service_in_registry(
            {"services": {}}, service_id="fixture-engine",
            raw={"protocol": "openai", "base_url": "http://engine.fk.test", "extra_request_fields": [name]},
        )
    body = json.dumps({"model": "sample"}).encode()
    for through_router in (False, True):
        assert _strip_litellm_router_body_overrides(
            body, trusted_num_retries=None, trusted_max_retries=None,
            engine_fields={name: "protected-value"}, through_router=through_router) == body


def test_the_pinned_router_leaves_its_engine_fields_in_the_engine_body(fake_upstreams):  # noqa: F811
    import litellm

    fake = fake_upstreams.loopback(load_scenario("openai-compatible/chat-text", model="sample", content="ok"))
    router = litellm.Router(model_list=[{"model_name": "target", "litellm_params": {
        "model": "openai/sample", "api_base": f"{fake.base_url}/v1", "api_key": "fixture",
    }}], num_retries=0)

    body = _strip_litellm_router_body_overrides(
        json.dumps({"model": "target", "messages": [{"role": "user", "content": "hi"}]}).encode(),
        trusted_num_retries=None, trusted_max_retries=None,
        engine_fields={"engine_sampling_mode": "balanced"}, through_router=True,
    )
    asyncio.run(router.acompletion(**json.loads(body)))
    [sent] = fake.calls("chat")
    assert sent.json["engine_sampling_mode"] == "balanced"
    assert "extra_body" not in sent.json
