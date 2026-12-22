"""A caller of a chat engine that is off reads since when, and is asked to wait longer the longer it is off."""
from __future__ import annotations

import asyncio
import json
import time
from typing import Any, cast

import pytest

import proxy
from gateway import engine_absence
from tests.support.config_snapshot import derived_patch


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    monkeypatch.setattr(engine_absence, "_since", {})
    monkeypatch.setattr(engine_absence, "_seen", set())


@pytest.mark.parametrize("off_for, wait, words", [
    (0, 30, "30 seconds"), (100, 50, "50 seconds"), (600, 300, "5 minutes"), (9 * 3600, 900, "15 minutes")])
def test_the_wait_grows_with_the_time_the_engine_is_off_and_has_an_end(monkeypatch, off_for, wait, words):
    now = time.mktime((2026, 12, 20, 21, 4, 0, 0, 0, -1))
    monkeypatch.setattr(engine_absence.time, "time", lambda: now)
    engine_absence.unanswered("chat")
    monkeypatch.setattr(engine_absence.time, "time", lambda: now + off_for)
    engine_absence.unanswered("chat")  # asked again: the first time counts
    off = engine_absence.chat_off("chat")
    since = "December 20, 9:04 PM" if off_for > 3 * 3600 else "9:04 PM"
    assert off == (f"Local chat has been off since at least {since}. It may be paused while another job uses the graphics "
                   f"card. Try again in about {words}.", wait, int(now))
    engine_absence.answered("chat")
    assert engine_absence.chat_off("chat") is None and engine_absence.chat_off() is None


@pytest.mark.parametrize("worked, looks, since", [
    (["chat"], [("unused", 1000), ("chat", 5000)], 5000),   # chat stopped long after the unused one was first asked
    (["chat"], [("chat", 5000), ("unused", 8000)], 5000),
    ([], [("chat", 5000), ("unused", 8000)], 5000),         # a restart during the pause: none has worked yet
    (["chat", "second"], [("chat", 5000), ("second", 9000)], 9000)])
def test_an_engine_that_is_never_used_does_not_move_the_time(monkeypatch, worked, looks, since):
    for engine_id in worked:
        engine_absence.answered(engine_id)
    for engine_id, at in looks:
        monkeypatch.setattr(engine_absence.time, "time", lambda at=at: float(at))
        engine_absence.unanswered(engine_id)
    engines = [engine_id for engine_id, _ in looks]
    assert engine_absence.chat_off(*engines).since == engine_absence.chat_off(*reversed(engines)).since == since
    assert engine_absence.chat_off("other") is None


@pytest.mark.parametrize("error, status", [
    ({"off_since": 1000}, 502), ({"off_since": "1000"}, 503), ({"off_since": True}, 503), ({"off_since": 10**12}, 503),
    ({"off_since": -5}, 503), ({}, 503), ("off_since", 503), (None, 503)])
def test_only_a_past_time_in_a_503_is_read_from_a_reply(error, status):
    assert engine_absence.off_in_reply(error, status) is None
    assert engine_absence.off_in_reply({"off_since": 1000}, 503).since == 1000


def test_a_health_check_starts_and_ends_it_and_the_loaded_model_route_says_it(monkeypatch):
    state = {"status": "unavailable"}

    async def fact(_service_id):
        return state

    monkeypatch.setattr(proxy, "_service_resource_runtime_fact", fact)
    monkeypatch.setattr(proxy, "_llm_backend_candidates", lambda: ["chat"])
    with derived_patch("LLM_BACKEND_HOSTS", {"chat": "http://127.0.0.1:59001"}):
        _target, refusal = asyncio.run(proxy._current_loaded_llm_target(cast(Any, object())))
    error = json.loads(refusal.body)["error"]
    assert (refusal.status_code, refusal.headers["retry-after"], error["code"]) == (503, "30", "current_model_unavailable")
    assert error["message"].startswith("Local chat has been off since at least ")
    state["status"] = "available"
    assert asyncio.run(proxy.check_service_health("chat")) is True
    assert engine_absence.chat_off("chat") is None
