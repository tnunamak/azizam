"""After the owner is told that a change is in use, the next request on a kept-open connection uses it.

A real web server serves the real gateway here, because the fault was in how the server starts a request: it can start
one in the context of an earlier request on the same connection (docs/design/CONFIG_HOMES.md, 5.2). The two orders that
do this are forced with events: the server is told to wait, never the test.
"""
from __future__ import annotations

import asyncio
import json

import pytest
import uvloop
from uvicorn.protocols.http.flow_control import FlowControl

import proxy
from gateway.decisions_api import DecisionDispatchResult
from tests.support import gateway as support
from tests.support.config_snapshot import publish_config
from tests.test_litellm_cancellation_boundary import _free_port, _serve

QUESTION = json.dumps({
    "model": "decide", "state": "Hello", "questions": {"q": {"type": "noul", "instructions": "Greeting?"}},
}).encode()
ANSWER = {"model": "small-v1", "usage": {}, "answers": {"q": {"type": "noul", "noul": 1.0}}}
ALIASES = {"decisions": {"engines": {"small": {"service": "small", "model": "small-v1"}}, "stable": {"decide": ["small"]}}}
SMALL = {"host": "127.0.0.1", "port": 9, "enabled": True}


class _Connection:
    """One kept-open connection of an ordinary client: it reads an answer to its end, then asks again."""

    async def open(self, port: int) -> None:
        self.reader, self.writer = await asyncio.open_connection("127.0.0.1", port)

    def ask(self, body: bytes = QUESTION) -> None:
        head = (f"POST /v1/systemone HTTP/1.1\r\nhost: 127.0.0.1\r\nauthorization: Bearer {support._APP_KEY['key']}\r\n"
                f"content-type: application/json\r\ncontent-length: {len(body)}\r\n\r\n")
        self.writer.write(head.encode() + body)

    async def answer(self) -> tuple[int, dict]:
        head = (await self.reader.readuntil(b"\r\n\r\n")).decode().lower()
        length = int(head.split("content-length:")[1].split("\r\n")[0])
        return int(head.split()[1]), json.loads(await self.reader.readexactly(length))


@pytest.mark.parametrize("loop_factory, order", [
    (asyncio.new_event_loop, "asked before the response was closed"),
    (uvloop.new_event_loop, "asked before the response was closed"),
    (asyncio.new_event_loop, "asked after a large upload"),
], ids=["next-request-asyncio", "next-request-uvloop", "upload-asyncio"])
def test_a_model_that_was_just_added_answers_on_a_connection_that_was_open_before(monkeypatch, tmp_path, loop_factory, order):
    support.use_admin_db(monkeypatch, tmp_path)
    upload = order == "asked after a large upload"

    async def answered(auth, profile, body, deadline, attempts, resolved):
        return DecisionDispatchResult(ANSWER, backend=resolved.service)

    # The engine itself is not the subject: the route, its access check and the choice of the engine are the real ones.
    monkeypatch.setattr(proxy.DECISION_RUNTIME, "_dispatch_before_deadline", answered)
    without = {**proxy.config, "backends": {}, "model_aliases": ALIASES}
    publish_config(monkeypatch, without)

    async def scenario() -> None:
        stopped_reading, close_response, closed = asyncio.Event(), asyncio.Event(), asyncio.Event()
        pause_reading = FlowControl.pause_reading

        def pause(self) -> None:
            pause_reading(self)
            stopped_reading.set()

        monkeypatch.setattr(FlowControl, "pause_reading", pause)
        requests = 0

        async def server_app(scope, receive, send):
            nonlocal requests
            requests += 1
            if requests > 1:
                return await proxy.app(scope, receive, send)
            if upload:
                await stopped_reading.wait()  # the server has stopped reading; the gateway makes it go on
                await proxy.app(scope, receive, send)
                closed.set()
                return

            async def slow_to_close(message) -> None:
                if message["type"] == "http.response.body" and not message.get("more_body"):
                    assert not message.get("body"), "the client has the whole answer before the response is closed"
                    await close_response.wait()
                await send(message)

            await proxy.app(scope, receive, slow_to_close)

        port, client = _free_port(), _Connection()
        async with asyncio.timeout(60), _serve(server_app, port):
            await client.open(port)
            client.ask(QUESTION + b" " * 200_000 if upload else QUESTION)
            status, refused = await client.answer()
            assert (status, refused["error"]["code"]) == (503, "model_not_deployed"), refused
            if upload:
                await closed.wait()

            publish_config(monkeypatch, {**without, "backends": {"small": SMALL}})  # saved, and the owner is told

            client.ask()
            if not upload:
                await stopped_reading.wait()  # the request is in; the response before it is still open
                close_response.set()
            answers = [await client.answer()]
            client.ask()
            answers.append(await client.answer())
            client.writer.close()
        assert [status for status, _body in answers] == [200, 200], answers

    with asyncio.Runner(loop_factory=loop_factory) as runner:
        runner.run(scenario())
