"""A chat name with a list of models: who is asked next, what is never sent twice, and what the caller is told."""
import asyncio
import gc
import json
import time

import pytest
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse

from gateway import model_fallbacks, stable_aliases, subscription_oauth
from gateway.receipts import RouteReceipt
from gateway.stable_aliases import ModelStep

LOCAL, CLOUD, LAST = ModelStep("local"), ModelStep("cloud"), ModelStep("last", reasoning_effort="max")
STEPS = (LOCAL, CLOUD, LAST)


def request_for(body):
    raw = json.dumps(body).encode()
    left = asyncio.Event()
    messages = [{"type": "http.request", "body": raw, "more_body": False}]

    async def receive():
        if messages:
            return messages.pop()
        await left.wait()  # as a server does: after the body, only the caller leaving is news
        return {"type": "http.disconnect"}

    request = Request({"type": "http", "method": "POST", "path": "/v1/chat/completions", "query_string": b"",
                       "headers": [(b"content-length", str(len(raw)).encode()), (b"x-app", b"1")], "state": {"kept": 1}}, receive)
    request.left = left
    return request


def refused(status, code="down", **headers):
    return JSONResponse({"error": {"code": code, "message": f"{code} says no"}}, status_code=status, headers=headers)


def stream(*chunks, closed=None):
    async def source():
        try:
            for chunk in chunks:
                if isinstance(chunk, Exception):
                    raise chunk
                yield chunk
        finally:
            if closed is not None:
                closed.append(True)
    return StreamingResponse(source(), media_type="text/event-stream")


def data(**fields):
    return f"data: {json.dumps(fields)}\n\n"


ROLE = data(choices=[{"delta": {"role": "assistant", "content": ""}}])
HELLO = data(choices=[{"delta": {"content": "hello"}}])
ERROR = data(error={"code": "engine_died", "message": "gone"})


@pytest.fixture(autouse=True)
def places(monkeypatch):
    """No conversation is known yet; ``places.clock`` is the time."""
    fresh = model_fallbacks.Places(clock=lambda: fresh.clock)
    fresh.clock = 10_000.0
    monkeypatch.setattr(model_fallbacks, "PLACES", fresh)
    return fresh


class Run:
    def __init__(self, replies, *, body=None, steps=STEPS, used=None, responses=False, free=("local",), caller="me"):
        self.free, self.caller = free, caller
        self.replies, self.asked, self.receipts = replies, [], []
        self.body = body or {"model": "assistant", "messages": [{"role": "user", "content": "hi"}], "reasoning_effort": "low"}
        self.request = request_for(self.body)
        self.steps, self.used, self.responses = steps, used or {}, responses

    async def handler(self, request):
        body = json.loads(await request.body())
        assert int(request.headers["content-length"]) == len(await request.body())
        self.asked.append(body)
        request.state.ran = body["model"]
        self.receipts.append(RouteReceipt(protocol="openai.chat", intent="chat.completions", requested_model=body["model"]))
        reply = self.replies[body["model"]]
        if isinstance(reply, BaseException):
            raise reply
        return reply

    async def send(self):
        async def used(model):
            return self.used.get(model)
        response = await model_fallbacks.answer(
            self.request, self.body, self.steps, self.handler, responses=self.responses, plan_use=used,
            free=lambda model: model in self.free, caller=self.caller,
            refuse=lambda status, code, message: JSONResponse({"error": {"code": code, "message": message}}, status_code=status))
        raw = response.body if not isinstance(response, StreamingResponse) else b"".join(
            [chunk if isinstance(chunk, bytes) else chunk.encode() async for chunk in response.body_iterator])
        return response, raw.decode()

    def go(self):
        return asyncio.run(self.send())

    @property
    def models(self):
        return [body["model"] for body in self.asked]


def ok(text="fine"):
    return JSONResponse({"choices": [{"message": {"content": text}}]})


def test_the_first_model_that_answers_is_the_only_one_asked():
    run = Run({"local": ok()})
    response, _ = run.go()
    assert run.models == ["local"] and response.status_code == 200
    assert response.headers["x-azizam-model"] == "local" and "x-azizam-fallback" not in response.headers


@pytest.mark.parametrize("status, code", [(503, "backend_unavailable"), (502, "x"), (500, "x"), (529, "overloaded"), (504, "timeout"),
                                          (408, "x"), (429, "plan_limit"), (404, "model_not_found"), (400, "alias_not_configured"),
                                          (400, "unsupported_reasoning_effort"),
                                          (400, "plan_unsupported_reasoning_effort")])
def test_a_first_model_that_cannot_answer_leads_to_the_next(status, code):
    run = Run({"local": refused(status, code), "cloud": ok()})
    response, _ = run.go()
    assert run.models == ["local", "cloud"] and response.status_code == 200
    assert response.headers["x-azizam-model"] == "cloud"
    assert response.headers["x-azizam-fallback"] == f"local->cloud ({code})"
    assert run.request.state.ran == "cloud" and run.request.state.kept == 1


@pytest.mark.parametrize("status, code", [(400, "invalid_request"), (401, "invalid_api_key"), (403, "not_in_access_plan"),
                                          (413, "too_large"), (422, "x"), (499, "x")])
def test_a_fault_of_the_request_or_the_caller_is_the_answer(status, code):
    run = Run({"local": refused(status, code)})
    response, raw = run.go()
    assert run.models == ["local"] and response.status_code == status and code in raw


@pytest.mark.parametrize("body", [b"", b"[]", b"null", b'{"error": "x"}', b'{"error": []}', b'{"error": {"code": 5}}',
                                  b'{"error": {"code": ["x"], "param": "reasoning"}}', b'{"error": {"code": {"x": 1}}}'])
def test_an_error_of_an_odd_shape_has_no_code(body):
    assert model_fallbacks.error_code(body) is None


def test_a_reasoning_field_of_the_wrong_shape_is_the_answer():
    wrong = {"error": {"code": "plan_unsupported_reasoning_effort", "message": "reasoning must be an object.", "param": "reasoning"}}
    run = Run({"local": JSONResponse(wrong, 400)})
    response, raw = run.go()
    assert run.models == ["local"] and response.status_code == 400 and "must be an object" in raw


@pytest.mark.parametrize("status", [400, 404, 413, 429, 503])
def test_a_later_model_that_does_not_fit_is_passed_over(status):
    run = Run({"local": refused(503), "cloud": refused(status, "no_fit"), "last": ok()})
    response, _ = run.go()
    assert run.models == ["local", "cloud", "last"] and response.status_code == 200
    assert response.headers["x-azizam-fallback"] == "local->cloud (down), cloud->last (no_fit)"


def test_a_caller_that_hung_up_stops_the_list():
    run = Run({"local": refused(503), "cloud": Response(status_code=499)})
    response, _ = run.go()
    assert run.models == ["local", "cloud"] and response.status_code == 499


def test_when_nobody_answers_the_first_refusal_is_given_with_the_shortest_wait():
    run = Run({"local": refused(503, "off", **{"retry-after": "600"}), "cloud": refused(429, "limit", **{"retry-after": "30"}),
               "last": refused(500)})
    response, raw = run.go()
    assert response.status_code == 503 and "off says no" in raw and response.headers["retry-after"] == "30"
    assert response.headers["x-azizam-fallback"].endswith("last->none (down)")
    assert run.request.state.ran == "local"


@pytest.mark.parametrize("chunks, code", [((ROLE,), "empty_answer"), ((ROLE, RuntimeError("cut")), "stream_interrupted")])
def test_when_nobody_answers_a_first_stream_that_just_stopped_is_told_as_an_error(chunks, code):
    run = Run({"local": stream(*chunks), "cloud": refused(503), "last": refused(429, "limit", **{"retry-after": "30"})})
    response, raw = run.go()
    assert response.status_code == 502 and json.loads(raw)["error"]["code"] == code
    assert response.headers["retry-after"] == "30" and response.headers["x-azizam-fallback"].startswith(f"local->cloud ({code})")


@pytest.mark.parametrize("last", [(ROLE,), (ROLE, RuntimeError("cut")), (ROLE, ERROR)])
def test_a_last_stream_that_fails_before_its_first_piece_is_a_failure_too(last):
    run = Run({"local": refused(503, "off"), "cloud": refused(503), "last": stream(*last)})
    response, raw = run.go()
    assert response.status_code == 503 and "off says no" in raw


def test_when_nobody_answers_a_refusal_cut_in_half_is_told_whole():
    cut = stream(b'{"error":', RuntimeError("cut"))
    cut.status_code = 503
    response, raw = Run({"local": cut, "cloud": refused(500), "last": refused(500)}).go()
    assert response.status_code == 503 and json.loads(raw)["error"]["code"] == "http_503"


def test_each_step_keeps_the_request_and_sets_its_own_model_and_effort():
    run = Run({"local": refused(503), "cloud": refused(503), "last": ok()})
    run.go()
    assert [body["reasoning_effort"] for body in run.asked] == ["low", "low", "max"]
    assert all(body["messages"] == run.body["messages"] for body in run.asked)
    responses = Run({"last": ok()}, body={"model": "assistant", "input": "hi", "reasoning": {"summary": "auto"}},
                    steps=(LAST, LOCAL), responses=True)
    responses.go()
    assert responses.asked[0]["reasoning"] == {"summary": "auto", "effort": "max"} and "reasoning_effort" not in responses.asked[0]


def test_an_answer_only_the_same_model_can_continue_is_not_moved():
    run = Run({"local": refused(503)}, body={"model": "assistant", "previous_response_id": "resp_1", "input": "hi"}, responses=True)
    response, _ = run.go()
    assert run.models == ["local"] and response.status_code == 503


def test_a_stream_that_fails_before_its_first_piece_leads_to_the_next():
    for chunks, reason in (((ROLE, ERROR), "engine_died"), ((ROLE, RuntimeError("cut")), "stream_interrupted"),
                           ((ROLE, "data: [DONE]\n\n"), "empty_answer"), ((": wait\n\n", ERROR), "engine_died"),
                           ((ERROR[:20], ERROR[20:]), "engine_died"),
                           (('{"error": "gone"}\n',), "stream_error"),
                           ((ROLE, data(choices=[{"delta": {"content": "Error"}, "finish_reason": "error"}])), "stream_error"),
                           ((ERROR.replace("\n\n", "\r\n\r"), "\n"), "engine_died"),
                           ((f"event: error\n{data(type='error', error={'type': 'overloaded_error'})}",), "overloaded_error"),
                           ((data(type="response.created"), data(type="response.failed", response={"error": {"code": "server_error"}})), "server_error")):
        closed = []
        run = Run({"local": stream(*chunks, closed=closed), "cloud": stream(ROLE, HELLO)}, caller=str(chunks))
        response, raw = run.go()
        assert raw == ROLE + HELLO and closed == [True], chunks
        assert response.headers["x-azizam-fallback"] == f"local->cloud ({reason})"


@pytest.mark.parametrize("error, moves", [({"code": 400}, False), ({"code": "400"}, False), ({"code": 503}, True), ({"type": "permission_error"}, False),
                                          ({"type": "invalid_request_error", "code": "context_length_exceeded"}, False),
                                          ({"code": "rate_limit_exceeded"}, True), ({"code": 499}, False)])
def test_an_error_inside_a_stream_follows_the_same_rule_as_a_refusal(error, moves):
    run = Run({"local": stream(ROLE, data(error=error)), "cloud": stream(HELLO)})
    _, raw = run.go()
    assert run.models == (["local", "cloud"] if moves else ["local"])
    assert (raw == HELLO) if moves else ("error" in raw)


def test_a_model_the_caller_may_not_use_is_not_named_to_it():
    run = Run({"local": refused(503), "cloud": refused(403, "not_in_access_plan"), "last": ok()})
    response, _ = run.go()
    assert response.headers["x-azizam-fallback"] == "local->another model (down), another model->last (not_in_access_plan)"
    assert run.receipts[2].fallback_reasons == ["local->cloud (down)", "cloud->last (not_in_access_plan)"]


@pytest.mark.parametrize("status", [401, 403])
def test_a_refusal_of_the_caller_outranks_a_model_that_is_gone(status):
    run = Run({"local": refused(status, "model_not_found")})
    assert run.go()[0].status_code == status and run.models == ["local"]


def test_a_later_crash_frees_what_the_earlier_steps_held():
    from starlette.background import BackgroundTask
    freed = []
    held = refused(503)
    held.background = BackgroundTask(lambda: freed.append(True))
    run = Run({"local": held, "cloud": RuntimeError("boom")})
    with pytest.raises(RuntimeError, match="boom"):
        run.go()
    assert freed == [True]


def test_one_answer_that_cannot_be_freed_or_read_keeps_neither_the_others_nor_the_next_model():
    from starlette.background import BackgroundTask
    freed = []

    def fail():
        raise RuntimeError("cannot free")

    broken, held = stream(b'{"error":', RuntimeError("cut")), refused(503)
    broken.status_code, broken.background, held.background = 503, BackgroundTask(fail), BackgroundTask(lambda: freed.append(True))
    run = Run({"local": broken, "cloud": held, "last": ok()})
    response, raw = run.go()
    assert response.status_code == 200 and "fine" in raw and freed == [True]


def test_a_stream_that_fails_after_its_first_piece_stays_that_streams_failure():
    run = Run({"local": stream(ROLE, HELLO, ERROR)})
    _, raw = run.go()
    assert run.models == ["local"] and raw == ROLE + HELLO + ERROR
    broken = Run({"local": stream(ROLE, HELLO, RuntimeError("cut"))})
    with pytest.raises(RuntimeError, match="cut"):
        broken.go()
    assert broken.models == ["local"]


def test_a_tool_call_is_an_answer():
    call = data(choices=[{"delta": {"tool_calls": [{"index": 0, "function": {"name": "f", "arguments": ""}}]}}])
    run = Run({"local": stream(ROLE, call, ERROR)})
    _, raw = run.go()
    assert run.models == ["local"] and raw.endswith(ERROR)


def test_a_slow_start_is_sent_on_and_nothing_of_it_is_lost(monkeypatch):
    monkeypatch.setattr(model_fallbacks, "HOLD_SECONDS", 0.02)

    async def slow():
        yield ROLE
        await asyncio.sleep(0.1)
        yield HELLO
    run = Run({"local": StreamingResponse(slow())})
    _, raw = run.go()
    assert run.models == ["local"] and raw == ROLE + HELLO


def test_a_started_stream_nobody_reads_is_closed():
    closed = []

    async def go():
        run = Run({"local": stream(HELLO, HELLO, HELLO, closed=closed)})
        response = await model_fallbacks.answer(run.request, run.body, STEPS, run.handler, responses=False,
                                                plan_use=None, refuse=None, free=lambda _model: False)
        assert not closed
        del response, run
        gc.collect()
        for _ in range(5):
            await asyncio.sleep(0)
        await asyncio.sleep(0.01)
        assert closed == [True]
    asyncio.run(go())


def test_a_plan_above_its_share_is_passed_over():
    steps = (ModelStep("cloud", max_plan_use_percent=80), LAST)
    run = Run({"last": ok()}, steps=steps, used={"cloud": 80.0})
    response, _ = run.go()
    assert run.models == ["last"] and response.headers["x-azizam-fallback"] == "cloud->last (plan_use_limit)"
    under = Run({"cloud": ok()}, steps=steps, used={"cloud": 79.9}, caller="another")
    under.go()
    assert under.models == ["cloud"]
    everyone = Run({}, steps=(ModelStep("cloud", max_plan_use_percent=80), ModelStep("last", max_plan_use_percent=1)),
                   used={"cloud": 90, "last": 5}, caller="a third")
    response, raw = everyone.go()
    assert response.status_code == 429 and "plan_use_limit" in raw


def test_plan_use_reads_the_fullest_limit_that_counts_the_model_and_has_not_reset():
    stored = {"captured_at": 1, "windows": [
        {"used_percent": 20, "window_minutes": 300, "resets_at": 200}, {"used_percent": 95, "resets_at": 50},
        {"used_percent": 70, "models": "Opus", "resets_at": 900}]}
    assert subscription_oauth.used_percent(stored, "claude-sonnet-5-6", now=100) == 20
    assert subscription_oauth.used_percent(stored, "claude-opus-5-6", now=100) == 70
    assert subscription_oauth.used_percent({"windows": []}, "x", now=100) is None


def chat(*roles):
    return {"model": "assistant", "messages": [{"role": "system", "content": "s"}] + [
        {"role": role, "content": f"{role} {at}"} for at, role in enumerate(roles)]}


ASK, TOOLS_RAN = chat("user"), chat("user", "assistant", "tool")
NEXT = chat("user", "assistant", "tool", "assistant", "user")
AWAY = {"local": refused(503, "off"), "cloud": ok(), "last": ok()}
BACK = {"local": ok(), "cloud": ok(), "last": ok()}
PLANS = (ModelStep("plan-a"), ModelStep("plan-b"))


def asked(replies, body, **options):
    run = Run(replies, body=body, **options)
    response, _ = run.go()
    return run.models, response.headers.get("x-azizam-fallback")


def test_a_conversation_stays_with_the_model_that_answered_it(places):
    """Between two plans: going back to the first one would make it read the whole conversation again."""
    away = {"plan-a": refused(429, "busy"), "plan-b": ok()}
    both = {"plan-a": ok(), "plan-b": ok()}
    assert asked(away, ASK, steps=PLANS)[0] == ["plan-a", "plan-b"]
    for body in (TOOLS_RAN, NEXT):
        places.clock += 1800
        assert asked(both, body, steps=PLANS) == (["plan-b"], "plan-a->plan-b (conversation_kept)")
    assert asked(both, NEXT, steps=PLANS, caller="someone else")[0] == ["plan-a"]
    assert asked(both, {**NEXT, "messages": NEXT["messages"][1:]}, steps=PLANS)[0] == ["plan-a"]  # another conversation


@pytest.mark.parametrize("why", ["idle", "shortened"])
def test_a_conversation_whose_cache_is_gone_starts_at_the_first_model(places, why):
    asked({"plan-a": refused(429), "plan-b": ok()}, chat("user", *["assistant", "tool"] * 5), steps=PLANS)
    if why == "idle":
        places.clock += places.STAY_SECONDS + 1
    body = TOOLS_RAN if why == "shortened" else chat("user", *["assistant", "tool"] * 6)
    assert asked({"plan-a": ok(), "plan-b": ok()}, body, steps=PLANS)[0] == ["plan-a"]


def test_a_local_model_gets_the_conversation_back_at_a_new_message_once_it_has_rested(places):
    asked(AWAY, ASK)
    assert asked(BACK, NEXT)[0] == ["cloud"]  # it failed a moment ago
    places.clock += places.REST_SECONDS
    assert asked(BACK, chat("user", "assistant", "user", "assistant", "tool"))[0] == ["cloud"]  # a turn is not split
    assert asked(BACK, NEXT) == (["local"], None)
    assert asked(BACK, TOOLS_RAN)[0] == ["local"]


def test_a_local_model_that_is_still_away_costs_one_question_and_rests_again(places):
    asked(AWAY, ASK)
    places.clock += places.REST_SECONDS
    assert asked(AWAY, NEXT)[0] == ["local", "cloud"]
    places.clock += places.REST_SECONDS / 2
    assert asked(AWAY, NEXT)[0] == ["cloud"]


def test_a_request_that_does_not_fit_a_model_does_not_make_it_rest(places):
    asked({"local": refused(503), "cloud": refused(400, "too_long"), "last": ok()}, ASK, free=("local", "cloud"))
    assert set(places._failed) == {"local"}


def test_a_kept_model_that_fails_leads_to_the_list_from_its_start(places):
    asked(AWAY, ASK)
    dead = {"local": refused(503, "off"), "cloud": refused(500, "broke"), "last": refused(502, "gone")}
    run = Run(dead, body=TOOLS_RAN)
    response, raw = run.go()
    assert run.models == ["cloud", "local", "last"] and response.status_code == 503 and "off says no" in raw
    assert response.headers["x-azizam-fallback"] == (
        "local->cloud (conversation_kept), cloud->local (broke), local->last (off), last->none (gone)")


def test_after_a_kept_model_the_first_models_refusal_does_not_end_the_list():
    asked(AWAY, ASK)
    replies = {"local": refused(400, "too_long"), "cloud": refused(500, "broke"), "last": ok()}
    assert asked(replies, TOOLS_RAN)[0] == ["cloud", "local", "last"]


def test_a_slow_older_request_does_not_move_a_longer_conversation(places):
    key = places.key("assistant", "me", ASK)
    asked_at = places.now()
    places.clock += 5
    places.answered(key, NEXT, 2, PLANS[1], places.now())
    places.clock += 5
    places.answered(key, ASK, 1, PLANS[0], asked_at)
    assert places.order(key, NEXT, PLANS, lambda _model: False)[0] == [2, 1]


def test_a_list_the_owner_changed_starts_at_its_first_model():
    asked({"plan-a": refused(429), "plan-b": ok()}, ASK, steps=PLANS)
    changed = (ModelStep("plan-a"), ModelStep("plan-c"))
    assert asked({"plan-a": ok(), "plan-c": ok()}, NEXT, steps=changed)[0] == ["plan-a"]


def test_a_plan_that_passes_its_share_in_the_middle_of_a_turn_finishes_the_turn():
    steps = (ModelStep("plan-a", max_plan_use_percent=80), ModelStep("plan-b"))
    both = {"plan-a": ok(), "plan-b": ok()}
    asked(both, ASK, steps=steps, used={"plan-a": 79})
    assert asked(both, TOOLS_RAN, steps=steps, used={"plan-a": 81})[0] == ["plan-a"]
    assert asked(both, NEXT, steps=steps, used={"plan-a": 81})[0] == ["plan-b"]


def test_what_one_model_kept_goes_back_to_that_model(places):
    body = {"model": "assistant", "input": [{"role": "user", "content": "hi"}]}
    asked(AWAY, body)
    kept = {**body, "input": [*body["input"], {"type": "reasoning", "encrypted_content": "x"},
                              {"type": "function_call_output", "call_id": "1", "output": "2"}]}
    assert asked(BACK, kept)[0] == ["cloud"]


@pytest.mark.parametrize("last,new", [
    ({"role": "user", "content": "hi"}, True), ({"role": "tool", "content": "1"}, False),
    ({"type": "function_call_output", "output": "1"}, False),
    ({"role": "user", "content": [{"type": "tool_result", "content": "1"}]}, False),
    ({"role": "user", "content": [{"type": "text", "text": "hi"}]}, True)])
def test_a_tool_result_is_not_a_new_message(last, new):
    assert model_fallbacks._is_new_message([last]) is new


def test_the_apps_own_conversation_key_tells_two_equal_starts_apart(places):
    one, two = ({**ASK, "prompt_cache_key": key} for key in ("a", "b"))
    assert places.key("n", "me", one) != places.key("n", "me", two)
    assert places.key("n", "me", {"model": "n", "prompt": "text"}) is None


def test_receipts_say_the_asked_name_the_step_and_why():
    run = Run({"local": refused(503, "off"), "cloud": ok()})
    run.go()
    first, second = run.receipts
    assert first.requested_model == second.requested_model == "assistant"
    assert first.metadata["model_step"] == {"number": 1, "of": 3, "model": "local"} and first.fallback_reasons == []
    assert second.metadata["model_step"]["number"] == 2 and second.fallback_reasons == ["local->cloud (off)"]
    assert RouteReceipt(protocol="openai.chat", intent="x").metadata == {}


def test_the_gateways_own_hop_stays_the_same_step():
    async def go():
        seen = []

        async def inner(request):
            seen.append(model_fallbacks.current())
            return ok()

        async def handler(request):
            header = model_fallbacks.attempt_header()[model_fallbacks.ATTEMPT_HEADER]
            token = model_fallbacks._attempt.set(None)
            try:
                assert not model_fallbacks.is_backup() and model_fallbacks.attempt_header() == {}
                return await model_fallbacks.continue_attempt(header, request, inner) if seen or True else None
            finally:
                model_fallbacks._attempt.reset(token)
        run = Run({})
        await model_fallbacks.answer(run.request, run.body, STEPS, handler, responses=False, plan_use=None, refuse=None,
                                     free=lambda _model: False)
        assert seen[0].name == "assistant" and seen[0].reasons == () and seen[0].number == 1
    asyncio.run(go())


CONFIG = {"chat": {"stable": {"assistant": ["Local/A", {"model": "cloud", "max_plan_use_percent": 80}], "helper": "assistant",
                              "plain": "local"}, "openai": [{"match": "gpt-9*", "to": "helper"}]}}


def test_a_name_a_pattern_or_another_name_leads_to_the_list():
    steps = (ModelStep("Local/A"), ModelStep("cloud", max_plan_use_percent=80.0))
    assert [stable_aliases.model_steps(CONFIG, name) for name in ("Assistant", "helper", "gpt-9-mini", "plain", "other", None)] == \
        [steps, steps, steps, (), (), ()]
    assert stable_aliases.resolve_alias(CONFIG, "chat", "gpt-9-mini").target == "Local/A"
    assert stable_aliases.validate_aliases(CONFIG) == []
    view = stable_aliases.describe_aliases(CONFIG)["chat"]["stable"]
    assert view[0]["candidates"] == ["Local/A", "cloud"] and view[0]["resolves_to"] == "Local/A"


@pytest.mark.parametrize("steps, fault", [
    (["a"], "2 to 6"), (list("abcdefg"), "2 to 6"), (["a", "a"], "repeats"), (["x", "a"], "itself a list"), (["other", "a"], "itself a list"),
    (["a", {"model": "b", "top_p": 1}], "step 2 must be"), (["a", {"model": "b", "reasoning_effort": "Very High"}], "step 2 must be"),
    (["a", {"model": "b", "max_plan_use_percent": 0}], "step 2 must be"), (["a", 3], "step 2 must be"),
    *[(["a", {"model": "b", "move_on_after_seconds": bad}], "move_on_after_seconds") for bad in (0, 601, True, "5", float("nan"), float("inf"))]])
def test_a_list_that_cannot_work_is_refused(steps, fault):
    problems = stable_aliases.validate_aliases({"chat": {"stable": {"x": steps, "other": ["m", "n"]}}})
    assert any(fault in problem for problem in problems), problems


def test_one_model_may_be_asked_twice_with_another_effort():
    assert stable_aliases.validate_aliases({"chat": {"stable": {"x": ["a", {"model": "a", "reasoning_effort": "low"}]}}}) == []


def test_the_listed_name_is_as_usable_as_its_best_model_and_as_roomy_as_its_smallest():
    row = model_fallbacks.listed({"id": "assistant", "context_window": 9, "azizam_availability": {"state": "unavailable"}}, [
        {"id": "a", "context_window": 500, "azizam_availability": {"state": "unavailable", "reason": "stopped"}},
        {"id": "b", "context_window": 200, "azizam_availability": {"state": "available"}}, {"id": "c"}])
    assert row["context_window"] == 200 and row["azizam_availability"] == {"state": "available"}


def test_declared_short_cache_life_returns_to_primary_at_expiry(places):
    steps = (ModelStep("primary"), ModelStep("backup", cache_life_seconds=300))
    away = {"primary": refused(429), "backup": ok()}
    both = {"primary": ok(), "backup": ok()}
    assert asked(away, ASK, steps=steps)[0] == ["primary", "backup"]
    places.clock += 299
    assert asked(both, NEXT, steps=steps)[0] == ["backup"]
    places.clock += 300
    assert asked(both, NEXT, steps=steps)[0] == ["primary"]


def test_a_cache_life_of_zero_goes_back_at_the_next_message_but_never_inside_a_turn(places):
    steps = (ModelStep("primary"), ModelStep("backup", cache_life_seconds=0))
    both = {"primary": ok(), "backup": ok()}
    assert asked({"primary": refused(429), "backup": ok()}, ASK, steps=steps)[0] == ["primary", "backup"]
    places.clock += 5
    assert asked(both, TOOLS_RAN, steps=steps)[0] == ["backup"]
    assert asked(both, NEXT, steps=steps)[0] == ["primary"]
    # A life longer than an hour also covers a tool that runs that long.
    steps = (ModelStep("primary"), ModelStep("backup", cache_life_seconds=7200))
    places.clear()
    assert asked({"primary": refused(429), "backup": ok()}, ASK, steps=steps)[0] == ["primary", "backup"]
    places.clock += 7000
    assert asked(both, TOOLS_RAN, steps=steps)[0] == ["backup"]


def test_cache_life_defaults_to_previous_hour(places):
    steps = (ModelStep("primary"), ModelStep("backup"))
    assert asked({"primary": refused(429), "backup": ok()}, ASK, steps=steps)[0] == ["primary", "backup"]
    places.clock += 3599
    both = {"primary": ok(), "backup": ok()}
    assert asked(both, NEXT, steps=steps)[0] == ["backup"]
    places.clock += 3601
    assert asked(both, NEXT, steps=steps)[0] == ["primary"]


@pytest.mark.parametrize("bad", [-1, True, "300", float("inf"), float("nan")])
def test_bad_cache_life_has_clear_validation_message(bad):
    cfg = {"chat": {"stable": {"fixture": ["first", {"model": "second", "cache_life_seconds": bad}]}}}
    assert any("cache_life_seconds" in problem for problem in stable_aliases.validate_aliases(cfg))


def test_cache_life_survives_settings_serialization(tmp_path):
    cfg = {"chat": {"stable": {"fixture": ["first", {"model": "second", "cache_life_seconds": 300}]}}}
    assert stable_aliases.validate_aliases(cfg) == []
    path = tmp_path / "model-aliases.json"
    path.write_text(json.dumps(cfg))
    steps = stable_aliases.model_steps(json.loads(path.read_text()), "fixture")
    assert steps[0].cache_life_seconds is None
    assert steps[1].cache_life_seconds == 300


async def _never_starts():
    yield ROLE
    await asyncio.sleep(30)
    yield HELLO


def test_a_model_that_does_not_begin_in_its_time_is_left_and_stopped(monkeypatch):
    stopped = []

    class Slow(Run):
        async def handler(self, request):
            if json.loads(await request.body())["model"] == "local":
                self.asked.append({"model": "local"})
                try:
                    await asyncio.sleep(30)
                finally:
                    stopped.append(True)
            # One question is never with two models at once: the slow one has ended before the next is asked.
            assert stopped == [True]
            return await super().handler(request)

    steps = (ModelStep("local", move_on_after_seconds=0.1), CLOUD)
    for run in (Slow({"cloud": ok()}, steps=steps), Run({"local": StreamingResponse(_never_starts()), "cloud": ok()}, steps=steps)):
        model_fallbacks.PLACES.clear()  # two conversations, not one that stays with the model that answered
        response, _ = run.go()
        assert run.models == ["local", "cloud"] and response.status_code == 200
        assert response.headers["x-azizam-fallback"] == "local->cloud (deadline_exceeded)"
    assert stopped == [True]


def test_a_stream_that_began_in_time_and_the_last_model_are_never_cut_short(monkeypatch):
    async def slow_end():
        yield HELLO
        await asyncio.sleep(0.2)
        yield HELLO

    async def late():
        yield ROLE
        await asyncio.sleep(0.2)
        yield HELLO
    limited = ModelStep("local", move_on_after_seconds=0.1)
    run = Run({"local": StreamingResponse(slow_end())}, steps=(limited, CLOUD))
    assert run.go()[1] == HELLO + HELLO and run.models == ["local"]
    run = Run({"cloud": refused(503), "local": StreamingResponse(late())}, steps=(CLOUD, limited))
    assert run.go()[1] == ROLE + HELLO and run.models == ["cloud", "local"]


def test_a_limit_longer_than_the_hold_still_counts(monkeypatch):
    monkeypatch.setattr(model_fallbacks, "HOLD_SECONDS", 0.02)
    run = Run({"local": StreamingResponse(_never_starts()), "cloud": ok()}, steps=(ModelStep("local", move_on_after_seconds=0.2), CLOUD))
    assert run.go()[0].status_code == 200 and run.models == ["local", "cloud"]


def test_a_request_only_one_model_can_continue_is_not_cut_short():
    class Slow(Run):
        async def handler(self, request):
            await asyncio.sleep(0.2)
            return await super().handler(request)
    run = Slow({"local": ok()}, steps=(ModelStep("local", move_on_after_seconds=0.1), CLOUD), responses=True,
               body={"model": "assistant", "previous_response_id": "resp_1", "input": "go on"})
    assert run.go()[0].status_code == 200 and run.models == ["local"]


@pytest.mark.parametrize("cut", [1, 3, 5, 9])
def test_an_event_that_arrives_in_pieces_still_moves_on(cut):
    run = Run({"local": stream(ROLE[:cut], ROLE[cut:], ERROR[:cut], ERROR[cut:]), "cloud": ok()})
    response, _ = run.go()
    assert run.models == ["local", "cloud"] and response.headers["x-azizam-fallback"] == "local->cloud (engine_died)"


def test_a_paid_right_goes_by_the_place_in_the_list_not_by_the_order_asked():
    """The conversation is with step 2: it is still a backup when it is asked first, and step 1 is none when second."""
    backups = {}

    class Watched(Run):
        async def handler(self, request):
            response = await super().handler(request)
            backups[self.asked[-1]["model"]] = model_fallbacks.is_backup()
            return response
    two, body = (CLOUD, LAST), {"model": "assistant", "messages": [{"role": "user", "content": "hi"}]}
    Watched({"cloud": refused(503), "last": ok()}, steps=two, body=body).go()
    backups.clear()
    run = Watched({"last": refused(503), "cloud": ok()}, steps=two, body=body)
    run.go()
    assert run.models == ["last", "cloud"] and backups == {"last": True, "cloud": False}


def test_a_caller_that_leaves_before_the_answer_begins_stops_the_model_and_no_other_is_asked():
    closed = []

    async def reads_for_long():
        try:
            while True:
                yield ": still reading\n\n"
                await asyncio.sleep(0.01)
        finally:
            closed.append(True)

    async def leave():
        run = Run({"local": StreamingResponse(reads_for_long(), media_type="text/event-stream"), "cloud": stream(HELLO)})
        asking = asyncio.create_task(run.send())
        await asyncio.sleep(0.05)
        assert not asking.done() and not closed
        run.request.left.set()
        async with asyncio.timeout(2):
            await asking
        assert closed == [True]
        assert [body["model"] for body in run.asked] == ["local"]

    asyncio.run(leave())


def test_a_piece_that_comes_as_the_hold_ends_is_not_lost():
    """The hold may end in any step of the loop, also after the piece was taken and before it was looked at. Slow steps
    around the end of the hold, as on a busy machine, reach each of them."""
    async def answer(arrives):
        loop = asyncio.get_running_loop()
        busy_until = loop.time() + 0.02

        def busy():
            time.sleep(0.0005)
            if loop.time() < busy_until:
                loop.call_soon(busy)

        async def late():
            yield 'data: {"choices": [{"index": 0, "delta": {"role": "assistant"}}]}\n\n'
            await asyncio.sleep(arrives)
            for word in ("one", "two"):
                yield 'data: {"choices": [{"index": 0, "delta": {"content": "%s"}}]}\n\n' % word

        loop.call_soon(busy)
        response, failure = await model_fallbacks._started(
            StreamingResponse(late(), media_type="text/event-stream"), request_for({}), hold=0.01)
        assert failure is None
        return "".join([part.decode() async for part in response.body_iterator])

    for step in range(80):
        said = asyncio.run(answer(0.006 + step * 0.00005))
        assert '"one"' in said and '"two"' in said, f"a piece was lost when it came after {0.006 + step * 0.00005:.5f} s"


@pytest.mark.parametrize("last", ['{"error": {"message": "died", "code": 500}}', '{"choices": [{"index": 0, "delta": {"content": "hi"}}]}'],
                         ids=["the model fails", "the answer begins"])
def test_no_other_model_is_asked_when_the_caller_leaves_as_the_hold_ends(last):
    async def leave(steps):
        faults = []
        asyncio.get_running_loop().set_exception_handler(lambda _loop, context: faults.append(context))

        async def ends():
            yield ": still reading\n\n"
            await asyncio.sleep(0.01)
            run.request.left.set()
            for _ in range(steps):
                await asyncio.sleep(0)
            yield f"data: {last}\n\n"

        run = Run({"local": StreamingResponse(ends(), media_type="text/event-stream"), "cloud": stream(HELLO)}, caller=f"{last} {steps}")
        async with asyncio.timeout(2):
            response, _ = await run.send()
        assert (response.status_code, run.models, faults) == (499, ["local"], []), steps

    for steps in range(7):  # the two come in the same step of the loop, or the caller's leaving a little earlier
        asyncio.run(leave(steps))
