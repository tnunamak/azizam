"""The real pinned LiteLLM, in process, against a fake engine on a loopback port.

LiteLLM stands between the gateway and the engine, and it does not forward what the engine sends: with
``include_usage`` it writes its own last chunk, and for an engine that reports nothing it estimates. These
tests feed LiteLLM's serialized stream (as its proxy writes it) to the usage tap and compare the client's view
with a run where nobody asked for usage.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from gateway import receipt_telemetry
from tests.support.fake_upstream.loopback import LoopbackServer

TOTALS = {"prompt_tokens": 11, "completion_tokens": 5, "total_tokens": 16}


def _engine(reports_usage: bool) -> LoopbackServer:
    async def app(scope: dict, receive: Any, send: Any) -> None:
        raw = b""
        while True:
            message = await receive()
            raw += message.get("body", b"")
            if not message.get("more_body"):
                break
        body = json.loads(raw)
        chat = scope["path"].endswith("/chat/completions")
        asked = bool((body.get("stream_options") or {}).get("include_usage"))

        def chunk(text: str | None, finish: str | None, **extra: Any) -> bytes:
            choice = ({"index": 0, "delta": {"content": text} if text else {}, "finish_reason": finish} if chat
                      else {"index": 0, "text": text or "", "finish_reason": finish})
            event = {"id": "e1", "object": "chat.completion.chunk" if chat else "text_completion", "created": 1,
                     "model": "fk", "choices": [choice], **extra}
            return b"data: " + json.dumps(event).encode() + b"\n\n"

        out = [chunk("Hel", None), chunk("lo", None), chunk(None, "stop")]
        if reports_usage and asked:
            tail = {"id": "e1", "object": "chat.completion.chunk", "created": 1, "model": "fk", "choices": [], "usage": TOTALS}
            out.append(b"data: " + json.dumps(tail).encode() + b"\n\n")
        out.append(b"data: [DONE]\n\n")
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"text/event-stream")]})
        for part in out:
            await send({"type": "http.response.body", "body": part, "more_body": True})
        await send({"type": "http.response.body", "body": b"", "more_body": False})

    return LoopbackServer(app).start()


async def _litellm_stream(port: int, *, chat: bool, ask: bool) -> list[bytes]:
    """The stream LiteLLM's proxy would write for this request: one serialized chunk per event."""
    import litellm

    options = {"stream_options": {"include_usage": True}} if ask else {}
    common = dict(api_base=f"http://127.0.0.1:{port}/v1", api_key="fk", stream=True, num_retries=0, **options)
    if chat:
        stream = await litellm.acompletion(model="openai/fk", messages=[{"role": "user", "content": "hi"}], **common)
    else:
        stream = await litellm.atext_completion(model="text-completion-openai/fk", prompt="hi", **common)
    events = [b"data: " + chunk.model_dump_json(exclude_none=True, exclude_unset=True).encode() + b"\n\n" async for chunk in stream]
    return [*events, b"data: [DONE]\n\n"]


def _shape(events: list[bytes]) -> list[Any]:
    """What a client can tell apart: each event without the ids and times LiteLLM makes up."""
    out = []
    for event in events:
        text = event[len(b"data: "):].strip()
        if text == b"[DONE]":
            out.append("[DONE]")
            continue
        payload = json.loads(text)
        for volatile in ("id", "created", "system_fingerprint"):
            payload.pop(volatile, None)
        out.append(payload)
    return out


@pytest.mark.parametrize("chat", [True, False], ids=["chat", "completions"])
@pytest.mark.parametrize("reports_usage", [True, False], ids=["engine-reports", "engine-silent"])
def test_the_client_sees_the_same_stream_with_or_without_the_gateway_in_the_path(chat: bool, reports_usage: bool) -> None:
    from types import SimpleNamespace

    import proxy

    server = _engine(reports_usage)
    try:
        port = server.port
        plain = asyncio.run(_litellm_stream(port, chat=chat, ask=False))
        # what the gateway sends for a streamed request with no stream_options of its own
        request = SimpleNamespace(state=SimpleNamespace())
        body = {"stream": True, **({"messages": []} if chat else {"prompt": "hi"})}
        sent = proxy._with_usage_ask(request, "/v1/chat/completions" if chat else "/v1/completions", body)
        through = asyncio.run(_litellm_stream(port, chat=chat, ask=bool(sent.get("stream_options"))))
    finally:
        server.stop()
    if chat:
        # the gateway's ask is sent and hidden: the app's stream is the stream it would have had without the ask
        assert sent["stream_options"] == {"include_usage": True} and request.state.usage_asked_by_gateway is True
        tap = receipt_telemetry.UsageTap(hide=True)
        seen = [event for event in ([tap.feed(event) for event in through] + [tap.flush()]) if event]
        assert _shape(seen) == _shape(plain)
    else:
        # /v1/completions is never asked (LiteLLM stamps all-zero usage on its chunks only when nobody asks), so the
        # gateway adds nothing and hides nothing: the app's stream is exactly what it was without the gateway.
        assert sent is body and not hasattr(request.state, "usage_asked_by_gateway")
        assert _shape(through) == _shape(plain)
