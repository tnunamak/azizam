"""What an agent and an owner do every day: tools, a look at old requests, a problem report, names and settings."""
import hashlib
import json
import time
import uuid
from urllib.parse import quote

VERSION = "2025-06-18"
PREFIX = "agents-and-everyday-care/"
TOOLS = {
    "capabilities", "run", "job", "view_asset", "requests", "report_problem", "rename_app", "rename_key", "retention",
}
GUIDE = {"tool": "report_problem", "rest": "POST /gateway/v1/problem-reports"}
USAGE = {"prompt_tokens": 3, "completion_tokens": 5, "total_tokens": 8}
CLAIMS = (
    "mcp-handshake", "tool-names", "tool-presentation", "tool-input-schemas", "capability-guide",
    "capability-inventory", "typed-capability", "typed-capability-shape", "wrong-call", "short-chat-answer",
    "short-chat-engine", "receipt", "receipt-app-label", "receipt-read", "requests-list", "requests-tagged-link",
    "requests-get", "requests-get-link", "app-label-save", "app-label-reread", "app-label-next-answer",
    "app-label-next-receipt", "problem-report-submit", "problem-report-text", "problem-report-app",
    "problem-report-list", "problem-report-invalid-status", "problem-report-invalid-no-change",
    "problem-report-state-save", "problem-report-state-reread", "settings-save", "settings-reread",
    "settings-next-discovery", "settings-invalid-theme", "settings-invalid-no-change",
)


class Unavailable(Exception):
    """An earlier step gave nothing to go on with."""


class HttpMismatch(Exception):
    """The gateway answered in another way than it must."""


def difference(expected, seen, path=""):
    """The first place where two answers differ, with what is there in each. None when they are equal."""
    if type(expected) is type(seen) is dict:
        pairs = [(key, expected.get(key, "(nothing)"), seen.get(key, "(nothing)")) for key in sorted({*expected, *seen})]
    elif type(expected) is type(seen) is list and len(expected) == len(seen):
        pairs = [(index, *both) for index, both in enumerate(zip(expected, seen))]
    else:
        return None if type(expected) is type(seen) and expected == seen else (path or "/", str(expected)[:200], str(seen)[:200])
    return next((found for key, e, s in pairs if (found := difference(e, s, f"{path}/{key}"))), None)


class Claims:
    """One red comparison doesn't keep the later ones from running."""

    def __init__(self):
        self.red, self.reported = [], set()

    def say(self, name, wrong=None):
        self.reported.add(name)
        print(f"FAIL {PREFIX}{name}: {wrong}" if wrong else f"PASS {PREFIX}{name}", flush=True)
        if wrong:
            self.red.append(name)

    def equal(self, name, expected, seen):
        found = difference(expected, seen)
        self.say(name, found and f"expected at {found[0]}: {found[1]}; saw {found[2]}")

    def case(self, name, fn):
        try:
            fn()
        except (Unavailable, HttpMismatch) as error:
            self.say(name, str(error))
        except Exception as error:
            self.say(name, f"expected a complete answer; saw {type(error).__name__}: {str(error)[:160]}")


def body(response, expected=200):
    if response.status_code != expected:
        raise HttpMismatch(f"expected HTTP {expected}; saw {response.status_code}")
    value = response.json()
    if not isinstance(value, dict):
        raise HttpMismatch("expected a JSON object; saw another JSON type")
    return value


class Agent:
    def __init__(self, run):
        self.run, self.serial = run, 0

    def rpc(self, method, params=None):
        self.serial += 1
        ident = self.serial
        request = {"jsonrpc": "2.0", "id": ident, "method": method, "params": params or {}}
        reply = body(self.run.app_http("POST", "/mcp", json=request,
                    headers={"MCP-Protocol-Version": VERSION, "Accept": "application/json, text/event-stream"}))
        if set(reply) != {"jsonrpc", "id", "result"} or reply["jsonrpc"] != "2.0" or reply["id"] != ident:
            raise HttpMismatch("expected matching JSON-RPC result envelope")
        return reply["result"]

    def tool(self, name, args, *, error=False):
        result = self.rpc("tools/call", {"name": name, "arguments": args})
        if bool(result.get("isError", False)) != error:
            raise HttpMismatch(f"expected tool error={error}; saw error={bool(result.get('isError', False))}")
        content = result["structuredContent"]
        # For these read-only or text-only calls the JSON text block and
        # structuredContent must agree in every field.
        blocks = []
        for block in result["content"]:
            if block.get("type") == "text":
                try:
                    blocks.append(json.loads(block["text"]))
                except (TypeError, ValueError):
                    pass
        if blocks != [content]:
            raise HttpMismatch("expected one complete JSON text block matching structuredContent")
        return content


def require(state, key):
    if key not in state:
        raise Unavailable("an earlier fixture response was unavailable")
    return state[key]


def pick(mapping, keys):
    return {key: mapping.get(key) for key in keys}


def wait_receipt(run, response, *, seconds=8):
    tag = response.request.headers.get("x-azizam-tag")
    if not tag:
        raise HttpMismatch("expected a tagged synthetic request")
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        rows = body(run.client.get("/admin/api/activity/requests", params={"limit": 100}, timeout=3))["records"]
        row = next((item for item in rows if item["receipt"].get("tag") == tag), None)
        if row and row["receipt"].get("status") == "succeeded" and row["receipt"].get("usage"):
            return row
        time.sleep(.25)
    raise HttpMismatch("expected the tagged successful receipt with usage; it was not ready")


def agents_care(run):
    checks, state = Claims(), {}
    agent = Agent(run)
    # Reuse the existing recipe's local-only provisioning once; this module
    # never creates or examines another credential or changes access settings.
    run.first(lifecycle=True)

    def connect():
        result = agent.rpc("initialize", {
            "protocolVersion": VERSION, "capabilities": {},
            "clientInfo": {"name": "fixture-agent", "version": "1"},
        })
        checks.equal("mcp-handshake", {
            "protocolVersion": VERSION, "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "azizam", "version": True}, "instructions": True,
        }, {
            "protocolVersion": result.get("protocolVersion"), "capabilities": result.get("capabilities"),
            "serverInfo": {"name": result.get("serverInfo", {}).get("name"),
                           "version": bool(result.get("serverInfo", {}).get("version"))},
            "instructions": bool(result.get("instructions")),
        })
    checks.case("mcp-handshake", connect)

    def catalog():
        listed = agent.rpc("tools/list")["tools"]
        discovered = body(run.client.get("/.well-known/azizam", timeout=5))["mcp"]["tools"]
        selected = {entry["name"]: entry for entry in listed if entry["name"] in TOOLS}
        expected = {entry["name"]: entry for entry in discovered if entry["name"] in TOOLS}
                # The tool list holds exactly these tools, no extra entry.
        checks.equal("tool-names", sorted(TOOLS), sorted(entry["name"] for entry in listed))
        checks.equal("tool-presentation", expected, {
            name: pick(entry, ("name", "title", "description")) for name, entry in selected.items()
        })
        checks.equal("tool-input-schemas", {name: True for name in TOOLS}, {
            name: entry.get("inputSchema", {}).get("type") == "object" for name, entry in selected.items()
        })
    checks.case("tool-catalog", catalog)

    def capabilities():
        listing = agent.tool("capabilities", {})
        checks.equal("capability-guide", GUIDE, listing.get("report_problem"))
        rows = listing["workflows"]
        checks.equal("capability-inventory", True, bool(rows) and all(
            isinstance(row.get("target"), str) and bool(row["target"]) and isinstance(row.get("aliases"), list)
            and isinstance(row.get("intent"), str) and bool(row.get("description")) and row.get("mode") in {"sync", "async"}
            for row in rows
        ))
        row = next((row for row in rows if row["target"] == "speech"), None)
        if row is None:
            raise Unavailable("the speech capability is not advertised by this fixture")
        state["speech"] = row
        detail = agent.tool("capabilities", {"target": "speech"})
        checks.equal("typed-capability", pick(row, ("target", "intent", "aliases", "mode")),
                     pick(detail, ("target", "intent", "aliases", "mode")))
        checks.equal("typed-capability-shape", True, isinstance(detail.get("inputs"), dict) and bool(detail.get("outputs")))
    checks.case("capabilities", capabilities)

    def wrong_call():
        error = agent.tool("run", {"target": "report_problem"}, error=True)
        checks.equal("wrong-call", {
            "status": "error",
            "error": "`report_problem` is a tool, not a run target. To file a report, call the `report_problem` tool, or send the same JSON arguments to POST /gateway/v1/problem-reports with your key.",
        }, error)
    checks.case("wrong-call", wrong_call)

    def short_work():
        question = "fixture-question-" + uuid.uuid4().hex
        run.secrets.append(question)
        response = run.success(question, run.key)
        result = body(response)
        expected_text = "answer-" + hashlib.sha256(question.encode()).hexdigest()[:16]
        # Compare stable answer fields, not generated timestamps or IDs.
        choices = [{"index": choice.get("index"), "finish_reason": choice.get("finish_reason"),
                    "message": pick(choice["message"], ("role", "content"))} for choice in result["choices"]]
        checks.equal("short-chat-answer", {"object": "chat.completion", "choices": [
            {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": expected_text}}
        ], "usage": USAGE}, {"object": result.get("object"), "choices": choices, "usage": result.get("usage")})
        checks.equal("short-chat-engine", True, ("fixture-upstream", question) in run.mock_calls)
        state["response"] = response
    checks.case("short-chat", short_work)

    def receipt():
        response = require(state, "response")
        row = wait_receipt(run, response)
        receipt = row["receipt"]
        state["receipt"] = receipt
        checks.equal("receipt", {
            "requested_model": "fixture-public", "status": "succeeded",
            "backend": "litellm", "usage": USAGE, "app_id": run.first_app["id"],
            "tag": response.request.headers.get("x-azizam-tag"),
        }, pick(receipt, ("requested_model", "status", "backend", "usage", "app_id", "tag")))
        checks.equal("receipt-app-label", run.first_app["name"], row["app_label"])
        view = body(run.app_http("GET", "/gateway/v1/receipts/" + quote(receipt["request_id"], safe="")))
        checks.equal("receipt-read", pick(receipt, ("request_id", "status", "requested_model", "usage", "tag")),
                     pick(view, ("request_id", "status", "requested_model", "usage", "tag")))
    checks.case("receipt", receipt)

    def history():
        response = require(state, "response")
        tag = response.request.headers.get("x-azizam-tag")
        args = {"action": "list", "limit": 20, "tag": tag}
        listed = agent.tool("requests", args)
        rest = body(run.app_http("GET", "/gateway/v1/requests", params={"limit": 20, "tag": tag}))
        checks.equal("requests-list", rest, listed)
        matches = [item for item in listed.get("requests", []) if item.get("tag") == tag]
        if not matches:
            raise Unavailable("the existing fixture has not kept this request; no history settings changed")
        checks.equal("requests-tagged-link", [require(state, "receipt")["request_id"]],
                     [item.get("request_id") for item in matches])
        ident = matches[0]["record_id"]
        detail = agent.tool("requests", {"action": "get", "record_id": ident})
        rest_detail = body(run.app_http("GET", "/gateway/v1/requests/" + quote(ident, safe="")))
        checks.equal("requests-get", rest_detail, detail)
        checks.equal("requests-get-link", {"record_id": ident, "request_id": require(state, "receipt")["request_id"]},
                     pick(detail, ("record_id", "request_id")))
    checks.case("requests-history", history)

    def rename():
        app_id = run.first_app["id"]
        name = "Fixture renamed app with a longer name"
        path = "/admin/api/apps/" + quote(app_id, safe="")
        result = body(run.client.patch(path, headers=run.csrf, json={"name": name}, timeout=5))["app"]
        checks.equal("app-label-save", {"id": app_id, "name": name}, pick(result, ("id", "name")))
        apps = body(run.client.get("/admin/api/apps", timeout=5))["apps"]
        same = [pick(item, ("id", "name")) for item in apps if item.get("id") == app_id]
        checks.equal("app-label-reread", [{"id": app_id, "name": name}], same)
        question = "fixture-question-" + uuid.uuid4().hex
        run.secrets.append(question)
        response = run.success(question, run.key)
        expected = "answer-" + hashlib.sha256(question.encode()).hexdigest()[:16]
        checks.equal("app-label-next-answer", expected, body(response)["choices"][0]["message"]["content"])
        row = wait_receipt(run, response)
        checks.equal("app-label-next-receipt", {"app_id": app_id, "app_label": name, "status": "succeeded"},
                     {"app_id": row["receipt"].get("app_id"), "app_label": row.get("app_label"),
                      "status": row["receipt"].get("status")})
        state["app_label"] = name
    checks.case("app-label", rename)

    def report():
        summary = "Synthetic fixture used the chat route instead of the media tool"
        workaround = "Used the local chat stand-in"
        result = agent.tool("report_problem", {"category": "workaround", "summary": summary, "workaround": workaround})
        report_id = result["report_id"]
        checks.equal("problem-report-submit", {
            "status": "recorded", "report_id": report_id, "duplicate": False, "count": 1,
            "known_workaround": None, "note": "The operator has been told. Carry on with your task.",
        }, result)
        path = "/admin/api/problem-reports/" + quote(report_id, safe="")
        record = body(run.client.get(path, timeout=5))
        state["report"] = (path, record)
        checks.equal("problem-report-text", {
            "id": report_id, "status": "open", "category": "workaround", "summary": summary,
            "workaround_used": workaround, "count": 1, "text_format": "plain_text",
        }, pick(record, ("id", "status", "category", "summary", "workaround_used", "count", "text_format")))
        checks.equal("problem-report-app", [{"app_id": run.first_app["id"],
                     "app_name": state.get("app_label", run.first_app["name"])}], record["apps"])
        listing = body(run.client.get("/admin/api/problem-reports", params={"status": "open"}, timeout=5))
        checks.equal("problem-report-list", [record], [item for item in listing["reports"] if item["id"] == report_id])
    checks.case("problem-report", report)

    def report_state():
        path, original = require(state, "report")
        bad = run.client.patch(path, headers=run.csrf, json={"status": "fixture-invalid"}, timeout=5)
        checks.equal("problem-report-invalid-status", {"error": {"code": "invalid_request",
                     "message": "status must be one of open, resolved, ignored"}}, body(bad, 400))
        checks.equal("problem-report-invalid-no-change", original, body(run.client.get(path, timeout=5)))
        update = {"status": "resolved", "workaround": "Use the fixture chat route"}
        expected = {**original, "status": update["status"], "operator_workaround": update["workaround"]}
        saved = body(run.client.patch(path, headers=run.csrf, json=update, timeout=5))
        checks.equal("problem-report-state-save", expected, saved)
        checks.equal("problem-report-state-reread", expected, body(run.client.get(path, timeout=5)))
    checks.case("problem-report-state", report_state)

    def settings():
        path = "/admin/api/settings/instance"
        initial = body(run.client.get(path, timeout=5))
        old = initial["instance"]
        wanted = {"name": "Fixture gateway presentation", "base_url": old["base_url"],
                  "theme_default": "dark" if old["theme_default"] != "dark" else "light"}
        headers = {**run.csrf, "If-Match": initial["revision"]}
        saved = body(run.client.put(path, headers=headers, json=wanted, timeout=5))
        checks.equal("settings-save", wanted, saved["instance"])
        current = body(run.client.get(path, timeout=5))
        checks.equal("settings-reread", saved, current)
        discovery = body(run.client.get("/.well-known/azizam", timeout=5))
        checks.equal("settings-next-discovery", {"name": wanted["name"], "theme_default": wanted["theme_default"]},
                     {"name": discovery["service"]["name"], "theme_default": discovery["presentation"]["theme_default"]})
        bad = run.client.put(path, headers={**run.csrf, "If-Match": current["revision"]},
                             json={**wanted, "theme_default": "fixture-invalid"}, timeout=5)
        checks.equal("settings-invalid-theme", {"error": {"code": "invalid_instance",
                     "message": "Supply a name, a valid HTTP(S) base URL and system/light/dark theme"}}, body(bad, 400))
        checks.equal("settings-invalid-no-change", current, body(run.client.get(path, timeout=5)))
    checks.case("settings-presentation", settings)

    for name in CLAIMS:
        if name not in checks.reported:
            checks.say(name, "not reached: an earlier step gave nothing to go on with")
    return checks.red
