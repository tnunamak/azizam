"""A chat name with a list of models over every chat route, through the real app and a fake model router."""
import asyncio
import json

import pytest
from starlette.applications import Starlette
from starlette.responses import JSONResponse, StreamingResponse
from starlette.routing import Route

import proxy
from gateway import model_fallbacks, receipt_store
from tests.support.config_snapshot import section_published
from tests.support.fake_upstream import FakeUpstreams, fake_upstreams  # noqa: F401 - fixture
from tests.support.gateway import gateway_client, register_litellm, use_admin_db

MESSAGES = [{"role": "user", "content": "hi"}]
ROUTES = {"/v1/chat/completions": {"messages": MESSAGES}, "/v1/completions": {"prompt": "hi"},
          "/v1/messages": {"messages": MESSAGES, "max_tokens": 16}, "/api/chat": {"messages": MESSAGES},
          "/api/generate": {"prompt": "hi"}, "/v1/responses": {"input": "hi"}}
ALIASES = {"chat": {"stable": {"assistant": ["model-a", {"model": "model-b", "reasoning_effort": "high"}], "fast": "model-a"}}}
TOOL = {"id": "call_1", "type": "function", "function": {"name": "look", "arguments": "{\"at\": \"sky\"}"}}


class Router:
    """The model router: ``down`` models refuse, ``dying`` ones begin a stream and fail, the others answer."""

    def __init__(self):
        self.asked, self.down, self.dying, self.message = [], {}, set(), {"role": "assistant", "content": "From b"}
        self.app = Starlette(routes=[Route("/{path:path}", self.reply, methods=["GET", "POST"])])

    async def reply(self, request):
        if request.method == "GET":
            return JSONResponse({"object": "list", "data": [{"id": name, "object": "model"} for name in ("model-a", "model-b")]})
        body = await request.json()
        self.asked.append(body)
        model = body["model"]
        if model in self.down:
            status, code = self.down[model]
            return JSONResponse({"error": {"message": "x", "code": code}}, status_code=status, headers={"retry-after": "9"})
        text = "prompt" in body
        shape = {"id": "c-1", "created": 1, "model": model, "object": "text_completion" if text else "chat.completion"}
        if not body.get("stream"):
            choice = {"text": "From b"} if text else {"message": self.message}
            return JSONResponse({**shape, "choices": [{"index": 0, "finish_reason": "stop", **choice}],
                                 "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}})

        async def events():
            if not text:
                yield self.event(shape, {"delta": {"role": "assistant", "content": ""}})
            if model in self.dying:
                yield f"data: {json.dumps({'error': {'message': 'engine died', 'code': 500}})}\n\n"
                return
            yield self.event(shape, {"text": "From b"} if text else {"delta": {"content": "From b"}})
            yield self.event(shape, {**({"text": ""} if text else {"delta": {}}), "finish_reason": "stop"})
            yield "data: [DONE]\n\n"
        return StreamingResponse(events(), media_type="text/event-stream")

    @staticmethod
    def event(shape, choice):
        return f"data: {json.dumps({**shape, 'choices': [{'index': 0, 'finish_reason': None, **choice}]})}\n\n"

    @property
    def models(self):
        return [body["model"] for body in self.asked]


@pytest.fixture
def router(fake_upstreams: FakeUpstreams, monkeypatch, tmp_path):  # noqa: F811
    fake = Router()
    fake_upstreams.router.add("litellm.fk.test", fake.app)
    fake_upstreams.router.add(f"127.0.0.1:{proxy.PROXY_PORT}", proxy.app)
    register_litellm(monkeypatch, use_admin_db(monkeypatch, tmp_path), "http://litellm.fk.test")
    rows = []
    monkeypatch.setattr(receipt_store, "finalize", lambda row: rows.append(row.to_dict()))
    fake.receipts = rows
    fake.filed = []
    monkeypatch.setattr(receipt_store, "file_under", lambda ids, answer: fake.filed.append((ids, answer)) or 0)
    with section_published("model_aliases", ALIASES):
        yield fake


def send(path, **fields):
    async def call():
        async with asyncio.timeout(20), gateway_client() as client:
            response = await client.post(path, json={"model": "assistant", **ROUTES[path], **fields})
            await asyncio.gather(*model_fallbacks._filing)
            return response, response.text
    return asyncio.run(call())


@pytest.mark.parametrize("stream", [False, True], ids=["whole", "stream"])
@pytest.mark.parametrize("path", ROUTES)
def test_the_second_model_answers_when_the_first_is_down(router, path, stream):
    router.down["model-a"] = (503, "model_loading")
    response, text = send(path, stream=stream)
    assert response.status_code == 200 and "From b" in text, text
    assert router.models == ["model-a", "model-b"]
    assert response.headers["x-azizam-model"] == "model-b"
    assert response.headers["x-azizam-fallback"].startswith("model-a->model-b (")
    assert "model-b" in text and "engine died" not in text
    assert router.asked[1]["reasoning_effort"] == "high" and router.asked[0].get("reasoning_effort") != "high"
    assert {row["requested_model"] for row in router.receipts} == {"assistant"}
    assert router.receipts[-1]["metadata"]["model_step"] == {"number": 2, "of": 2, "model": "model-b"}
    steps = {row["request_id"]: row["metadata"]["model_step"]["number"] for row in router.receipts}
    assert [([steps[item] for item in ids], steps[answer]) for ids, answer in router.filed] == [([1], 2)]


@pytest.mark.parametrize("path", [path for path in ROUTES if "completions" not in path or "chat" in path])
def test_a_stream_that_dies_at_once_is_not_shown(router, path):
    router.dying.add("model-a")
    response, text = send(path, stream=True)
    assert response.status_code == 200 and "From b" in text, text
    assert "died" not in text and "failed" not in text and "event: error" not in text, text
    assert router.models == ["model-a", "model-b"]


@pytest.mark.parametrize("path", ROUTES)
def test_when_both_are_down_the_first_refusal_is_told_in_the_apps_own_form(router, path):
    router.down.update({"model-a": (503, "model_loading"), "model-b": (429, "rate_limit_exceeded")})
    response, _ = send(path)
    steps = {row["request_id"]: row["metadata"]["model_step"]["number"] for row in router.receipts}
    assert [([steps[item] for item in ids], steps[answer]) for ids, answer in router.filed] == [([2], 1)]
    direct, _ = send(path, model="model-a")
    assert response.status_code == direct.status_code == 503
    assert response.json() == direct.json()
    assert router.models == ["model-a", "model-b", "model-a"]


@pytest.mark.parametrize("path", ROUTES)
def test_a_wrong_request_is_not_sent_to_the_next_model(router, path):
    router.down["model-a"] = (400, "invalid_request_error")
    response, _ = send(path)
    assert response.status_code == 400 and router.models == ["model-a"]


@pytest.mark.parametrize("stream", [False, True], ids=["whole", "stream"])
@pytest.mark.parametrize("path", ROUTES)
def test_a_model_that_cannot_read_a_file_passes_the_request_on_and_alone_says_why(router, path, stream):
    router.down["model-a"] = (400, "files_not_accepted")
    response, text = send(path, stream=stream)
    assert response.status_code == 200 and "From b" in text, text
    assert router.models == ["model-a", "model-b"]
    assert response.headers["x-azizam-fallback"] == "model-a->model-b (files_not_accepted)"
    response, text = send(path, stream=stream, model="model-a")
    assert response.status_code == 400 and "This model cannot read files." in text, text


def test_a_name_with_one_model_never_moves(router):
    router.down["model-a"] = (503, "model_loading")
    for model in ("fast", "model-a"):
        response, _ = send("/v1/chat/completions", model=model)
        assert response.status_code == 503 and "x-azizam-model" not in response.headers
    assert router.models == ["model-a", "model-a"]


def test_a_tool_call_and_a_conversation_with_one_pass_unchanged(router):
    router.down["model-a"] = (503, "model_loading")
    router.message = {"role": "assistant", "content": None, "tool_calls": [TOOL]}
    history = [*MESSAGES, {"role": "assistant", "content": None, "tool_calls": [TOOL]},
               {"role": "tool", "tool_call_id": "call_1", "content": "blue"}]
    tools = [{"type": "function", "function": {"name": "look", "parameters": {"type": "object", "properties": {}}}}]
    response, _ = send("/v1/chat/completions", messages=history, tools=tools)
    assert response.json()["choices"][0]["message"]["tool_calls"] == [TOOL]
    assert router.asked[0]["messages"] == router.asked[1]["messages"] and router.asked[1]["tools"] == tools


def test_the_attempt_header_of_a_stranger_is_not_believed(router):
    async def call():
        async with gateway_client() as client:
            return await client.post("/v1/chat/completions", json={"model": "model-b", "messages": MESSAGES},
                                     headers={"x-azizam-fallback-attempt": '{"name": "forged"}'})
    assert asyncio.run(call()).status_code == 200
    assert {row["requested_model"] for row in router.receipts} == {"model-b"}


def test_the_model_list_shows_the_name_and_its_models(router):
    async def call(query=""):
        async with gateway_client() as client:
            return {row["id"]: row for row in (await client.get(f"/v1/models{query}")).json()["data"]}
    rows = asyncio.run(call())
    assert rows["assistant"]["azizam_engine_candidates"]["chat"] == ["model-a", "model-b"]
    assert "assistant" in asyncio.run(call("?available=true"))


def test_the_plan_share_is_read_from_the_plan_behind_the_model(monkeypatch):
    from types import SimpleNamespace

    from gateway import registry_snapshot
    from tests.test_model_route_dispatch import graph
    snapshot = registry_snapshot.build({"services": graph()}, registry_snapshot.BundledRelease({}), generation=1)
    request = SimpleNamespace(state=SimpleNamespace(registry_snapshot=snapshot))
    rows = [{"connection_id": "other", "usage": {"windows": [{"used_percent": 99}]}},
            {"connection_id": "chatgpt-owner", "usage": {"windows": [{"used_percent": 41.5}]}}]
    monkeypatch.setattr(proxy.SUBSCRIPTIONS, "store", SimpleNamespace(connections=lambda: rows))
    assert asyncio.run(proxy._plan_use_percent(request, "logical-test")) == 41.5
    assert asyncio.run(proxy._plan_use_percent(request, "chatgpt-plan/gpt-test")) == 41.5
    assert asyncio.run(proxy._plan_use_percent(request, "paid/gpt-test")) is None
    assert asyncio.run(proxy._plan_use_percent(request, "nobody")) is None
    rows[1]["usage"] = None
    assert asyncio.run(proxy._plan_use_percent(request, "logical-test")) is None


def test_a_file_on_the_responses_form_is_refused_with_the_code_that_a_list_goes_on_after(router):
    """Both models here are local, so the last one says why. The engine would leave the file out and answer without it."""
    file = {"type": "input_file", "filename": "a.pdf", "file_data": "data:application/pdf;base64,JVBE"}
    response, text = send("/v1/responses", input=[{"role": "user", "content": [file]}])
    assert (response.status_code, json.loads(text)["error"]["code"]) == (400, "files_not_accepted")
    assert router.models == []
    assert model_fallbacks.moves_on(400, "files_not_accepted", first=True)


def test_a_long_error_of_a_stream_keeps_its_code():
    import httpx
    body = json.dumps({"error": {"message": "x" * 20_000, "code": "model_loading"}}).encode()

    async def read():
        client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(503, content=body)))
        upstream = await client.send(client.build_request("POST", "http://engine.test/"), stream=True)
        await proxy._drain_streaming_upstream_error(client, upstream, fallback="failed")
        return upstream.extensions["refusal_code"]
    assert asyncio.run(read()) == "model_loading"
