"""The gateway ends an assistant's repeats of a failing tool call inside one answer (gateway/failed_turns.py)."""

from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest

from gateway import client_errors, engine_unavailable, failed_turns, mcp_server, request_source
from gateway.failed_turns import FailedTurns
from tests.test_mcp_server import CATALOG, _build_env, _entry, call

DEAD = {"error_code": engine_unavailable.CODE, "error_category": "upstream", "retryable": True}
BROKE = {"error_code": "upstream_error", "error_category": "upstream", "retryable": False}
REFUSED = {"error_code": "policy_denied", "error_category": "authorization", "retryable": False}

VIDEO = next(entry for entry in CATALOG if entry["short_id"] == "ltx")
EDIT = next(entry for entry in CATALOG if entry["short_id"] == "qwen-edit")
OTHER_VIDEO = {**VIDEO, **{key: _entry("other", "video.generate")[key] for key in ("id", "short_id", "aliases")}}
OTHER_KIND = {**OTHER_VIDEO, "id": "video.edit.redo", "short_id": "redo", "intent": "video.edit"}
ENGINES = {"ltx": ["graph"], "other": ["graph"], "redo": ["graph"], "qwen-edit": ["graph"]}


@pytest.fixture()
def chat():
    """One MCP client whose requests name the answer they belong to, over engines that fail as the test says."""
    clock = SimpleNamespace(now=1000.0)
    env = _build_env([{**entry, "engines": ENGINES[entry["short_id"]]} for entry in (VIDEO, OTHER_VIDEO, OTHER_KIND, EDIT)],
                     turn=lambda request, _auth: request.headers.get("x-turn"),
                     failed_turns=FailedTurns(now=lambda: clock.now))
    env.clock, env.job, env.n = clock, {"status": "failed", "error": {"message": "It broke."}, **BROKE}, 0

    def submit(_kwargs):
        env.n += 1
        env.core.polls[f"/v1/videos/video_{env.n}"] = [{"id": f"video_{env.n}", **env.job}]
        return httpx.Response(200, json={"id": f"video_{env.n}", "status": "queued"})

    env.core.routes[("POST", "/v1/videos")] = submit
    return env


def run(env, prompt="waves", target="ltx", turn="answer-1", **extra):
    headers = {"x-turn": turn} if turn else {}
    return call(env, "run", {"target": target, "inputs": {"prompt": prompt, **extra}}, headers=headers)


def test_a_dead_engine_answers_the_first_repeat_at_once_whatever_the_words_or_workflow(chat):
    chat.job.update(DEAD)
    first = run(chat)["structuredContent"]
    assert first["status"] == "failed" and first["next"] == mcp_server.AFTER_AN_UNREACHABLE_ENGINE
    for prompt, target in (("waves", "ltx"), ("calm waves", "ltx"), ("waves", "other"), ("waves", "redo")):
        again = run(chat, prompt, target)
        out = again["structuredContent"]
        assert again["isError"] and out["started"] is False and out["retryable"] is False
        assert out["error"] == mcp_server.NOT_STARTED + "It broke." and out["next"] == mcp_server.STOP_TRYING
        assert out["error_code"] == engine_unavailable.CODE
    assert chat.n == 1


def test_work_that_breaks_gets_one_more_try_and_no_third(chat):
    assert run(chat)["structuredContent"]["next"] == mcp_server.AFTER_A_FAILED_JOB
    assert run(chat, "calm waves", "other")["structuredContent"]["next"] == mcp_server.STOP_TRYING
    assert run(chat, "tiny waves")["structuredContent"]["started"] is False
    assert chat.n == 2
    assert "started" not in run(chat, "calm waves", "redo")["structuredContent"], "another kind of work still runs"


def test_a_new_message_always_runs(chat):
    chat.job.update(DEAD)
    run(chat)
    assert run(chat)["structuredContent"]["started"] is False
    assert "started" not in run(chat, turn="answer-2")["structuredContent"]
    assert chat.n == 2


def test_a_client_that_names_no_answer_is_never_stopped(chat):
    chat.job.update(DEAD)
    for _ in range(4):
        assert "started" not in run(chat, turn=None)["structuredContent"]
    assert chat.n == 4


@pytest.mark.parametrize("facts", [REFUSED, {"error_code": "bad", "error_category": "invalid_input"},
                                   {"error_code": "full", "error_category": "capacity"}])
def test_a_refusal_never_stops_the_next_try(chat, facts):
    chat.job.update({"error_code": None, "error_category": None, "retryable": None, **facts})
    for _ in range(4):
        assert "started" not in run(chat)["structuredContent"]
    assert chat.n == 4


def test_a_success_clears_what_failed_before(chat):
    broke = dict(chat.job)
    run(chat)
    chat.job = {"status": "completed"}
    run(chat)
    chat.job = broke
    run(chat)
    assert "started" not in run(chat)["structuredContent"]
    assert chat.n == 4


def test_after_a_quiet_time_one_try_runs_and_an_answered_repeat_starts_the_quiet_time_again(chat):
    chat.job.update(DEAD)
    run(chat)
    chat.clock.now += failed_turns.QUIET_S - 1
    assert run(chat)["structuredContent"]["started"] is False
    chat.clock.now += failed_turns.QUIET_S - 1
    assert run(chat)["structuredContent"]["started"] is False
    chat.clock.now += failed_turns.QUIET_S
    assert "started" not in run(chat)["structuredContent"], "the person may have answered a question in between"
    assert chat.n == 2


def test_a_failure_read_by_the_job_tool_counts_once_and_only_in_the_answer_that_started_it(chat):
    failed = dict(chat.job)
    chat.job = {"status": "in_progress"}
    started = [call(chat, "run", {"target": "ltx", "inputs": {"prompt": "waves"}, "wait_seconds": 0},
                    headers={"x-turn": "answer-1"})["structuredContent"]["job_id"] for _ in range(2)]
    for job_id in started:
        chat.core.polls[f"/v1/videos/{job_id}"] = [{"id": job_id, **failed}]
    chat.job = failed

    def read(job_id, turn):
        return call(chat, "job", {"job_id": job_id}, headers={"x-turn": turn})["structuredContent"]

    for _ in range(3):
        assert read(started[0], "answer-2")["status"] == "failed"
    assert "started" not in run(chat, turn="answer-2")["structuredContent"], "an older job's end is not this answer's try"
    for _ in range(3):
        assert read(started[0], "answer-1")["next"] == mcp_server.AFTER_A_FAILED_JOB
    assert read(started[1], "answer-1")["next"] == mcp_server.STOP_TRYING
    assert run(chat)["structuredContent"]["started"] is False


@pytest.mark.parametrize("status,code,real_tries", [(502, engine_unavailable.CODE, 1), (502, None, 2), (503, None, 4), (400, "bad", 4)])
def test_an_edit_that_answers_at_once_follows_the_same_rule(chat, status, code, real_tries):
    chat.core.routes[("POST", "/v1/images/edits")] = httpx.Response(status, json={"error": {"message": "No.", "code": code}})
    picture = "data:image/png;base64,iVBORw0KGgo="
    outs = [run(chat, f"evening {n}", "qwen-edit", source_image=picture)["structuredContent"] for n in range(4)]
    assert ["started" in out for out in outs] == [False] * real_tries + [True] * (4 - real_tries)
    assert len(chat.core.calls) == real_tries
    # The picture engine is dead; the video family has its own service and still runs.
    assert "started" not in run(chat)["structuredContent"]


def test_an_engine_out_of_memory_never_stops_a_smaller_try(chat):
    refused = client_errors.client_error(502, "upstream_out_of_memory", error_type="api_error", subject="Engine")
    chat.core.routes[("POST", "/v1/images/edits")] = httpx.Response(502, content=refused.body)
    chat.job["error_code"] = "upstream_out_of_memory"
    for n in range(4):
        picture = run(chat, f"evening {n}", "qwen-edit", source_image="data:image/png;base64,iVBORw0KGgo=")["structuredContent"]
        assert "started" not in picture and "out of memory" in picture["error"]
        assert "started" not in run(chat)["structuredContent"]
    assert chat.n == 4


def test_a_workflow_that_several_engines_can_run_is_never_stopped(chat, monkeypatch):
    monkeypatch.setitem(ENGINES, "ltx", ["graph", "spare"])
    env = _build_env([{**VIDEO, "engines": ENGINES["ltx"]}], turn=lambda request, _auth: request.headers.get("x-turn"))
    env.core.routes[("POST", "/v1/videos")] = httpx.Response(200, json={"id": "video_1", "status": "queued"})
    env.core.polls["/v1/videos/video_1"] = [{"id": "video_1", "status": "failed", "error": {"message": "no"}, **DEAD}]
    assert all("started" not in run(env)["structuredContent"] for _ in range(3))


def test_an_answered_repeat_is_not_noted_as_a_new_failure():
    noted = []

    async def report(*_args):
        return {}

    env = _build_env([{**VIDEO, "engines": ["graph"]}], turn=lambda request, _auth: "answer-1", problem_report=report,
                     note_failure=lambda _request, _auth, info: noted.append(info))
    env.core.routes[("POST", "/v1/videos")] = httpx.Response(200, json={"id": "video_1", "status": "queued"})
    env.core.polls["/v1/videos/video_1"] = [{"id": "video_1", "status": "failed", "error": {"message": "no"}, **DEAD}]
    assert "report_hint" in run(env)["structuredContent"]
    assert "report_hint" not in run(env)["structuredContent"]
    assert len(noted) == 1


def test_the_engines_of_a_workflow_are_shown_by_no_tool(chat):
    for arguments in ({}, {"target": "ltx"}, {"intent": "video.generate"}):
        assert "graph" not in str(call(chat, "capabilities", arguments))


def test_memory_is_bounded():
    turns = FailedTurns(now=lambda: 0.0)
    work = failed_turns.Work("video:graph", "video.generate")
    for n in range(failed_turns.MAX_TURNS + 10):
        turns.started(f"t{n}", "job", work)
    for n in range(failed_turns.MAX_JOBS_PER_TURN + 10):
        turns.started("one", f"job{n}", work)
    assert len(turns._turns) == failed_turns.MAX_TURNS
    assert len(turns._turns["one"].jobs) == failed_turns.MAX_JOBS_PER_TURN


def test_the_answer_is_named_by_the_header_a_data_row_declares(monkeypatch):
    rows = {"a": {"label": "A", "user_agent": ["aaa"]}, "b": {"label": "B", "user_agent": ["bbb"], "turn_header": "X-Answer"}}
    monkeypatch.setattr(request_source, "client_programs", lambda: {"programs": rows})
    assert request_source.turn_id(httpx.Headers({"x-answer": "m-1"})) == "m-1"
    assert request_source.turn_id(httpx.Headers({"x-other": "m-1"})) is None
    assert request_source.turn_id(httpx.Headers({"x-answer": "m" * (request_source.TURN_ID_MAX + 1)})) is None
    monkeypatch.setattr(request_source, "client_programs", lambda: {})
    assert request_source.turn_id(httpx.Headers({"x-answer": "m-1"})) is None
