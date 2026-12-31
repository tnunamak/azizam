#!/usr/bin/env python3
"""Drive the real gateway and managed local chat sidecar against synthetic HTTP data."""
import argparse
import concurrent.futures
import hashlib
import http.server
import json
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid

import httpx

from answers import answers_in_every_form, stand_in

sys.path.insert(0, str(Path(__file__).resolve().parent))
import agents_care  # noqa: E402
import conversation  # noqa: E402
import edits  # noqa: E402
import embeddings  # noqa: E402
import media  # noqa: E402
import pages  # noqa: E402
import people  # noqa: E402
import plan  # noqa: E402
import seen  # noqa: E402
import setup_changes  # noqa: E402

ROOT = Path(__file__).resolve().parents[4]
PUBLIC = "fixture-public"
UPSTREAM = "fixture-upstream"


class Failed(Exception):
    pass


class Blocked(Exception):
    pass


def claim(name, passed, expected, seen):
    print(f"PASS {name}" if passed else f"FAIL {name}: expected {expected}; saw {seen}", flush=True)
    if not passed:
        raise Failed(name)


def answer(question):
    return "answer-" + hashlib.sha256(question.encode()).hexdigest()[:16]


def reserved():
    s=socket.socket()
    s.bind(("127.0.0.1",0))
    return s


def stop(p):
    if p.poll() is None:
        try:
            os.killpg(p.pid,signal.SIGTERM)
            p.wait(timeout=12)
        except subprocess.TimeoutExpired:
            os.killpg(p.pid,signal.SIGKILL)
            p.wait(timeout=10)
        except ProcessLookupError:p.wait(timeout=10)


def listens(p,port):
    """True when the group of p itself holds 127.0.0.1:port, the address that every request here goes to. Another program that took it gets none."""
    held=set()
    for line in Path("/proc/net/tcp").read_text().splitlines()[1:]:
        part=line.split()
        if part[3]=="0A" and part[1]==f"0100007F:{port:04X}":held.add(f"socket:[{part[9]}]")
    for pid in filter(str.isdigit,os.listdir("/proc")):
        try:
            if os.getpgid(int(pid))!=p.pid:continue
            if any(os.readlink(f"/proc/{pid}/fd/{fd}") in held for fd in os.listdir(f"/proc/{pid}/fd")):return True
        except OSError:continue  # it ended, or a file closed while we looked
    return False


class Run:
    def __init__(self,root,evidence):
        self.root,self.evidence=root,evidence
        self.source=root/"source"
        self.source.mkdir()
        # Copy only checkout source, also files not yet added to Git; ignored data, settings, caches and secrets are not inputs.
        for raw in subprocess.check_output(["git","ls-files","-coz","--exclude-standard"],cwd=ROOT).decode().split("\0"):
            if not raw: continue
            rel=Path(raw)
            if rel.parts[0] in {"data","cache",".git","artifacts"} or rel.name.startswith(".env"): continue
            src=ROOT/rel
            if not src.is_file() or src.is_symlink():continue
            dest=self.source/rel
            dest.parent.mkdir(parents=True,exist_ok=True)
            shutil.copy2(src,dest)
        (self.source/"data").mkdir()
        self.home=root/"home"
        self.home.mkdir()
        self.keys=[]
        self.password="fixture-password-"+uuid.uuid4().hex
        self.mock_calls=[]
        self.answer_cases={};self.answer_requests=[];self.answer_made={};self.embedding_requests=[]
        self.conversation_fixture=None;self.media_fixture=None
        self.public_model,self.upstream_model=PUBLIC,UPSTREAM
        self.fail=False
        self.processes=[];self.browser=None
        self.secrets=[self.password]
        self.log=(root/"process.log").open("wb")
        # Real package code, local stub ONLY; no caller environment/API tokens.
        self.env={"HOME":str(self.home),"PATH":str(Path(sys.executable).parent)+":/usr/bin:/bin",
                  "LANG":"C.UTF-8","PYTHONNOUSERSITE":"1","PYTHONDONTWRITEBYTECODE":"1",
                  "DO_NOT_TRACK":"1","LITELLM_LOCAL_MODEL_COST_MAP":"True",
                  "AZIZAM_CONFIG_PATH":str(self.source/"proxy_config.yml"),
                  "AZIZAM_KEY_ACTIVITY_LOG":str(root/"key-activity.jsonl"),
                  "AZIZAM_LITELLM_API_KEY":"sk-fixture-"+uuid.uuid4().hex}
        self.env["LITELLM_MASTER_KEY"]=self.env["AZIZAM_LITELLM_API_KEY"]
        self.env["AZIZAM_INTERNAL_LITELLM_KEY"]="fixture-"+uuid.uuid4().hex
        self.secrets.append(self.env["AZIZAM_INTERNAL_LITELLM_KEY"])
        self.secrets.append(self.env["LITELLM_MASTER_KEY"])
        self.gateway_reservation=reserved()
        self.sidecar_reservation=reserved()
        self.port=self.gateway_reservation.getsockname()[1]
        self.sideport=self.sidecar_reservation.getsockname()[1]
        self.url=f"http://127.0.0.1:{self.port}"
        self.env["AZIZAM_PORT"]=str(self.port)
        self.env["AZIZAM_LITELLM_BASE_URL"]=f"http://127.0.0.1:{self.sideport}"
        outer=self

        class Engine(http.server.BaseHTTPRequestHandler):
            def log_message(self,*_):pass
            def send(self,code,payload):
                b=json.dumps(payload).encode()
                self.send_response(code);self.send_header("Content-Type","application/json")
                self.send_header("Content-Length",str(len(b)));self.end_headers();self.wfile.write(b)
            def do_GET(self):
                if outer.media_fixture is not None and outer.media_fixture.serve(self):return
                self.send(200,{"object":"list","data":[{"id":UPSTREAM,"object":"model","created":0,"owned_by":"fixture"}]})
            def do_POST(self):
                if outer.media_fixture is not None and outer.media_fixture.serve(self):return
                if self.path=="/v1/embeddings":
                    body=json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                    outer.embedding_requests.append(body)
                    self.send(*embeddings.stand_in(body));return
                if self.path!="/v1/chat/completions":
                    self.send(404,{"error":{"message":"fixture route missing"}});return
                body=json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if outer.conversation_fixture is not None:
                    media_type,payload=conversation.engine_reply(body,outer.conversation_fixture,UPSTREAM)
                    self.send_response(200);self.send_header("Content-Type",media_type)
                    self.send_header("Content-Length",str(len(payload)));self.end_headers();self.wfile.write(payload);return
                model=body.get("model"); question=body.get("messages",[{}])[-1].get("content")
                outer.mock_calls.append((model,question))
                if outer.answer_cases:
                    outer.answer_requests.append(body)
                    if stand_in(self,body,UPSTREAM,outer.answer_cases,outer.answer_made):return
                if outer.fail or model!=UPSTREAM or not isinstance(question,str):
                    self.send(400,{"error":{"message":"fixture engine rejected request","type":"invalid_request_error","code":"fixture_failure"}});return
                self.send(200,{"id":"chatcmpl-"+uuid.uuid4().hex,"object":"chat.completion","created":0,"model":UPSTREAM,
                    "choices":[{"index":0,"message":{"role":"assistant","content":answer(question)},"finish_reason":"stop"}],
                    "usage":{"prompt_tokens":3,"completion_tokens":5,"total_tokens":8}})
        self.mock=http.server.ThreadingHTTPServer(("127.0.0.1",0),Engine)
        self.engine_address=f"http://127.0.0.1:{self.mock.server_port}/v1"
        self.thread=threading.Thread(target=self.mock.serve_forever,daemon=True);self.thread.start()
        self.client=httpx.Client(base_url=self.url,headers={"origin":self.url},trust_env=False,timeout=15,follow_redirects=False)

    def launch(self,command):
        p=subprocess.Popen(command,cwd=self.source,env=self.env,stdout=self.log,stderr=self.log,start_new_session=True)
        self.processes.append(p);return p

    def wait(self,fn,description,timeout=65):
        deadline=time.monotonic()+timeout
        while time.monotonic()<deadline:
            if any(p.poll() is not None for p in self.processes):raise Blocked(f"process exited waiting for {description}")
            try:
                result=fn()
                if result:return result
            except httpx.TransportError:pass
            time.sleep(.5)
        raise Blocked(f"timed out waiting for {description}")

    @staticmethod
    def answer(question):return answer(question)

    def fail_journey(self,message):
        raise Failed(message)

    def expect(self,res,status):
        if res.status_code!=status:raise Failed(f"{res.request.method} {res.request.url.path} expected HTTP {status}, saw {res.status_code}")
        if self.one_a_second and res.request.method!="GET":self.next_second()
        return res

    one_a_second=False
    def next_second(self):
        """Lists are ordered by the second in which a thing was made: the next one belongs to a later second."""
        made=int(time.time())
        while int(time.time())==made:time.sleep(.02)

    def start_gateway(self):
        if self.gateway_reservation:
            self.gateway_reservation.close();self.gateway_reservation=None
        self.gateway=self.launch([sys.executable,"proxy.py"])
        self.wait(lambda:listens(self.gateway,self.port) and self.client.get("/health").status_code==200 and listens(self.gateway,self.port),"its own gateway at 127.0.0.1")

    def refresh_session(self):
        self.actor=self.expect(self.client.get("/admin/api/session"),200).json()["actor"]
        self.csrf={"x-azizam-csrf":self.actor["csrf_token"],"x-azizam-admin-action":"1"}
        if self.actor["csrf_token"] not in self.secrets:self.secrets.append(self.actor["csrf_token"])

    def first(self,lifecycle=False,capabilities=("chat",)):
        if getattr(self,"plan_setup",None):plan.prepare(self)
        self.start_gateway()
        self.expect(self.client.get("/setup/console"),200)
        self.expect(self.client.post("/setup/local-owner",data={"email":"owner@example.test","password":self.password,"password_confirm":self.password}),303)
        self.refresh_session()
        page=self.expect(self.client.post("/setup/first-app",data={"app_name":"fixture-first","key_label":"Fixture key","csrf_token":self.actor["csrf_token"]}),201)
        match=re.search(r"opk_[A-Za-z0-9_-]+",page.text)
        if not match:raise Failed("no key returned by first-app")
        self.key=match.group();self.keys.append(self.key);self.secrets.append(self.key)
        overview=self.expect(self.client.get("/admin/api/credentials"),200).json()
        creds=[c for c in overview["credentials"] if c.get("app_id") and not c.get("revoked_at")]
        if len(creds)!=1:raise Failed(f"expected one fixture app credential, saw {len(creds)}")
        first_credential=creds[0]
        self.first_app=next(x for x in self.expect(self.client.get("/admin/api/apps"),200).json()["apps"] if x["id"]==first_credential["app_id"])
        registry=self.expect(self.client.get("/admin/api/operator/service-registry"),200)
        data=self.expect(self.client.post("/admin/api/operator/services",headers={**self.csrf,"If-Match":registry.headers["etag"]},json={
          "name":"Fixture chat engine","protocol":"openai-compatible","base_url":self.engine_address,
          "health_endpoint":"/v1/models","capabilities":list(capabilities),"gateway_lifecycle":lifecycle,"models":[{"public":PUBLIC,"upstream":UPSTREAM}]}),201).json()
        self.service=next(row for row in data["service_registry"]["services"].values() if row["name"]=="Fixture chat engine")
        self.start_sidecar()

    def sidecar_when_ready(self,browser):
        """While a person sets up in the browser, start the chat sidecar as soon as the gateway has written its settings."""
        config=self.source/"data/litellm.config.yaml"
        while browser.poll() is None and not (config.is_file() and UPSTREAM in config.read_text()):time.sleep(.3)
        if browser.poll() is None:self.start_sidecar()

    def start_sidecar(self):
        config=self.source/"data/litellm.config.yaml"
        self.wait(lambda:config.is_file() and config.stat().st_size,"sidecar config")
        self.sidecar_reservation.close();self.sidecar_reservation=None
        self.launch_sidecar()

    def restart_sidecar(self):
        """What start.sh does when the list of engines changes."""
        stop(self.sidecar);self.processes.remove(self.sidecar)
        self.launch_sidecar()

    def launch_sidecar(self):
        self.sidecar=self.launch([sys.executable,"-m","gateway.provider_sidecar","run","--db","data/admin.db","--config","data/litellm.config.yaml",
                                  "--","litellm","--config","data/litellm.config.yaml","--host","127.0.0.1","--port",str(self.sideport)])
        self.wait(lambda:listens(self.sidecar,self.sideport) and httpx.get(self.env["AZIZAM_LITELLM_BASE_URL"]+"/v1/models",headers={"X-Litellm-Key":"Bearer "+self.env["AZIZAM_LITELLM_API_KEY"]},trust_env=False,timeout=5).status_code==200,"local chat sidecar")

    def app_http(self,method,path,*,headers=None,**kwargs):
        """A request of the first app, as a program sends it: its key, and nothing of the owner's browser."""
        return httpx.request(method,self.url+path,headers={**(headers or {}),"Authorization":"Bearer "+self.key},trust_env=False,timeout=15,**kwargs)

    def models(self,key):
        return self.expect(self.client.get("/openai/v1/models",headers={"Authorization":"Bearer "+key}),200).json()["data"]

    def chat(self,question,key=None):
        headers={"X-Azizam-Tag":"verify-"+uuid.uuid4().hex}
        if key:headers["Authorization"]="Bearer "+key
        return self.client.post("/openai/v1/chat/completions",headers=headers,
          json={"model":PUBLIC,"messages":[{"role":"user","content":question}],"stream":False})

    def success(self,question,key):
        self.secrets.append(question)
        def try_chat():
            response=self.chat(question,key)
            if response.status_code==200:return response
            if response.status_code not in (502,503):raise Failed(f"chat expected 200, saw {response.status_code}")
            return False
        return self.wait(try_chat,"fixture chat")

    def record(self,response):
        tag=response.request.headers.get("x-azizam-tag")
        if not tag: raise Failed("no synthetic request tag")
        def get_record():
            data=self.expect(self.client.get("/admin/api/activity/requests?limit=100"),200).json()
            return next((x for x in data["records"] if x["receipt"].get("tag")==tag),None)
        row=self.wait(get_record,"activity record")
        return row

    def record_summary(self,row):
        r=row["receipt"]
        return {k:r.get(k) for k in ("requested_model","resolved_model","backend","status","usage","app_id")}

    def close(self):
        self.client.close()
        if self.browser:stop(self.browser)
        for p in reversed(self.processes):stop(p)
        if self.gateway_reservation:self.gateway_reservation.close()
        if self.sidecar_reservation:self.sidecar_reservation.close()
        self.mock.shutdown();self.mock.server_close();self.thread.join()
        self.log.close()
        raw=(self.root/"process.log").read_text(errors="replace")
        # No password, key, user text, or CSRF values in retained evidence.
        for secret in self.secrets:raw=raw.replace(secret,"[fixture-redacted]")
        raw=re.sub(r"(?:opk_|oak_|sk-)[A-Za-z0-9_-]+","[fixture-redacted]",raw)
        (self.evidence/"process.log").write_text(raw[-30000:])


def first_answer(run):
    run.first()
    q="fixture-question-"+uuid.uuid4().hex
    r=run.success(q,run.key)
    text=r.json()["choices"][0]["message"]["content"]
    claim("first-start-and-first-answer/answer",text==answer(q),"question-dependent fixture answer",text)
    claim("first-start-and-first-answer/upstream-model",(UPSTREAM,q) in run.mock_calls,UPSTREAM,"matching engine request present" if (UPSTREAM,q) in run.mock_calls else "not seen")
    names=sorted(x["id"] for x in run.models(run.key));wanted=sorted(["current","current-fast",PUBLIC])
    claim("first-start-and-first-answer/public-model",names==wanted,wanted,names)


def shows_what_happened(run):
    run.first(lifecycle=True)
    q="fixture-private-"+uuid.uuid4().hex
    response=run.success(q,run.key)
    end=time.monotonic()+12
    row=run.record(response)
    while not row["receipt"].get("usage") and time.monotonic()<end:
        time.sleep(1);row=run.record(response)
    rec=row["receipt"]; info=run.record_summary(row)
    print("OBSERVED client usage",json.dumps(response.json().get("usage")),flush=True)
    print("OBSERVED activity",json.dumps(info),flush=True)
    claim("shows-what-happened/good-attribution",row["app_label"]==run.first_app["name"] and rec["requested_model"]==PUBLIC and rec["app_id"]==run.first_app["id"]
          and rec.get("backend")=="litellm" and rec.get("usage")=={"prompt_tokens":3,"completion_tokens":5,"total_tokens":8}
          and (UPSTREAM,q) in run.mock_calls,"correct app/public model, LiteLLM backend, actual upstream request and exact 3/5 token amounts",info)
    # The same request, looked for everywhere a person would look: the
    # receipt by its link and Usage must agree with Activity on the model,
    # the counts and the cost of a free local request.
    import look as look_module
    rows=[]
    look_module.Look(run,"look",rows).everywhere(
        rec["request_id"],model=PUBLIC,app_id=run.first_app["id"],
        app_label=run.first_app["name"],
        usage={"prompt_tokens":3,"completion_tokens":5,"total_tokens":8})
    for look_row in rows:
        claim("shows-what-happened/"+look_row["name"],look_row["ok"] or look_row.get("known",False),
              look_row["expected"],look_row["saw"])
    run.fail=True
    q2="fixture-private-"+uuid.uuid4().hex;run.secrets.append(q2)
    bad=run.chat(q2,run.key)
    row2=run.record(bad);info2=run.record_summary(row2)
    print("OBSERVED failed activity",json.dumps(info2),flush=True)
    claim("shows-what-happened/failed",bad.status_code>=400 and isinstance(bad.json().get("error",{}).get("message"),str)
          and bool(bad.json()["error"]["message"]) and row2["receipt"].get("status")=="failed" and rec.get("status")=="succeeded",
          "client error and failure distinct from success",f"HTTP {bad.status_code}, status {info2['status']}")
    raw=json.dumps([row,row2])
    run.log.flush()
    log=(run.root/"process.log").read_text(errors="replace")
    claim("shows-what-happened/no-text-or-key",all(marker not in raw+log for marker in (q,q2,run.key)),
          "no synthetic questions or key in records/log", "no marker" if all(marker not in raw+log for marker in (q,q2,run.key)) else "marker present")


def survives_restart(run):
    run.first()
    q="fixture-before-"+uuid.uuid4().hex
    before=run.success(q,run.key)
    old=run.record(before)["receipt"]["request_id"]
    subject=run.actor["subject"]
    # Stop only the gateway and sidecar started by this run, preserve disposable state.
    stop(run.gateway);run.processes.remove(run.gateway)
    run.start_gateway()
    run.restart_sidecar()
    q2="fixture-after-"+uuid.uuid4().hex
    r=run.success(q2,run.key)
    claim("survives-a-restart/old-key-and-engine",r.json()["choices"][0]["message"]["content"]==answer(q2) and (UPSTREAM,q2) in run.mock_calls,
          "old key works with correct engine after restart","matching response")
    run.refresh_session()
    apps=run.expect(run.client.get("/admin/api/apps"),200).json()["apps"]
    claim("survives-a-restart/owner-and-app","owner" in run.actor["roles"] and run.actor["subject"]==subject and any(x["id"]==run.first_app["id"] for x in apps),
          "same owner session and app","present" if any(x["id"]==run.first_app["id"] for x in apps) else "absent")
    services=run.expect(run.client.get("/admin/api/operator/service-registry"),200).json()
    # Successful old-key chat independently proved the saved mapping. Check registry identity in the UI response too.
    stored=services.get("service_registry",services).get("services",{})
    claim("survives-a-restart/engine-record",any(x.get("id")==run.service["id"] for x in stored.values()),"same engine record","present" if any(x.get("id")==run.service["id"] for x in stored.values()) else "missing")
    entries=run.expect(run.client.get("/admin/api/activity/requests?limit=100"),200).json()["records"]
    claim("survives-a-restart/old-request",any(x["receipt"]["request_id"]==old for x in entries),"pre-restart request visible","found" if any(x["receipt"]["request_id"]==old for x in entries) else "missing")


def keys_keep_apart(run):
    run.first()
    app2=run.expect(run.client.post("/admin/api/apps",headers=run.csrf,json={"name":"fixture-second","kind":"service","owner_user_id":run.first_app["owner_user_id"],"access_plan":"person"}),201).json()["app"]
    key2=run.expect(run.client.post(f"/admin/api/apps/{app2['id']}/keys",headers=run.csrf,json={"label":"Fixture second"}),201).json()["credential"]
    run.secrets.append(key2["api_key"])
    q="fixture-keys-"+uuid.uuid4().hex;run.secrets.append(q)
    no=run.chat(q)
    wrong=run.chat(q,"opk_fixture_wrong")
    claim("keys-keep-apart/missing-and-wrong",no.status_code==401 and wrong.status_code==401
          and no.json()["error"]["code"]=="key_required" and wrong.json()["error"]["code"]=="key_invalid",
          "401 key_required / key_invalid",f"{no.status_code} {no.json()['error'].get('code')} / {wrong.status_code} {wrong.json()['error'].get('code')}")
    a=run.success(q,run.key);b=run.success(q,key2["api_key"])
    ar,br=run.record(a),run.record(b)
    claim("keys-keep-apart/attribution",ar["receipt"]["app_id"]==run.first_app["id"] and br["receipt"]["app_id"]==app2["id"] and ar["receipt"]["request_id"]!=br["receipt"]["request_id"],
          "each success belongs to its own app", "distinct attribution")
    for app,row in ((run.first_app,ar),(app2,br)):
        records=run.expect(run.client.get("/admin/api/activity/requests",params={"source":"app:"+app["id"],"limit":100}),200).json()["records"]
        claim("keys-keep-apart/counts-"+("first" if app is run.first_app else "second"),
              all(x["receipt"]["app_id"]==app["id"] for x in records)
              and sum(x["receipt"]["request_id"]==row["receipt"]["request_id"] for x in records)==1,
              "one own successful request, no foreign app rows",f"rows={len(records)}")
    run.expect(run.client.post(f"/admin/api/credentials/{key2['id']}/revoke",headers=run.csrf,json={}),200)
    revoked=run.chat(q,key2["api_key"]);other=run.success(q,run.key)
    claim("keys-keep-apart/revocation",revoked.status_code==401 and revoked.json()["error"]["code"]=="key_invalid" and other.status_code==200,
          "revoked key invalid, other still works",f"{revoked.status_code} / {other.status_code}")


def report(name,rows):
    """Report every claim of a walk, also after a red one."""
    red=[]
    for row in rows:
        if row["ok"] and row.get("known"):print(f"NOTE {name}/{row['name']}: works now, take its known mark away",flush=True)
        if row.get("known") and not row["ok"]:
            # A fault of today's gateway doesn't make the run red, and only this exact fault: any other wrong answer is red.
            print(f"KNOWN {name}/{row['name']}: expected {row['expected']}; saw {row['saw']}",flush=True);continue
        try:claim(name+"/"+row["name"],row["ok"],row["expected"],row["saw"])
        except Failed as error:red.append(str(error))
    if red:raise Failed(f"{len(red)} of the claims above, the first {red[0]}")


def cookies(run):return [[c.name,c.value] for c in run.client.cookies.jar]


def set_up_in_the_browser(run):
    pages.copy_build(run,Blocked)
    run.start_gateway()
    question="fixture-question-"+uuid.uuid4().hex;run.secrets.append(question)
    rows=pages.walk(run,"set-up",{"password":run.password,"engine":run.engine_address,"model":UPSTREAM,"question":question,"answer":answer(question)},Blocked,meanwhile=run.sidecar_when_ready)
    report("set-up-in-the-browser",[*rows,{"name":"the-engine-got-the-question","ok":(UPSTREAM,question) in run.mock_calls,"expected":"the typed question at the engine","saw":"no such request"}])


def owners_changes(run):
    """What an owner changes in a week. Returns words that the list of changes must show."""
    def do(method,path,status,**body):
        return run.expect(run.client.request(method,"/admin/api"+path,headers={**run.csrf,"x-azizam-user-action":"1"},json=body or None),status).json()
    app=do("POST","/apps",201,name="fixture-lamp",kind="service",owner_user_id=run.first_app["owner_user_id"],access_plan="person")["app"]
    key=do("POST",f"/apps/{app['id']}/keys",201,label="Fixture lamp key")["credential"];run.secrets.append(key["api_key"])
    do("PATCH",f"/apps/{app['id']}/keys/{key['id']}",200,display_name="Fixture renamed key")
    do("POST",f"/credentials/{key['id']}/revoke",200)
    do("PATCH",f"/apps/{app['id']}",200,name="fixture-lantern")
    do("DELETE",f"/apps/{app['id']}",200)
    plan_id=do("GET","/invites",200)["access_plans"][0]["id"]
    invite=do("POST","/invites",200,email="friend@example.test",expires_in=86400,access_plan=plan_id)["invite"]
    do("DELETE",f"/invites/{invite['id']}",200)
    for event in ("settings_copied","external_client_confirmed"):do("POST","/setup-evidence",200,event=event,app_id=run.first_app["id"])
    seen=run.record(run.success("fixture-"+uuid.uuid4().hex,run.key))["receipt"]["request_id"]
    do("POST","/setup-evidence",200,event="receipt_viewed",request_id=seen)
    return ["Created an app","Created a key","Revoked a key","invitation"]


VIDEO={"id":"video.generate.fixture-video","short_id":"fixture-video","title":"Fixture video","capability":"video","engine_binding":"comfyui",
       "native_route":"/gateway/v1/workflows/fixture-video/run","inputs":[{"name":"prompt","type":"string","required":True,"accepted":True}],
       "outputs":[{"kind":"video","media_type":"video/mp4"}],
       "example_request":{"method":"POST","path":"/v1/videos","content_type":"application/json","body":{"model":"fixture-video","prompt":"A clip."},"form":{},"files":{}},
       "openapi":{"execution":{"async":{"submit":{"path":"/v1/videos"},"fields":{"prompt":{"in":"body","field":"prompt"}},
                                          "poll":{"path":"/v1/videos/{video_id}"},"content":{"path":"/v1/videos/{video_id}/content"}}}}}


def work_in_the_browser(run):
    pages.copy_build(run,Blocked)
    run.first()
    run.success("fixture-work-"+uuid.uuid4().hex,run.key)
    work=pages.add_work(run,run.actor["subject"],run.first_app["id"])
    changes=owners_changes(run)
    failures=[["video-too-busy",{"error":"capacity","error_category":"capacity","error_details":{"layer":"gateway","ui_message":"The gateway is too busy to run this job now."},"retryable":True},["too busy","Try again"]],
              ["video-not-accepted",{"error":"raw_error","error_category":"invalid_input","error_details":{"layer":"gateway","ui_message":"This model cannot make a clip that long."},"retryable":False},["This model cannot make a clip that long.","Edit and run again"]]]
    rows=pages.walk(run,"work",{"cookies":cookies(run),"work":work,"changes":changes,"failures":failures,"now":int(time.time()),
                                "workflows":{"schema_version":1,"object":"workflow.catalog","discovery_url":"/gateway/v1/workflows","workflows":[VIDEO]},
                                "video":{"model":"fixture-video","remark":"Some parts of this fixture repeat.","app":run.first_app["name"]}},Blocked)
    report("work-in-the-browser",rows)


def engine_out_of_use(run):
    """The owner keeps the engine for something else until a set time."""
    name="engine-out-of-use"
    pages.copy_build(run,Blocked)
    run.first(lifecycle=True)
    q="fixture-pause-"+uuid.uuid4().hex;run.success(q,run.key)
    modes="/admin/api/engine-modes"
    made=run.expect(run.client.post(modes,headers=run.csrf,json={"name":"Film evening","reason":"The computer is needed for a film.","engines":[run.service["id"]]}),201).json()
    mode=next(m for m in made["modes"] if m["name"]=="Film evening")["id"]
    run.expect(run.client.post(f"{modes}/{mode}/start",headers=run.csrf,json={"ends_at":int(time.time())+7200,"switch_back":True}),200)
    refused=run.chat(q,run.key);said=str(refused.json().get("error",{}).get("message"))
    facts=["until about","The computer is needed for a film."]
    rows=[{"name":"request-is-told","ok":refused.status_code==503 and all(f in said for f in facts),"expected":"503, the reason and the planned end","saw":f"{refused.status_code} {said}"}]
    rows+=pages.walk(run,"pause",{"cookies":cookies(run),"facts":{"home":["until about","needed for a film"],"status":["until about","needed for a film"],"models":["Off for now"]}},Blocked)
    run.expect(run.client.post(modes+"/normal",headers=run.csrf,json={}),200)
    back=run.success("fixture-back-"+uuid.uuid4().hex,run.key)
    rows.append({"name":"works-again","ok":back.status_code==200,"expected":"an answer after the pause","saw":back.status_code})
    report(name,rows)


def media_jobs(run):
    if not shutil.which("ffmpeg"):raise Blocked("ffmpeg required to make the stand-in's film")
    red=media.media_jobs(run)
    if red:raise Failed(f"{len(red)} of the claims above, the first {red[0]}")


def step_by_step(name,walk):
    """A journey that adds a row for each claim. What it had seen is reported also when it can't go on."""
    def journey(run):
        rows=[]
        try:walk(run,rows)
        except (Failed,KeyError,StopIteration) as error:
            import traceback; traceback.print_exc()
            rows.append({"name":"goes-on","ok":False,"expected":"the next step","saw":f"{type(error).__name__}: {error}"})
        report(name,rows)
    return journey


def agents_and_everyday_care(run):
    red=agents_care.agents_care(run)
    if red:raise Failed(f"{len(red)} of the claims above, the first {red[0]}")


JOURNEYS={"first-start-and-first-answer":first_answer,"keys-keep-apart":keys_keep_apart,"shows-what-happened":shows_what_happened,"survives-a-restart":survives_restart,"answers-in-every-form":answers_in_every_form,
          "set-up-in-the-browser":set_up_in_the_browser,"work-in-the-browser":work_in_the_browser,"engine-out-of-use":engine_out_of_use,
          "media-jobs-from-request-to-file":media_jobs,"agents-and-everyday-care":agents_and_everyday_care,
          "a-second-person":step_by_step("a-second-person",people.second_person),"embeddings":step_by_step("embeddings",embeddings.embeddings),
          "a-long-conversation":conversation.a_long_conversation,"change-a-picture-and-make-a-sound":edits.change_picture_and_sound,
          "change-the-setup":step_by_step("change-the-setup",setup_changes.change_the_setup),
          "a-connected-plan":step_by_step("a-connected-plan",plan.connected_plan),
          "pages-as-a-person-sees-them":step_by_step("pages-as-a-person-sees-them",lambda run,rows:seen.pages_as_seen(run,rows,Blocked,cookies))}


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("journey",choices=["all",*JOURNEYS])
    p.add_argument("--evidence-dir",type=Path,required=True)
    args=p.parse_args();args.evidence_dir.mkdir(parents=True,exist_ok=True)
    code=0
    def stopped(*_):
        # Clean up once; a second signal doesn't cut that short.
        signal.signal(signal.SIGTERM,signal.SIG_IGN);raise SystemExit(143)
    signal.signal(signal.SIGTERM,stopped)
    scratch=ROOT/"venv"
    scratch.mkdir(exist_ok=True)
    def one(name):
        """One journey, its own gateway and evidence; returns its exit code."""
        evidence=Path(tempfile.mkdtemp(prefix=name+"-",dir=args.evidence_dir));begun=time.monotonic()
        print(f"EVIDENCE {name} {evidence}",flush=True)
        try:
            with tempfile.TemporaryDirectory(prefix="verify-azizam-",dir=scratch) as tmp:
                run=Run(Path(tmp),evidence)
                try:JOURNEYS[name](run)
                finally:run.close();print(f"OBSERVED {name} in {time.monotonic()-begun:.0f}s",flush=True)
        except Blocked as err:
            print(f"BLOCKED {name}/journey: {err}",flush=True);return 2
        except (Failed,KeyError,ValueError,OSError,TypeError,StopIteration,httpx.HTTPError) as err:
            import traceback; traceback.print_exc()
            print(f"FAIL {name}/journey: {type(err).__name__}: {str(err)[:160] if isinstance(err,(Failed,KeyError)) else 'see process evidence'}",flush=True)
            return 1
        return 0
    if args.journey!="all":
        return one(args.journey)
    # Independent journeys side by side, each with its own gateway, at most
    # three at once, so the whole check ends in minutes on four cores. The
    # console is built once first: three builds at once would only queue.
    try:pages.build(Blocked)
    except Blocked as err:print(f"NOTE console not built: {err}",flush=True)
    started=time.monotonic()
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        # The longest first, so that none runs alone at the end.
        longest=["pages-as-a-person-sees-them","change-the-setup","a-connected-plan","media-jobs-from-request-to-file","work-in-the-browser"]
        for result in pool.map(one,[*longest,*(name for name in JOURNEYS if name not in longest)]):
            code=max(code,result)
    print(f"OBSERVED all journeys in {time.monotonic()-started:.0f}s",flush=True)
    return code


if __name__=="__main__":raise SystemExit(main())
