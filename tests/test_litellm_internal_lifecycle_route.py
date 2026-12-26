from __future__ import annotations

import asyncio
import copy
import gc
import json
import os
import threading
import unittest
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import Response
from fastapi.testclient import TestClient
from starlette.requests import Request

import proxy


# Hang guard, not an oracle: every wait below is on an event the test is about, so the guard
# only turns a real hang into a failure and never decides pass/fail for a correct run. In-process
# steps take milliseconds; a stall measured at load 51 was 0.27 s, so 30 s is >100x that.
_HANG_GUARD_S = 30.0


def _migrated_model_policy_config() -> dict:
    config = copy.deepcopy(proxy.config)
    for service in (config.get("backends") or {}).values():
        if isinstance(service, dict) and isinstance(service.get("models"), list):
            service["model_policy_schema_version"] = proxy.service_registry.MODEL_POLICY_SCHEMA_VERSION
    return config


class _FakeExecutionClient:
    closed = False

    async def aclose(self) -> None:
        self.closed = True


class _TrackedCloseClient:
    def __init__(self) -> None:
        self.close_attempted = False

    async def aclose(self) -> None:
        self.close_attempted = True


class _RaisingCloseExecutionResponse:
    """A successful nonstream response whose own aclose() fails.

    Proves the internal-litellm-local route routes cleanup through the
    shared close_llm_response helper: client teardown must still be
    attempted even though the response's own close raised.
    """

    status_code = 200
    headers = {"content-type": "application/json"}

    async def aread(self) -> bytes:
        return json.dumps(
            {
                "id": "chatcmpl_internal_close_probe",
                "object": "chat.completion",
                "model": "Qwen.gguf",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "ok"},
                        "finish_reason": "stop",
                    }
                ],
            }
        ).encode("utf-8")

    async def aclose(self) -> None:
        raise RuntimeError("response close failed")


class _FakeExecutionResponse:
    status_code = 200
    headers = {
        "content-type": "application/json",
        "x-upstream": "local",
    }

    def __init__(self, payload: dict):
        self._payload = payload
        self.closed = False

    async def aread(self) -> bytes:
        return json.dumps(self._payload).encode("utf-8")

    async def aclose(self) -> None:
        self.closed = True


class _BodyThenDisconnect:
    def __init__(self, payload: dict) -> None:
        self._body = json.dumps(payload).encode("utf-8")
        self._body_sent = False
        self.abort = asyncio.Event()
        self.receive_calls = 0
        self.body_deliveries = 0

    async def receive(self) -> dict:
        self.receive_calls += 1
        if not self._body_sent:
            self._body_sent = True
            self.body_deliveries += 1
            return {"type": "http.request", "body": self._body, "more_body": False}
        await self.abort.wait()
        return {"type": "http.disconnect"}


class _NonBlockingDisconnectRequest(Request):
    async def is_disconnected(self) -> bool:
        return False


class _FakeInferenceTask:
    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.read_cancelled = asyncio.Event()
        self.released = asyncio.Event()


class _BlockingInferenceResponse:
    status_code = 200
    headers = {"content-type": "application/json"}

    def __init__(self, task: _FakeInferenceTask) -> None:
        self._task = task
        self._never = asyncio.Event()
        self.closed = False

    async def aread(self) -> bytes:
        self._task.started.set()
        try:
            await self._never.wait()
        except asyncio.CancelledError:
            self._task.read_cancelled.set()
            raise
        return b"unreachable"

    async def aclose(self) -> None:
        self.closed = True
        self._task.released.set()


def _internal_current_request(receiver: _BodyThenDisconnect) -> Request:
    return _NonBlockingDisconnectRequest(
        {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/internal/litellm/current/v1/chat/completions",
            "raw_path": b"/internal/litellm/current/v1/chat/completions",
            "query_string": b"",
            "headers": [(b"content-type", b"application/json")],
            "client": ("127.0.0.1", 12345),
            "server": ("testserver", 80),
        },
        receive=receiver.receive,
    )


def test_internal_litellm_local_route_requires_internal_key() -> None:
    client = TestClient(proxy.app)

    with patch.dict(os.environ, {}, clear=True):
        response = client.post(
            "/internal/litellm/local/kobold/v1/chat/completions",
            json={"model": "Qwen.gguf", "messages": []},
        )

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "invalid_api_key"


def test_internal_litellm_local_route_activates_and_forwards_directly() -> None:
    client = TestClient(proxy.app)
    captured = {}

    async def fake_send(execution_request, *, cancellation_token=None):
        captured["request"] = execution_request
        return _FakeExecutionClient(), _FakeExecutionResponse(
            {
                "id": "chatcmpl_internal_lifecycle",
                "object": "chat.completion",
                "model": "Qwen.gguf",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "ok"},
                        "finish_reason": "stop",
                    }
                ],
            }
        )

    with patch.dict(
        os.environ,
        {"AZIZAM_INTERNAL_LITELLM_KEY": "internal-secret"},
        clear=False,
    ), patch.object(
        proxy,
        "inner_hop_backend_hosts",
        return_value={"kobold": "http://127.0.0.1:5051"},
    ), patch.object(
        proxy,
        "_service_availability_response",
        return_value=None,
    ), patch.object(
        proxy,
        "ensure_target",
        AsyncMock(return_value=True),
    ) as ensure_target, patch.object(
        proxy,
        "send_llm_execution_request",
        fake_send,
    ):
        response = client.post(
            "/internal/litellm/local/kobold/v1/chat/completions",
            headers={"Authorization": "Bearer internal-secret"},
            json={
                "model": "openai/Qwen.gguf",
                "messages": [{"role": "user", "content": "hi"}],
            },
        )

    assert response.status_code == 200, response.text
    ensure_target.assert_awaited_once_with("kobold", "Qwen.gguf", None, profile=None)
    execution_request = captured["request"]
    assert execution_request.url == "http://127.0.0.1:5051/v1/chat/completions"
    assert execution_request.headers == {"content-type": "application/json"}
    forwarded_body = json.loads(execution_request.body.decode("utf-8"))
    assert forwarded_body["model"] == "Qwen.gguf"
    assert response.headers["x-upstream"] == "local"
    assert response.json()["choices"][0]["message"]["content"] == "ok"


def test_internal_litellm_local_route_still_closes_client_when_response_close_fails() -> None:
    client = TestClient(proxy.app, raise_server_exceptions=False)
    tracked_client = _TrackedCloseClient()

    async def fake_send(_execution_request, *, cancellation_token=None):
        return tracked_client, _RaisingCloseExecutionResponse()

    with patch.dict(
        os.environ,
        {"AZIZAM_INTERNAL_LITELLM_KEY": "internal-secret"},
        clear=False,
    ), patch.object(
        proxy,
        "inner_hop_backend_hosts",
        return_value={"kobold": "http://127.0.0.1:5051"},
    ), patch.object(
        proxy,
        "_service_availability_response",
        return_value=None,
    ), patch.object(
        proxy,
        "ensure_target",
        AsyncMock(return_value=True),
    ), patch.object(
        proxy,
        "send_llm_execution_request",
        fake_send,
    ):
        response = client.post(
            "/internal/litellm/local/kobold/v1/chat/completions",
            headers={"Authorization": "Bearer internal-secret"},
            json={
                "model": "openai/Qwen.gguf",
                "messages": [{"role": "user", "content": "hi"}],
            },
        )

    assert response.status_code == 500, response.text
    assert tracked_client.close_attempted is True


def test_internal_litellm_local_route_reports_activation_failure() -> None:
    client = TestClient(proxy.app)

    with patch.dict(
        os.environ,
        {"AZIZAM_INTERNAL_LITELLM_KEY": "internal-secret"},
        clear=False,
    ), patch.object(
        proxy,
        "inner_hop_backend_hosts",
        return_value={"kobold": "http://127.0.0.1:5051"},
    ), patch.object(
        proxy,
        "_service_availability_response",
        return_value=None,
    ), patch.object(
        proxy,
        "ensure_target",
        AsyncMock(return_value=False),
    ):
        response = client.post(
            "/internal/litellm/local/kobold/v1/chat/completions",
            headers={"Authorization": "Bearer internal-secret"},
            json={"model": "Qwen.gguf", "messages": []},
        )

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "backend_unavailable"


def test_internal_litellm_local_route_resolves_activation_path_from_model_data() -> None:
    client = TestClient(proxy.app)
    captured = {}
    activation_path = "/models/Qwen.gguf"
    activation_mmproj = "/models/Qwen-mmproj.gguf"

    async def fake_send(execution_request, *, cancellation_token=None):
        captured["request"] = execution_request
        return _FakeExecutionClient(), _FakeExecutionResponse({"ok": True})

    with patch.dict(
        os.environ,
        {"AZIZAM_INTERNAL_LITELLM_KEY": "internal-secret"},
        clear=False,
    ), patch.object(
        proxy,
        "inner_hop_backend_hosts",
        return_value={"kobold": "http://127.0.0.1:5051"},
    ), patch.object(
        proxy,
        "config",
        {
            "backends": {
                "kobold": {
                    "models": [
                        {
                            "model_group": "default",
                            "upstream_model": "Qwen.gguf",
                            "activation_model": activation_path,
                            "activation_mmproj": activation_mmproj,
                        }
                    ]
                }
            }
        },
    ), patch.object(
        proxy,
        "_service_availability_response",
        return_value=None,
    ), patch.object(
        proxy,
        "ensure_target",
        AsyncMock(return_value=True),
    ) as ensure_target, patch.object(
        proxy,
        "send_llm_execution_request",
        fake_send,
    ):
        response = client.post(
            "/internal/litellm/local/kobold/v1/chat/completions",
            headers={"Authorization": "Bearer internal-secret"},
            json={"model": "openai/Qwen.gguf", "messages": []},
        )

    assert response.status_code == 200, response.text
    ensure_target.assert_awaited_once_with(
        "kobold",
        activation_path,
        activation_mmproj,
        profile=None,
    )
    forwarded_body = json.loads(captured["request"].body.decode("utf-8"))
    assert forwarded_body["model"] == "Qwen.gguf"


def test_internal_litellm_route_preserves_q8_profile_alias_and_forwards_backend_model() -> None:
    client = TestClient(proxy.app)
    captured = {}
    activation_path = "/models/Qwen.gguf"

    async def fake_send(execution_request, *, cancellation_token=None):
        captured["request"] = execution_request
        return _FakeExecutionClient(), _FakeExecutionResponse({"ok": True})

    with patch.dict(
        os.environ,
        {"AZIZAM_INTERNAL_LITELLM_KEY": "internal-secret"},
        clear=False,
    ), patch.object(
        proxy,
        "inner_hop_backend_hosts",
        return_value={"kobold": "http://127.0.0.1:5051"},
    ), patch.object(
        proxy,
        "config",
        {
            "backends": {
                "kobold": {
                    "models": [
                        {
                            "id": "coder-q8",
                            "model_group": "coder-q8",
                            "upstream_model": "coder-q8",
                            "backend_model": "Qwen.gguf",
                            "activation_model": activation_path,
                            "activation_profile": "kv-q8",
                        }
                    ]
                }
            }
        },
    ), patch.object(
        proxy,
        "_service_availability_response",
        return_value=None,
    ), patch.object(
        proxy,
        "ensure_target",
        AsyncMock(return_value=True),
    ) as ensure_target, patch.object(
        proxy,
        "send_llm_execution_request",
        fake_send,
    ):
        response = client.post(
            "/internal/litellm/local/kobold/v1/chat/completions",
            headers={"Authorization": "Bearer internal-secret"},
            json={"model": "openai/coder-q8", "messages": []},
        )

    assert response.status_code == 200, response.text
    ensure_target.assert_awaited_once_with(
        "kobold",
        activation_path,
        None,
        profile="kv-q8",
    )
    forwarded_body = json.loads(captured["request"].body.decode("utf-8"))
    assert forwarded_body["model"] == "Qwen.gguf"


def test_internal_litellm_route_preserves_rp_context_profile_and_huihui_model() -> None:
    client = TestClient(proxy.app)
    captured = {}
    activation_path = "/models/Huihui-Qwen.gguf"

    async def fake_send(execution_request, *, cancellation_token=None):
        captured["request"] = execution_request
        return _FakeExecutionClient(), _FakeExecutionResponse({"ok": True})

    with patch.dict(
        os.environ,
        {"AZIZAM_INTERNAL_LITELLM_KEY": "internal-secret"},
        clear=False,
    ), patch.object(
        proxy,
        "inner_hop_backend_hosts",
        return_value={"kobold": "http://127.0.0.1:5051"},
    ), patch.object(
        proxy,
        "config",
        {
            "backends": {
                "kobold": {
                    "models": [
                        {
                            "id": "rp",
                            "model_group": "rp",
                            "upstream_model": "rp",
                            "backend_model": "Huihui-Qwen.gguf",
                            "activation_model": activation_path,
                            "activation_profile": "kv-q5-q4-rp",
                        }
                    ]
                }
            }
        },
    ), patch.object(
        proxy,
        "_service_availability_response",
        return_value=None,
    ), patch.object(
        proxy,
        "ensure_target",
        AsyncMock(return_value=True),
    ) as ensure_target, patch.object(
        proxy,
        "send_llm_execution_request",
        fake_send,
    ):
        response = client.post(
            "/internal/litellm/local/kobold/v1/chat/completions",
            headers={"Authorization": "Bearer internal-secret"},
            json={"model": "openai/rp", "messages": []},
        )

    assert response.status_code == 200, response.text
    ensure_target.assert_awaited_once_with(
        "kobold",
        activation_path,
        None,
        profile="kv-q5-q4-rp",
    )
    forwarded_body = json.loads(captured["request"].body.decode("utf-8"))
    assert forwarded_body["model"] == "Huihui-Qwen.gguf"


def test_internal_litellm_current_route_does_not_enforce_gateway_profile_policy() -> None:
    captured = {}

    async def fake_forward(
        request, *, request_path, auth_context, body_json, enforce_gateway_policy=True, request_id=""
    ):
        captured.update(
            {
                "request_path": request_path,
                "auth_context": auth_context,
                "body_json": body_json,
                "enforce_gateway_policy": enforce_gateway_policy,
                "request_id": request_id,
            }
        )
        return Response(
            content='{"ok": true}',
            status_code=200,
            media_type="application/json",
        )

    client = TestClient(proxy.app)
    with patch.dict(
        os.environ,
        {"AZIZAM_INTERNAL_LITELLM_KEY": "internal-secret"},
        clear=False,
    ), patch.object(
        proxy,
        "_forward_current_loaded_openai_request",
        fake_forward,
    ):
        response = client.post(
            "/internal/litellm/current/v1/chat/completions",
            headers={"Authorization": "Bearer internal-secret"},
            json={"model": "openai/current-fast", "messages": [{"role": "user", "content": "hi"}]},
        )

    assert response.status_code == 200, response.text
    assert captured["request_path"] == "/v1/chat/completions"
    assert captured["auth_context"] == proxy.NO_AUTH_CONTEXT
    assert captured["body_json"]["model"] == "current-fast"
    assert captured["enforce_gateway_policy"] is False


class InternalCurrentLoadedCancellationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._model_policy_config = patch.object(proxy, "config", _migrated_model_policy_config())
        self._model_policy_config.start()
        self.addCleanup(self._model_policy_config.stop)

    def _patches(self, send):
        return (
            patch.object(proxy, "_is_internal_litellm_lifecycle_request", return_value=True),
            patch.object(
                proxy,
                "_current_loaded_llm_target",
                AsyncMock(
                    return_value=(
                        proxy.CurrentLoadedLlmTarget(
                            backend="local",
                            host="http://upstream.test",
                            model="loaded.gguf",
                        ),
                        None,
                    )
                ),
            ),
            patch.object(proxy, "prepare_downstream_headers", return_value={}),
            patch.object(proxy, "send_llm_execution_request", send),
        )

    async def test_abort_releases_current_loaded_upstream_task_after_body_read(self) -> None:
        receiver = _BodyThenDisconnect(
            {"model": "current", "messages": [{"role": "user", "content": "hi"}]}
        )
        task = _FakeInferenceTask()
        upstream = _BlockingInferenceResponse(task)
        client = _FakeExecutionClient()

        async def fake_send(_execution_request, *, disconnect_watcher=None, cancellation_token=None, on_signal=None):
            return client, upstream

        patches = self._patches(fake_send)
        with patches[0], patches[1], patches[2], patches[3]:
            route_task = asyncio.create_task(
                proxy.internal_litellm_current_chat_completions(
                    _internal_current_request(receiver)
                )
            )
            await asyncio.wait_for(task.started.wait(), timeout=_HANG_GUARD_S)
            receiver.abort.set()
            response = await asyncio.wait_for(route_task, timeout=_HANG_GUARD_S)

        self.assertEqual(response.status_code, 499)
        self.assertEqual(receiver.body_deliveries, 1)
        self.assertEqual(receiver.receive_calls, 2)
        self.assertTrue(task.read_cancelled.is_set())
        self.assertTrue(task.released.is_set())
        self.assertTrue(upstream.closed)
        self.assertTrue(client.closed)

    async def test_current_loaded_non_stream_response_completes_without_a_second_body_read(self) -> None:
        receiver = _BodyThenDisconnect(
            {"model": "current", "messages": [{"role": "user", "content": "hi"}]}
        )
        upstream = _FakeExecutionResponse({"id": "chatcmpl_123", "choices": []})
        client = _FakeExecutionClient()

        async def fake_send(_execution_request, *, disconnect_watcher=None, cancellation_token=None, on_signal=None):
            return client, upstream

        patches = self._patches(fake_send)
        with patches[0], patches[1], patches[2], patches[3]:
            response = await asyncio.wait_for(
                proxy.internal_litellm_current_chat_completions(
                    _internal_current_request(receiver)
                ),
                timeout=_HANG_GUARD_S,
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(response.body), {"id": "chatcmpl_123", "choices": []})
        self.assertEqual(receiver.body_deliveries, 1)
        self.assertLessEqual(receiver.receive_calls, 2)
        self.assertTrue(upstream.closed)
        self.assertTrue(client.closed)


    async def test_a_current_loaded_stream_that_reports_an_error_is_not_a_success(self) -> None:
        for last, status in ((b'{"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}', "succeeded"),
                             (b'{"error":{"message":"engine stopped"}}', "failed")):
            with self.subTest(status=status):
                receiver = _BodyThenDisconnect(
                    {"model": "current", "stream": True, "messages": [{"role": "user", "content": "hi"}]}
                )
                wire = b'data: {"choices":[{"index":0,"delta":{"content":"Half"}}]}\n\ndata: ' + last + b"\n\n"
                finalized = []

                async def fake_send(_execution_request, *, disconnect_watcher=None, cancellation_token=None, on_signal=None):
                    return _FakeExecutionClient(), httpx.Response(
                        200, content=wire, headers={"content-type": "text/event-stream"})

                patches = self._patches(fake_send)
                with patches[0], patches[1], patches[2], patches[3], patch.object(
                    proxy.receipt_store, "finalize", side_effect=lambda receipt: finalized.append(receipt) or True
                ):
                    response = await proxy.internal_litellm_current_chat_completions(_internal_current_request(receiver))
                    sent = b"".join([chunk async for chunk in response.body_iterator])
                self.assertIn(b"Half", sent)
                self.assertEqual([receipt.status for receipt in finalized], [status])


# The slot key of a backend whose inner hop goes to the fake upstream the tests below patch in.
_FAKE_UPSTREAM_KEY = proxy._internal_llm_request_key("any", "http://upstream.test/v1/chat/completions")


def _local_chat_request(backend: str, body: dict) -> Request:
    payload = json.dumps(body).encode()
    delivered = False

    async def receive() -> dict:
        nonlocal delivered
        if delivered:
            return {"type": "http.request", "body": b"", "more_body": False}
        delivered = True
        return {"type": "http.request", "body": payload, "more_body": False}

    path = f"/internal/litellm/local/{backend}/v1/chat/completions"
    return _NonBlockingDisconnectRequest(
        {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "headers": [(b"content-type", b"application/json")],
            "client": ("127.0.0.1", 12345),
            "server": ("testserver", 80),
        },
        receive=receive,
    )


class InternalLitellmLocalSerialTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.addCleanup(proxy._internal_llm_request_locks.clear)

    async def test_stream_holds_backend_slot_until_it_finishes(self) -> None:
        lock = proxy._internal_llm_request_lock("stream-slot-test")
        await lock.acquire()
        lease = proxy._InternalLlmRequestLease(lock)

        async def chunks():
            yield b"first chunk"
            yield b"last chunk"

        response_stream = lease.hand_off(chunks())
        self.assertEqual(await anext(response_stream), b"first chunk")
        self.assertTrue(lock.locked())
        self.assertEqual(await anext(response_stream), b"last chunk")
        with self.assertRaises(StopAsyncIteration):
            await anext(response_stream)
        self.assertFalse(lock.locked())

    async def test_transition_lease_stays_held_for_stream_completion_error_and_cancel(self) -> None:
        for outcome in ("complete", "error", "cancel"):
            with self.subTest(outcome=outcome):
                backend = f"transition-{outcome}"
                drain = proxy.SwapDrain()
                serving_lease = drain.lease(backend, admit=False)
                release_stream = asyncio.Event()
                next_read_started = asyncio.Event()

                class StreamResponse:
                    status_code = 200
                    headers = {"content-type": "text/event-stream"}
                    closed = False

                    async def aiter_bytes(self):
                        yield b"data: progress\n\n"
                        next_read_started.set()
                        await release_stream.wait()
                        if outcome == "error":
                            raise RuntimeError("upstream stream failed")
                        yield b"data: [DONE]\n\n"

                    async def aclose(self) -> None:
                        self.closed = True

                upstream = StreamResponse()
                execution_client = _FakeExecutionClient()

                def request() -> Request:
                    body = json.dumps({"model": "model.gguf", "stream": True}).encode()
                    delivered = False

                    async def receive() -> dict:
                        nonlocal delivered
                        if delivered:
                            return {"type": "http.request", "body": b"", "more_body": False}
                        delivered = True
                        return {"type": "http.request", "body": body, "more_body": False}

                    return _NonBlockingDisconnectRequest(
                        {
                            "type": "http",
                            "asgi": {"version": "3.0", "spec_version": "2.3"},
                            "http_version": "1.1",
                            "method": "POST",
                            "scheme": "http",
                            "path": f"/internal/litellm/local/{backend}/v1/chat/completions",
                            "raw_path": f"/internal/litellm/local/{backend}/v1/chat/completions".encode(),
                            "query_string": b"",
                            "headers": [(b"content-type", b"application/json")],
                            "client": ("127.0.0.1", 12345),
                            "server": ("testserver", 80),
                        },
                        receive=receive,
                    )

                async def fake_send(_execution_request, *, cancellation_token=None):
                    return execution_client, upstream

                patches = (
                    patch.object(proxy, "_is_internal_litellm_lifecycle_request", return_value=True),
                    patch.object(proxy, "inner_hop_backend_hosts", return_value={backend: "http://upstream.test"}),
                    patch.object(proxy, "_service_availability_response", return_value=None),
                    patch.object(proxy, "_transition_policy", return_value=SimpleNamespace(enabled=True, domain=backend)),
                    patch.object(proxy, "_backend_serves_inner_endpoint", return_value=True),
                    patch.object(proxy, "_litellm_local_activation_target", return_value=proxy.LocalModelActivation(
                        backend=backend, model="model.gguf"
                    )),
                    patch.object(proxy, "_ensure_target_leased", AsyncMock(return_value=(True, serving_lease))),
                    patch.object(proxy, "_inference_connection", return_value=SimpleNamespace(
                        url="http://upstream.test/v1/chat/completions", headers={}, read_timeout=30
                    )),
                    patch.object(proxy, "_dispatch_admission_response", return_value=None),
                    patch.object(proxy, "send_llm_execution_request", fake_send),
                    patch.object(proxy.ADMIN_STORE, "get_service_registry", return_value={"services": {}}),
                    patch.object(proxy, "_record_internal_hop_receipt"),
                )

                with ExitStack() as stack:
                    for mock_patch in patches:
                        stack.enter_context(mock_patch)
                    response = await proxy.internal_litellm_local_chat_completions(backend, request())
                    stream = response.body_iterator
                    self.assertTrue(serving_lease.handed_off)
                    self.assertFalse(serving_lease.released)
                    self.assertEqual(drain.in_flight(backend), 1)

                    self.assertEqual(await anext(stream), b"data: progress\n\n")
                    pending_read = asyncio.create_task(anext(stream))
                    await asyncio.wait_for(next_read_started.wait(), timeout=_HANG_GUARD_S)
                    self.assertFalse(serving_lease.released)
                    self.assertTrue(proxy._internal_llm_request_lock(_FAKE_UPSTREAM_KEY).locked())

                    if outcome == "complete":
                        release_stream.set()
                        self.assertEqual(await pending_read, b"data: [DONE]\n\n")
                        with self.assertRaises(StopAsyncIteration):
                            await anext(stream)
                    elif outcome == "error":
                        release_stream.set()
                        with self.assertRaisesRegex(RuntimeError, "upstream stream failed"):
                            await pending_read
                    else:
                        pending_read.cancel()
                        with self.assertRaises(asyncio.CancelledError):
                            await pending_read

                    self.assertTrue(serving_lease.released)
                    self.assertEqual(drain.in_flight(backend), 0)
                    self.assertFalse(proxy._internal_llm_request_lock(_FAKE_UPSTREAM_KEY).locked())
                    self.assertTrue(upstream.closed)
                    self.assertTrue(execution_client.closed)

    async def test_same_backend_waits_for_first_response_to_finish(self) -> None:
        first_read_started = asyncio.Event()
        second_reached_lock = asyncio.Event()
        release_first = asyncio.Event()
        sent: list[str] = []
        active = 0
        max_active = 0
        lock_lookups = 0
        get_backend_lock = proxy._internal_llm_request_lock

        class Response:
            status_code = 200
            headers = {"content-type": "application/json"}

            def __init__(self, request_id: str) -> None:
                self.request_id = request_id

            async def aread(self) -> bytes:
                nonlocal active, max_active
                active += 1
                max_active = max(max_active, active)
                sent.append(self.request_id)
                if self.request_id == "first":
                    first_read_started.set()
                    await release_first.wait()
                return json.dumps({"id": self.request_id, "choices": []}).encode()

            async def aclose(self) -> None:
                nonlocal active
                active -= 1

        async def fake_send(execution_request, *, cancellation_token=None):
            request_id = json.loads(execution_request.body)["request_id"]
            return _FakeExecutionClient(), Response(request_id)

        def tracked_backend_lock(backend: str) -> asyncio.Lock:
            nonlocal lock_lookups
            lock_lookups += 1
            if lock_lookups == 2:
                second_reached_lock.set()
            return get_backend_lock(backend)

        def request(request_id: str) -> Request:
            body = json.dumps({"model": "model.gguf", "request_id": request_id}).encode()
            delivered = False

            async def receive() -> dict:
                nonlocal delivered
                if delivered:
                    return {"type": "http.request", "body": b"", "more_body": False}
                delivered = True
                return {"type": "http.request", "body": body, "more_body": False}

            return _NonBlockingDisconnectRequest(
                {
                    "type": "http",
                    "asgi": {"version": "3.0", "spec_version": "2.3"},
                    "http_version": "1.1",
                    "method": "POST",
                    "scheme": "http",
                    "path": "/internal/litellm/local/local/v1/chat/completions",
                    "raw_path": b"/internal/litellm/local/local/v1/chat/completions",
                    "query_string": b"",
                    "headers": [(b"content-type", b"application/json")],
                    "client": ("127.0.0.1", 12345),
                    "server": ("testserver", 80),
                },
                receive=receive,
            )

        patches = (
            patch.object(proxy, "_is_internal_litellm_lifecycle_request", return_value=True),
            patch.object(proxy, "inner_hop_backend_hosts", return_value={"local": "http://upstream.test"}),
            patch.object(proxy, "_service_availability_response", return_value=None),
            patch.object(proxy, "_backend_serves_inner_endpoint", return_value=True),
            patch.object(proxy, "_litellm_local_activation_target", return_value=proxy.LocalModelActivation(
                backend="local", model="model.gguf"
            )),
            patch.object(proxy, "_ensure_target_leased", AsyncMock(return_value=(True, None))),
            patch.object(proxy, "_internal_llm_request_lock", tracked_backend_lock),
            patch.object(proxy, "_inference_connection", return_value=SimpleNamespace(
                url="http://upstream.test/v1/chat/completions", headers={}, read_timeout=30
            )),
            patch.object(proxy, "_dispatch_admission_response", return_value=None),
            patch.object(proxy, "send_llm_execution_request", fake_send),
            patch.object(proxy.ADMIN_STORE, "get_service_registry", return_value={"services": {}}),
            patch.object(proxy, "_record_internal_hop_receipt"),
        )
        for mock_patch in patches:
            mock_patch.start()
        self.addCleanup(lambda: [mock_patch.stop() for mock_patch in reversed(patches)])

        first = asyncio.create_task(proxy.internal_litellm_local_chat_completions("local", request("first")))
        await asyncio.wait_for(first_read_started.wait(), timeout=_HANG_GUARD_S)
        second = asyncio.create_task(proxy.internal_litellm_local_chat_completions("local", request("second")))
        try:
            await asyncio.wait_for(second_reached_lock.wait(), timeout=_HANG_GUARD_S)
            self.assertEqual(sent, ["first"], "the second upstream request overlapped the first")
        finally:
            release_first.set()
            await asyncio.wait_for(asyncio.gather(first, second), timeout=_HANG_GUARD_S)

        self.assertEqual(sent, ["first", "second"])
        self.assertEqual(max_active, 1)

    async def test_a_busy_backend_does_not_hold_another_backend(self) -> None:
        busy = proxy._internal_llm_request_lock("busy-backend-test")
        other = proxy._internal_llm_request_lock("other-backend-test")
        await busy.acquire()
        self.addCleanup(busy.release)
        await asyncio.wait_for(other.acquire(), timeout=_HANG_GUARD_S)
        self.assertTrue(other.locked())
        other.release()

    async def test_dropped_started_stream_releases_only_after_upstream_closes(self) -> None:
        lock = proxy._internal_llm_request_lock("dropped-stream-test")
        await lock.acquire()
        lease = proxy._InternalLlmRequestLease(lock)
        upstream_closed = False

        async def chunks():
            nonlocal upstream_closed
            try:
                yield b"first chunk"
                yield b"second chunk"
            finally:
                upstream_closed = True

        response_stream = lease.hand_off(chunks())
        self.assertEqual(await anext(response_stream), b"first chunk")
        del response_stream
        gc.collect()
        for _ in range(20):
            if not lock.locked():
                break
            await asyncio.sleep(0)
        self.assertTrue(upstream_closed, "the slot was released before the upstream response closed")
        self.assertFalse(lock.locked())

    async def test_unstarted_stream_dropped_on_another_thread_releases_on_the_loop(self) -> None:
        lock = proxy._internal_llm_request_lock("unstarted-stream-test")
        await lock.acquire()
        lease = proxy._InternalLlmRequestLease(lock)
        release_threads: list[int] = []
        real_release = lock.release

        def recording_release(service: str = "") -> None:
            release_threads.append(threading.get_ident())
            real_release(service)

        lock.release = recording_release

        async def chunks():
            yield b"never read"

        holder = [lease.hand_off(chunks())]
        dropper = threading.Thread(target=holder.clear)
        dropper.start()
        dropper.join()
        for _ in range(20):
            if not lock.locked():
                break
            await asyncio.sleep(0)
        self.assertFalse(lock.locked())
        self.assertEqual(release_threads, [threading.get_ident()])

    async def test_connect_failure_releases_the_backend_slot(self) -> None:
        backend = "connect-failure-test"
        send = AsyncMock(side_effect=httpx.ConnectError("refused"))
        lock = proxy._internal_llm_request_lock(_FAKE_UPSTREAM_KEY)
        patches = (
            patch.object(proxy, "_is_internal_litellm_lifecycle_request", return_value=True),
            patch.object(proxy, "inner_hop_backend_hosts", return_value={backend: "http://upstream.test"}),
            patch.object(proxy, "_service_availability_response", return_value=None),
            patch.object(proxy, "_backend_serves_inner_endpoint", return_value=True),
            patch.object(proxy, "_litellm_local_activation_target", return_value=proxy.LocalModelActivation(
                backend=backend, model="model.gguf"
            )),
            patch.object(proxy, "_ensure_target_leased", AsyncMock(return_value=(True, None))),
            patch.object(proxy, "_inference_connection", return_value=SimpleNamespace(
                url="http://upstream.test/v1/chat/completions", headers={}, read_timeout=30
            )),
            patch.object(proxy, "_dispatch_admission_response", return_value=None),
            patch.object(proxy, "send_llm_execution_request", send),
            patch.object(proxy.ADMIN_STORE, "get_service_registry", return_value={"services": {}}),
            patch.object(proxy, "_record_internal_hop_receipt"),
        )
        with ExitStack() as stack:
            for mock_patch in patches:
                stack.enter_context(mock_patch)
            response = await proxy.internal_litellm_local_chat_completions(
                backend, _local_chat_request(backend, {"model": "model.gguf"})
            )
        self.assertEqual((response.status_code, response.headers["retry-after"]), (503, "30"))
        self.assertIn(b"Chat has been off since at least ", response.body)
        proxy.engine_absence.answered(backend)
        send.assert_awaited_once()
        self.assertFalse(lock.locked())


class InternalLitellmSharedEngineTests(unittest.IsolatedAsyncioTestCase):
    """Two service records that point at one engine address take turns; other addresses do not wait."""

    def setUp(self) -> None:
        super().setUp()
        self.addCleanup(proxy._internal_llm_request_locks.clear)

    def _route_patches(self, hosts: dict[str, str], send) -> tuple:
        def connection(service_id, record, endpoint, **kwargs):
            return SimpleNamespace(
                url=f"{hosts[service_id]}/v1/chat/completions", headers={}, read_timeout=30
            )

        return (
            patch.object(proxy, "_is_internal_litellm_lifecycle_request", return_value=True),
            patch.object(proxy, "inner_hop_backend_hosts", return_value=hosts),
            patch.object(proxy, "_service_availability_response", return_value=None),
            patch.object(proxy, "_backend_serves_inner_endpoint", return_value=True),
            patch.object(
                proxy, "_litellm_local_activation_target",
                side_effect=lambda backend, model: proxy.LocalModelActivation(backend=backend, model="model.gguf"),
            ),
            patch.object(proxy, "_ensure_target_leased", AsyncMock(return_value=(True, None))),
            patch.object(proxy, "_inference_connection", side_effect=connection),
            patch.object(proxy, "_dispatch_admission_response", return_value=None),
            patch.object(proxy, "send_llm_execution_request", send),
            patch.object(proxy.ADMIN_STORE, "get_service_registry", return_value={"services": {}}),
            patch.object(proxy, "_record_internal_hop_receipt"),
        )

    async def _run_two(self, hosts: dict[str, str]) -> tuple[list[str], int]:
        """Start 'first' on one backend, then 'second' on the other; return what reached the engine and the peak overlap."""
        first_read_started = asyncio.Event()
        release_first = asyncio.Event()
        sent: list[str] = []
        active = 0
        max_active = 0

        class Response:
            status_code = 200
            headers = {"content-type": "application/json"}

            def __init__(self, request_id: str) -> None:
                self.request_id = request_id

            async def aread(self) -> bytes:
                nonlocal active, max_active
                active += 1
                max_active = max(max_active, active)
                sent.append(self.request_id)
                if self.request_id == "first":
                    first_read_started.set()
                    await release_first.wait()
                return json.dumps({"id": self.request_id, "choices": []}).encode()

            async def aclose(self) -> None:
                nonlocal active
                active -= 1

        async def fake_send(execution_request, *, cancellation_token=None):
            return _FakeExecutionClient(), Response(json.loads(execution_request.body)["request_id"])

        with ExitStack() as stack:
            for mock_patch in self._route_patches(hosts, fake_send):
                stack.enter_context(mock_patch)
            first = asyncio.create_task(proxy.internal_litellm_local_chat_completions(
                "plain", _local_chat_request("plain", {"model": "model.gguf", "request_id": "first"})))
            await asyncio.wait_for(first_read_started.wait(), timeout=_HANG_GUARD_S)
            second = asyncio.create_task(proxy.internal_litellm_local_chat_completions(
                "adapter", _local_chat_request("adapter", {"model": "model.gguf", "request_id": "second"})))
            # Let the second request run as far as it can while the first is still on the engine: up to half a second,
            # so a busy machine that is slow to schedule it cannot pass for a lock that held it back.
            loop = asyncio.get_running_loop()
            deadline = loop.time() + 0.5
            while len(sent) < 2 and loop.time() < deadline:
                await asyncio.sleep(0.01)
            seen_while_first_runs = list(sent)
            release_first.set()
            await asyncio.wait_for(asyncio.gather(first, second), timeout=_HANG_GUARD_S)
        self.assertEqual(sent, ["first", "second"])
        return seen_while_first_runs, max_active

    async def test_two_service_ids_on_one_engine_address_take_turns(self) -> None:
        seen_while_first_runs, max_active = await self._run_two(
            {"plain": "http://engine.test:8080", "adapter": "http://engine.test:8080"}
        )
        self.assertEqual(seen_while_first_runs, ["first"], "the adapter request reached the engine during the plain request")
        self.assertEqual(max_active, 1)

    async def test_two_engine_addresses_do_not_wait_for_each_other(self) -> None:
        seen_while_first_runs, max_active = await self._run_two(
            {"plain": "http://engine.test:8080", "adapter": "http://engine.test:8081"}
        )
        self.assertEqual(seen_while_first_runs, ["first", "second"])
        self.assertEqual(max_active, 2)

    def test_lock_key_is_the_upstream_origin_and_falls_back_to_the_backend(self) -> None:
        key = proxy._internal_llm_request_key
        self.assertEqual(key("a", "http://Engine.test:8080/v1/chat/completions"), key("b", "http://engine.test:8080/v1/completions?x=1"))
        self.assertEqual(key("a", "http://engine.test/v1/x"), key("b", "http://engine.test:80/v1/x"))
        self.assertNotEqual(key("a", "http://engine.test:8080/v1/x"), key("a", "http://engine.test:8081/v1/x"))
        self.assertNotEqual(key("a", "http://engine.test:8080/v1/x"), key("a", "https://engine.test:8080/v1/x"))
        for unresolvable in ("", "not a url", "/v1/chat/completions", None):
            self.assertEqual(key("a", unresolvable), "a")
            self.assertNotEqual(key("a", unresolvable), key("b", unresolvable))

    async def test_engine_refusal_of_an_unknown_adapter_reaches_the_caller(self) -> None:
        """The engine's error status and body come back unchanged; the gateway does not re-send without the field."""
        calls: list[dict] = []

        class Response:
            status_code = 400
            headers = {"content-type": "application/json"}

            async def aread(self) -> bytes:
                return json.dumps({"error": {"message": "unknown lora 'nope'"}}).encode()

            async def aclose(self) -> None:
                pass

        async def fake_send(execution_request, *, cancellation_token=None):
            calls.append(json.loads(execution_request.body))
            body = calls[-1]
            if body.get("lora") != "jam:1":
                raise AssertionError("the engine was sent a request without the adapter field")
            return _FakeExecutionClient(), Response()

        with ExitStack() as stack:
            for mock_patch in self._route_patches({"adapter": "http://engine.test:8080"}, fake_send):
                stack.enter_context(mock_patch)
            response = await proxy.internal_litellm_local_chat_completions(
                "adapter", _local_chat_request("adapter", {"model": "model.gguf", "lora": "jam:1"})
            )
        self.assertEqual(response.status_code, 400)
        self.assertIn("unknown lora", response.body.decode())
        self.assertEqual(len(calls), 1, "the gateway re-sent the request after the engine refused it")
        self.assertFalse(proxy._internal_llm_request_lock(proxy._internal_llm_request_key("adapter", "http://engine.test:8080/v1/x")).locked())
