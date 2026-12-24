"""A caller that has a whole reply and then reads its History finds the request there.

The record is written on the writer thread after the reply's last byte has gone out, so no reply waits for its own
write. A History read waits instead, briefly, for the replies that had ended when it began."""
from __future__ import annotations

import asyncio
import threading
import time

import httpx
import pytest

from tests.support import gateway as gateway_support
from tests.support.fake_upstream import fake_upstreams  # noqa: F401 - fixture
from tests.support.fake_upstream.transport import StreamingASGITransport
from tests.test_request_history_capture import _kept_rows, chat_gateway  # noqa: F401 - fixture

import proxy
from gateway import request_history_capture


@pytest.fixture(autouse=True)
def _own_pending_replies(monkeypatch):
    """Each test sees only the replies it makes, not one another test left unsettled."""
    monkeypatch.setattr(request_history_capture, "_UNWRITTEN", {})


def _chat(app):
    async def call():
        transport = StreamingASGITransport(app, client=("127.0.0.1", 40000))
        headers = {"authorization": f"Bearer {gateway_support._APP_KEY['key']}"}
        async with httpx.AsyncClient(transport=transport, base_url="http://gateway.test", headers=headers) as client:
            return await client.post("/v1/chat/completions", json={
                "model": "garage-chat", "messages": [{"role": "user", "content": "hi"}]})
    return asyncio.run(call())


def test_a_history_read_begun_at_the_last_byte_sees_the_request_though_its_write_is_queued(chat_gateway):
    _, media, _ = chat_gateway
    writer_free = threading.Event()
    request_history_capture.WRITER.submit(writer_free.wait, 10)  # the write queues behind this
    seen: list[int] = []
    readers: list[threading.Thread] = []

    def read_history():
        request_history_capture.wait_for_ended_replies(timeout=10)
        seen.append(len(_kept_rows(media)))

    async def tap(scope, receive, send):
        async def watched(message):
            await send(message)
            if message["type"] == "http.response.body" and not message.get("more_body", False):
                # The caller has the whole reply; its record cannot be written yet.
                readers.append(threading.Thread(target=read_history))
                readers[-1].start()
                threading.Timer(0.3, writer_free.set).start()
        await proxy.app(scope, receive, watched)

    try:
        assert _chat(tap).status_code == 200
    finally:
        writer_free.set()
    readers[0].join(10)
    assert seen == [1]


def test_a_history_read_with_no_write_outstanding_does_not_wait(chat_gateway):
    _chat(proxy.app)
    started = time.monotonic()
    request_history_capture.wait_for_ended_replies(timeout=60)
    assert time.monotonic() - started < 10


def test_the_history_reads_wait_for_ended_replies(chat_gateway, monkeypatch):
    _chat(proxy.app)  # the fixture's upstream expects one chat
    calls = []
    monkeypatch.setattr(request_history_capture, "wait_for_ended_replies", lambda *a, **k: calls.append(1))

    async def call():
        transport = StreamingASGITransport(proxy.app, client=("127.0.0.1", 40000))
        headers = {"authorization": f"Bearer {gateway_support._APP_KEY['key']}"}
        async with httpx.AsyncClient(transport=transport, base_url="http://gateway.test", headers=headers) as client:
            for method, path in (("GET", "/gateway/v1/requests"), ("GET", "/gateway/v1/requests/req_none"),
                                 ("DELETE", "/gateway/v1/requests")):
                await client.request(method, path)
    asyncio.run(call())
    assert len(calls) == 3


def test_a_reply_that_is_never_settled_stops_delaying_reads_once_its_wait_has_passed():
    request_history_capture._reply_ended(1)  # a capture driven outside the middleware: no write ever settles it
    time.sleep(1.1)
    started = time.monotonic()
    request_history_capture.wait_for_ended_replies(timeout=1.0)
    assert time.monotonic() - started < 0.8


def test_a_read_waits_no_longer_than_its_timeout_after_the_reply_ended():
    ended = time.monotonic()
    request_history_capture._reply_ended(1)
    time.sleep(1.0)
    asked = time.monotonic()
    request_history_capture.wait_for_ended_replies(timeout=2.0)
    done = time.monotonic()
    assert done - ended >= 1.9 or asked - ended >= 2.0
    assert done - asked < 1.8  # a wait counted from the read would take 2 s
