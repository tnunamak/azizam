"""The owner changes the setup in the console while a program goes on working."""
import socket
import uuid

import edits

FIRST = "fixture-public"
SECOND, RENAMED = "fixture-second", "fixture-renamed"


def change_the_setup(run, rows):
    def row(name, ok, expected, saw):
        rows.append({"name": name, "ok": bool(ok), "expected": expected, "saw": str(saw)[:300]})

    def ask(model):
        question = "Fixture " + uuid.uuid4().hex
        run.secrets.append(question)
        return run.app_http("POST", "/openai/v1/chat/completions", json={"model": model, "messages": [{"role": "user", "content": question}]}), question

    def answers(model):
        """The engine's own answer to this very question, under the name that the program used."""
        def once():
            reply, question = ask(model)
            if reply.status_code in (502, 503): return False
            return reply, question
        reply, question = run.wait(once, "an answer of " + model)
        said = reply.json()
        return (reply.status_code, (said.get("choices") or [{}])[0].get("message", {}).get("content"), said.get("model")) == (200, run.answer(question), model), (reply.status_code, str(said)[:200])

    def names():
                # Exactly the models offered, aliases included: no extra entry.
        return {m["id"] for m in run.models(run.key)}

    def refusal(reply):
        error = reply.json().get("error") or {}
        return reply.status_code, error.get("code"), error.get("message")

    def change(method, path, body=None, etag=None):
        """One save in the console: it names the version of the page that the owner looked at."""
        etag = etag or run.expect(run.client.get("/admin/api/operator/service-registry"), 200).headers["etag"]
        return run.client.request(method, "/admin/api/operator" + path, headers={**run.csrf, "If-Match": etag}, json=body), etag

    def engine(name):
        found = run.expect(run.client.get("/admin/api/operator/service-registry"), 200).json()["service_registry"]["services"]
        return next((s for s in found.values() if s["name"] == name), None)

    run.first()
    free = socket.socket(); free.bind(("127.0.0.1", 0)); nobody = f"http://127.0.0.1:{free.getsockname()[1]}/v1"  # held, and never listening
    try:
        for name, address, there in (("address-that-answers", run.engine_address, True), ("address-where-nobody-is", nobody, False)):
            tried = run.client.post("/admin/api/operator/services/test", headers=run.csrf, json={"base_url": address, "health_endpoint": "/v1/models"})
            row(name, tried.status_code == 200 and tried.json()["probe"].get("ok") is there, f"ok is {there}", tried.text)
    finally: free.close()
    row("trying-adds-nothing", names() == {"current", "current-fast", FIRST}, {"current", "current-fast", FIRST}, names())

    draft = {"name": "Fixture second engine with a longer name", "protocol": "openai-compatible", "base_url": run.engine_address, "health_endpoint": "/v1/models",
             "capabilities": ["chat"], "gateway_lifecycle": False, "models": [{"public": SECOND, "upstream": run.upstream_model}]}
    added, old_page = change("POST", "/services", draft)
    row("second-engine-is-added", added.status_code == 201, 201, added.text)
    run.restart_sidecar(); second = engine(draft["name"])["id"]
    for model in (FIRST, SECOND):
        ok, saw = answers(model); row("both-answer/" + model, ok, "the engine's answer under this name", saw)
    row("both-are-listed", names() == {"current", "current-fast", FIRST, SECOND}, {"current", "current-fast", FIRST, SECOND}, names())

    late, _ = change("PATCH", "/services/" + second, {"models": [{"public": "fixture-late", "upstream": run.upstream_model}]}, etag=old_page)
    row("a-save-from-an-old-page-is-refused", late.status_code in (409, 412) and refusal(late)[2], "a conflict with a reason", late.text)
    row("and-changes-nothing", names() == {"current", "current-fast", FIRST, SECOND}, {"current", "current-fast", FIRST, SECOND}, names())

    renamed, _ = change("PATCH", "/services/" + second, {"models": [{"public": RENAMED, "upstream": run.upstream_model}]})
    row("model-is-renamed", renamed.status_code == 200, 200, renamed.text)
    run.restart_sidecar()
    ok, saw = answers(RENAMED); row("new-name-answers", ok, "the engine's answer under the new name", saw)
    code, reason, message = refusal(ask(SECOND)[0])
    row("old-name-is-unknown", code in (400, 404) and reason == "model_not_found" and message, "model_not_found, in words too", (code, reason, message))
    row("list-has-the-new-name", names() == {"current", "current-fast", FIRST, RENAMED}, {"current", "current-fast", FIRST, RENAMED}, names())

    off, _ = change("POST", f"/services/{second}/enabled", {"enabled": False})
    row("switched-off", off.status_code == 200, 200, off.text)
    run.restart_sidecar()
    code, reason, message = refusal(ask(RENAMED)[0])
    row("off-says-so", 400 <= code < 600 and code != 200 and reason and message, "a refusal with a reason", (code, reason, message))
    row("off-isnt-offered", names() == {"current", "current-fast", FIRST}, {"current", "current-fast", FIRST}, names())
    ok, saw = answers(FIRST); row("the-other-goes-on", ok, "the engine's answer", saw)
    on, _ = change("POST", f"/services/{second}/enabled", {"enabled": True}); run.restart_sidecar()
    ok, saw = answers(RENAMED); row("switched-on-again", on.status_code == 200 and ok, "the engine's answer", saw)

    # A workflow that the owner closes: the program is told so, and it works again when it is opened.
    run.media_fixture = graph = edits.MediaStandIn()
    pictures, _ = change("POST", "/services", {"name": "Fixture picture engine", "protocol": "node-graph", "base_url": f"http://127.0.0.1:{run.mock.server_port}",
        "health_endpoint": "/system_stats", "capabilities": ["images"], "gateway_lifecycle": False, "models": [{"public": edits.MODEL, "upstream": edits.MODEL}]})
    row("picture-engine-is-added", pictures.status_code == 201, 201, pictures.text)
    def picture():
        before = len(graph.graphs)
        reply = run.app_http("POST", "/openai/v1/images/edits", data={"model": edits.MODEL, "prompt": "Fixture edit"}, files={"image": ("a.png", edits.picture((9, 80, 160)), "image/png")})
        return reply, len(graph.graphs) - before
    listing = run.expect(run.client.get("/admin/api/workflows"), 200)
    flow = next(w for w in listing.json()["workflows"] if edits.MODEL in str(w.get("id")))
    def state(value):
        page = run.expect(run.client.get("/admin/api/workflows/" + flow["id"]), 200)
        return run.client.post(f"/admin/api/workflows/{flow['id']}/state", headers={**run.csrf, "If-Match": page.headers["etag"]}, json={"state": value})
    reply, sent = picture(); row("workflow-works", reply.status_code == 200 and sent == 1, "a picture", (reply.status_code, sent, reply.text[:200]))
    closed = state("disabled"); row("workflow-is-closed", closed.status_code == 200, 200, closed.text)
    reply, sent = picture(); code, reason, message = refusal(reply)
    row("closed-says-so", code >= 400 and reason == "workflow_disabled" and message and sent == 0, "workflow_disabled, and nothing reaches the engine", (code, reason, message, sent))
    opened = state("active"); reply, sent = picture()
    row("opened-works-again", opened.status_code == 200 and reply.status_code == 200 and sent == 1, "a picture", (opened.text[:120], reply.status_code, reply.text[:120]))

    gone, _ = change("DELETE", "/services/" + second)
    row("engine-is-removed", gone.status_code == 200 and engine(draft["name"]) is None, "gone from the list of engines", gone.status_code)
    run.restart_sidecar()
    code, reason, message = refusal(ask(RENAMED)[0])
    row("removed-is-unknown", code in (400, 404) and reason == "model_not_found" and message, "model_not_found, in words too", (code, reason, message))
    ok, saw = answers(FIRST); row("the-first-still-works", ok, "the engine's answer", saw)
    kept = [r["receipt"]["requested_model"] for r in run.expect(run.client.get("/admin/api/activity/requests?limit=100"), 200).json()["records"] if r["receipt"]["status"] in ("ok", "succeeded")]
    row("old-requests-stay", {SECOND, RENAMED, FIRST} <= set(kept), "the finished requests of the engine that is gone", sorted(set(map(str, kept))))
