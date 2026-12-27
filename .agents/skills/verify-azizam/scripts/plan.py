"""A connected plan, answered by a local stand-in: models in the provider's
own order, limits read from its answers, counts that were never reported
shown as missing rather than zero, and an end when the owner disconnects.

The plan kind is data this journey writes into its scratch directory; the
stand-in speaks TLS on loopback with a throwaway certificate the gateway
alone is told to trust. No real provider, account or network beyond loopback.
"""
import contextlib
import datetime
import hashlib
import http.server
import ipaddress
import json
import ssl
import threading
import time
import urllib.parse
import uuid

# The provider's own order, deliberately not alphabetical; one hidden model
# must not appear, and a duplicate must not appear twice.
MODELS = ["zeta-large-9", "alpha-small-1", "middle-long-named-model-7"]
ANSWER = "A plan answer {u}."
USAGE = {"input_tokens": 123456, "output_tokens": 789}
# Limits the provider reports on its answer: 42.5% of a 5-hour window and
# 7% of a week. A third count (cache writes) is never reported at all.
LIMITS = [("x-fixture-primary-used-percent", "42.5"),
          ("x-fixture-primary-window-minutes", "300"),
          ("x-fixture-secondary-used-percent", "7"),
          ("x-fixture-secondary-window-minutes", "10080")]

KIND = """id: fixture-plan
display_name: Fixture Plan With A Long Name
mechanism: oauth-pkce-dynamic
protocol: openai-responses-plan
billing_mode: plan
model_prefix: fixture-plan
oauth:
  authorize_url: "{upstream}/authorize"
  token_url: "{upstream}/oauth/token"
  discovery_url: "{upstream}/.well-known/openid-configuration"
  issuer: "{upstream}"
  resource: "{upstream}/v1"
  scope: openid profile email offline_access plan.use
  required_scope: plan.use
  redirect_uri: "{redirect}/auth/callback"
  dynamic_client_id: fixture_plan_client
  agent_name_hint: Azizam
  host_id_scheme: urn:uuid
  refresh_margin_seconds: 300
upstream:
  base_url: "{upstream}/v1"
  models_path: /models
  models_items_path: models
  models_id_path: slug
  models_visibility_path: visibility
  models_visible_value: list
  responses_path: /responses
usage_windows:
  - used_percent: x-fixture-primary-used-percent
    window_minutes: x-fixture-primary-window-minutes
    resets_at: x-fixture-primary-reset-at
  - used_percent: x-fixture-secondary-used-percent
    window_minutes: x-fixture-secondary-window-minutes
    resets_at: x-fixture-secondary-reset-at
status_errors:
  default: {status: 502, code: plan_upstream_error, message: "The upstream plan service could not complete the request."}
"""


def _certificate(directory):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "fixture-plan")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(minutes=5))
            .not_valid_after(now + datetime.timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName(
                [x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), critical=False)
            .sign(key, hashes.SHA256()))
    cert_path, key_path = directory / "plan-cert.pem", directory / "plan-key.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM,
                                           serialization.PrivateFormat.PKCS8,
                                           serialization.NoEncryption()))
    key_path.chmod(0o600)
    return cert_path, key_path


class PlanStandIn:
    """The one stand-in engine for a connected plan: it records exactly what
    it received and makes content unique to each request."""

    def __init__(self, directory):
        from authlib.jose import JsonWebKey
        self.key = JsonWebKey.generate_key("RSA", 2048, options={"kid": "fixture-key"},
                                           is_private=True)
        self.received = []
        self.made = {}
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def reply(self, code, payload, media="application/json", headers=()):
                body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
                self.send_response(code)
                self.send_header("Content-Type", media)
                for name, value in headers:
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            @property
            def origin(self):
                return f"https://{self.headers['host']}"

            def do_GET(self):
                path = urllib.parse.urlparse(self.path).path
                outer.received.append(("GET", path, None))
                if path == "/authorize":
                    self.reply(200, b"<p>Fixture sign-in.</p>", "text/html")
                elif path == "/.well-known/openid-configuration":
                    self.reply(200, {"issuer": self.origin, "jwks_uri": f"{self.origin}/jwks",
                                     "revocation_endpoint": f"{self.origin}/revoke"})
                elif path == "/jwks":
                    self.reply(200, {"keys": [outer.key.as_dict(is_private=False)]})
                elif path == "/v1/models":
                    rows = [{"slug": slug, "visibility": "list"} for slug in MODELS]
                    rows += [{"slug": "hidden-model-0", "visibility": "hide"},
                             {"slug": MODELS[0], "visibility": "list"}]
                    self.reply(200, {"models": rows})
                else:
                    self.reply(404, {"error": "fixture route missing"})

            def do_POST(self):
                path = urllib.parse.urlparse(self.path).path
                raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                if path == "/oauth/token":
                    form = urllib.parse.parse_qs(raw.decode())
                    outer.received.append(("POST", path, {k: v[0] for k, v in form.items()
                                                          if k != "code_verifier"}))
                    body = {"access_token": "fixture-access-" + uuid.uuid4().hex,
                            "refresh_token": "fixture-refresh", "token_type": "Bearer",
                            "expires_in": 3600,
                            "scope": "openid profile email offline_access plan.use"}
                    if form.get("grant_type") == ["authorization_code"]:
                        code = form.get("code", [""])[0]
                        if not code.startswith("fake-"):
                            self.reply(400, {"error": "invalid_grant"})
                            return
                        from authlib.jose import jwt
                        claims = {"iss": self.origin, "aud": [form.get("client_id", [""])[0]],
                                  "sub": "acct-fixture", "email": "owner@example.test",
                                  "exp": int(time.time()) + 600,
                                  "nonce": code.removeprefix("fake-")}
                        body["id_token"] = jwt.encode({"alg": "RS256", "kid": "fixture-key"},
                                                      claims, outer.key).decode("ascii")
                    self.reply(200, body)
                elif path == "/revoke":
                    outer.received.append(("POST", path, None))
                    self.reply(200, {})
                elif path == "/v1/responses":
                    asked = json.loads(raw)
                    outer.received.append(("POST", path, asked))
                    unique = hashlib.sha256(raw).hexdigest()[:10]
                    text = ANSWER.replace("{u}", unique)
                    outer.made[unique] = text
                    completed = {"type": "response.completed", "response": {
                        "id": "resp_fixture", "status": "completed", "usage": USAGE,
                        "output": [{"type": "message", "role": "assistant",
                                    "content": [{"type": "output_text", "text": text}]}]}}
                    events = b"".join(
                        b"event: " + event["type"].encode() + b"\ndata: "
                        + json.dumps(event).encode() + b"\n\n"
                        for event in ({"type": "response.created", "response": {}},
                                      {"type": "response.output_text.delta", "output_index": 0, "content_index": 0, "delta": text}, completed))
                    resets = str(int(time.time()) + 3600)
                    headers = LIMITS + [("x-fixture-primary-reset-at", resets),
                                        ("x-fixture-secondary-reset-at", resets)]
                    self.reply(200, events, "text/event-stream", headers)
                else:
                    self.reply(404, {"error": "fixture route missing"})

        cert, key = _certificate(directory)
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert, key)
        self.server.socket = context.wrap_socket(self.server.socket, server_side=True)
        self.address = f"https://127.0.0.1:{self.server.server_port}"
        self.cert = cert
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@contextlib.contextmanager
def plan_ready(run):
    """The stand-in and its plan kind, there before the gateway starts."""
    scratch = run.root / "plan"
    scratch.mkdir()
    stand_in = PlanStandIn(scratch)
    kinds = scratch / "kinds"
    kinds.mkdir()
    run.plan_setup = (stand_in, kinds)
    try:
        yield stand_in
    finally:
        stand_in.close()


def connected_plan(run, rows):
    """Rows for each claim, in the shape verify.py reports."""
    def row(name, expected, saw, known=False):
        rows.append({"name": name, "ok": expected == saw, "expected": expected,
                     "saw": str(saw)[:400], "known": known})

    with plan_ready(run) as stand_in:
        run.first()
        _journey(run, row, stand_in)


def prepare(run):
    """Called before the gateway starts: write the kind, trust the stand-in."""
    stand_in, kinds = run.plan_setup
    (kinds / "fixture-plan.yml").write_text(
        KIND.replace("{upstream}", stand_in.address).replace("{redirect}", run.url))
    run.env["AZIZAM_SUBSCRIPTION_KINDS_DIR"] = str(kinds)
    run.env["SSL_CERT_FILE"] = str(stand_in.cert)


def connection(run):
    """The plan as the owner's Providers page reads it."""
    return next((s for s in run.expect(run.client.get("/admin/api/subscriptions"), 200)
                 .json()["subscriptions"] if s.get("kind") == "fixture-plan"), {})


def connect(run, row):
    """Connect the plan as its owner does, and let the owner's access plan use it."""
    client, csrf = run.client, run.csrf
    others = {m["id"] for m in run.models(run.key)}  # offered before the plan is connected
    before = connection(run)
    row("plan-listed-before-connecting", "Fixture Plan With A Long Name", before.get("display_name"))
    # A count nobody reported is missing, never zero.
    row("unreported-count-is-not-zero", None, before.get("usage_limits"))
    started = run.expect(client.post("/admin/api/subscriptions/fixture-plan/connect",
                                     headers=csrf, json={}), 200).json()["subscription"]
    authorize = urllib.parse.urlparse(started["authorize_url"])
    query = urllib.parse.parse_qs(authorize.query)
    callback = (f"{started['redirect_uri']}?code=fake-{query['nonce'][0]}"
                f"&state={query['state'][0]}")
    finished = client.post("/admin/api/subscriptions/fixture-plan/finish", headers=csrf,
                           json={"attempt_id": started["attempt_id"], "callback": callback})
    row("connect-finishes", 200, finished.status_code)
    view = connection(run)
    row("models-in-provider-order", MODELS, view.get("models"))
    row("connected-as", "owner@example.test", view.get("account_email"))
    # Grant the connected plan to the owner's access plan, the way the
    # console does: the connection joins the plan's connections list.
    plans = run.expect(client.get("/admin/api/access-plans"), 200).json()["access_plans"]
    granted = []
    for record in plans:
        document = dict(record["plan"])
        document["connections"] = sorted({*document.get("connections", []),
                                          "fixture-plan-owner"})
        saved = client.put("/admin/api/access-plans/" + record["id"],
                           headers=csrf, json=document)
        granted.append((record["name"], saved.status_code,
                        "fixture-plan-owner" in (saved.json().get("access_plan", {})
                                                 .get("plan", {}).get("connections", [])
                                                 if saved.status_code == 200 else [])))
    row("plan-granted-to-the-owner", True,
        bool(granted) and all(code == 200 and held for _, code, held in granted))
    # What a program is offered: exactly the plan's visible models, each once.
    row("plan-models-offered", sorted(MODELS),
        sorted(m["id"] for m in run.models(run.key) if m["id"] not in others))
    return others


def ask(run, row, stand_in):
    question = "fixture-plan-question-" + uuid.uuid4().hex
    run.secrets.append(question)
    answer = run.app_http("POST", "/openai/v1/responses",
                          headers={"X-Azizam-Tag": "verify-" + uuid.uuid4().hex},
                          json={"model": "fixture-plan/" + MODELS[0], "input": [
                              {"role": "user", "content": [{"type": "input_text", "text": question}]}]})
    body = answer.json() if answer.headers.get("content-type", "").startswith(
        "application/json") else {}
    text = "".join(block.get("text", "") for item in body.get("output") or []
                   for block in item.get("content") or [])
    row("plan-answer", (200, list(stand_in.made.values())[-1:] or [None]),
        (answer.status_code, [text] if answer.status_code == 200 else answer.text[:300]))
    asked = [r for r in stand_in.received if r[1] == "/v1/responses"]
    row("engine-received-the-question", True,
        bool(asked) and question in json.dumps(asked[-1][2]))
    return question


def streamed(run, row, stand_in):
    """The plan speaks another protocol than the app: the stream is translated, and still ends as the app expects."""
    question = "fixture-plan-question-" + uuid.uuid4().hex
    run.secrets.append(question)
    answer = run.app_http("POST", "/openai/v1/chat/completions", json={
        "model": "fixture-plan/" + MODELS[0], "stream": True, "messages": [{"role": "user", "content": question}]})
    frames = [line[5:].strip() for line in answer.text.splitlines() if line.startswith("data:")]
    parts = [json.loads(frame) for frame in frames if frame != "[DONE]"]
    text = "".join((choice.get("delta") or {}).get("content") or "" for part in parts for choice in part.get("choices") or [])
    reasons = [choice["finish_reason"] for part in parts for choice in part.get("choices") or [] if choice.get("finish_reason")]
    row("plan-stream-is-whole-and-ends", (200, list(stand_in.made.values())[-1:], ["stop"], ["[DONE]"]),
        (answer.status_code, [text], reasons, frames[-1:]))


def usable_first(run):
    """In each list of models a person chooses from, what works comes before what does not."""
    catalog = run.expect(run.client.get("/me/api/models/catalog"), 200).json()
    lists = {name: [row["availability"]["available"] for row in catalog.get(name) or []] for name in ("aliases", "models")}
    return lists, {name: sorted(can, reverse=True) for name, can in lists.items()}


def wait_for_counts(run):
    """The gateway counts a plan's requests again once a minute: wait for that."""
    deadline = time.monotonic() + 80
    view = connection(run)
    while not ((view.get("token_totals") or {}).get("day") or {}).get("requests") and time.monotonic() < deadline:
        time.sleep(0.5)
        view = connection(run)
    return view


def _journey(run, row, stand_in):
    client, csrf = run.client, run.csrf
    others = connect(run, row)
    question = ask(run, row, stand_in)
    streamed(run, row, stand_in)
    view = wait_for_counts(run)
    windows = (view.get("usage_limits") or {}).get("windows") or []
    row("limits-read-exactly", [(42.5, 300), (7, 10080)],
        [(w.get("used_percent"), w.get("window_minutes")) for w in windows])
    day = (view.get("token_totals") or {}).get("day") or {}
    row("counts-read-exactly", (2, 2 * USAGE["input_tokens"], 2 * USAGE["output_tokens"]),
        (day.get("requests"), day.get("input_tokens"), day.get("output_tokens")))
    # Cache writes and reasoning were never reported: absent, not zero.
    row("unreported-counts-absent", [],
        [name for name in ("cache_write_tokens", "reasoning_tokens") if name in day])
    row("plan-models-say-available", {name: "available" for name in MODELS},
        {m["id"]: (m.get("azizam_availability") or {}).get("state")
         for m in run.models(run.key) if m["id"] not in others})
    # Disconnect: the models say so, and asking again is refused.
    gone = client.delete("/admin/api/subscriptions/fixture-plan", headers=csrf)
    row("disconnect-accepted", True, gone.status_code in (200, 204))
    # The names stay listed, so that a program finds them again after a
    # reconnect, but each says that it cannot be used now.
    row("plan-models-say-unavailable", {name: "unavailable" for name in MODELS},
        {m["id"]: (m.get("azizam_availability") or {}).get("state")
         for m in run.models(run.key) if m["id"] not in others})
    seen, wanted = usable_first(run)
    row("catalog-has-both-kinds", {True, False}, set(seen["models"]))
    row("catalog-lists-what-works-first", wanted, seen)
    again = run.app_http("POST", "/openai/v1/responses",
                         json={"model": "fixture-plan/" + MODELS[0], "input": [
                              {"role": "user", "content": [{"type": "input_text", "text": question}]}]})
    row("asking-after-disconnect-refused", True, again.status_code >= 400)
