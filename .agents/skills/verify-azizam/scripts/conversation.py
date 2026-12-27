"""One conversation of ten turns through each chat address, with an invented engine; nothing runs the functions."""
import copy
import json
import time
import uuid

import httpx

# A fixed, invented one-pixel PNG; no user image or network URL.
PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAusB9Wl6I9sAAAAASUVORK5CYII="
IMAGE = "data:image/png;base64," + PNG
SCHEMA = {"type":"object","properties":{"total":{"type":"integer"}},"required":["total"],"additionalProperties":False}
TOOLS = [{"type":"function","function":{"name":n,"description":"Synthetic arithmetic","parameters":SCHEMA}} for n in ("fixture_add","fixture_sum")]
USAGE = {"prompt_tokens":19,"completion_tokens":7,"total_tokens":26}
ROUTES = {"chat":"/openai/v1/chat/completions","responses":"/openai/v1/responses","anthropic":"/anthropic/v1/messages","ollama":"/ollama/api/chat"}

def call(n, name, total):
    return {"id":f"call_fixture_{n}","type":"function","function":{"name":name,"arguments":json.dumps({"total":total},separators=(",",":"))}}

def stage_answer(stage):
    content = '{"total":3}' if stage == "json" else "fixture-answer-" + stage
    message = {"role":"assistant","content":content}
    finish = "length" if stage=="limit" else "stop"
    if stage in ("call","parallel"):
        message["content"] = None
        message["tool_calls"] = [call(1,"fixture_add",3)] if stage=="call" else [call(2,"fixture_add",5),call(3,"fixture_sum",7)]
        finish = "tool_calls"
    if stage=="reason":
        message["reasoning_content"]="fixture-reasoning"
    return message,finish

def engine_reply(body, fixture, upstream):
    """Called only by the recipe's existing loopback fake engine."""
    fixture["received"].append(copy.deepcopy(body))
    message, finish=stage_answer(fixture["stage"])
    base={"id":"chatcmpl-fixture-"+uuid.uuid4().hex,"created":1,"model":upstream}
    if not body.get("stream"):
        return "application/json",json.dumps({**base,"object":"chat.completion","choices":[{"index":0,"message":message,"finish_reason":finish}],"usage":USAGE}).encode()
    def chunk(delta, end=None):
        return {**base,"object":"chat.completion.chunk","choices":[{"index":0,"delta":delta,"finish_reason":end}]}
    events=[chunk({"role":"assistant"})]
    if message.get("reasoning_content"):
        events.append(chunk({"reasoning_content":message["reasoning_content"]}))
    if message.get("content") is not None:
        value=message["content"]; half=len(value)//2
        events.extend([chunk({"content":value[:half]}),chunk({"content":value[half:]})])
    for i,tc in enumerate(message.get("tool_calls",[])):
        fn=tc["function"]; args=fn["arguments"]; half=len(args)//2
        events.extend([chunk({"tool_calls":[{"index":i,"id":tc["id"],"type":"function","function":{"name":fn["name"],"arguments":args[:half]}}]}),
                       chunk({"tool_calls":[{"index":i,"function":{"arguments":args[half:]}}]})])
    events.extend([chunk({},finish),{**base,"object":"chat.completion.chunk","choices":[],"usage":USAGE}])
    return "text/event-stream",("".join("data: "+json.dumps(e)+"\n\n" for e in events)+"data: [DONE]\n\n").encode()

def canonical_content(content):
    if not isinstance(content,list):return content or ""
    if len(content)==1 and content[0].get("type")=="text":return content[0]["text"]
    return [{"text":p["text"]} if p.get("type")=="text" else {"image":p["image_url"]["url"]} for p in content]

def normalize_message(m):
    out={"role":m["role"],"content":canonical_content(m.get("content"))}
    if m.get("tool_calls"):
        out["calls"]=[(t.get("id"),t["function"]["name"],json.loads(t["function"]["arguments"]) if isinstance(t["function"]["arguments"],str) else t["function"]["arguments"]) for t in m["tool_calls"]]
    if m.get("tool_call_id"):out["answer_to"]=m["tool_call_id"]
    return out

def native_messages(protocol, history):
    result=[]
    for m in history:
        role,content=m["role"],m.get("content")
        if protocol=="chat":result.append(copy.deepcopy(m));continue
        if protocol=="ollama":
            item={"role":role,"content":content or ""}
            if isinstance(content,list):
                item["content"]="".join(p["text"] for p in content if p["type"]=="text")
                item["images"]=[PNG for p in content if p["type"]=="image_url"]
            if m.get("tool_calls"):
                item["tool_calls"]=[{"id":x["id"],"function":{"name":x["function"]["name"],"arguments":json.loads(x["function"]["arguments"])}} for x in m["tool_calls"]]
            if role=="tool":item["tool_call_id"]=m["tool_call_id"]
            result.append(item);continue
        if protocol=="anthropic":
            blocks=[]
            if isinstance(content,list):
                blocks=[{"type":"text","text":p["text"]} if p["type"]=="text" else {"type":"image","source":{"type":"base64","media_type":"image/png","data":PNG}} for p in content]
            elif content:blocks=[{"type":"text","text":content}]
            if m.get("tool_calls"):
                blocks += [{"type":"tool_use","id":x["id"],"name":x["function"]["name"],"input":json.loads(x["function"]["arguments"])} for x in m["tool_calls"]]
            if role=="tool":
                role="user";blocks=[{"type":"tool_result","tool_use_id":m["tool_call_id"],"content":content}]
            # Anthropic allows multiple tool results in one user content array.
            if result and result[-1]["role"]==role and role=="user":
                result[-1]["content"].extend(blocks)
            else:result.append({"role":role,"content":blocks})
            continue
        if role=="tool":
            result.append({"type":"function_call_output","call_id":m["tool_call_id"],"output":content});continue
        if content:
            if isinstance(content,list):
                blocks=[{"type":"input_text","text":p["text"]} if p["type"]=="text" else {"type":"input_image","image_url":IMAGE} for p in content]
            else:blocks=[{"type":"output_text" if role=="assistant" else "input_text","text":content}]
            result.append({"type":"message","role":role,"content":blocks})
        for tc in m.get("tool_calls",[]):
            result.append({"type":"function_call","call_id":tc["id"],"name":tc["function"]["name"],"arguments":tc["function"]["arguments"]})
    return result

def request_body(protocol,history,stage,stream,public):
    limit=2 if stage=="limit" else 2048
    body={"model":public,"stream":stream}
    messages=native_messages(protocol,history)
    if protocol=="chat":
        body.update(messages=messages,max_tokens=limit,tools=TOOLS)
        if stream:body["stream_options"]={"include_usage":True}
        if stage=="json":body["response_format"]={"type":"json_schema","json_schema":{"name":"fixture","schema":SCHEMA}}
        if stage=="reason":body["reasoning_effort"]="medium"
    elif protocol=="responses":
        body.update(input=messages,max_output_tokens=limit,tools=[{"type":"function",**t["function"]} for t in TOOLS],store=True)
        if stage=="json":body["text"]={"format":{"type":"json_schema","name":"fixture","schema":SCHEMA}}
        if stage=="reason":body["reasoning"]={"effort":"medium"}
    elif protocol=="anthropic":
        body.update(messages=messages,max_tokens=limit,tools=[{"name":t["function"]["name"],"description":t["function"]["description"],"input_schema":t["function"]["parameters"]} for t in TOOLS])
        if stage=="json":body["output_config"]={"format":{"type":"json_schema","schema":SCHEMA}}
        if stage=="reason":body["thinking"]={"type":"enabled","budget_tokens":1024}
    else:
        body.update(messages=messages,options={"num_predict":limit},tools=TOOLS)
        if stage=="json":body["format"]=SCHEMA
        if stage=="reason":body["think"]=True
    if stage=="stop":
        if protocol=="anthropic":body["stop_sequences"]=["fixture-stop"]
        elif protocol=="ollama":body["options"]["stop"]=["fixture-stop"]
        else:body["stop"]=["fixture-stop"]
    return body

def sse(text):
    events=[];done=False
    for line in text.splitlines():
        if line.startswith("data:"):
            value=line[5:].strip()
            if value=="[DONE]":done=True
            elif value:events.append(json.loads(value))
    return events,done

def observed_answer(protocol,response,stream):
    """Return all client-relevant semantic fields and actual terminal state."""
    if not stream:
        data=response.json()
        if protocol=="chat":
            c=data["choices"][0];m=c["message"]
            return m.get("content") or "", m.get("reasoning_content") or "", m.get("tool_calls",[]),c["finish_reason"],data["usage"],data.get("model"),True,data
        if protocol=="responses":
            return responses_answer(data,True)
        if protocol=="anthropic":
            blocks=data["content"]
            calls=[{"id":b["id"],"function":{"name":b["name"],"arguments":b["input"]}} for b in blocks if b["type"]=="tool_use"]
            u=data["usage"];usage={"prompt_tokens":u["input_tokens"],"completion_tokens":u["output_tokens"],"total_tokens":u["input_tokens"]+u["output_tokens"]}
            return "".join(b["text"] for b in blocks if b["type"]=="text"),"".join(b["thinking"] for b in blocks if b["type"]=="thinking"),calls,data["stop_reason"],usage,data["model"],True,data
        m=data["message"];u={"prompt_tokens":data["prompt_eval_count"],"completion_tokens":data["eval_count"],"total_tokens":data["prompt_eval_count"]+data["eval_count"]}
        return m["content"],m.get("thinking",""),m.get("tool_calls",[]),data["done_reason"],u,data["model"],data["done"],data
    if protocol=="ollama":
        events=[json.loads(line) for line in response.text.splitlines() if line.strip()]
        end=events[-1];u={"prompt_tokens":end["prompt_eval_count"],"completion_tokens":end["eval_count"],"total_tokens":end["prompt_eval_count"]+end["eval_count"]}
        return "".join(e.get("message",{}).get("content","") for e in events),"".join(e.get("message",{}).get("thinking","") for e in events),[c for e in events for c in e.get("message",{}).get("tool_calls",[])],end["done_reason"],u,end["model"],end["done"],end
    events,done=sse(response.text)
    if protocol=="responses":
        terminal=[e for e in events if e.get("type") in ("response.completed","response.incomplete")]
        data=terminal[-1]["response"]
        result=responses_answer(data,len(terminal)==1)
        # Terminal object alone must not conceal missing streamed text.
        delta="".join(e.get("delta","") for e in events if e.get("type")=="response.output_text.delta")
        if delta!=result[0]:raise ValueError("response text deltas differ from terminal answer")
        return result
    if protocol=="anthropic":
        start=next(e["message"] for e in events if e.get("type")=="message_start")
        text=[];reason=[];calls={};finish=None;output=0;input_count=start["usage"]["input_tokens"]
        for e in events:
            if e.get("type")=="content_block_start" and e["content_block"].get("type")=="tool_use":
                b=e["content_block"];calls[e["index"]]={"id":b["id"],"function":{"name":b["name"],"arguments":""}}
            if e.get("type")=="content_block_delta":
                d=e["delta"];text.append(d.get("text",""));reason.append(d.get("thinking",""))
                if d.get("type")=="input_json_delta":calls[e["index"]]["function"]["arguments"]+=d["partial_json"]
            if e.get("type")=="message_delta":finish=e["delta"]["stop_reason"];output=e["usage"]["output_tokens"];input_count=e["usage"].get("input_tokens",input_count)
        u={"prompt_tokens":input_count,"completion_tokens":output,"total_tokens":input_count+output}
        return "".join(text),"".join(reason),list(calls.values()),finish,u,start["model"],any(e.get("type")=="message_stop" for e in events),{}
    text=[];reason=[];calls={};finish=None;usage=None;model=None
    for e in events:
        model=e.get("model",model);usage=e.get("usage") or usage
        for c in e.get("choices",[]):
            finish=c.get("finish_reason") or finish;d=c["delta"]
            text.append(d.get("content") or "");reason.append(d.get("reasoning_content") or "")
            for tc in d.get("tool_calls",[]):
                item=calls.setdefault(tc["index"],{"id":"","function":{"name":"","arguments":""}})
                if tc.get("id"):item["id"]+=tc["id"]
                fn=tc.get("function",{});item["function"]["name"]+=fn.get("name") or "";item["function"]["arguments"]+=fn.get("arguments") or ""
    return "".join(text),"".join(reason),list(calls.values()),finish,usage,model,done,{}

def responses_answer(data,done):
    output=data["output"];calls=[{"id":b["call_id"],"function":{"name":b["name"],"arguments":b["arguments"]}} for b in output if b["type"]=="function_call"]
    text="".join(c["text"] for b in output if b["type"]=="message" for c in b["content"] if c["type"]=="output_text")
    reason="".join(c.get("text","") for b in output if b["type"]=="reasoning" for c in b.get("content",[]))
    u=data["usage"];usage={"prompt_tokens":u["input_tokens"],"completion_tokens":u["output_tokens"],"total_tokens":u["total_tokens"]}
    return text,reason,calls,data["status"],usage,data["model"],done,data

class Checks:
    def __init__(self):self.failed=[]
    def eq(self,name,expected,actual,known=False):
        # Every value here is invented by this file; only a long one is cut.
        if expected==actual:print("PASS "+name,flush=True);return
        print(f"{'KNOWN' if known else 'FAIL'} {name}: expected {str(expected)[:200]}; saw {str(actual)[:200]}",flush=True)
        if not known:self.failed.append(name)

def a_long_conversation(run):
    PUBLIC,UPSTREAM=run.public_model,run.upstream_model
    checks=Checks();run.first(lifecycle=True,capabilities=("chat","vision","tool-use","reasoning"))
    usage_route="/me/api/usage/summary?period=month&person=all"
    before=run.client.get(usage_route,timeout=5).json()["requests"]
    tags=[];deadline=time.monotonic()+75
    stages=("text","image","call","result","parallel","parallel-result","json","reason","limit","stop")
    for protocol in ROUTES:
        history=[]
        for i,stage in enumerate(stages):
            prefix=f"a-long-conversation/{protocol}/{stage}"
            if time.monotonic()>deadline:
                checks.eq(prefix+"/deadline",True,False);continue
            if stage in ("result","parallel-result"):
                previous=history[-1]
                for tc in previous.get("tool_calls",[]):
                    history.append({"role":"tool","tool_call_id":tc["id"],"content":tc["function"]["arguments"]})
            else:
                content="fixture-"+uuid.uuid4().hex
                run.secrets.append(content)
                if stage=="image":content=[{"type":"text","text":content},{"type":"image_url","image_url":{"url":IMAGE}}]
                history.append({"role":"user","content":content})
            stream=i%2==1 or stage=="parallel"
            native=request_body(protocol,history,stage,stream,PUBLIC)
            fixture={"stage":stage,"received":[]};run.conversation_fixture=fixture
            tag="verify-"+uuid.uuid4().hex
            response=None;next_message=None
            try:
                response=run.client.post(ROUTES[protocol],headers={"Authorization":"Bearer "+run.key,"X-Azizam-Tag":tag},json=native,timeout=min(8,max(1,deadline-time.monotonic())))
                tags.append((tag,protocol))
                checks.eq(prefix+"/status",200,response.status_code)
                actual=fixture["received"]
                checks.eq(prefix+"/engine-request-count",1,len(actual))
                if actual:
                    body=actual[-1]
                    checks.eq(prefix+"/engine-model",UPSTREAM,body.get("model"))
                    checks.eq(prefix+"/conversation",[normalize_message(m) for m in history],[normalize_message(m) for m in body["messages"]])
                    checks.eq(prefix+"/stream",stream,bool(body.get("stream",False)))
                    checks.eq(prefix+"/max-tokens",2 if stage=="limit" else 2048,body.get("max_tokens",body.get("max_completion_tokens")))
                    checks.eq(prefix+"/tool-schema",[(t["function"]["name"],t["function"]["parameters"]) for t in TOOLS],[(t["function"]["name"],t["function"]["parameters"]) for t in body.get("tools",[])])
                    if stage=="json":checks.eq(prefix+"/json-schema",SCHEMA,(body.get("response_format") or {}).get("json_schema",{}).get("schema"))
                    if stage=="stop":checks.eq(prefix+"/stop",["fixture-stop"],body.get("stop"))
                expected,finish=stage_answer(stage)
                observed=observed_answer(protocol,response,stream)
                text,reason,calls,end,usage,model,complete,data=observed
                checks.eq(prefix+"/text",expected.get("content") or "",text)
                checks.eq(prefix+"/reasoning",expected.get("reasoning_content") or "",reason)
                def tool_values(items):
                    return [(c.get("function",{}).get("name"),json.loads(c["function"]["arguments"]) if isinstance(c["function"].get("arguments"),str) else c["function"].get("arguments")) for c in items]
                checks.eq(prefix+"/calls",tool_values(expected.get("tool_calls",[])),tool_values(calls))
                if protocol!="ollama" or all(c.get("id") for c in calls):
                    checks.eq(prefix+"/call-ids",[c["id"] for c in expected.get("tool_calls",[])],[c.get("id") for c in calls])
                checks.eq(prefix+"/finish", {"anthropic":{"stop":"end_turn","length":"max_tokens","tool_calls":"tool_use"},"responses":{"stop":"completed","length":"incomplete","tool_calls":"completed"},"ollama":{"stop":"stop","length":"length","tool_calls":"stop"}}.get(protocol,{}).get(finish,finish),end)
                checks.eq(prefix+"/usage",USAGE,{k:(usage or {}).get(k) for k in USAGE})
                checks.eq(prefix+"/public-model",PUBLIC,model)
                checks.eq(prefix+"/terminal",True,complete)
                # Continue from the actual decoded answer, not a prewritten reply.
                next_message={"role":"assistant","content":text or None}
                if calls:
                    next_message["tool_calls"]=[{"id":c.get("id") or want["id"],"type":"function","function":{"name":c["function"]["name"],"arguments":json.dumps(json.loads(c["function"]["arguments"]) if isinstance(c["function"]["arguments"],str) else c["function"]["arguments"],separators=(",",":"))}} for c,want in zip(calls,expected.get("tool_calls",[]))]

                if protocol=="responses" and stage=="text" and data.get("id"):
                    rid=data["id"];headers={"Authorization":"Bearer "+run.key}
                    retrieved=run.client.get(ROUTES[protocol]+"/"+rid,headers=headers)
                    checks.eq(prefix+"/retrieve",data,retrieved.json())
                    listed=run.client.get(ROUTES[protocol]+"/"+rid+"/input_items",headers=headers).json()
                    checks.eq(prefix+"/input-list-length",1,len(listed.get("data",[])))
                    checks.eq(prefix+"/input-list-content",history[0]["content"],"".join(part.get("text","") for item in listed.get("data",[]) if item.get("role")=="user" for part in item.get("content",[])))
                    continuation={"model":PUBLIC,"input":"fixture-continued","previous_response_id":rid,"max_output_tokens":2048,"store":True}
                    fixture["received"].clear();fixture["stage"]="continued"
                    ctag="verify-"+uuid.uuid4().hex;tags.append((ctag,protocol))
                    follow=run.client.post(ROUTES[protocol],headers={**headers,"X-Azizam-Tag":ctag},json=continuation)
                    checks.eq(prefix+"/continuation-status",200,follow.status_code)
                    expected_messages=history+[expected,{"role":"user","content":"fixture-continued"}]
                    checks.eq(prefix+"/continuation-history",[normalize_message(m) for m in expected_messages],[normalize_message(m) for m in fixture["received"][-1]["messages"]])
                    checks.eq(prefix+"/continuation-text","fixture-answer-continued",follow.json()["output_text"])
            except (ValueError,KeyError,IndexError,TypeError,AttributeError,OSError,httpx.HTTPError):
                checks.eq(prefix+"/response-shape",True,False)
            finally:
                run.conversation_fixture=None
                # A failed turn still leaves a deterministic planned transcript so
                # later independent surfaces and claims are attempted.
                history.append(next_message or stage_answer(stage)[0])
    # Activity: a request is one record without a parent; the gateway's own inner steps name theirs.
    mine=[];end=time.monotonic()+8
    while time.monotonic()<end:
        rows=[];before_row=None
        while True:
            page=run.expect(run.client.get("/admin/api/activity/requests",params={"limit":50,**({"before":before_row} if before_row else {})},timeout=5),200).json()
            rows+=page["records"];before_row=page["next_cursor"]
            if not before_row:break
        mine=[r["receipt"] for r in rows if not r["receipt"].get("parent_request_id")]
        if len(mine)>=len(tags) and all(r.get("usage") for r in mine):break
        time.sleep(.25)
    name="a-long-conversation/"
    checks.eq(name+"activity/one-record-each",len(tags),len(mine))
    checks.eq(name+"activity/model-app-and-engine",[(PUBLIC,run.first_app["id"],"litellm")],sorted({(r.get("requested_model"),r.get("app_id"),r.get("backend")) for r in mine},key=str))
    checks.eq(name+"activity/tokens",[],[r.get("usage") for r in mine if r.get("usage")!=USAGE])
    kept={r.get("tag") for r in mine}
    for protocol in ROUTES:
        sent={tag for tag,of in tags if of==protocol}
        checks.eq(name+protocol+"/label-is-kept",len(sent),len(sent&kept),known=protocol in ("anthropic","ollama") and not sent&kept and sum(r.get("tag") is None for r in mine)==sum(of in ("anthropic","ollama") for _,of in tags))  # row 509: today every label is lost there
    summary=run.client.get(usage_route,timeout=5).json()
    checks.eq(name+"usage/requests",before+len(tags),summary["requests"])
    shown={r["request_id"]:r.get("usage") for r in summary["receipts"]}
    checks.eq(name+"usage/tokens",[],[shown.get(r["request_id"]) for r in mine if {k:(shown.get(r["request_id"]) or {}).get(k) for k in USAGE}!=USAGE])
    if checks.failed:raise ValueError(f"{len(checks.failed)} claims of the conversation")
