"""What people and programs read while the owner keeps an engine out of use: what is paused, why, until when, what still works."""
from __future__ import annotations

import asyncio
import json
import time

import httpx
import pytest

import proxy
from gateway import engine_modes, pause_words, request_history_capture, request_source
from tests.support.access import identity, plan_for

NOW = time.mktime((2026, 12, 24, 14, 0, 0, 0, 0, -1))


@pytest.fixture
def two_o_clock(monkeypatch):
    monkeypatch.setattr(pause_words.time, "time", lambda: NOW)


@pytest.mark.parametrize("kinds, start", [
    (["chat"], "Chat is paused"), (["image"], "Pictures are paused"), (["speech", "video"], "Video and speech are paused"),
    (["video", "chat", "image"], "Chat, pictures and video are paused"), (["mesh"], "3D models are paused"),
    (["speech", "music", "video", "chat", "image"], "Chat, pictures, video and more are paused"), ([], "This is paused")])
def test_the_paused_work_is_named_in_natural_words(two_o_clock, kinds, start):
    assert pause_words.paused(kinds, reason="the card is busy.", since=NOW - 60, ends_at=NOW + 3600) == (
        f"{start} until about 3:00 PM: the card is busy.")


def test_the_date_is_said_when_it_is_not_today_and_a_passed_end_is_no_promise(two_o_clock):
    day = 24 * 3600
    assert pause_words.paused(["chat"], reason="moving house", since=NOW - day, ends_at=NOW + day) == (
        "Chat is paused until about December 25, 2:00 PM: moving house.")
    assert pause_words.paused(["chat"], reason="moving house", since=NOW - day) == (
        "Chat has been paused since December 23, 2:00 PM: moving house. No end time is set.")
    late = pause_words.paused(["image"], reason="moving house", since=NOW - 7200, ends_at=NOW - 60)
    assert late == "Pictures have been paused since 12:00 PM: moving house. It was planned to end by 1:59 PM."
    assert pause_words.resumes_at(NOW - 60) is None and pause_words.resumes_at(None) is None


@pytest.mark.parametrize("kinds, sentence", [
    ([], ""), (["unheard-of"], ""), (["video"], "Video still works."), (["image"], "Pictures still work."),
    (["speech", "image"], "Pictures and speech still work."),
    (["speech", "video", "image"], "Pictures, video and speech still work.")])
def test_what_still_works_is_named_and_nothing_is_said_when_nothing_is_known(kinds, sentence):
    assert pause_words.still_work(kinds) == sentence


def test_an_engines_words_become_the_kinds_people_know():
    assert pause_words.kinds_of(["completions", "chat", "vision"]) == ("chat",)
    assert pause_words.kinds_of(["videos", "images"]) == ("image", "video")
    assert pause_words.kinds_of([]) == ()


ENGINES = {"talker": ["chat"], "painter": ["images"], "filmer": ["videos"], "voice": ["speech"]}


@pytest.fixture
def paused_chat(monkeypatch):
    """Chat is paused for two hours. Pictures and speech are up, and the video engine is down."""
    rows = {name: {"id": name, "enabled": True, "capabilities": words, "host": "127.0.0.1", "port": 9}
            for name, words in ENGINES.items()}
    monkeypatch.setitem(proxy.config, "backends", rows)
    mode = engine_modes.Running("m", "Training", "Reserved for training", ("talker",), "run-1", int(time.time()) - 60,
                                int(time.time()) + 7200, {"talker": ("chat",)})
    monkeypatch.setattr(proxy.CURRENT_MODE, "get", lambda: mode)
    monkeypatch.setattr(proxy.CURRENT_MODE, "known", lambda: mode)
    monkeypatch.setattr(proxy.ADMIN_STORE, "operator_overrides", lambda: {})
    evidence = {name: {"status": "down" if name == "filmer" else "up", "source": "status_probe"} for name in ENGINES}
    monkeypatch.setattr(proxy.status_endpoint, "latest_payload", lambda: {"_availability_evidence": evidence})
    return mode


def refusal(caller, make) -> tuple[dict, dict]:
    """The refusal ``make`` builds inside one real request of ``caller``."""
    async def app(scope, receive, send):
        setattr(proxy.Request(scope).state, request_history_capture.IDENTITY_STATE_KEY, proxy.AuthContext(caller))
        await make()(scope, receive, send)

    async def call():
        transport = httpx.ASGITransport(app=request_source.RequestSourceMiddleware(app))
        async with httpx.AsyncClient(transport=transport, base_url="http://gateway.test") as client:
            return await client.get("/")
    response = asyncio.run(call())
    assert response.status_code == 503
    return response.json()["error"], dict(response.headers)


@pytest.mark.parametrize("make", [
    lambda: proxy._chat_off_response("talker", code="backend_unavailable", message="x"),
    lambda: proxy._service_availability_response("talker")], ids=["chat", "service"])
def test_a_refusal_says_until_when_and_what_this_caller_can_still_use(paused_chat, make):
    error, headers = refusal(identity(plan_for("all")), make)
    assert error["message"] == f"{paused_chat.sentence} Pictures and speech still work."
    assert error["resumes_at"] == pause_words.resumes_at(paused_chat.ends_at) and headers["retry-after"] == "3600"
    assert (error["code"], error["reason"]) == ("backend_unavailable", "service_maintenance")
    fewer, _ = refusal(identity(plan_for("talk", caps=("chat", "speech"))), make)
    assert fewer["message"].endswith(" Speech still works.")
    none, _ = refusal(identity(plan_for("chat-only", caps=("chat",))), make)
    assert none["message"] == paused_chat.sentence


def test_an_engine_that_must_be_started_is_not_promised_to_a_plan_that_starts_nothing(paused_chat, monkeypatch):
    monkeypatch.setitem(proxy.config, "backends", {**proxy.config["backends"], "voice": {
        **proxy.config["backends"]["voice"], "gateway_lifecycle": True}})
    monkeypatch.setattr(proxy.status_endpoint, "latest_payload", lambda: {
        "_availability_evidence": {"voice": {"status": "stopped", "source": "lifecycle"}}})
    answers = [refusal(identity(plan_for("p", load=load)), lambda: proxy._service_availability_response("talker"))[0]["message"]
               for load in (True, False)]
    assert answers == [f"{paused_chat.sentence} Speech still works.", paused_chat.sentence]


def test_without_a_request_or_a_fresh_reading_nothing_is_promised(paused_chat, monkeypatch):
    assert proxy._still_works() == ""
    monkeypatch.setattr(proxy.status_endpoint, "latest_payload", lambda: {})
    assert refusal(identity(plan_for("all")), lambda: proxy._service_availability_response("talker"))[0]["message"] == paused_chat.sentence


@pytest.mark.parametrize("state, words", [("maintenance", "out of use for now"), ("disabled", "turned off")])
def test_an_ordinary_mark_gives_a_plain_sentence(monkeypatch, state, words):
    monkeypatch.setattr(proxy, "_operator_service_availability_overrides", lambda: {"voice": {"state": state, "reason": "a note"}})
    response = proxy._service_availability_response("voice", service_label="Speech")
    error = json.loads(bytes(response.body))["error"]
    assert error["message"] == f"Speech is {words}." and "resumes_at" not in error
