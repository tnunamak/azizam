"""The reason an app gets when an engine refuses, asked at the public address and passed through the real router.

Other tests stand in for the router. On 28 December 2026 a repair was right for the stand-in and had no effect on a
real request, because the real router (LiteLLM) words and numbers an engine's error in its own way.
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest
import yaml

import proxy
from gateway.litellm_substrate import NO_RETRIES, compile_litellm_substrate_config
from tests.support.fake_upstream import FakeUpstreams, fake_upstreams  # noqa: F401 - fixture
from tests.support.gateway import LITELLM_MASTER_KEY, ResponseTap, gateway_client, register_litellm, use_admin_db

ROOT = Path(__file__).resolve().parent.parent
MODEL = "family-model"
ENGINE_WORDS = "ENGINE-WORDS"
# The router ends when the test closes its input: a test may not signal a process, and none is left if the test run dies.
RUN_UNTIL_INPUT_CLOSES = """
import os, runpy, sys, threading
threading.Thread(target=lambda: (sys.stdin.buffer.read(), os._exit(0)), daemon=True).start()
del sys.argv[0]
runpy.run_path(sys.argv[0], run_name="__main__")
"""
MESSAGES = [{"role": "user", "content": "hi"}]

# form -> (public path, request body)
FORMS = {
    "chat": ("/v1/chat/completions", {"model": MODEL, "messages": MESSAGES}),
    "responses": ("/v1/responses", {"model": MODEL, "input": "hi", "store": False}),
    "messages": ("/v1/messages", {"model": MODEL, "max_tokens": 10, "messages": MESSAGES}),
    "ollama": ("/api/chat", {"model": MODEL, "messages": MESSAGES, "stream": False}),
    "embeddings": ("/v1/embeddings", {"model": MODEL, "input": "hi"}),
    "ollama-embeddings": ("/api/embed", {"model": MODEL, "input": "hi"}),
}


def _refusal(status: int, message: str, **fields) -> tuple[int, dict]:
    return status, {"error": {"code": status, "message": f"{message} {ENGINE_WORDS}", **fields}}


EMBEDDING_TOO_LONG = _refusal(500, "input (9002 tokens) is too large to process. increase the physical batch size "
                                   "(current batch size: 8192)", type="server_error")
CHAT_TOO_LONG = _refusal(400, "request exceeds the context window: prompt (9002 tokens) leaves no room to answer in the context "
                              "(4096); requests are never truncated", type="invalid_request_error")
BUSY = _refusal(503, "Loading model", type="unavailable_error")


class _Engine(ThreadingHTTPServer):
    """An engine that gives every request the answer the test has set."""

    daemon_threads = True
    answer: tuple[int, dict] | None = None  # None: a stream that breaks off after its first words
    asked = 0


class _Handler(BaseHTTPRequestHandler):
    server: _Engine

    def log_message(self, *args) -> None:
        pass

    def do_POST(self) -> None:
        self.rfile.read(int(self.headers.get("content-length") or 0))
        self.server.asked += 1
        if self.server.answer is None:
            chunk = {"id": "c", "object": "chat.completion.chunk", "created": 1, "model": MODEL,
                     "choices": [{"index": 0, "delta": {"role": "assistant", "content": "Half"}, "finish_reason": None}]}
            self.send_response(200)
            self.send_header("content-type", "text/event-stream")
            self.end_headers()
            self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
            return
        status, body = self.server.answer
        content = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)


@pytest.fixture(scope="module")
def stand_in():
    engine = _Engine(("127.0.0.1", 0), _Handler)
    threading.Thread(target=engine.serve_forever, daemon=True).start()
    yield engine
    engine.shutdown()
    engine.server_close()


@pytest.fixture(scope="module")
def router(stand_in, tmp_path_factory):
    """The router as the product starts it, with the product's own settings and the stand-in as its only engine."""
    folder = tmp_path_factory.mktemp("router")
    config = compile_litellm_substrate_config({})
    config["model_list"] = [{"model_name": MODEL, "litellm_params": {
        "model": f"openai/{MODEL}", "api_base": f"http://127.0.0.1:{stand_in.server_port}/v1", "api_key": "none", **NO_RETRIES}}]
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

    def send(form: str, answer: tuple[int, dict] | None, **fields) -> httpx.Response:
        path, body = FORMS[form]
        stand_in.answer, stand_in.asked = answer, 0

        async def call() -> httpx.Response:
            async with asyncio.timeout(30), gateway_client() as client:
                return await client.post(path, json={**body, **fields})

        response = asyncio.run(call())
        assert stand_in.asked == 1, f"the engine was asked {stand_in.asked} times: {response.status_code} {response.text}"
        assert ENGINE_WORDS not in response.text and "litellm" not in response.text.lower()
        return response

    return send


def _reason(form: str, response: httpx.Response) -> str:
    error = response.json()["error"]
    return error if form.startswith("ollama") else error["message"]


@pytest.mark.parametrize("form,answer", [
    ("embeddings", EMBEDDING_TOO_LONG), ("ollama-embeddings", EMBEDDING_TOO_LONG),
    ("chat", CHAT_TOO_LONG), ("responses", CHAT_TOO_LONG), ("messages", CHAT_TOO_LONG), ("ollama", CHAT_TOO_LONG),
], ids=lambda value: value if isinstance(value, str) else "")
def test_a_text_that_is_too_long_is_named_as_that(ask, form, answer):
    response = ask(form, answer)
    assert response.status_code == 400, response.text
    assert "too long" in _reason(form, response).lower() or "context" in _reason(form, response).lower(), response.text
    if form in ("embeddings", "chat", "responses"):
        assert response.json()["error"]["code"] == "context_length_exceeded"


@pytest.mark.parametrize("form", ["embeddings", "chat", "responses", "messages", "ollama"])
def test_a_busy_engine_is_not_the_persons_mistake(ask, form):
    response = ask(form, BUSY)
    assert response.status_code in (502, 503, 529), response.text
    assert "context_length_exceeded" not in response.text and "too long" not in response.text.lower()


@pytest.mark.parametrize("form,whole", [
    ("chat", '"finish_reason":"stop"'), ("responses", "response.completed"), ("messages", "message_stop"), ("ollama", '"done":true'),
])
def test_an_answer_that_breaks_off_does_not_end_as_if_it_were_whole(ask, form, whole):
    response = ask(form, None, stream=True)
    text = response.text.replace('": ', '":')
    assert "Half" in text and "error" in text, response.text
    assert whole not in text
