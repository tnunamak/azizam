"""Each request the web server starts has context variables of its own (gateway/fresh_context.py)."""
from __future__ import annotations

import asyncio
import contextvars

import pytest
import uvloop
from uvicorn.protocols.http.flow_control import FlowControl

import proxy
from gateway.fresh_context import FreshContext
from gateway.request_source import RequestSourceMiddleware, current_gateway_ui
from tests.test_litellm_cancellation_boundary import _free_port, _serve

LEFT = contextvars.ContextVar("left", default="nothing")


@pytest.mark.parametrize("loop_factory", [asyncio.new_event_loop, uvloop.new_event_loop], ids=["asyncio", "uvloop"])
def test_the_next_request_on_a_connection_finds_nothing_of_the_one_before(monkeypatch, loop_factory):
    seen: list[tuple[bool, str]] = []

    async def scenario() -> None:
        next_is_in = asyncio.Event()
        pause_reading = FlowControl.pause_reading

        def pause(self) -> None:  # the server stops reading when a request comes in before the last one is closed
            pause_reading(self)
            next_is_in.set()

        monkeypatch.setattr(FlowControl, "pause_reading", pause)

        async def app(scope, receive, send):
            seen.append((current_gateway_ui(), LEFT.get()))
            LEFT.set("the first request")
            await send({"type": "http.response.start", "status": 200, "headers": [(b"content-length", b"2")]})
            await send({"type": "http.response.body", "body": b"ok", "more_body": True})
            if len(seen) == 1:
                await next_is_in.wait()
            await send({"type": "http.response.body"})

        LEFT.set("set at startup")
        port = _free_port()
        async with asyncio.timeout(60), _serve(FreshContext(RequestSourceMiddleware(app)), port):
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            for page in (f"referer: http://127.0.0.1:{port}/try/\r\n", ""):
                writer.write(f"GET / HTTP/1.1\r\nhost: 127.0.0.1:{port}\r\n{page}\r\n".encode())
                assert (await reader.readuntil(b"\r\n\r\n")).startswith(b"HTTP/1.1 200")
                assert await reader.readexactly(2) == b"ok", "the client has the answer while the app still runs"
            writer.close()

    with asyncio.Runner(loop_factory=loop_factory) as runner:
        runner.run(scenario())
    assert seen == [(True, "set at startup"), (False, "set at startup")]


@pytest.mark.parametrize("kind, found", [("http", "at startup"), ("websocket", "at startup"), ("lifespan", "the caller")])
def test_requests_and_sockets_get_the_startup_context_and_the_lifespan_passes_through(kind, found):
    async def scenario() -> None:
        LEFT.set("at startup")
        calls: list[tuple] = []

        async def app(*call):
            calls.append((LEFT.get(), *call))

        wrapped = FreshContext(app)
        LEFT.set("the caller")
        scope, receive, send = {"type": kind}, object(), object()
        await wrapped(scope, receive, send)
        assert calls == [(found, scope, receive, send)]

    asyncio.run(scenario())


def test_an_exception_of_the_app_reaches_the_server():
    error = ValueError("the app failed")

    async def app(scope, receive, send):
        raise error

    with pytest.raises(ValueError) as raised:
        asyncio.run(FreshContext(app)({"type": "http"}, None, None))
    assert raised.value is error


def test_a_request_the_server_cancels_ends_its_clean_up_first():
    steps: list[str] = []

    async def scenario() -> None:
        started = asyncio.Event()

        async def app(scope, receive, send):
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError as cancelled:
                await asyncio.sleep(0)
                steps.append(f"cleaned up after: {cancelled}")
                raise

        request = asyncio.create_task(FreshContext(app)({"type": "http"}, None, None))
        await started.wait()
        request.cancel("the server stops")
        with pytest.raises(asyncio.CancelledError):
            await request
        steps.append("the server goes on")

    asyncio.run(scenario())
    assert steps == ["cleaned up after: the server stops", "the server goes on"]


def test_the_gateway_is_served_through_it():
    assert isinstance(proxy.server_app, FreshContext) and proxy.server_app.app is proxy.app
