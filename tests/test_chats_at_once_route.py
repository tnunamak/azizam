"""``config.concurrency_limit`` on a service record: how many chats the gateway sends to a local engine at once.

A fake engine behind the gateway's own hop. The saved record is read for each chat, so a test changes the number by
changing the record."""
from __future__ import annotations

import asyncio
import gc
import json
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

import proxy
from gateway.swap_drain import SwapDrain, SwapDrainSettings
from tests.test_litellm_internal_lifecycle_route import _local_chat_request

URL = "http://engine.test:8080/v1/chat/completions"
GUARD_S = 10
FIRST, SECOND = b"data: first\n\n", b"data: second\n\n"


async def _settle() -> None:
    """Let everything go as far as it can. A chat does one step in a thread; ``_run`` gives the loop one thread, so an
    empty step ends only after every step asked for before it."""
    for _ in range(5):
        await asyncio.to_thread(int)
        for _ in range(10):
            await asyncio.sleep(0)


class _Engine:
    """Answers each chat when the test says so. ``running`` holds the chats it is answering."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.limits: dict[str, Any] = {}
        self.drain = SwapDrain()
        self.reached: list[str] = []
        self.running: set[str] = set()
        self.most = 0
        self.fail: set[str] = set()
        self.closed: list[str] = []
        self._done: dict[str, asyncio.Event] = {}

        async def leased(backend, activation):
            return True, self.drain.lease(backend)

        async def send(request, *, cancellation_token=None):
            body = json.loads(request.body)
            name = body["request_id"]
            self.reached.append(name)
            if cancellation_token is not None and cancellation_token.cancelled:
                raise proxy.ClientDisconnectedBeforeHeaders()
            if name in self.fail:
                raise httpx.ConnectError("refused")
            self.running.add(name)
            self.most = max(self.most, len(self.running))
            return SimpleNamespace(aclose=_nothing), _Answer(self, name)

        for name, value in {
            "_is_internal_litellm_lifecycle_request": lambda request: True,
            "inner_hop_backend_hosts": lambda: {"local": "http://engine.test:8080", "other": "http://engine.test:8080"},
            "_service_availability_response": lambda *a, **k: None,
            "_backend_serves_inner_endpoint": lambda *a: True,
            "_litellm_local_activation_target": lambda backend, model: proxy.LocalModelActivation(backend=backend, model="m.gguf"),
            "_ensure_target_leased": leased,
            "_inference_connection": lambda *a, **k: SimpleNamespace(url=URL, headers={}, read_timeout=30),
            "_dispatch_admission_response": lambda *a, **k: None,
            "send_llm_execution_request": send,
            "_record_internal_hop_receipt": lambda **k: None,
            "_internal_llm_request_locks": {},
        }.items():
            monkeypatch.setattr(proxy, name, value)
        monkeypatch.setattr(proxy.ADMIN_STORE, "get_service_registry", lambda: {
            "services": {name: {"config": {"concurrency_limit": limit}} for name, limit in self.limits.items()}})

    def done(self, name: str) -> asyncio.Event:
        return self._done.setdefault(name, asyncio.Event())

    def chat(self, name: str, *, backend: str = "local", stream: bool = False, **extra: Any) -> asyncio.Task:
        """One chat from start to end; the result is the bytes the caller got, or the status of a failure."""

        async def run():
            response = await self.open(name, backend=backend, stream=stream, **extra)
            if stream and response.status_code == 200:
                return b"".join([chunk async for chunk in response.body_iterator])
            return response.body if response.status_code == 200 else response.status_code

        return asyncio.create_task(run())

    async def open(self, name: str, *, backend: str = "local", stream: bool = True, **extra: Any):
        return await proxy.internal_litellm_local_chat_completions(
            backend, _local_chat_request(backend, {"model": "m.gguf", "request_id": name, "stream": stream, **extra}))

    def idle(self) -> bool:
        turns = proxy._internal_llm_request_lock(proxy._internal_llm_request_key("local", URL))
        return not self.running and not turns.locked() and self.drain.in_flight("local") == 0


async def _nothing() -> None:
    return None


class _Answer:
    status_code = 200
    headers = {"content-type": "application/json"}

    def __init__(self, engine: _Engine, name: str) -> None:
        self.engine, self.name = engine, name

    async def aread(self) -> bytes:
        await self.engine.done(self.name).wait()
        return self.name.encode()

    async def aiter_bytes(self):
        yield FIRST  # whole events, as an engine sends them: the gateway holds back an event that has not ended
        yield SECOND  # the gateway reads one piece ahead
        await self.engine.done(self.name).wait()
        yield self.name.encode()

    async def aclose(self) -> None:
        self.engine.running.discard(self.name)
        self.engine.closed.append(self.name)


@pytest.fixture
def engine(monkeypatch):
    return _Engine(monkeypatch)


def _run(test) -> None:
    async def guarded():
        asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(1))
        await asyncio.wait_for(test, GUARD_S)

    asyncio.run(guarded())


def test_with_two_a_short_chat_answers_while_a_long_stream_runs_and_a_third_waits_in_order(engine):
    async def test():
        engine.limits["local"] = 2
        long = engine.chat("long", stream=True)
        await _settle()
        short = engine.chat("short")
        await _settle()
        third, fourth = engine.chat("third"), engine.chat("fourth")
        await _settle()
        assert engine.reached == ["long", "short"]
        engine.done("short").set()
        assert await short == b"short"
        assert not long.done()
        await _settle()
        assert engine.reached == ["long", "short", "third"]
        for name in ("third", "fourth", "long"):
            engine.done(name).set()
        assert await asyncio.gather(third, fourth, long) == [b"third", b"fourth", FIRST + SECOND + b"long"]
        assert engine.reached == ["long", "short", "third", "fourth"] and engine.most == 2 and engine.idle()

    _run(test())


@pytest.mark.parametrize("number", [None, 1])
def test_with_one_or_no_number_chats_go_one_at_a_time_in_order(engine, number):
    async def test():
        if number is not None:
            engine.limits["local"] = number
        chats = [engine.chat(name, stream=name == "a") for name in "abc"]
        for at, name in enumerate("abc"):
            await _settle()
            assert engine.reached == list("abc")[:at + 1] and engine.running == {name}
            engine.done(name).set()
            await chats[at]
        assert engine.most == 1 and engine.idle()

    _run(test())


def test_a_chat_with_an_adapter_never_runs_beside_a_plain_one(engine):
    async def test():
        engine.limits["local"] = 2
        chats = [engine.chat("plain"), engine.chat("jam-1", lora="jam:1"), engine.chat("jam-2", lora="jam:1"), engine.chat("plain-2")]
        await _settle()
        assert engine.running == {"plain"}
        engine.done("plain").set()
        await _settle()
        assert engine.running == {"jam-1", "jam-2"}, "chats with the same adapter share the engine"
        engine.done("jam-1").set()
        await _settle()
        assert engine.running == {"jam-2"}
        engine.done("jam-2").set()
        engine.done("plain-2").set()
        await asyncio.gather(*chats)
        assert engine.idle()

    _run(test())


def test_a_second_record_at_the_same_address_without_a_number_has_the_engine_to_itself(engine):
    async def test():
        engine.limits["local"] = 2
        chats = [engine.chat("a"), engine.chat("alone", backend="other"), engine.chat("b"), engine.chat("c")]
        for running in ({"a"}, {"alone"}, {"b", "c"}):
            await _settle()
            assert engine.running == running
            for name in running:
                engine.done(name).set()
        await asyncio.gather(*chats)
        assert engine.idle()

    _run(test())


def test_a_waiting_chat_that_is_cancelled_takes_no_place(engine):
    async def test():
        engine.limits["local"] = 2
        chats = [engine.chat(name) for name in ("a", "b", "gone", "c")]
        await _settle()
        chats[2].cancel()
        await _settle()
        engine.done("a").set()
        await _settle()
        assert engine.running == {"b", "c"} and "gone" not in engine.reached
        engine.done("b").set()
        engine.done("c").set()
        await asyncio.gather(*chats, return_exceptions=True)
        assert chats[2].cancelled() and engine.idle()

    _run(test())


@pytest.mark.parametrize("ending", ["engine fails", "caller leaves", "stream dropped unread", "stream dropped halfway"])
def test_each_early_end_gives_exactly_one_place_back(engine, ending):
    async def test():
        engine.limits["local"] = 2
        stays = engine.chat("stays")
        await _settle()
        if ending == "engine fails":
            engine.fail.add("ends")
            assert await engine.chat("ends") == 503
        elif ending == "caller leaves":
            ends = engine.chat("ends", stream=True)
            await _settle()
            ends.cancel()
            await asyncio.gather(ends, return_exceptions=True)
        else:
            response = await engine.open("ends")
            if ending == "stream dropped halfway":
                assert await anext(response.body_iterator) == FIRST
            del response
            gc.collect()
        await _settle()
        chats = [engine.chat("next"), engine.chat("one too many")]
        await _settle()
        assert engine.reached == ["stays", "ends", "next"], "one place came back, not none and not two"
        for name in ("stays", "next", "one too many"):
            engine.done(name).set()
        await asyncio.gather(stays, *chats)
        turns = proxy._internal_llm_request_lock(proxy._internal_llm_request_key("local", URL))
        assert not turns.locked() and engine.drain.in_flight("local") == 0

    _run(test())


def test_a_model_change_waits_for_both_running_chats(engine):
    async def test():
        engine.limits["local"] = 2
        chats = [engine.chat("a", stream=True), engine.chat("b")]
        await _settle()
        assert engine.running == {"a", "b"}
        swap = asyncio.create_task(engine.drain.clear_for_swap("local", SwapDrainSettings(enabled=True, timeout_s=GUARD_S)))
        engine.done("b").set()
        await _settle()
        assert not swap.done()
        engine.done("a").set()
        await asyncio.gather(*chats, swap)
        assert engine.idle()

    _run(test())


def test_the_number_can_change_while_chats_run(engine):
    async def test():
        engine.limits["local"] = 2
        chats = [engine.chat("a"), engine.chat("b")]
        await _settle()
        assert engine.running == {"a", "b"}
        engine.limits["local"] = 1
        chats += [engine.chat("c"), engine.chat("d")]
        await _settle()
        assert engine.running == {"a", "b"}, "a lower number ends no running chat"
        engine.done("a").set()
        await _settle()
        assert engine.running == {"b"}
        engine.done("b").set()
        await _settle()
        assert engine.running == {"c"}
        engine.limits["local"] = 3
        chats.append(engine.chat("e"))
        await _settle()
        assert engine.running == {"c", "d", "e"}, "a higher number counts from the next chat on"
        for name in "cde":
            engine.done(name).set()
        await asyncio.gather(*chats)
        assert engine.idle()

    _run(test())
