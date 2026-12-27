"""Embeddings: a program sends texts and gets one row of numbers for each, in the same order."""
import base64
import hashlib
import json
import struct
import uuid

UPSTREAM = "fixture-numbers-upstream"
PUBLIC = "fixture-numbers"


def numbers(text):
    """The stand-in's row for a text. Each number is exact in the short form too, so that a comparison can be exact."""
    return [byte / 256 for byte in hashlib.sha256(text.encode()).digest()[:8]]


def stand_in(body):
    """The engine's own answer: HTTP status and JSON."""
    texts = body.get("input")
    texts = [texts] if isinstance(texts, str) else texts
    if body.get("model") != UPSTREAM or not texts or not all(isinstance(text, str) for text in texts):
        return 400, {"error": {"message": "fixture engine rejected request", "type": "invalid_request_error", "code": "fixture_failure"}}
    if any("too long" in text for text in texts):
        return 400, {"error": {"message": "This text has 9000 tokens, and the model takes 8192.", "type": "invalid_request_error", "code": "context_length_exceeded"}}
    rows = [numbers(text) for text in texts]
    if body.get("encoding_format") == "base64":
        rows = [base64.b64encode(struct.pack("<8f", *row)).decode() for row in rows]
    return 200, {"object": "list", "model": UPSTREAM, "usage": {"prompt_tokens": 7, "total_tokens": 7},
                 "data": [{"object": "embedding", "index": index, "embedding": row} for index, row in enumerate(rows)]}


def embeddings(run, rows):
    """Adds one row for each claim."""
    run.first()
    registry = run.expect(run.client.get("/admin/api/operator/service-registry"), 200)
    run.expect(run.client.post("/admin/api/operator/services", headers={**run.csrf, "If-Match": registry.headers["etag"]}, json={
        "name": "Fixture numbers engine", "protocol": "openai-compatible", "base_url": run.engine_address, "health_endpoint": "/v1/models",
        "capabilities": ["embeddings"], "gateway_lifecycle": False, "models": [{"public": PUBLIC, "upstream": UPSTREAM}]}), 201)
    texts = [f"fixture-text-{n}-{uuid.uuid4().hex}" for n in range(3)]
    run.secrets += texts

    def row(name, expected, saw, known=False):
        rows.append({"name": name, "ok": expected == saw, "expected": expected, "saw": str(saw)[:300], "known": known})

    def ask(path, **body):
        answer = run.app_http("POST", path, json={"model": PUBLIC, **body}, headers={"X-Azizam-Tag": "verify-" + uuid.uuid4().hex})
        return answer, answer.json()

    def ready():
        """A new engine is ready a moment after it was added."""
        answer, said = ask("/openai/v1/embeddings", input=texts[0])
        return answer.status_code not in (404, 502, 503)

    run.restart_sidecar()
    run.wait(ready, "the embeddings engine", 30)
    answer, said = ask("/openai/v1/embeddings", input=texts[0])
    row("one-text", (200, "list", [{"object": "embedding", "index": 0, "embedding": numbers(texts[0])}]), (answer.status_code, said.get("object"), said.get("data")))
    row("amount", {"prompt_tokens": 7, "total_tokens": 7}, {k: (said.get("usage") or {}).get(k) for k in ("prompt_tokens", "total_tokens")})
    record = run.record(answer)["receipt"]
    row("record", (PUBLIC, "succeeded", run.first_app["id"]), tuple(record.get(k) for k in ("requested_model", "status", "app_id")))
    answer, said = ask("/openai/v1/embeddings", input=texts)
    row("several-texts-in-order", [(n, numbers(text)) for n, text in enumerate(texts)], [(r["index"], r["embedding"]) for r in said.get("data", [])])
    answer, said = ask("/openai/v1/embeddings", input=texts, encoding_format="base64")
    row("short-form", [numbers(text) for text in texts],
        [list(struct.unpack("<8f", base64.b64decode(r["embedding"]))) if isinstance(r["embedding"], str) else "not the short form" for r in said.get("data", [])])
    # Fewer numbers than the engine makes: the first ones, brought back to length one, in each form.
    first = numbers(texts[0])[:4]
    short = [round(value / sum(n * n for n in first) ** 0.5, 5) for value in first]
    for form in ("float", "base64"):
        answer, said = ask("/openai/v1/embeddings", input=texts[0], dimensions=4, encoding_format=form)
        given = (said.get("data") or [{}])[0].get("embedding") or []
        if isinstance(given, str):
            raw = base64.b64decode(given)
            given = struct.unpack(f"<{len(raw) // 4}f", raw)
        row("fewer-numbers/" + form, short, [round(value, 5) for value in given])
    answer, said = ask("/ollama/api/embed", input=texts)
    row("ollama", (200, PUBLIC, [numbers(text) for text in texts]), (answer.status_code, said.get("model"), said.get("embeddings")))
    answer, said = ask("/ollama/api/embeddings", prompt=texts[0])
    row("ollama-older-form", (200, numbers(texts[0])), (answer.status_code, said.get("embedding")))
    row("listed-exactly", ["current", "current-fast", PUBLIC, "fixture-public"],
        sorted(m["id"] for m in run.models(run.key)))
    # The engine received exactly the texts that were asked, in order, under
    # its own name for the model; nothing was added, dropped or reordered.
    received = [r for r in run.embedding_requests if r.get("model") == UPSTREAM]
    row("engine-received-exactly", texts,
        next((r.get("input") for r in received if r.get("input") == texts), None))
    # And the one-text request is found everywhere a person would look.
    import look as look_module
    look_rows = []
    look_module.Look(run, "look", look_rows).everywhere(
        record.get("request_id") or "", model=PUBLIC, app_id=run.first_app["id"],
        app_label=run.first_app["name"])
    for look_row in look_rows:
        row(look_row["name"], look_row["expected"], look_row["saw"])

    answer, said = ask("/openai/v1/embeddings", input="fixture text that is too long")
    refusal = said.get("error") or {}
    # Today the engine's exact reason is replaced by a generic refusal.
    row("engine-says-too-long", (400, "invalid_request_error", "context_length_exceeded", "This text has 9000 tokens, and the model takes 8192."), (answer.status_code, refusal.get("type"), refusal.get("code"), refusal.get("message")),
        known=refusal.get("message") == "The engine rejected the request.")
    answer, said = ask("/openai/v1/embeddings", input=texts[0], model="fixture-nobody")
    refusal = said.get("error") or {}
    row("model-that-nobody-has", (400, "model_not_found", "model"), (answer.status_code, refusal.get("code"), refusal.get("param")))
    answer, said = ask("/openai/v1/embeddings")
    refusal = said.get("error") or {}
    row("no-text", "a refusal with a reason", "a refusal with a reason" if 400 <= answer.status_code < 500 and (said.get("error") or {}).get("message") else (answer.status_code, refusal.get("message")))
    answer, said = ask("/openai/v1/embeddings", input=texts[0])
    row("works-after-the-refusals", (200, numbers(texts[0])), (answer.status_code, said["data"][0]["embedding"] if answer.status_code == 200 else said))
