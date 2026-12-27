"""Synthetic whole-answer journeys; no product imports or live providers."""
import json
import socket
import uuid

import httpx

USAGE = {"prompt_tokens": 3, "completion_tokens": 5, "total_tokens": 8}
TEXT = "A complete fixture answer."
TOOLS = [
    {"id": "call_alpha", "type": "function", "function": {"name": "lookup", "arguments": '{"number":7}'}},
    {"id": "call_beta", "type": "function", "function": {"name": "empty", "arguments": "{}"}},
]
# Case definitions are shared by the stand-in and the independent wire oracle.
CASES = {
    "plain": ({"content": TEXT}, "stop"),
    "limit": ({"content": "An unfinished",}, "length"),
    "thinking": ({"content": TEXT, "reasoning_content": "Synthetic preparation."}, "stop"),
    "structured": ({"content": '{"number":7}'}, "stop"),
    "one-tool": ({"content": None, "tool_calls": TOOLS[:1]}, "tool_calls"),
    "two-tools": ({"content": None, "tool_calls": TOOLS}, "tool_calls"),
    # An engine that stops at its limit in the middle of the second call. The first call takes no arguments.
    "cut-tools": ({"content": None, "tool_calls": [
        {"id": "call_beta", "type": "function", "function": {"name": "empty", "arguments": ""}},
        {"id": "call_alpha", "type": "function", "function": {"name": "lookup", "arguments": '{"num'}}]}, "length"),
    "tool-result": ({"content": "The tool returned seven."}, "stop"),
    "refuse": ({"content": None, "refusal": "Fixture refusal."}, "stop"),
    "reject": ({}, "stop"),
    "broken": ({"content": "A partial"}, "stop"),
    "unfinished": ({"content": "A partial"}, None),
}
FUNCTIONS = [
    {"name": "lookup", "description": "Fixture lookup", "parameters": {"type": "object", "properties": {"number": {"type": "integer"}}, "required": ["number"]}},
    {"name": "empty", "description": "Fixture empty", "parameters": {"type": "object", "properties": {}}},
]


def stand_in(handler, body, model, cases):
    """Return False for the recipe's original question-dependent engine."""
    # Deliberately selected by a unique per-journey synthetic marker.
    wire = json.dumps(body.get("messages", []))
    name = next((name for name, marker in cases.items() if marker in wire), None)
    if name is None:
        return False
    if body.get("model") != model or name == "reject":
        handler.send(400, {"error": {"message": "synthetic engine rejected request", "type": "invalid_request_error", "code": "fixture_failure"}})
        return True
    message, finish = CASES[name]
    identifier = "chatcmpl-" + uuid.uuid4().hex
    base = {"id": identifier, "created": 1, "model": model}
    if not body.get("stream") and name == "broken":
        whole = json.dumps({**base, "object": "chat.completion", "choices": [{"index": 0, "message": {"role": "assistant", **message}, "finish_reason": finish}], "usage": USAGE}).encode()
        handler.send_response(200)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(whole)))
        handler.end_headers()
        handler.wfile.write(whole[:whole.index(b"partial") + 7])
        handler.wfile.flush()
        handler.close_connection = True
        handler.connection.shutdown(socket.SHUT_WR)
        return True
    if not body.get("stream"):
        handler.send(200, {**base, "object": "chat.completion", "choices": [
            {"index": 0, "message": {"role": "assistant", **message}, "finish_reason": finish}], "usage": USAGE})
        return True
    handler.send_response(200)
    handler.send_header("Content-Type", "text/event-stream")
    handler.send_header("Connection", "close")
    handler.end_headers()

    def event(delta, reason=None):
        chunk = {**base, "object": "chat.completion.chunk", "choices": [{"index": 0, "delta": delta, "finish_reason": reason}]}
        handler.wfile.write(("data: " + json.dumps(chunk) + "\n\n").encode())
        handler.wfile.flush()

    event({"role": "assistant"})
    for key, value in message.items():
        if key == "tool_calls":
            for i, call in enumerate(value):
                fn = call["function"]
                event({"tool_calls": [{"index": i, "id": call["id"], "type": "function", "function": {"name": fn["name"], "arguments": ""}}]})
                for part in (fn["arguments"][:1], fn["arguments"][1:]):
                    event({"tool_calls": [{"index": i, "function": {"arguments": part}}]})
        elif isinstance(value, str):
            event({key: value[:len(value)//2]})
            event({key: value[len(value)//2:]})
    if name == "broken":
        handler.close_connection = True
        handler.connection.shutdown(socket.SHUT_WR)
        return True
    event({}, finish)
    handler.wfile.write(("data: " + json.dumps({**base, "object": "chat.completion.chunk", "choices": [], "usage": USAGE}) + "\n\ndata: [DONE]\n\n").encode())
    handler.wfile.flush()
    return True


def sse(response):
    data = []
    for line in response.text.splitlines():
        if line.startswith("data:"):
            raw = line[5:].strip()
            data.append(raw if raw == "[DONE]" else json.loads(raw))
    return data


def tools_from_openai(calls):
    return [(c["id"], c["function"]["name"], json.loads(c["function"]["arguments"])) for c in calls]


def usage_from(data, keys):
    return tuple(data.get(k) for k in keys)


def plain_view(protocol, data):
    if protocol == "chat":
        choice, = data["choices"]
        msg = choice["message"]
        return (msg["role"], msg.get("content") or "", choice["finish_reason"],
                usage_from(data["usage"], ("prompt_tokens", "completion_tokens", "total_tokens")))
    if protocol == "responses":
        blocks = [b for item in data["output"] if item["type"] == "message" for b in item["content"]]
        return ("assistant", "".join(b["text"] for b in blocks if b["type"] == "output_text"),
                data["status"], usage_from(data["usage"], ("input_tokens", "output_tokens", "total_tokens")))
    if protocol == "anthropic":
        return (data["role"], "".join(b["text"] for b in data["content"] if b["type"] == "text"),
                data["stop_reason"], usage_from(data["usage"], ("input_tokens", "output_tokens")))
    return ("assistant" if protocol == "generate" else data["message"]["role"],
            data["response"] if protocol == "generate" else data["message"]["content"],
            (data["done"], data["done_reason"]), usage_from(data, ("prompt_eval_count", "eval_count")))


def stream_view(protocol, response):
    if protocol == "chat":
        parts = sse(response)
        chunks = [p for p in parts if isinstance(p, dict)]
        choices = [c for p in chunks for c in p["choices"]]
        roles = [c["delta"]["role"] for c in choices if c["delta"].get("role")]
        usages = [p["usage"] for p in chunks if p.get("usage")]
        return ("assistant" if roles and set(roles) == {"assistant"} else roles,
                "".join(c["delta"].get("content") or "" for c in choices),
                [c["finish_reason"] for c in choices if c.get("finish_reason")],
                usage_from(usages[-1], ("prompt_tokens", "completion_tokens", "total_tokens")),
                parts.count("[DONE]"), parts[-1] == "[DONE]")
    if protocol == "responses":
        parts = sse(response)
        events = [p for p in parts if isinstance(p, dict)]
        end = [p for p in events if p["type"] in ("response.completed", "response.incomplete", "response.failed")]
        terminal, = end
        return (plain_view(protocol, terminal["response"]),
                "".join(p["delta"] for p in events if p["type"] == "response.output_text.delta"),
                terminal["type"], events[-1] == terminal)
    if protocol == "anthropic":
        events = sse(response)
        start, = [p["message"] for p in events if p.get("type") == "message_start"]
        delta, = [p for p in events if p.get("type") == "message_delta"]
        return (start["role"], "".join(p["delta"]["text"] for p in events if p.get("type") == "content_block_delta" and p["delta"]["type"] == "text_delta"),
                delta["delta"]["stop_reason"], (delta["usage"].get("input_tokens") or start["usage"].get("input_tokens"), delta["usage"].get("output_tokens")),
                sum(p.get("type") == "message_stop" for p in events), events[-1].get("type") == "message_stop")
    events = [json.loads(line) for line in response.text.splitlines() if line.strip()]
    end, = [p for p in events if p.get("done") is True]
    text = "".join(p.get("response", "") if protocol == "generate" else p.get("message", {}).get("content", "") for p in events)
    return (text, end["done_reason"], usage_from(end, ("prompt_eval_count", "eval_count")), events[-1] == end)


def answers_in_every_form(run):
    run.answer_cases = {name: "fixture-case-" + uuid.uuid4().hex for name in CASES}
    run.secrets.extend(run.answer_cases.values())
    run.first()
    failures = []
    model = "fixture-public"
    routes = {"chat": "/openai/v1/chat/completions", "responses": "/openai/v1/responses",
              "anthropic": "/anthropic/v1/messages", "ollama": "/ollama/api/chat", "generate": "/ollama/api/generate"}

    def post(protocol, case, stream=False, extra=None, path=None):
        marker = run.answer_cases[case]
        user = {"role": "user", "content": marker}
        body = {"model": model, "stream": stream}
        if protocol == "responses":
            body["input"] = marker
            body["store"] = False
        elif protocol == "generate":
            body["prompt"] = marker
        else:
            body["messages"] = [user]
        if protocol == "anthropic":
            body["max_tokens"] = 64
        if protocol == "chat" and stream:
            body["stream_options"] = {"include_usage": True}
        body.update(extra or {})
        return run.client.post(path or routes[protocol], headers={"Authorization": "Bearer " + run.key, "anthropic-version": "2023-06-01",
            "X-Azizam-Tag": "verify-" + uuid.uuid4().hex}, json=body)

    def compare(name, expected, fn, known=None):
        """`known` is the exact wrong answer of today's gateway. Any other wrong answer is red."""
        try:
            seen = fn()
        except (ValueError, KeyError, TypeError, IndexError, httpx.HTTPError, AttributeError) as exc:
            seen = f"{type(exc).__name__}: {exc}"[:200]
        if seen == expected:
            print("PASS answers-in-every-form/" + name, flush=True)
            if known is not None:
                print(f"NOTE answers-in-every-form/{name}: works now, take its known mark away", flush=True)
        elif known is not None and seen == known:
            # A fault of today's gateway. It doesn't make the run red. Take `known` away in the change that repairs it.
            print(f"KNOWN answers-in-every-form/{name}: expected {str(expected)[:400]}; saw {str(seen)[:400]}", flush=True)
        else:
            print(f"FAIL answers-in-every-form/{name}: expected {str(expected)[:400]}; saw {str(seen)[:400]}", flush=True)
            failures.append(name)

    def success(protocol, name, **kw):
        response = post(protocol, name, **kw)
        if response.status_code != 200:
            raise ValueError(f"HTTP {response.status_code} {response.text[:150]}")
        return response

    for protocol in routes:
        reason = {"chat":"stop", "responses":"completed", "anthropic":"end_turn"}.get(protocol, (True,"stop"))
        usage = (3,5,8) if protocol in {"chat","responses"} else (3,5)
        expected = ("assistant",TEXT,reason,usage)
        compare(protocol+"/plain", expected, lambda: plain_view(protocol, success(protocol,"plain").json()))
        compare(protocol+"/alias", expected, lambda: plain_view(protocol, success(protocol,"plain",path=routes[protocol].replace("/openai","").replace("/anthropic","").replace("/ollama","")).json()))
        if protocol == "chat":
            expected_stream = ("assistant",TEXT,["stop"],usage,1,True)
        elif protocol == "responses":
            expected_stream = (expected,TEXT,"response.completed",True)
        elif protocol == "anthropic":
            expected_stream = ("assistant",TEXT,"end_turn",usage,1,True)
        else:
            expected_stream = (TEXT,"stop",usage,True)
        compare(protocol+"/stream",expected_stream,lambda:stream_view(protocol,success(protocol,"plain",stream=True)))
        limit_reason = {"chat":"length","responses":"incomplete","anthropic":"max_tokens"}.get(protocol,(True,"length"))
        compare(protocol+"/limit",("assistant","An unfinished",limit_reason,usage),lambda:plain_view(protocol,success(protocol,"limit").json()))
        compare(protocol+"/engine-error",True,lambda:post(protocol,"reject").status_code >= 400)

    # Real request/response conversations and function calls. The upstream
    # request must contain the full roles/content, not simply the final marker.
    marker=run.answer_cases["plain"]
    msgs=[{"role":"system","content":"Synthetic instruction."},{"role":"user","content":"First question."},
          {"role":"assistant","content":"First answer."},{"role":"user","content":marker}]
    def context():
        result=success("chat","plain",extra={"messages":msgs})
        observed=run.answer_requests[-1].get("messages")
        return (plain_view("chat",result.json()), [(m["role"],m["content"]) for m in observed])
    compare("chat/context",(("assistant",TEXT,"stop",(3,5,8)),[(m["role"],m["content"]) for m in msgs]),context)

    openai_tools=[{"type":"function","function":f} for f in FUNCTIONS]
    for case in ("one-tool","two-tools"):
        expected_calls=tools_from_openai(CASES[case][0]["tool_calls"])
        def tool_answer():
            row=success("chat",case,extra={"tools":openai_tools}).json()["choices"][0]
            return (row["finish_reason"],tools_from_openai(row["message"]["tool_calls"]))
        compare("chat/"+case,("tool_calls",expected_calls),tool_answer)
        def response_calls():
            value=success("responses",case,extra={"tools":[{"type":"function",**f} for f in FUNCTIONS]}).json()
            return [(c["call_id"],c["name"],json.loads(c["arguments"])) for c in value["output"] if c["type"]=="function_call"]
        compare("responses/"+case,expected_calls,response_calls)
        def anthropic_calls():
            value=success("anthropic",case,extra={"tools":[{"name":f["name"],"description":f["description"],"input_schema":f["parameters"]} for f in FUNCTIONS]}).json()
            return (value["stop_reason"],[(c["id"],c["name"],c["input"]) for c in value["content"] if c["type"]=="tool_use"])
        compare("anthropic/"+case,("tool_use",expected_calls),anthropic_calls)
        def ollama_calls():
            value=success("ollama",case,extra={"tools":openai_tools}).json()
            return (value["done"],[(c["id"],c["function"]["name"],c["function"]["arguments"]) for c in value["message"]["tool_calls"]])
        compare("ollama/"+case,(True,expected_calls),ollama_calls)
        def streamed_chat_calls():
            parts=sse(success("chat",case,stream=True,extra={"tools":openai_tools}))
            slots={}
            for p in parts:
                if not isinstance(p,dict):
                    continue
                for c in p["choices"]:
                    for call in c["delta"].get("tool_calls",[]):
                        slot=slots.setdefault(call["index"],{"id":"","name":"","arguments":""})
                        if call.get("id"): slot["id"]=call["id"]
                        fn=call.get("function",{})
                        if fn.get("name"): slot["name"]+=fn["name"]
                        slot["arguments"]+=fn.get("arguments") or ""
            return ([(s["id"],s["name"],json.loads(s["arguments"])) for _,s in sorted(slots.items())],parts.count("[DONE]"))
        compare("chat/"+case+"/stream",(expected_calls,1),streamed_chat_calls)
        def streamed_response_calls():
            events=sse(success("responses",case,stream=True,extra={"tools":[{"type":"function",**f} for f in FUNCTIONS]}))
            end,=[p for p in events if isinstance(p,dict) and p.get("type")=="response.completed"]
            return [(c["call_id"],c["name"],json.loads(c["arguments"])) for c in end["response"]["output"] if c["type"]=="function_call"]
        compare("responses/"+case+"/stream",expected_calls,streamed_response_calls)

    # Each way in, whole and as a stream: an answer that the limit cut still says so, and keeps its complete call.
    tools={"chat":openai_tools,"ollama":openai_tools,"responses":[{"type":"function",**f} for f in FUNCTIONS],
           "anthropic":[{"name":f["name"],"description":f["description"],"input_schema":f["parameters"]} for f in FUNCTIONS]}
    said={"chat":"length","ollama":"length","responses":"max_output_tokens","anthropic":"max_tokens"}
    for protocol in tools:
        for stream in (False,True):
            def cut():
                response=post(protocol,"cut-tools",stream=stream,extra={"tools":tools[protocol]})
                return (response.status_code,said[protocol] in response.text,"call_beta" in response.text or protocol=="ollama" and '"empty"' in response.text)
            compare(protocol+"/calls-cut-by-the-limit"+("/stream" if stream else ""),(200,True,True),cut)

    def tool_result():
        msg=[{"role":"user","content":"Find the number."},{"role":"assistant","content":None,"tool_calls":TOOLS[:1]},
             {"role":"tool","tool_call_id":"call_alpha","content":run.answer_cases["tool-result"]}]
        value=success("chat","tool-result",extra={"messages":msg,"tools":openai_tools}).json()
        sent=run.answer_requests[-1]["messages"][-1]
        return (plain_view("chat",value),sent.get("role"),sent.get("tool_call_id"),sent.get("content"))
    compare("chat/tool-result",(("assistant","The tool returned seven.","stop",(3,5,8)),"tool","call_alpha",run.answer_cases["tool-result"]),tool_result)
    compare("chat/structured",({"number":7},"json_object"),lambda:(json.loads(success("chat","structured",extra={"response_format":{"type":"json_object"}}).json()["choices"][0]["message"]["content"]),run.answer_requests[-1]["response_format"]["type"]))
    compare("responses/structured",{"number":7},lambda:json.loads(plain_view("responses",success("responses","structured",extra={"text":{"format":{"type":"json_schema","name":"fixture","schema":{"type":"object","properties":{"number":{"type":"integer"}},"required":["number"],"additionalProperties":False},"strict":True}}}).json())[1]))
    compare("chat/reasoning",(TEXT,"Synthetic preparation."),lambda:(lambda msg:(msg["content"],msg["reasoning_content"]))(success("chat","thinking").json()["choices"][0]["message"]))
    compare("responses/reasoning",[TEXT,"Synthetic preparation."],lambda:(lambda value:[plain_view("responses",value)[1],"".join(b["text"] for x in value["output"] if x["type"]=="reasoning" for b in x["content"] if b["type"]=="reasoning_text")])(success("responses","thinking").json()))
    compare("anthropic/reasoning",(TEXT,"Synthetic preparation."),lambda:(lambda value:(plain_view("anthropic",value)[1],"".join(b["thinking"] for b in value["content"] if b["type"]=="thinking")))(success("anthropic","thinking",extra={"thinking":{"type":"enabled","budget_tokens":1024},"max_tokens":2048}).json()))
    compare("responses/refusal",["Fixture refusal."],lambda:[b["refusal"] for x in success("responses","refuse").json()["output"] if x["type"]=="message" for b in x["content"] if b["type"]=="refusal"],known=[])
    compare("responses/limit-reason",{"reason":"max_output_tokens"},lambda:success("responses","limit").json()["incomplete_details"])

    # The engine's stream ends in the middle. Each way in keeps the text so far, says that something went wrong, and never calls the answer complete.
    sent = CASES["broken"][0]["content"]
    for protocol in routes:
        def interrupted():
            text, told, complete, left = "", "", False, ""
            body = {"model": model, "stream": True, **({"prompt": run.answer_cases["broken"]} if protocol == "generate" else {"input": run.answer_cases["broken"], "store": False} if protocol == "responses"
                    else {"messages": [{"role": "user", "content": run.answer_cases["broken"]}]}), **({"max_tokens": 64} if protocol == "anthropic" else {})}
            try:
                with run.client.stream("POST", routes[protocol], json=body, headers={"Authorization": "Bearer " + run.key, "anthropic-version": "2023-06-01"}) as response:
                    for line in response.iter_lines():
                        line = line.removeprefix("data:").strip()
                        if line == "[DONE]":
                            left += " then [DONE]"
                        if not line.startswith("{"):
                            continue
                        event = json.loads(line)
                        kind = event.get("type")
                        text += "".join(c.get("delta", {}).get("content") or "" for c in event.get("choices", []))
                        if kind == "response.output_text.delta":
                            text += event["delta"]
                        if kind == "content_block_delta":
                            text += event["delta"].get("text", "")
                        text += event.get("response", "") if protocol == "generate" else (event.get("message") or {}).get("content", "") if protocol == "ollama" else ""
                        problem = event.get("error") or (event.get("response") or {}).get("error") if protocol != "generate" else event.get("error")
                        told = told or (json.dumps(problem) if problem else "")
                        complete = complete or event.get("done") is True or kind in ("response.completed", "message_stop") or any(c.get("finish_reason") for c in event.get("choices", []))
            except httpx.TransportError as error:
                told = told or f"the connection broke ({type(error).__name__})"
            print(f"NOTE answers-in-every-form/{protocol}/interruption: text {text!r}; told {told or 'nothing'}{left}; shown as complete: {complete}", flush=True)
            return (text, bool(told), complete)
        compare(protocol + "/interruption", (sent[:len(sent)//2] + sent[len(sent)//2:], True, False), interrupted, known=(sent, False, True))
    # The same for a whole answer: the engine breaks off in the middle of it, or hands over a part without saying why it ended.
    for case in ("broken", "unfinished"):
        for protocol in routes:
            def refused():
                before = len(run.answer_requests)
                response = post(protocol, case)
                print(f"NOTE answers-in-every-form/{protocol}/{case}-whole: HTTP {response.status_code} {response.text[:420]}; the engine was asked {len(run.answer_requests) - before} times", flush=True)
                if response.status_code >= 500 and response.json().get("error"):
                    return "refused with a reason"
                return response.status_code, plain_view(protocol, response.json())[1]
            compare(f"{protocol}/{case}-whole", "refused with a reason", refused, known=(200, CASES[case][0]["content"]) if case == "unfinished" else None)
    if failures:
        # ValueError is caught by verify's general journey exception handler.
        raise ValueError(f"{len(failures)} answer claims failed")
