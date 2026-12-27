"""Receipts say what a chat request carried and what the upstream counted for it.

End to end through the in-process gateway against a fake openai-compatible upstream:
the receipt gets ``input_parts`` at routing time and ``usage`` when the upstream
answers, for streamed and plain replies. Usage is read by response shape only.
"""

from __future__ import annotations

import asyncio
import base64
import json
import struct
import zlib
from typing import Any

import httpx
import pytest

import proxy
from gateway import receipt_store, receipt_telemetry
from tests.support.fake_upstream import FakeUpstream, fake_upstreams, load_scenario, scenario_from_data  # noqa: F401 - fixture
from tests.support.gateway import gateway_client, register_litellm, use_admin_db

MODEL = "fk-model"
MESSAGES = [{"role": "user", "content": "hi"}]
CHUNK = {"object": "chat.completion.chunk", "created": 1767225600, "model": MODEL}


def _serve(fakes, monkeypatch, tmp_path, name: str, **values: Any) -> FakeUpstream:
    fake = fakes.asgi(load_scenario(f"openai-compatible/{name}", model=MODEL, **values), host="litellm.fk.test")
    register_litellm(monkeypatch, use_admin_db(monkeypatch, tmp_path), fake.base_url)
    receipt_store.init_db()
    return fake


def _post(body: dict) -> tuple[httpx.Response, dict]:
    """The gateway's answer and the receipt it left (the store is shared across tests; the id picks ours)."""
    async def call():
        async with gateway_client() as client:
            return await client.post("/v1/chat/completions", json=body)
    response = asyncio.run(call())
    receipt = receipt_store.get(response.headers["x-azizam-request-id"], audience="internal")
    assert receipt is not None
    return response, receipt


def _png(width: int, height: int) -> str:
    def block(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    raw = b"\x89PNG\r\n\x1a\n" + block(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
    return "data:image/png;base64," + base64.b64encode(raw + block(b"IEND", b"")).decode()


def test_the_outer_reply_is_not_the_engines_word_so_it_never_lands_as_usage(fake_upstreams, monkeypatch, tmp_path) -> None:
    """LiteLLM writes its own totals (and estimates when an engine is silent): the engine hop reports usage, not this reply."""
    _serve(fake_upstreams, monkeypatch, tmp_path, "chat-text", content="Hello there")
    response, receipt = _post({"model": MODEL, "messages": MESSAGES})
    assert response.status_code == 200 and response.json()["usage"]["prompt_tokens"] == 7
    assert receipt["usage"] is None


def test_a_stream_that_reports_an_error_is_not_a_success(fake_upstreams, monkeypatch, tmp_path) -> None:
    said = {"event": {"id": "c1", **CHUNK, "choices": [{"index": 0, "delta": {"role": "assistant", "content": "Half"}, "finish_reason": None}]}}
    broke = {"event": {"error": {"message": "engine stopped", "type": "server_error", "param": None, "code": "500"}}}
    fake = fake_upstreams.asgi(scenario_from_data({
        "protocol": "openai-compatible", "name": "stream-error-event",
        "provenance": {"source": "hand-written", "reference": "OpenAI API streaming errors"},
        "exchanges": [{"id": "chat", "match": {"method": "POST", "path": "/v1/chat/completions", "json": {"model": MODEL, "stream": True}},
                       "response": {"status": 200, "body": [said, broke]}}]}), host="litellm.fk.test")
    register_litellm(monkeypatch, use_admin_db(monkeypatch, tmp_path), fake.base_url)
    receipt_store.init_db()
    response, receipt = _post({"model": MODEL, "messages": MESSAGES, "stream": True})
    assert response.status_code == 200 and b"Half" in response.content and b'"error"' in response.content
    assert receipt["status"] == "failed"


def test_a_stream_to_a_model_that_is_not_a_local_group_is_not_given_the_ask(fake_upstreams, monkeypatch, tmp_path) -> None:
    fake = _serve(fake_upstreams, monkeypatch, tmp_path, "chat-stream")
    response, receipt = _post({"model": MODEL, "messages": MESSAGES, "stream": True})
    assert receipt["usage"] is None  # the outer stream is LiteLLM's word; only the engine hop reports usage
    [forwarded] = fake.calls("chat")
    assert "stream_options" not in forwarded.json  # no engine hop behind this group to read the totals: no ask, no hiding
    assert b"[DONE]" in response.content


def test_a_client_that_asked_for_usage_gets_every_byte(fake_upstreams, monkeypatch, tmp_path) -> None:
    _serve(fake_upstreams, monkeypatch, tmp_path, "chat-stream")
    response, _ = _post({"model": MODEL, "messages": MESSAGES, "stream": True, "stream_options": {"include_usage": True}})
    last = json.loads([block for block in response.text.split("\n\n") if block][-2][len("data: "):])
    assert last["choices"] == [] and last["usage"]["total_tokens"] == 9


# -- engine truth: the hop that talks to the engine reports usage to the waiting receipt

ENGINE_TOTALS = {"prompt_tokens": 11, "completion_tokens": 5, "total_tokens": 16,
                 "prompt_tokens_details": {"cached_tokens": 4}, "completion_tokens_details": {"reasoning_tokens": 2}}


class _EngineReply:
    def __init__(self, status: int = 200) -> None:
        self.status_code = status
        self.headers = {"content-type": "application/json"}

    async def aclose(self) -> None:
        return None


class _EngineClient:
    async def aclose(self) -> None:
        return None


def _hop(monkeypatch, tmp_path, *, stream: bool, endpoint: str, engine_says: Any):
    """POST to the inner hop as LiteLLM would, with the gateway request id header; return (receipt, response)."""
    import os
    from unittest.mock import AsyncMock, patch

    from fastapi.testclient import TestClient

    from gateway.receipts import RouteReceipt
    from tests.support.config_snapshot import publish_config

    publish_config(monkeypatch, {**proxy.config, "backends": {**(proxy.config.get("backends") or {}),
        "eng": {"host": "127.0.0.1", "port": 5099, "capabilities": ["chat"], "enabled": True}}})
    sse = b"".join(b"data: " + json.dumps(e).encode() + b"\n\n" for e in engine_says) + b"data: [DONE]\n\n" if stream else b""
    reply = _EngineReply()
    reply.headers = {"content-type": "text/event-stream" if stream else "application/json"}

    async def send(_request, *, cancellation_token=None):
        return _EngineClient(), reply

    async def read(_client, _resp, **_kw):
        return json.dumps(engine_says).encode()

    async def wire(_client, _resp, **_kw):
        yield sse

    monkeypatch.setattr(proxy, "send_llm_execution_request", send)
    monkeypatch.setattr(proxy, "read_llm_response_body", read)
    monkeypatch.setattr(proxy, "iter_llm_response_bytes", wire)
    monkeypatch.setattr(proxy, "_service_availability_response", lambda *a, **k: None)
    monkeypatch.setattr(proxy, "ensure_target", AsyncMock(return_value=True))
    receipt = RouteReceipt(protocol="openai.chat", intent="chat.generate", path="/v1/chat/completions")
    receipt_telemetry.expect_engine_usage(receipt)
    body = {"model": "openai/m", "stream": stream, **({"messages": []} if endpoint == "/chat/completions" else {"prompt": "hi"})}
    with patch.dict(os.environ, {"AZIZAM_INTERNAL_LITELLM_KEY": "internal-secret"}, clear=False):
        response = TestClient(proxy.app).post(f"/internal/litellm/local/eng/v1{endpoint}", json=body, headers={
            "Authorization": "Bearer internal-secret", proxy.GATEWAY_REQUEST_ID_HEADER: receipt.request_id})
    assert response.status_code == 200, response.text
    return receipt, response


@pytest.mark.parametrize("endpoint", ["/chat/completions", "/completions"])
@pytest.mark.parametrize("stream", [False, True], ids=["plain", "stream"])
def test_usage_the_engine_reports_reaches_the_waiting_receipt(monkeypatch, tmp_path, stream: bool, endpoint: str) -> None:
    final = {"id": "e", "choices": [], "usage": ENGINE_TOTALS}
    says = [{"id": "e", "choices": [{"index": 0, "delta": {"content": "hi"}}]}, final] if stream else {"id": "e", "choices": [], "usage": ENGINE_TOTALS}
    receipt, _ = _hop(monkeypatch, tmp_path, stream=stream, endpoint=endpoint, engine_says=says)
    assert receipt.usage == ENGINE_TOTALS


def test_the_engine_hop_of_a_responses_request_reports_to_the_responses_receipt_too() -> None:
    from gateway.receipts import RouteReceipt

    outer = RouteReceipt(protocol="openai.responses", intent="chat.responses", path="/v1/responses")
    hop = RouteReceipt(protocol="openai.chat", intent="chat.generate", path="/v1/chat/completions", parent_request_id=outer.request_id)
    receipt_telemetry.expect_engine_usage(outer)
    receipt_telemetry.expect_engine_usage(hop)
    receipt_telemetry.report_engine_usage(hop.request_id, ENGINE_TOTALS)
    assert outer.usage == ENGINE_TOTALS and hop.usage == ENGINE_TOTALS
    receipt_telemetry.report_engine_usage(hop.request_id, None)  # nothing reported changes nothing


@pytest.mark.parametrize("stream", [False, True], ids=["plain", "stream"])
def test_an_engine_that_reports_nothing_leaves_the_receipt_without_usage(monkeypatch, tmp_path, stream: bool) -> None:
    says = [{"id": "e", "choices": [{"index": 0, "delta": {"content": "hi"}}]}] if stream else {"id": "e", "choices": []}
    receipt, _ = _hop(monkeypatch, tmp_path, stream=stream, endpoint="/chat/completions", engine_says=says)
    assert receipt.usage is None


def test_a_service_that_drops_stream_options_removes_the_ask() -> None:
    """The ask is added before the service transforms run, so a record's drop-params wins and the ask never goes out."""
    from types import SimpleNamespace

    asked, by_gateway = receipt_telemetry.with_usage_requested({"model": "m", "stream": True})
    assert by_gateway
    drop = {"kind": "drop-params", "drop": ["stream_options"], "phase": "request"}
    target = SimpleNamespace(base_transform_specs=[drop], alias_overlay_specs=[], reasoning_efforts=())
    error, prepared, _ = proxy._prepare_resolved_openai_request(asked, request_path="/v1/chat/completions", target=target)
    assert error is None and "stream_options" not in prepared


def test_receipt_counts_the_parts_of_the_request(fake_upstreams, monkeypatch, tmp_path) -> None:
    _serve(fake_upstreams, monkeypatch, tmp_path, "chat-text", content="ok")
    _, receipt = _post({"model": MODEL, "messages": [
        {"role": "system", "content": "be brief"},
        {"role": "user", "content": [{"type": "text", "text": "what is this"}, {"type": "text", "text": "and this"}]}]})
    assert receipt["input_parts"] == {"counts": {"text": 3}}
    assert "what is this" not in json.dumps(receipt["input_parts"])


def test_pictures_report_size_and_dimensions_but_never_their_address_or_content() -> None:
    picture = _png(640, 480)
    parts = receipt_telemetry.input_parts({"messages": [{"role": "user", "content": [
        {"type": "text", "text": "what is this"},
        {"type": "image_url", "image_url": {"url": picture}},
        {"type": "image_url", "image_url": {"url": "https://example.test/private/photo.png"}}]}]})
    assert parts == {"counts": {"text": 1, "image": 2},
                     "media": [{"kind": "image", "bytes": len(base64.b64decode(picture.split(",")[1])), "width": 640, "height": 480}]}
    assert "example.test" not in json.dumps(parts)


# -- the pure readers: shapes the fake upstream does not cover

def test_usage_reads_every_common_shape_and_never_reports_zero() -> None:
    read = receipt_telemetry.usage_from_payload
    assert read({"prompt_tokens": 5, "completion_tokens": 2, "prompt_tokens_details": {"cached_tokens": 3, "audio_tokens": 1},
                 "completion_tokens_details": {"reasoning_tokens": 1}, "secret": "x"}) == {
        "prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7,
        "prompt_tokens_details": {"cached_tokens": 3, "audio_tokens": 1}, "completion_tokens_details": {"reasoning_tokens": 1}}
    assert read({"input_tokens": 4, "output_tokens": 6, "input_tokens_details": {"cached_tokens": 2}}) == {
        "prompt_tokens": 4, "completion_tokens": 6, "total_tokens": 10, "prompt_tokens_details": {"cached_tokens": 2}}
    assert read({"input_tokens": 4, "output_tokens": 6, "cache_read_input_tokens": 3})["prompt_tokens_details"] == {"cached_tokens": 3}
    assert read({"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}) is None
    assert read({"prompt_tokens": "7"}) is None and read(None) is None and read({}) is None


def test_input_parts_across_request_shapes() -> None:
    read = receipt_telemetry.input_parts
    assert read({"input": "hello"}) == {"counts": {"text": 1}}
    assert read({"input": ["a", "b"]}) == {"counts": {"text": 2}}
    assert read({"prompt": "complete me"}) == {"counts": {"text": 1}}
    assert read({"input": [{"role": "user", "content": [
        {"type": "input_text", "text": "x"}, {"type": "input_image", "image_url": "https://e.test/a.png"},
        {"type": "input_file", "file_id": "f"}, {"type": "input_audio", "input_audio": {"data": "QUJD", "format": "wav"}}]}]}) == {
        "counts": {"text": 1, "image": 1, "audio": 1, "file": 1}, "media": [{"kind": "audio", "bytes": 3}]}
    assert read({"messages": [{"role": "user", "content": [{"type": "image", "source": {"type": "base64", "data": "QUJD"}},
                                                           {"type": "document"}, {"type": "mystery"}]}]}) == {
        "counts": {"image": 1, "file": 1, "other": 1}, "media": [{"kind": "image", "bytes": 3}]}
    assert read({"messages": []}) is None and read("x") is None


def _sse(*events: Any) -> bytes:
    return b"".join(b"data: " + (e if isinstance(e, bytes) else json.dumps(e).encode()) + b"\n\n" for e in events)


def test_usage_tap_hides_only_what_the_ask_added_and_survives_split_chunks() -> None:
    text = {"id": "c", **CHUNK, "choices": [{"index": 0, "delta": {"content": "hi"}, "finish_reason": None}], "usage": None}
    last = {"id": "c", **CHUNK, "choices": [], "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4}}
    wire = _sse(text, last, b"[DONE]")
    tap = receipt_telemetry.UsageTap(hide=True)
    seen = b"".join(tap.feed(wire[i:i + 7]) for i in range(0, len(wire), 7)) + tap.flush()  # cut anywhere, inside events too
    assert seen == _sse(text, b"[DONE]")  # the content chunk (null usage) is byte for byte; only the totals chunk is gone
    assert seen.endswith(b"data: [DONE]\n\n")
    assert tap.usage == {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4}
    keep = receipt_telemetry.UsageTap(hide=False)  # the client asked: every byte passes
    assert keep.feed(wire) + keep.flush() == wire and keep.usage == tap.usage


def test_an_upstream_that_ignores_the_ask_leaves_usage_unknown_not_zero() -> None:
    tap = receipt_telemetry.UsageTap(hide=True)
    wire = _sse({"id": "c", **CHUNK, "choices": [{"index": 0, "delta": {"content": "hi"}, "finish_reason": "stop"}]}, b"[DONE]")
    assert tap.feed(wire) + tap.flush() == wire and tap.usage is None


def test_when_the_gateway_asked_totals_are_removed_from_every_chunk_and_empty_leftovers_dropped() -> None:
    usage = {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7}
    finish = {"id": "c", **CHUNK, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}
    tail = {"id": "c", **CHUNK, "choices": [{"index": 0, "delta": {}}], "usage": usage}  # the shape LiteLLM writes last
    wire = _sse({**finish, "usage": usage}, tail, b"[DONE]")
    tap = receipt_telemetry.UsageTap(hide=True)
    assert [json.loads(e[6:]) for e in (tap.feed(wire) + tap.flush()).split(b"\n\n") if e.startswith(b"data: {")] == [finish]
    assert tap.usage == usage
    asked_by_client = receipt_telemetry.UsageTap(hide=False)
    assert asked_by_client.feed(wire) + asked_by_client.flush() == wire


@pytest.mark.parametrize("ending", [b"\n", b"\r\n", b"\r"])
@pytest.mark.parametrize("size", [1, 7, 10_000])
def test_an_event_that_loses_its_totals_keeps_its_line_endings(ending: bytes, size: int) -> None:
    first = {"id": "c", **CHUNK, "choices": [{"index": 0, "delta": {"content": "hi"}, "finish_reason": None}]}
    second = {"id": "c", **CHUNK, "choices": [{"index": 0, "delta": {"content": "!"}, "finish_reason": "stop"}]}
    usage = {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7}

    def wire(*events: Any) -> bytes:
        return b"".join(b"id: 1" + ending + b"data: " + json.dumps(e, separators=(",", ":")).encode() + ending * 2 for e in events)

    tap, sent = receipt_telemetry.UsageTap(hide=True), wire({**first, "usage": usage}, second)
    assert b"".join(tap.feed(sent[i:i + size]) for i in range(0, len(sent), size)) + tap.flush() == wire(first, second)
    assert tap.usage == usage


def test_a_huge_event_is_scanned_once_not_once_per_wire_chunk() -> None:
    import time

    big = b"data: " + json.dumps({"choices": [{"index": 0, "delta": {"content": "x" * 8_000_000}}]}).encode() + b"\n\n"
    tap = receipt_telemetry.UsageTap(hide=True)
    started = time.thread_time()  # work done, not time passed
    out = b"".join(tap.feed(big[i:i + 4096]) for i in range(0, len(big), 4096)) + tap.flush()
    assert out == big and time.thread_time() - started < 1.0  # was 2.25 s per 16 MB with a rescan per chunk


def test_with_usage_requested_respects_the_client() -> None:
    ask = receipt_telemetry.with_usage_requested
    assert ask({"stream": True}) == ({"stream": True, "stream_options": {"include_usage": True}}, True)
    assert ask({"stream_options": {"include_usage": False}}) == ({"stream_options": {"include_usage": False}}, False)
    assert ask({"stream_options": {"include_usage": True}})[1] is False
    assert ask({"stream_options": {"continuous_usage_stats": True}})[0]["stream_options"] == {"continuous_usage_stats": True, "include_usage": True}


# -- asking: "requests with pictures to model X in the last 14 days"

def _seed(path, *, model: str, parts: dict | None, age_days: float, usage: dict | None = None):
    from gateway.receipts import RouteReceipt

    receipt = RouteReceipt(protocol="openai.chat", intent="chat.generate", path="/v1/chat/completions",
                           requested_model=model, resolved_model=model, input_parts=parts, usage=usage)
    receipt_store.begin(receipt, now_ms=int((__import__("time").time() - age_days * 86400) * 1000), path=path)
    receipt.finish("succeeded")
    receipt_store.finalize(receipt, path=path)
    return receipt.request_id


def test_one_call_finds_the_pictures_sent_to_a_model_in_the_last_fourteen_days(tmp_path) -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from gateway.api import create_gateway_router
    from tests.test_gateway_api import _build_registry
    from tests.support.registry_provider import provider_of

    db = tmp_path / "receipts.db"
    receipt_store.init_db(db)
    picture = {"counts": {"text": 1, "image": 1}}
    want = _seed(db, model="vision-a", parts=picture, age_days=3, usage={"prompt_tokens": 9, "completion_tokens": 1, "total_tokens": 10})
    _seed(db, model="vision-a", parts={"counts": {"text": 1}}, age_days=3)  # no picture
    _seed(db, model="vision-b", parts=picture, age_days=3)  # other model
    _seed(db, model="vision-a", parts=picture, age_days=20)  # too old
    _seed(db, model="vision-a", parts=None, age_days=1)  # route that does not read parts: unknown, not "no picture"

    app = FastAPI()
    app.include_router(create_gateway_router(provider_of(_build_registry()), audience_resolver=lambda _r: "admin", receipt_store_path=db))
    client = TestClient(app)
    answer = client.get("/gateway/v1/receipts", params={"input_kind": "image", "model": "vision-a", "since_s": 14 * 86400})
    assert answer.status_code == 200
    [row] = answer.json()["receipts"]
    assert row["request_id"] == want
    assert row["input_parts"] == picture and row["usage"]["total_tokens"] == 10
    assert client.get("/gateway/v1/receipts", params={"input_kind": "pictures"}).status_code == 400
    assert len(client.get("/gateway/v1/receipts", params={"input_kind": "text"}).json()["receipts"]) == 4  # every receipt that read its parts


@pytest.mark.parametrize("stream", [False, True], ids=["plain", "stream"])
def test_responses_receipt_carries_usage_and_parts(monkeypatch, tmp_path, stream: bool) -> None:
    """/v1/responses translates to chat and loops back to the gateway; the loopback is stubbed with a chat answer."""
    register_litellm(monkeypatch, use_admin_db(monkeypatch, tmp_path), "http://litellm.fk.test")
    receipt_store.init_db()
    usage = {"prompt_tokens": 7, "completion_tokens": 2, "total_tokens": 9}
    chunk = {"id": "c", **CHUNK, "choices": [{"index": 0, "delta": {"content": "ok"}, "finish_reason": None}]}
    done = {"id": "c", **CHUNK, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}
    answer = {"id": "c", **CHUNK, "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}], "usage": usage}
    wire = b"".join(b"data: " + json.dumps(e).encode() + b"\n\n" for e in (chunk, done, {"id": "c", **CHUNK, "choices": [], "usage": usage})) + b"data: [DONE]\n\n"

    async def chat_loopback(_request, _auth, _body, *, stream):
        if stream:
            return httpx.AsyncClient(), httpx.Response(200, content=wire, headers={"content-type": "text/event-stream"})
        return httpx.Response(200, json=answer)

    monkeypatch.setattr(proxy, "_forward_chat_completions", chat_loopback)

    async def call():
        async with gateway_client() as client:
            return await client.post("/v1/responses", json={"model": MODEL, "stream": stream, "store": False, "input": [
                {"role": "user", "content": [{"type": "input_text", "text": "hi"}, {"type": "input_text", "text": "there"}]}]})
    assert asyncio.run(call()).status_code == 200
    mine = [row for row in receipt_store.recent(50, audience="internal") if row["path"] == "/v1/responses" and row["stream"] is stream]
    receipt = max(mine, key=lambda row: row["accepted_at_ms"])
    assert receipt["input_parts"] == {"counts": {"text": 2}}
    assert receipt["usage"] is None  # the chat reply here is not the engine's word; the engine hop reports to this receipt


def test_picture_headers_of_other_formats_give_their_size() -> None:
    size = receipt_telemetry._image_size
    assert size(b"GIF89a" + struct.pack("<HH", 320, 200) + b"\x00" * 8) == (320, 200)
    jpeg = b"\xff\xd8" + b"\xff\xe0" + struct.pack(">H", 16) + b"JFIF\x00" + b"\x00" * 9 + b"\xff\xc0" + struct.pack(">HBHH", 17, 8, 90, 120) + b"\x00" * 8
    assert size(jpeg) == (120, 90)
    webp = b"RIFF" + b"\x00" * 4 + b"WEBPVP8X" + b"\x00" * 8 + (799).to_bytes(3, "little") + (599).to_bytes(3, "little")
    assert size(webp) == (800, 600)
    assert size(b"not a picture at all, just bytes") is None


def test_the_tap_reports_totals_when_it_reads_them_not_when_the_stream_ends() -> None:
    seen: list[dict] = []
    tap = receipt_telemetry.UsageTap(hide=False, on_usage=seen.append)
    tail = _sse({"id": "c", **CHUNK, "choices": [], "usage": ENGINE_TOTALS})
    assert tap.feed(tail[:20]) == b"" and seen == []
    kept = tap.feed(tail[20:])
    assert kept == tail and len(seen) == 1 and seen[0]["total_tokens"] == 16  # reported before the event moves on


def test_a_streamed_receipt_is_stored_with_the_usage_reported_while_the_stream_ran(fake_upstreams, monkeypatch, tmp_path) -> None:
    """The engine hop reports at read time, so the totals are on the receipt when the outer stream settles and stores it."""
    _serve(fake_upstreams, monkeypatch, tmp_path, "chat-stream")
    real = proxy.iter_llm_response_bytes

    async def engine_hop_reporting(client, resp, **kw):
        request_id = resp.request.headers["x-azizam-request-id"]
        async for chunk in real(client, resp, **kw):
            if b'"usage"' in chunk:
                receipt_telemetry.report_engine_usage(request_id, ENGINE_TOTALS)
            yield chunk

    monkeypatch.setattr(proxy, "iter_llm_response_bytes", engine_hop_reporting)
    response, stored = _post({"model": MODEL, "messages": MESSAGES, "stream": True, "stream_options": {"include_usage": True}})
    assert response.status_code == 200 and b"[DONE]" in response.content
    assert stored["usage"] == ENGINE_TOTALS  # read back from the receipt store, not the in-memory object


def test_an_upstream_failure_inside_an_event_passes_the_held_bytes_on_first() -> None:
    async def source():
        yield b'data: {"choices":[{"index":0,"delta":{"content":"hi"}}]}\n\ndata: {"choices":[{"in'
        raise ConnectionError("cut")

    async def drain():
        got, tap = [], receipt_telemetry.UsageTap(hide=True)
        with pytest.raises(ConnectionError):
            async for piece in tap.wrap(source()):
                got.append(piece)
        return b"".join(got)

    assert asyncio.run(drain()) == b'data: {"choices":[{"index":0,"delta":{"content":"hi"}}]}\n\ndata: {"choices":[{"in'


def test_the_real_gateway_path_asks_a_local_stream_and_hides_the_ask_from_the_app(fake_upstreams, monkeypatch, tmp_path) -> None:
    """Only the non-route ask gate is patched (the fake model is no local group): the rest is the real path."""
    fake = _serve(fake_upstreams, monkeypatch, tmp_path, "chat-stream")
    real, calls = proxy._configured_litellm_local_model_target, []

    def gate_only(*args, **kwargs):  # the ask gate is the first lookup; every later one is the real answer
        calls.append(args)
        return proxy.LocalModelActivation(backend="fk-engine", model="m") if len(calls) == 1 else real(*args, **kwargs)

    monkeypatch.setattr(proxy, "_configured_litellm_local_model_target", gate_only)
    async def call():
        async with gateway_client() as client:
            return await client.post("/v1/chat/completions", json={"model": MODEL, "messages": MESSAGES, "stream": True})
    response = asyncio.run(call())
    assert response.status_code == 200, response.text
    [forwarded] = fake.calls("chat")
    assert forwarded.json["stream_options"] == {"include_usage": True}
    assert b"usage" not in response.content and b"[DONE]" in response.content
