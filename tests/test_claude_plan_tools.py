"""Caller tools cross real subprocess and loopback MCP boundaries."""
import asyncio
import json

import pytest

from gateway.protocols import claude_code_runner as runner, mcp_park
from tests.test_claude_plan_runner import (env, connect, dispatch, body_of, runs, run, MODEL, alive, _tiny_replay_png)

TOOLS = [{"type": "function", "function": {"name": "lookup", "parameters": {"type": "object"}}}]


def body(**extra):
    return {"model": MODEL, "messages": [{"role": "user", "content": "look it up"}], "tools": TOOLS, **extra}


def test_parallel_loop(env):
    connect(env)
    env.scenario(tool_count=2)
    async def check():
        try:
            first = body_of(await dispatch(env, body()))
            message = first["choices"][0]["message"]
            assert first["choices"][0]["finish_reason"] == "tool_calls"
            assert [c["id"] for c in message["tool_calls"]] == ["toolu_0", "toolu_1"]
            assert all(c["function"]["name"] == "lookup" for c in message["tool_calls"])
            assert runner.RUNNER.running("claude") == 0
            follow = body()
            follow["messages"] += [message, *[{"role": "tool", "tool_call_id": f"toolu_{i}", "content": str(i)} for i in range(2)]]
            final = body_of(await dispatch(env, follow))
            assert "0|1" in final["choices"][0]["message"]["content"]
            assert len(runs(env)) == 1
            assert not alive(runs(env)[0]["pid"])
        finally:
            await runner.RUNNER.close_parks()
            await mcp_park.close()
    run(check())


@pytest.mark.parametrize("extra,code", [
    ({"tool_choice": {"type": "function", "function": {"name": "unknown"}}}, "plan_tool_choice_unsupported"),
    ({"parallel_tool_calls": False}, "plan_parallel_tools_required"),
    ({"tools": [{"type": "web_search"}]}, "plan_tool_type_unsupported"),
    ({"tools": [{"type": "function", "function": {"name": "x", "strict": True}}]}, "plan_strict_tools_unsupported"),
])
def test_named_refusals(env, extra, code):
    connect(env)
    response = run(dispatch(env, body(**extra)))
    assert response.status_code == 400
    assert body_of(response)["error"]["code"] == code


def follow_up(message, count=1):
    follow = body()
    follow["messages"] += [message, *[{"role": "tool", "tool_call_id": f"toolu_{i}", "content": str(i)} for i in range(count)]]
    return follow


@pytest.mark.parametrize("change", ["history", "tools", "model", "effort"])
def test_changed_request_rebuilds(env, change):
    connect(env)
    async def check():
        try:
            first = body_of(await dispatch(env, body()))["choices"][0]["message"]
            pid = runs(env)[0]["pid"]
            follow = follow_up(first)
            if change == "history":
                follow["messages"][0]["content"] = "edited"
            elif change == "tools":
                follow["tools"] = [{"type": "function", "function": {"name": "other"}}]
            elif change == "model":
                follow["model"] = "claude-test-haiku"
            else:
                follow["reasoning_effort"] = "high"
            out = await dispatch(env, follow)
            assert out.status_code == 200
            assert len(runs(env)) == 2
            assert not alive(pid)
            assert "toolu_0" in json.dumps(runs(env)[1]["stdin"])
        finally:
            await runner.RUNNER.close_parks()
            await mcp_park.close()
    run(check())


def test_missing_results(env):
    connect(env)
    env.scenario(tool_count=2)
    async def check():
        try:
            first = body_of(await dispatch(env, body()))["choices"][0]["message"]
            result = await dispatch(env, follow_up(first))
            assert result.status_code == 400, result.body
            assert "toolu_1" in result.body.decode()
        finally:
            await runner.RUNNER.close_parks()
            await mcp_park.close()
    run(check())


@pytest.mark.parametrize("scenario", [{"tools": ["mcp__caller__lookup", "Bash"]},
    {"mcp_servers": [{"name": "caller", "status": "connected"}, {"name": "other", "status": "connected"}]}])
def test_tool_init_fails_closed(env, scenario):
    connect(env)
    env.scenario(**scenario)
    async def check():
        try:
            result = await dispatch(env, body())
            assert result.status_code == 502
            assert not alive(runs(env)[0]["pid"])
        finally:
            await runner.RUNNER.close_parks()
            await mcp_park.close()
    run(check())


def test_none_keeps_original_lockdown(env):
    connect(env)
    result = run(dispatch(env, body(tool_choice="none")))
    assert result.status_code == 200
    argv = runs(env)[0]["argv"]
    assert "--disallowedTools" in argv and "--mcp-config" not in argv


def test_responses_loop(env):
    connect(env)
    request = {"model": MODEL, "input": "look it up", "tools": [{"type": "function", **TOOLS[0]["function"]}],
               "store": False, "include": ["reasoning.encrypted_content"], "prompt_cache_key": "test-session",
               "reasoning": {"effort": "high", "summary": "auto"}}
    async def check():
        try:
            first = body_of(await dispatch(env, request, surface="responses"))
            call = next(c for c in first["output"] if c["type"] == "function_call")
            assert call["call_id"] == "toolu_0" and call["name"] == "lookup"
            follow = {**request, "input": [{"role": "user", "content": "look it up"}, call,
                      {"type": "function_call_output", "call_id": "toolu_0", "output": "found"}]}
            final = body_of(await dispatch(env, follow, surface="responses"))
            assert "found" in json.dumps(final["output"])
            assert len(runs(env)) == 1
        finally:
            await runner.RUNNER.close_parks()
            await mcp_park.close()
    run(check())


def test_messages_loop_through_shared_decoders(env):
    from gateway.protocols import anthropic
    connect(env)
    request = {"model": MODEL, "max_tokens": 100, "messages": [{"role": "user", "content": "look it up"}],
               "tools": [{"name": "lookup", "input_schema": {"type": "object"}}]}
    async def check():
        try:
            first = anthropic.canonical_response_to_messages(body_of(await dispatch(env, anthropic.messages_request_to_canonical(request))))
            assert first["stop_reason"] == "tool_use"
            call = next(c for c in first["content"] if c["type"] == "tool_use")
            assert call["id"] == "toolu_0"
            follow = {**request, "messages": [*request["messages"], {"role": "assistant", "content": first["content"]},
                       {"role": "user", "content": [{"type": "tool_result", "tool_use_id": call["id"], "content": "found"}]}]}
            final = anthropic.canonical_response_to_messages(body_of(await dispatch(env, anthropic.messages_request_to_canonical(follow))))
            assert final["stop_reason"] == "end_turn"
            assert "found" in json.dumps(final["content"])
            assert len(runs(env)) == 1
        finally:
            await runner.RUNNER.close_parks()
            await mcp_park.close()
    run(check())


@pytest.mark.parametrize("ending", ["ttl", "principal_cap", "connection_cap", "exit"])
def test_park_endings_release_process_and_config(env, ending):
    from pathlib import Path
    from tests.test_claude_plan_runner import with_runner
    connect(env)
    settings = {"max_concurrent": 1}
    if ending == "ttl":
        settings["park_ttl_seconds"] = 0.1
    elif ending == "principal_cap":
        settings["park_limit_per_principal"] = 1
    elif ending == "connection_cap":
        settings["park_limit_per_connection"] = 1
    else:
        env.scenario(exit_parked=True)
    env.scenario(park_child=True, exit_parked=ending == "exit")
    kind = with_runner(**settings)
    async def check():
        try:
            assert (await dispatch(env, body(prompt_cache_key="one"), kind=kind)).status_code == 200
            pid = runs(env)[0]["pid"]
            child = json.loads((env.home / "park-child.json").read_text())["pid"]
            argv = runs(env)[0]["argv"]
            config = Path(argv[argv.index("--mcp-config") + 1])
            assert runner.RUNNER.running("claude") == 0
            if "cap" in ending:
                assert config.stat().st_mode & 0o777 == 0o600
                assert (await dispatch(env, body(prompt_cache_key="two"), kind=kind)).status_code == 200
            else:
                for _ in range(100):
                    if not alive(pid) and not config.exists():
                        break
                    await asyncio.sleep(0.02)
            assert not alive(pid)
            assert not config.exists()
            for _ in range(100):
                if not alive(child):
                    break
                await asyncio.sleep(0.01)
            assert not alive(child)
            assert runner.RUNNER.running("claude") == 0
        finally:
            await runner.RUNNER.close_parks()
            await mcp_park.close()
        assert not runner.RUNNER._parks
    run(check())


@pytest.mark.parametrize("extra,code", [
    ({"store": True}, "plan_store_unsupported"),
    ({"include": ["other"]}, "plan_include_unsupported"),
    ({"tool_choice": {"type": "function", "name": "lookup"}}, "plan_tool_choice_unsupported"),
])
def test_responses_named_refusals(env, extra, code):
    connect(env)
    request = {"model": MODEL, "input": "hi", **extra}
    out = run(dispatch(env, request, surface="responses"))
    assert out.status_code == 400
    assert body_of(out)["error"]["code"] == code


def test_streaming_argument_deltas(env):
    from tests.test_claude_plan_runner import read_stream
    connect(env)
    async def check():
        try:
            response = await dispatch(env, body(stream=True))
            stream = await read_stream(response)
            chunks = [json.loads(line[6:]) for line in stream.splitlines() if line.startswith("data: {")]
            calls = [c["choices"][0]["delta"]["tool_calls"][0] for c in chunks if c["choices"] and c["choices"][0]["delta"].get("tool_calls")]
            assert calls[0]["id"] == "toolu_0"
            assert "".join(c.get("function", {}).get("arguments", "") for c in calls) == '{"x":0}'
            assert runner.RUNNER.running("claude") == 0
        finally:
            await runner.RUNNER.close_parks()
            await mcp_park.close()
    run(check())


@pytest.mark.parametrize("content", ["text", [{"type": "text", "text": "parts"},
    {"type": "image_url", "image_url": {"url": "DATA:image/png;BASE64," + _tiny_replay_png(1)}}]])
def test_tool_result_content(env, content):
    connect(env)
    async def check():
        try:
            first = body_of(await dispatch(env, body()))["choices"][0]["message"]
            follow = follow_up(first)
            follow["messages"][-1]["content"] = content
            final = body_of(await dispatch(env, follow))
            answer = final["choices"][0]["message"]["content"]
            assert ("parts[image]" if isinstance(content, list) else "text") in answer
            assert len(runs(env)) == 1
        finally:
            await runner.RUNNER.close_parks()
            await mcp_park.close()
    run(check())


@pytest.mark.parametrize("change", ["unknown", "extra", "affinity"])
def test_bad_result_ids_or_other_session_cannot_resume(env, change):
    connect(env)
    async def check():
        try:
            first = body_of(await dispatch(env, body(prompt_cache_key="one")))["choices"][0]["message"]
            follow = follow_up(first)
            follow["prompt_cache_key"] = "one"
            if change == "unknown":
                follow["messages"][-1]["tool_call_id"] = "toolu_unknown"
            elif change == "extra":
                follow["messages"].append({"role": "tool", "tool_call_id": "toolu_unknown", "content": "extra"})
            else:
                follow["prompt_cache_key"] = "two"
            out = await dispatch(env, follow)
            assert out.status_code == 200
            assert len(runs(env)) == 2
            if change != "affinity":
                assert not alive(runs(env)[0]["pid"])
        finally:
            await runner.RUNNER.close_parks()
            await mcp_park.close()
    run(check())


def test_disconnect_mid_continuation(env):
    connect(env)
    env.scenario(delay=1)
    async def check():
        try:
            first = body_of(await dispatch(env, body()))["choices"][0]["message"]
            pid = runs(env)[0]["pid"]
            gone = asyncio.Event()
            task = asyncio.create_task(dispatch(env, follow_up(first), disconnected=gone))
            for _ in range(100):
                if runner.RUNNER.running("claude"):
                    break
                await asyncio.sleep(0.01)
            gone.set()
            assert (await task).status_code == 499
            assert not alive(pid)
            assert runner.RUNNER.running("claude") == 0
        finally:
            await runner.RUNNER.close_parks()
            await mcp_park.close()
    run(check())


def test_two_tool_rounds_keep_one_process(env):
    connect(env)
    env.scenario(tool_rounds=2)
    async def check():
        try:
            request = body()
            for i in range(2):
                answer = body_of(await dispatch(env, request))["choices"][0]["message"]
                call = answer["tool_calls"][0]
                request["messages"] += [answer, {"role": "tool", "tool_call_id": call["id"], "content": f"round {i}"}]
                assert runner.RUNNER.running("claude") == 0
            final = body_of(await dispatch(env, request))
            assert "round 1" in final["choices"][0]["message"]["content"]
            assert len(runs(env)) == 1
        finally:
            await runner.RUNNER.close_parks()
            await mcp_park.close()
    run(check())


def test_each_tool_round_reports_its_own_call_usage(env):
    # The binary's result reports the whole turn; each step must report only the API call it made.
    calls = [[100, 10, 1000, 5], [120, 0, 1110, 6], [130, 0, 1230, 7]]
    connect(env)
    env.scenario(tool_rounds=2, call_usage=calls)
    async def check():
        try:
            request, seen = body(), []
            for i in range(3):
                reply = body_of(await dispatch(env, request))
                seen.append(reply["usage"])
                if i < 2:
                    answer = reply["choices"][0]["message"]
                    request["messages"] += [answer, {"role": "tool", "tool_call_id": answer["tool_calls"][0]["id"],
                                                     "content": f"round {i}"}]
            assert [(u["prompt_tokens"], u["prompt_tokens_details"]["cached_tokens"], u["completion_tokens"],
                     u["completion_tokens_details"]["reasoning_tokens"]) for u in seen] == [(f + w + r, r, o, 1) for f, w, r, o in calls]
        finally:
            await runner.RUNNER.close_parks()
            await mcp_park.close()
    run(check())


def test_lost_park_discloses_rebuilt_in_responses(env):
    connect(env)
    async def check():
        try:
            await dispatch(env, body())
            await runner.RUNNER.close_parks()
            request = {"model": MODEL, "input": [{"role": "user", "content": "look it up"},
                {"type": "function_call", "call_id": "toolu_0", "name": "lookup", "arguments": '{"x":0}'},
                {"type": "function_call_output", "call_id": "toolu_0", "output": "already ran"}]}
            out = body_of(await dispatch(env, request, surface="responses"))
            assert out["metadata"]["plan_turn_start"] == "rebuilt"
            assert len(runs(env)) == 2
            assert "already ran" in json.dumps(runs(env)[1]["stdin"])
            assert "Go on from the last result." in json.dumps(runs(env)[1]["stdin"])
        finally:
            await runner.RUNNER.close_parks()
            await mcp_park.close()
    run(check())


def test_timeout_budget_restarts_after_a_park(env):
    from tests.test_claude_plan_runner import with_runner
    connect(env)
    kind = with_runner(timeout_seconds=1)
    async def check():
        try:
            first = body_of(await dispatch(env, body(), kind=kind))["choices"][0]["message"]
            await asyncio.sleep(1.1)
            out = await dispatch(env, follow_up(first), kind=kind)
            assert out.status_code == 200
            assert len(runs(env)) == 1
            assert runner.RUNNER.running("claude") == 0
        finally:
            await runner.RUNNER.close_parks()
            await mcp_park.close()
    run(check())


def test_a_lost_park_request_leaves_other_conversations_parked(env):
    # Two conversations of one caller share a park scope when neither sends a cache key; a request whose
    # results match no park (its own park was lost) must rebuild without ending the other conversation's park.
    connect(env)
    async def check():
        try:
            other = body()
            other["messages"][0]["content"] = "another task"
            await dispatch(env, other)
            parked_pid = runs(env)[0]["pid"]
            request = {"model": MODEL, "messages": [{"role": "user", "content": "look it up"},
                {"role": "assistant", "content": None, "tool_calls": [
                    {"id": "toolu_lost", "type": "function", "function": {"name": "lookup", "arguments": "{}"}}]},
                {"role": "tool", "tool_call_id": "toolu_lost", "content": "already ran"}], "tools": TOOLS}
            out = await dispatch(env, request)
            assert out.status_code == 200
            assert alive(parked_pid)
        finally:
            await runner.RUNNER.close_parks()
            await mcp_park.close()
    run(check())


def test_a_tool_run_keeps_the_lockdown_and_loads_only_the_callers_server(env):
    connect(env)
    async def check():
        try:
            await dispatch(env, body())
            record = runs(env)[0]
            argv = record["argv"]
            def after(flag):
                return argv[argv.index(flag) + 1]
            assert "--disallowedTools" not in argv
            assert after("--tools") == "" and after("--setting-sources") == ""
            assert after("--permission-mode") == "dontAsk" and "--strict-mcp-config" in argv
            assert after("--allowedTools") == "mcp__caller__*"
            servers = json.loads(open(after("--mcp-config")).read())["mcpServers"]
            assert list(servers) == ["caller"] and servers["caller"]["url"].startswith("http://127.0.0.1:")
            assert record["env"]["ENABLE_TOOL_SEARCH"] == "false"
            assert record["env"]["MCP_TOOL_TIMEOUT"] == str(1800 * 1000)
        finally:
            await runner.RUNNER.close_parks()
            await mcp_park.close()
    run(check())


def test_the_message_after_a_tool_turn_resumes_the_session(env):
    """The plan reads only what is new. Before, a tool result anywhere in the history sent all of it again as text."""
    connect(env)
    async def check():
        try:
            first = body_of(await dispatch(env, body()))["choices"][0]["message"]
            follow = follow_up(first)
            reply = body_of(await dispatch(env, follow))["choices"][0]["message"]["content"]
            follow["messages"] += [{"role": "assistant", "content": reply}, {"role": "user", "content": "and now"}]
            assert (await dispatch(env, follow)).status_code == 200
            one, two = runs(env)
            assert two["argv"][two["argv"].index("--resume") + 1] == one["argv"][one["argv"].index("--session-id") + 1]
            assert two["stdin"][0]["message"]["content"] == [{"type": "text", "text": "and now"}]
            other = {**follow, "tools": [{"type": "function", "function": {"name": "other"}}]}
            await dispatch(env, other)  # a session holds calls to the tools it was given
            assert "--resume" not in runs(env)[2]["argv"]
        finally:
            await runner.RUNNER.close_parks()
            await mcp_park.close()
    run(check())


@pytest.mark.parametrize("loss", ["run_ended", "changed_answer"])
def test_a_lost_tool_run_reads_only_its_last_step_again(env, monkeypatch, loss):
    """A long tool turn whose waiting run ended goes on in its session. Before, the plan read the whole chat again."""
    from tests.test_claude_plan_runner import spy_receipts
    connect(env)
    env.scenario(tool_rounds=3, tool_count=3)
    seen = spy_receipts(monkeypatch)
    async def check():
        try:
            request = body()
            for i in range(2):
                answer = body_of(await dispatch(env, request))["choices"][0]["message"]
                if i and loss == "run_ended":
                    await runner.RUNNER.close_parks()  # as at the end of its waiting time
                elif i:
                    answer = {**answer, "content": "the app changed this text"}
                request["messages"] += [answer, *({"role": "tool", "tool_call_id": call["id"], "content": f"round {i}"}
                                                  for call in answer["tool_calls"])]
            assert (await dispatch(env, request)).status_code == 200
            one, two = runs(env)
            assert two["argv"][two["argv"].index("--resume") + 1] == one["argv"][one["argv"].index("--session-id") + 1]
            # After the last of the three results, before the open calls: an earlier one would lose results.
            (session,) = env.home.glob(f"projects/*/{one['argv'][one['argv'].index('--session-id') + 1]}.jsonl")
            held = [text for text in json.loads(session.read_text()) if text.startswith("result ")]
            assert len(held) == 3
            assert "result " + two["argv"][two["argv"].index("--resume-session-at") + 1] == held[-1]
            assert len(two["stdin"][0]["message"]["content"]) == 1
            sent = json.dumps(two["stdin"])
            assert "round 1" in sent and "toolu_1_0" in sent and "Go on from the last result." in sent
            assert "round 0" not in sent and "look it up" not in sent
            assert [r.metadata["plan_turn_start"] for r in seen] == ["new", "continued", "resumed"]
        finally:
            await runner.RUNNER.close_parks()
            await mcp_park.close()
    run(check())


def test_a_run_that_is_ending_takes_no_more_requests(env):
    from tests.test_claude_plan_runner import with_runner
    connect(env)
    env.scenario(ignore_term=True)
    kind = with_runner(kill_grace_seconds=2)
    async def check():
        try:
            answer = body_of(await dispatch(env, body(), kind=kind))["choices"][0]["message"]
            (ending,) = runner.RUNNER._parks.values()
            stop = asyncio.create_task(ending._stop())
            await asyncio.sleep(0)
            assert (await dispatch(env, follow_up(answer), kind=kind)).status_code == 200
            assert len(runs(env)) == 2
            await stop
        finally:
            await runner.RUNNER.close_parks()
            await mcp_park.close()
    run(check())


def test_a_chat_read_again_without_tool_results_says_rebuilt(env, monkeypatch):
    from tests.test_claude_plan_runner import spy_receipts
    connect(env)
    seen = spy_receipts(monkeypatch)
    hello = [{"role": "user", "content": "hi"}]
    for messages in (hello, [*hello, {"role": "assistant", "content": "answered elsewhere"}, *hello]):
        assert run(dispatch(env, {"model": MODEL, "messages": messages})).status_code == 200
    assert [r.metadata["plan_turn_start"] for r in seen] == ["new", "rebuilt"]


def test_named_choice_instructs_the_model_to_use_the_requested_function(env):
    connect(env)
    env.scenario(follow_choice=True)
    request = {"model": MODEL, "input": "look it up", "tools": [
        {"type": "function", "name": "other"}, {"type": "function", **TOOLS[0]["function"]}],
        "tool_choice": {"type": "function", "name": "lookup"}}

    async def check():
        try:
            reply = body_of(await dispatch(env, request, surface="responses"))
            assert [item["name"] for item in reply["output"] if item["type"] == "function_call"] == ["lookup"]
        finally:
            await runner.RUNNER.close_parks()
            await mcp_park.close()
    run(check())


def _named(name):
    return {"type": "function", "function": {"name": name}}


@pytest.mark.parametrize("choice,next_choice", [
    ("required", "auto"), (_named("lookup"), "auto"), (_named("lookup"), _named("other.tool")),
    ("auto", "required"),
])
def test_a_demanded_call_is_asked_for_in_a_turn_of_its_own_and_lasts_one_step(env, choice, next_choice):
    connect(env)
    env.scenario(tool_rounds=1 if next_choice == "auto" else 2, follow_choice=True)
    request = body(tools=[*TOOLS, _named("other.tool")], tool_choice=choice)

    async def check():
        try:
            first = body_of(await dispatch(env, request))["choices"][0]["message"]
            assert first["tool_calls"][0]["function"]["name"] == "lookup"
            request["messages"] += [first, {"role": "tool", "tool_call_id": "toolu_0", "content": "done"}]
            request["tool_choice"] = next_choice
            second = body_of(await dispatch(env, request))["choices"][0]["message"]
            if next_choice == "auto":
                assert second["content"] == "done"
            else:
                wanted = "lookup" if next_choice == "required" else "other.tool"
                assert second["tool_calls"][0]["function"]["name"] == wanted
            # The held run answers a free step. A demand after tool results starts a new turn: a model does not obey
            # an instruction that stands inside a tool result.
            asked = ["For this turn" in json.dumps(one["stdin"]) for one in runs(env)]
            assert asked == ([True] if next_choice == "auto" else [choice != "auto", True])
            assert not any("For this turn" in one["system"] for one in runs(env))
        finally:
            await runner.RUNNER.close_parks()
            await mcp_park.close()
    run(check())


def test_named_choice_rejects_an_entire_parallel_group_before_streaming(env):
    from tests.test_claude_plan_runner import read_stream
    connect(env)
    request = body(tools=[*TOOLS, _named("other")], tool_choice=_named("lookup"))

    async def check():
        try:
            env.scenario(tool_count=2, tool_indices=[0, 1])
            stream = await read_stream(await dispatch(env, {**request, "stream": True}))
            assert "plan_tool_choice_unmet" in stream and "tool_calls" not in stream and "toolu_" not in stream
            env.scenario(tool_indices=[1])
            failed = await dispatch(env, request)
            assert failed.status_code == 502 and body_of(failed)["error"]["code"] == "plan_tool_choice_unmet"
            assert not runner.RUNNER._parks
        finally:
            await runner.RUNNER.close_parks()
            await mcp_park.close()
    run(check())


def test_broken_arguments_of_an_unchecked_tool_do_not_blame_another_tools_schema(env):
    connect(env)
    env.scenario(broken_arguments=True)
    request = body(tools=[*TOOLS, {"type": "function", "function": {
        "name": "other", "strict": True, "parameters": {"type": "object"}}}])

    async def check():
        try:
            failed = await dispatch(env, request)
            assert failed.status_code == 502 and body_of(failed)["error"]["code"] == "plan_upstream_error"
        finally:
            await runner.RUNNER.close_parks()
            await mcp_park.close()
    run(check())


def test_any_requires_a_call_even_when_the_model_answers_in_words(env):
    from gateway.protocols import anthropic
    from tests.test_claude_plan_runner import read_stream
    connect(env)
    env.scenario(tool_rounds=0, reply="just words")
    request = anthropic.messages_request_to_canonical({
        "model": MODEL, "max_tokens": 100, "messages": body()["messages"],
        "tools": [{"name": "lookup", "input_schema": {"type": "object"}}], "tool_choice": {"type": "any"}})

    async def check():
        try:
            response = await dispatch(env, request)
            assert response.status_code == 502
            assert body_of(response)["error"]["code"] == "plan_tool_choice_unmet"
            stream = await read_stream(await dispatch(env, {**request, "stream": True}))
            assert "plan_tool_choice_unmet" in stream and "just words" not in stream
        finally:
            await runner.RUNNER.close_parks()
            await mcp_park.close()
    run(check())


@pytest.mark.parametrize("part,kind,url", [
    ({"type": "image_url", "image_url": {"url": "https://example.test/shot"}}, "image", "https://example.test/shot"),
    ({"type": "file", "file": {"file_url": "https://example.test/doc.pdf"}}, "document", "https://example.test/doc.pdf"),
])
def test_linked_result_uses_transcript_then_resumes_the_same_session(env, part, kind, url):
    connect(env)

    async def check():
        try:
            message = body_of(await dispatch(env, body()))["choices"][0]["message"]
            follow = follow_up(message)
            follow["messages"][-1]["content"] = [part]
            env.scenario(tool_rounds=0)
            reply = body_of(await dispatch(env, follow))["choices"][0]["message"]
            sent = runs(env)[-1]["stdin"][0]["message"]["content"]
            assert [b for b in sent if "source" in b] == [{"type": kind, "source": {"type": "url", "url": url}}]
            assert not runner.RUNNER._parks
            follow["messages"] += [reply, {"role": "user", "content": "go on"}]
            assert (await dispatch(env, follow)).status_code == 200
            previous, last = runs(env)[-2:]
            assert last["argv"][last["argv"].index("--resume") + 1] == previous["argv"][previous["argv"].index("--session-id") + 1]
            assert url not in json.dumps(last["stdin"])
        finally:
            await runner.RUNNER.close_parks()
            await mcp_park.close()
    run(check())


def test_a_non_web_tool_address_is_refused_before_the_run(env):
    connect(env)
    request = {"model": MODEL, "input": [{"type": "function_call_output", "call_id": "c",
               "output": [{"type": "input_image", "image_url": "ftp://example.test/shot"}]}]}
    response = run(dispatch(env, request, surface="responses"))
    assert response.status_code == 400 and body_of(response)["error"]["param"] == "image_url"
    assert not runs(env)


def test_tool_links_and_inline_files_share_one_limit_across_parallel_results(env, monkeypatch):
    connect(env)
    monkeypatch.setattr(runner, "_MAX_SENT_PICTURES", 2)
    pdf = {"type": "input_file", "file_data": "data:application/pdf;base64,JVBERi0xLjQ="}
    image = {"type": "input_image", "image_url": "https://example.test/shot"}
    doc = {"type": "input_file", "file_url": "https://example.test/doc.pdf"}
    request = {"model": MODEL, "input": [
        {"type": "function_call_output", "call_id": "a", "output": [pdf, image]},
        {"type": "function_call_output", "call_id": "b", "output": [image, doc]}]}
    assert run(dispatch(env, request, surface="responses")).status_code == 200
    sent = runs(env)[-1]["stdin"][0]["message"]["content"]
    assert [b["type"] for b in sent if "source" in b] == ["document", "image"]
    text = "".join(b.get("text", "") for b in sent)
    assert "picture" in text and "PDF" in text and "example.test" not in text


def test_tool_pdf_keeps_readable_files_and_marks_broken_or_large_ones(env, monkeypatch):
    connect(env)
    monkeypatch.setattr(runner, "_MAX_SENT_IMAGE_BYTES", 32)
    pdf = "JVBERi0xLjQ="
    request = {"model": MODEL, "input": [{"type": "function_call_output", "call_id": "c",
               "output": [{"type": "input_file", "file_data": "data:application/pdf;base64," + data}
                          for data in (pdf, "AAAA", "JVBERi0x" * 6)]}]}
    response = run(dispatch(env, request, surface="responses"))
    assert response.status_code == 200
    sent = runs(env)[-1]["stdin"][0]["message"]["content"]
    assert [b["source"]["data"] for b in sent if b["type"] == "document"] == [pdf]
    text = "".join(b.get("text", "") for b in sent)
    assert "PDF could not be read" in text and "PDF too large to show" in text and "base64," not in text


def test_strict_calls_are_checked_before_any_arguments_reach_the_app(env):
    from tests.test_claude_plan_runner import read_stream
    connect(env)
    schema = {"type": "object", "$defs": {"zero": {"const": 0}},
              "properties": {"x": {"$ref": "#/$defs/zero"}}, "required": ["x"]}
    request = body(tools=[{"type": "function", "function": {"name": "lookup", "strict": True, "parameters": schema}}])

    async def check():
        try:
            valid = await read_stream(await dispatch(env, {**request, "stream": True}))
            chunks = [json.loads(line[6:]) for line in valid.splitlines() if line.startswith("data: {")]
            calls = [call for chunk in chunks for choice in chunk["choices"]
                     for call in choice["delta"].get("tool_calls", [])]
            assert json.loads("".join(call["function"]["arguments"] for call in calls)) == {"x": 0}
            await runner.RUNNER.close_parks()
            env.scenario(tool_count=2)  # x=0 followed by x=1, which fails the schema
            invalid = await read_stream(await dispatch(env, {**request, "stream": True}))
            assert "plan_strict_tool_mismatch" in invalid and "tool_calls" not in invalid
            assert not runner.RUNNER._parks
            failed = await dispatch(env, request)
            assert failed.status_code == 502 and body_of(failed)["error"]["code"] == "plan_strict_tool_mismatch"
        finally:
            await runner.RUNNER.close_parks()
            await mcp_park.close()
    run(check())


def test_schema_patterns_have_a_deadline_for_answers_and_strict_tools(env, monkeypatch):
    from gateway import plan_schemas
    connect(env)
    schema = {"type": "object", "patternProperties": {"^x$": {"type": "integer"}}}
    tool_request = body(tools=[{"type": "function", "function": {
        "name": "lookup", "strict": True, "parameters": schema}}])
    answer_request = body(tools=[], response_format={"type": "json_schema", "json_schema": {
        "name": "reply", "strict": True, "schema": {"properties": {"answer": {"pattern": ".+"}}}}})

    async def check():
        try:
            assert (await dispatch(env, answer_request)).status_code == 200
            assert (await dispatch(env, tool_request)).status_code == 200
            await runner.RUNNER.close_parks()
            # The hermetic runner forbids signalling even a child. Simulate only the timeout from subprocess.run.
            import subprocess
            original = subprocess.run

            def expire(command, **options):
                if command[-1] != plan_schemas.__file__:
                    return original(command, **options)
                assert 0 < options["timeout"] <= 5
                raise subprocess.TimeoutExpired(command, options["timeout"])

            monkeypatch.setattr(subprocess, "run", expire)
            for request in (answer_request, tool_request):
                failed = await dispatch(env, request)
                assert failed.status_code == 502 and body_of(failed)["error"]["code"] == "plan_schema_check_timeout"
                assert not runner.RUNNER._parks
        finally:
            await runner.RUNNER.close_parks()
            await mcp_park.close()
    run(check())
