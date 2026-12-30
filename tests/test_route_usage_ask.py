"""The gateway's token-count ask goes only to streamed chat on a local engine edge.

Plan and paid edges, and every Responses request, refuse or echo ``stream_options`` in ways the caller never saw
before, so none of them may get the ask. Driven through ``proxy._model_route_response`` with its real ``prepare``.
"""

from __future__ import annotations

import json

import httpx
import pytest

import proxy
from gateway import registry_snapshot
from tests.support import access as acc
from tests.support.fake_upstream.route_dispatch import event, request_for
from tests.test_model_route_dispatch import QUOTA, async_test, consume, graph, harness  # noqa: F401 - fixture

LOCAL = {"eng": {"id": "eng", "kind": "provider", "enabled": True, "capabilities": ["openai"], "config": {
    "models": [{"id": "lg", "upstream_model": "lg-up", "routes": [{"id": "local/loc", "service_id": "eng", "model_id": "loc"}]},
               {"id": "loc", "upstream_model": "loc-up"}]}}}


async def _route(harness, monkeypatch, tmp_path, *, surface: str, body: dict, services: dict):
    plan = acc.plan_for(connections=["chatgpt-owner"], paid=["cloud"], fallback=True)
    identity = acc.identity(plan)
    context = proxy.AuthContext(identity=identity)
    monkeypatch.setattr(proxy, "SUBSCRIPTIONS", harness.service)
    from gateway import admin_store

    admin_store.init_db(tmp_path / "synthetic-admin.db")
    monkeypatch.setattr(proxy, "ADMIN_DB_PATH", tmp_path / "synthetic-admin.db")
    monkeypatch.setattr(proxy, "_litellm_runtime_config", lambda: harness.runtime)
    monkeypatch.setattr(proxy, "_auth_context_from_image_job_payload", lambda value: context)
    monkeypatch.setattr(proxy, "_dispatch_admission_response", lambda *a, **kw: None)
    monkeypatch.setattr(proxy, "_operator_service_availability_overrides", lambda: {})
    request = request_for(body, surface=surface)
    await request.body()
    request.state.registry_snapshot = registry_snapshot.build({"services": services}, registry_snapshot.BundledRelease({}), generation=8)
    return request, await proxy._model_route_response(request, context, body, surface=surface)


def _stream_body(surface: str, model: str) -> dict:
    return {"model": model, "stream": True,
            **({"input": [{"role": "user", "content": "hi"}]} if surface == "responses" else {"messages": [{"role": "user", "content": "hi"}]})}


@async_test
@pytest.mark.parametrize("surface", ["responses", "chat"])
async def test_a_plan_edge_never_gets_the_ask(harness, monkeypatch, tmp_path, surface) -> None:
    request, response = await _route(harness, monkeypatch, tmp_path, surface=surface, body=_stream_body(surface, "logical-test"), services=harness.services)
    assert response.status_code == 200
    output = await consume(response)
    sent = [json.loads(call.content) for call in harness.upstream.calls if call.url.path == "/v1/responses"]
    assert len(sent) == 1 and "stream_options" not in sent[0]
    assert not getattr(request.state, "usage_asked_by_gateway", False)
    # chat: no trailing totals chunk the app never asked for
    assert b'"choices": []' not in output and b'"choices":[]' not in output


@async_test
@pytest.mark.parametrize("surface", ["responses", "chat"])
async def test_a_paid_edge_never_gets_the_ask_the_client_did_not_make(harness, monkeypatch, tmp_path, surface) -> None:
    harness.upstream.routes[("POST", "/v1/responses")] = lambda req: httpx.Response(
        429, json={"error": {"code": "subscription_sharing_usage_limit_exceeded"}}, headers={"retry-after": "9"})
    request, response = await _route(harness, monkeypatch, tmp_path, surface=surface, body=_stream_body(surface, "logical-test"), services=harness.services)
    assert response.status_code == 200, response.body
    assert (await consume(response))
    assert harness.paid_calls  # the paid executor sets its own include_usage; the dispatcher added nothing
    assert not getattr(request.state, "usage_asked_by_gateway", False)


@async_test
@pytest.mark.parametrize("surface,asked", [("chat", True), ("responses", False)])
async def test_only_streamed_chat_on_a_local_edge_gets_the_ask(harness, monkeypatch, tmp_path, surface, asked) -> None:
    sent = []

    async def local(request, *, request_path, auth_context, body_json, **_kw):
        sent.append(body_json)
        return proxy.Response(content=b"{}", media_type="application/json")

    async def no_activation(*_a, **_kw):
        return None

    monkeypatch.setattr(proxy, "_forward_litellm_proxy_request", local)
    monkeypatch.setattr(proxy, "_ensure_litellm_local_backend_target", no_activation)
    monkeypatch.setattr(proxy, "_target_activation", lambda context: "existing_only")
    request, response = await _route(harness, monkeypatch, tmp_path, surface=surface, body=_stream_body(surface, "lg"), services=LOCAL)
    assert response.status_code == 200 and len(sent) == 1
    # both surfaces reach the engine edge asking for usage: Responses through its translator, chat through the gateway.
    # Only the gateway's ask is flagged, because only that one is hidden from the app.
    assert sent[0]["stream_options"] == {"include_usage": True}
    assert bool(getattr(request.state, "usage_asked_by_gateway", False)) is asked


@async_test
async def test_a_local_model_that_always_thinks_says_so_and_the_next_backup_model_is_asked(harness, monkeypatch, tmp_path) -> None:
    from gateway import model_fallbacks

    config = LOCAL["eng"]["config"]
    group, model = config["models"]
    services = {"eng": {**LOCAL["eng"], "config": {**config, "models": [group, {**model, "reasoning_efforts": ["low", "high"]}]}}}
    _, response = await _route(harness, monkeypatch, tmp_path, surface="responses", services=services,
                               body={"model": "lg", "input": "hi", "reasoning": {"effort": "none"}})
    error = json.loads(response.body)["error"]
    assert (response.status_code, error["code"], error["message"]) == (
        400, "unsupported_reasoning_effort", "This model cannot turn reasoning off.")
    assert model_fallbacks.moves_on(response.status_code, model_fallbacks.error_code(response.body), first=True)


@async_test
async def test_a_local_member_of_a_group_refuses_a_file_and_is_never_asked(harness, monkeypatch, tmp_path) -> None:
    from gateway import model_fallbacks

    async def local(*_a, **_kw):
        raise AssertionError("the engine would leave the file out and answer without it")

    monkeypatch.setattr(proxy, "_forward_litellm_proxy_request", local)
    monkeypatch.setattr(proxy, "_target_activation", lambda context: "existing_only")
    file = {"type": "file", "file": {"filename": "a.pdf", "file_data": "data:application/pdf;base64,JVBE"}}
    _, response = await _route(harness, monkeypatch, tmp_path, surface="chat", services=LOCAL,
                               body={"model": "lg", "messages": [{"role": "user", "content": [file]}]})
    assert (response.status_code, json.loads(response.body)["error"]["code"]) == (400, "files_not_accepted")
    assert model_fallbacks.moves_on(400, model_fallbacks.error_code(response.body), first=True)


@async_test
@pytest.mark.parametrize("surface", ["responses", "chat"])
async def test_a_file_goes_past_the_local_member_of_a_group_to_the_plan_model(harness, monkeypatch, tmp_path, surface) -> None:
    async def local(*_a, **_kw):
        raise AssertionError("the engine would leave the file out and answer without it")

    monkeypatch.setattr(proxy, "_forward_litellm_proxy_request", local)
    monkeypatch.setattr(proxy, "_target_activation", lambda context: "existing_only")
    plan = harness.services["plan-source"]
    plan = {**plan, "config": {**plan["config"], "models": [{"id": "plain", "upstream_model": "gpt-test", "execution_only": True}]}}
    config = LOCAL["eng"]["config"]
    group = {**config["models"][0], "routes": [*config["models"][0]["routes"],
                                               {"id": "plan/plain", "service_id": "plan-source", "model_id": "plain"}]}
    services = {"plan-source": plan, "eng": {**LOCAL["eng"], "config": {**config, "models": [group, config["models"][1]]}}}
    data = "data:application/pdf;base64,JVBE"
    said = ({"input": [{"role": "user", "content": [{"type": "input_file", "filename": "a.pdf", "file_data": data}]}]} if surface == "responses"
            else {"messages": [{"role": "user", "content": [{"type": "file", "file": {"filename": "a.pdf", "file_data": data}}]}]})
    _, response = await _route(harness, monkeypatch, tmp_path, surface=surface, services=services, body={"model": "lg", "stream": True, **said})
    assert response.status_code == 200, response.body
    await consume(response)
    sent = [json.loads(call.content) for call in harness.upstream.calls if call.url.path == "/v1/responses"]
    assert len(sent) == 1 and sent[0]["input"][0]["content"][0]["file_data"] == data
