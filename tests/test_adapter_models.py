"""An operator offers a LoRA adapter as its own model, as data: one alias row.

The caller never picks the adapter. The gateway drops any caller `lora` before the transforms
run, so no operator rule is needed; the alias row's overlay then sets the trusted one. Plain
and adapter requests share the service's slot.
"""

from __future__ import annotations

import json
from contextlib import ExitStack, contextmanager
from typing import Any, Iterator
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

import proxy
from gateway import service_registry
from tests.support.access import authenticated
from tests.support.config_snapshot import derived_patch

ADAPTER = "jam:1"

# The one addition an operator makes to an existing local chat service record.
ADAPTER_ROW = {
    "id": "default-jam",
    "model_group": "default-jam",
    "base_model_id": "default",
    "upstream_model": "default.gguf",
    "activation_model": "/models/default.gguf",
    "policy_overlay": [{"kind": "default-params", "set": {"lora": ADAPTER}}],
}


def _service_config(*, transforms: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return {
        "transforms": list(transforms or []),
        "model_policy_schema_version": service_registry.MODEL_POLICY_SCHEMA_VERSION,
        "models": [
            {
                "id": "default",
                "model_group": "default",
                "upstream_model": "default.gguf",
                "activation_model": "/models/default.gguf",
            },
            dict(ADAPTER_ROW),
        ],
        "capabilities": ["chat", "completions"],
    }


def _prepared(model: str, body_extra: dict[str, Any], *, transforms: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    runtime = {"backends": {"local": _service_config(transforms=transforms)}}
    target = proxy._resolve_request_target(model, runtime_config=runtime)
    assert target is not None
    error, prepared, _ = proxy._prepare_resolved_openai_request(
        {"model": model, "messages": [], **body_extra},
        request_path="/v1/chat/completions",
        target=target,
        execution_service_id="local",
        runtime_config=runtime,
    )
    assert error is None
    return dict(prepared)


def test_the_adapter_model_sets_the_adapter_and_the_plain_model_sets_none() -> None:
    assert _prepared("default-jam", {})["lora"] == ADAPTER
    assert "lora" not in _prepared("default", {})


@pytest.mark.parametrize("caller_value", ["other:9", "none", "jam:1", "jam:99", "", None, {"name": "x"}])
@pytest.mark.parametrize("model", ["default", "default-jam"])
def test_a_caller_cannot_choose_the_adapter(model: str, caller_value: Any) -> None:
    prepared = _prepared(model, {"lora": caller_value})
    if model == "default-jam":
        assert prepared["lora"] == ADAPTER
    else:
        assert "lora" not in prepared


def test_a_plain_record_with_no_drop_rule_still_never_sends_a_caller_adapter() -> None:
    """The gateway drops the caller's `lora` itself; the operator's service has no transforms at all."""
    assert _service_config()["transforms"] == []
    assert "lora" not in _prepared("default", {"lora": "nope:1"})


def test_the_alias_overlay_still_sets_the_adapter_after_the_callers_value_is_dropped() -> None:
    assert _prepared("default-jam", {"lora": "nope:1"})["lora"] == ADAPTER


def test_an_operator_drop_rule_is_harmless_belt_and_braces() -> None:
    drop = [{"kind": "drop-params", "drop": ["lora"]}]
    assert _prepared("default-jam", {"lora": "other:9"}, transforms=drop)["lora"] == ADAPTER
    assert "lora" not in _prepared("default", {"lora": "other:9"}, transforms=drop)


def test_the_registry_accepts_the_alias_row_with_its_overlay() -> None:
    service_registry._validate_model_policy_graphs({"local": {"config": _service_config()}})


# --- through the real chat route, with a fake engine behind it ---------------------------------


class _FakeClient:
    async def aclose(self) -> None:
        return None


class _FakeResponse:
    status_code = 200
    headers = {"content-type": "application/json"}

    async def aread(self) -> bytes:
        return b'{"choices":[{"message":{"role":"assistant","content":"ok"}}]}'

    async def aclose(self) -> None:
        return None


@contextmanager
def _local_config() -> Iterator[None]:
    with ExitStack() as stack:
        stack.enter_context(patch.object(proxy, "config", {"backends": {"local": _service_config()}}))
        stack.enter_context(derived_patch("LLM_BACKEND_HOSTS", {"local": "http://fake-local"}))
        yield


def _litellm_registry() -> dict[str, Any]:
    return {
        "services": {
            "litellm": {
                "id": "litellm",
                "kind": "llm-substrate",
                "enabled": True,
                "capabilities": ["llm.execution"],
                "config": {"base_url": "http://fake-litellm"},
            }
        }
    }


def _sent_to_the_engine_side(body: dict[str, Any]) -> dict[str, Any]:
    captured: list[dict[str, Any]] = []

    async def fake_send(execution_request, **_kwargs):
        captured.append(json.loads(execution_request.body))
        return _FakeClient(), _FakeResponse()

    with _local_config(), authenticated(), patch.object(
        proxy.ADMIN_STORE, "get_service_registry", _litellm_registry
    ), patch.object(proxy, "ensure_target", AsyncMock(return_value=True)), patch.object(
        proxy, "send_llm_execution_request", fake_send
    ), patch.object(proxy, "_service_availability_response", lambda *_a, **_k: None):
        response = TestClient(proxy.app).post("/v1/chat/completions", json=body)
    assert response.status_code == 200, response.text
    assert len(captured) == 1
    return captured[0]


def test_the_chat_route_sends_the_trusted_adapter_whatever_the_caller_asked() -> None:
    messages = [{"role": "user", "content": "hi"}]
    adapter_request = _sent_to_the_engine_side({"model": "default-jam", "messages": messages, "lora": "other:9"})
    assert adapter_request["lora"] == ADAPTER
    plain_request = _sent_to_the_engine_side({"model": "default", "messages": messages, "lora": "jam:1"})
    assert "lora" not in plain_request


def test_a_second_service_record_with_one_default_rule_ends_with_the_trusted_adapter() -> None:
    """The guide's second-record shape: its own `default-params` is the only rule it needs."""
    second = [{"kind": "default-params", "set": {"lora": ADAPTER}}]
    for caller in ({}, {"lora": "other:9"}, {"lora": "none"}):
        assert _prepared("default", caller, transforms=second)["lora"] == ADAPTER
