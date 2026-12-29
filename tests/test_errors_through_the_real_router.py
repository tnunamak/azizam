"""The reason an app gets when an engine refuses, asked at the public address and passed through the real router.

Other tests stand in for the router. On 28 December 2026 a repair was right for the stand-in and had no effect on a
real request, because the real router (LiteLLM) words and numbers an engine's error in its own way.
"""

from __future__ import annotations

import asyncio
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest
import yaml

import proxy
from gateway.litellm_substrate import NO_RETRIES, compile_litellm_substrate_config
from tests.support.fake_upstream import FakeUpstreams, fake_upstreams, scenario_from_data  # noqa: F401 - fixture
from tests.support.fake_upstream.app import FakeUpstream
from tests.support.fake_upstream.clock import VirtualClock
from tests.support.fake_upstream.loopback import LoopbackServer
from tests.support.gateway import LITELLM_MASTER_KEY, ResponseTap, gateway_client, register_litellm, use_admin_db

ROOT = Path(__file__).resolve().parent.parent
ENGINE_WORDS = "ENGINE-WORDS"
MESSAGES = [{"role": "user", "content": "hi"}]
# The router ends when the test closes its input: a test may not signal a process, and none is left if the test run dies.
RUN_UNTIL_INPUT_CLOSES = """
import os, runpy, sys, threading
threading.Thread(target=lambda: (sys.stdin.buffer.read(), os._exit(0)), daemon=True).start()
del sys.argv[0]
runpy.run_path(sys.argv[0], run_name="__main__")
"""

# form -> (public path, request body without the model, the path the engine is asked)
FORMS = {
    "chat": ("/v1/chat/completions", {"messages": MESSAGES}, "/v1/chat/completions"),
    "responses": ("/v1/responses", {"input": "hi", "store": False}, "/v1/chat/completions"),
    "messages": ("/v1/messages", {"max_tokens": 10, "messages": MESSAGES}, "/v1/chat/completions"),
    "ollama": ("/api/chat", {"messages": MESSAGES, "stream": False}, "/v1/chat/completions"),
    "embeddings": ("/v1/embeddings", {"input": "hi"}, "/v1/embeddings"),
    "ollama-embeddings": ("/api/embed", {"input": "hi"}, "/v1/embeddings"),
}


def _refusal(status: int, message: str, kind: str) -> dict:
    return {"status": status, "json": {"error": {"code": status, "message": f"{message} {ENGINE_WORDS}", "type": kind}}}


_BUSY = _refusal(503, "Loading model", "unavailable_error")
_HALF = {"id": "c", "object": "chat.completion.chunk", "created": 1, "model": "breaks-off",
         "choices": [{"index": 0, "delta": {"role": "assistant", "content": "Half"}, "finish_reason": None}]}
# (model, the path the engine is asked) -> the engine's answer, in the words of the engines that run behind Azizam
ANSWERS = {
    ("counts", "/v1/embeddings"): {"status": 400, "json": {"error": {
        "code": "context_length_exceeded", "type": "invalid_request_error",
        "message": f"This text has 9000 tokens, and the model takes 8192. {ENGINE_WORDS}"}}},
    ("fits", "/v1/embeddings"): _refusal(
        400, "This text has 8000 tokens, and the model takes 8192.", "invalid_request_error"),
    ("too-long", "/v1/embeddings"): _refusal(
        500, "input (9002 tokens) is too large to process. increase the physical batch size (current batch size: 8192)", "server_error"),
    ("too-long", "/v1/chat/completions"): _refusal(
        400, "request exceeds the context window: prompt (9002 tokens) leaves no room to answer in the context (4096); "
             "requests are never truncated", "invalid_request_error"),
    ("busy", "/v1/embeddings"): _BUSY,
    ("busy", "/v1/chat/completions"): _BUSY,
    ("breaks-off", "/v1/chat/completions"): {"status": 200, "body": [{"event": _HALF}]},
}


@pytest.fixture(scope="module")
def stand_in():
    """An engine whose answer depends on the model that is asked for."""
    fake = FakeUpstream(scenario_from_data({
        "protocol": "openai-compatible", "name": "refusals",
        "provenance": {"source": "hand-written", "reference": "errors through the real router"},
        "exchanges": [{"id": f"{model} {path}", "match": {"method": "POST", "path": path, "json": {"model": model}},
                       "response": answer, "required": False, "repeat": True} for (model, path), answer in ANSWERS.items()],
    }), VirtualClock(), name="refusals")
    server = LoopbackServer(fake).start()
    fake.base_url = server.base_url
    yield fake
    server.stop()


@pytest.fixture(scope="module")
def router(stand_in, tmp_path_factory):
    """The router as the product starts it, with the product's own settings and the stand-in as its only engine."""
    folder = tmp_path_factory.mktemp("router")
    config = compile_litellm_substrate_config({})
    config["model_list"] = [{"model_name": model, "litellm_params": {
        "model": f"openai/{model}", "api_base": stand_in.base_url + "/v1", "api_key": "none", **NO_RETRIES}}
        for model in sorted({model for model, _ in ANSWERS})]
    (folder / "config.yaml").write_text(yaml.safe_dump(config))
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    env = {**os.environ, "LITELLM_MASTER_KEY": LITELLM_MASTER_KEY, "LITELLM_LOCAL_MODEL_COST_MAP": "True", "NO_PROXY": "*"}
    env.pop("DATABASE_URL", None)
    with (folder / "log.txt").open("wb") as log:
        child = subprocess.Popen(
            [sys.executable, "-c", RUN_UNTIL_INPUT_CLOSES, str(ROOT / "gateway/litellm_launcher.py"),
             "--config", str(folder / "config.yaml"), "--host", "127.0.0.1", "--port", str(port), "--telemetry", "False"],
            cwd=folder, env=env, stdin=subprocess.PIPE, stdout=log, stderr=log)
    url = f"http://127.0.0.1:{port}"
    try:
        deadline = time.monotonic() + 90
        while True:
            assert child.poll() is None, (folder / "log.txt").read_text()[-3000:]
            try:
                if httpx.get(url + "/health/liveliness", timeout=2, trust_env=False).status_code == 200:
                    break
            except httpx.TransportError:
                pass
            assert time.monotonic() < deadline, (folder / "log.txt").read_text()[-3000:]
            time.sleep(0.1)
        yield url
    finally:
        child.stdin.close()
        child.wait(20)


@pytest.fixture
def ask(router, stand_in, fake_upstreams: FakeUpstreams, monkeypatch, tmp_path):  # noqa: F811 - fixture
    fake_upstreams.router.add(f"127.0.0.1:{proxy.PROXY_PORT}", ResponseTap(proxy.app))
    register_litellm(monkeypatch, use_admin_db(monkeypatch, tmp_path), router)

    def send(form: str, model: str, **fields) -> httpx.Response:
        path, body, _ = FORMS[form]
        before = len(stand_in.requests)

        async def call() -> httpx.Response:
            async with asyncio.timeout(30), gateway_client() as client:
                return await client.post(path, json={"model": model, **body, **fields})

        response = asyncio.run(call())
        asked = [request.exchange for request in stand_in.requests[before:]]
        assert asked == [f"{model} {FORMS[form][2]}"], f"{response.status_code} {response.text}"
        assert ENGINE_WORDS not in response.text and "litellm" not in response.text.lower()
        return response

    return send


def _reason(form: str, response: httpx.Response) -> str:
    error = response.json()["error"]
    return error if form.startswith("ollama") else error["message"]


@pytest.mark.parametrize("form", FORMS)
def test_a_text_that_is_too_long_is_named_as_that(ask, form):
    response = ask(form, "too-long")
    assert response.status_code == 400 and "longer than the model's context window" in _reason(form, response), response.text
    if form in ("embeddings", "chat", "responses"):
        assert response.json()["error"]["code"] == "context_length_exceeded"


def test_embedding_refusal_compares_counts_without_repeating_them(ask):
    response = ask("embeddings", "counts")
    error = response.json()["error"]
    assert (response.status_code, error["code"], error["message"]) == (
        400, "context_length_exceeded", "The request is longer than the model's context window.")
    assert ask("embeddings", "fits").json()["error"]["code"] != "context_length_exceeded"


@pytest.mark.parametrize("form", FORMS)
def test_a_busy_engine_is_not_the_persons_mistake(ask, form):
    response = ask(form, "busy")
    assert response.status_code == 503, response.text
    assert "context" not in response.text


@pytest.mark.parametrize("form,whole", [
    ("chat", '"finish_reason":"stop"'), ("responses", "response.completed"), ("messages", "message_stop"), ("ollama", '"done":true'),
])
def test_an_answer_that_breaks_off_does_not_end_as_if_it_were_whole(ask, form, whole):
    text = ask(form, "breaks-off", stream=True).text.replace('": ', '":')
    assert "Half" in text and "error" in text, text
    assert whole not in text
