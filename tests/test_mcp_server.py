"""MCP server (gateway/mcp_server.py) with a fake core: protocol eras, auth, tools, results."""

from __future__ import annotations

import asyncio
import base64
import json
import io
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from PIL import Image, ImageDraw
from fastapi import FastAPI, Response
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from gateway import mcp_server
from gateway.mcp_server import McpDeps

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
MP4 = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 32
MODERN = "2026-07-28"
META = {
    "io.modelcontextprotocol/protocolVersion": MODERN,
    "io.modelcontextprotocol/clientInfo": {"name": "t", "version": "1"},
    "io.modelcontextprotocol/clientCapabilities": {},
}


def _entry(short, intent, *, aliases=(), props=None, required=(), recommended="sync", sync=None, async_=None,
           route_inputs=()):
    return {
        "id": f"{intent}.{short}", "short_id": short, "intent": intent, "display_name": short,
        "description": f"{short} workflow", "aliases": list(aliases), "typical_seconds": 5.0,
        "outputs": [], "route_inputs": list(route_inputs),
        "inputs": {"type": "object", "properties": props or {}, "required": list(required), "additionalProperties": False,
                   "x-azizam-workflow-id": f"{intent}.{short}"},
        "execution": {"recommended": recommended, "sync": sync, "async": async_},
    }


CATALOG = [
    _entry(
        "krea", "image.generate", aliases=["image"], required=["prompt"],
        props={"prompt": {"type": "string"}, "width": {"type": "integer", "minimum": 64, "maximum": 2048},
               "height": {"type": "integer", "minimum": 64, "maximum": 2048}, "steps": {"type": "integer", "minimum": 1, "maximum": 20},
               "seed": {"type": "integer"}},
        sync={"method": "POST", "path": "/v1/images/generations", "content_type": "application/json", "model": "krea",
              "fields": {"prompt": {"in": "body", "field": "prompt"},
                         "width": {"in": "body", "field": "size", "combine": ["width", "height"]},
                         "height": {"in": "body", "field": "size", "combine": ["width", "height"]},
                         "steps": {"in": "extension", "field": "steps"}, "seed": {"in": "none"}}},
        async_={"kind": "media_job", "submit": {"method": "POST", "path": "/gateway/v1/media/jobs", "content_type": "application/json",
                                                "body": {"intent": "image.generate", "request": "<>"}, "model": "krea"},
                "fields": {"prompt": {"in": "body", "field": "prompt"}}},
        route_inputs=[{"name": "n", "type": "integer", "minimum": 1, "maximum": 10, "in": "body", "field": "n"}],
    ),
    _entry(
        "qwen-edit", "image.edit", aliases=["image", "image-edit"], required=["prompt", "source_image"],
        props={"prompt": {"type": "string"}, "source_image": {"type": "string"}},
        sync={"method": "POST", "path": "/v1/images/edits", "content_type": "multipart/form-data", "model": "qwen-edit",
              "fields": {"prompt": {"in": "form", "field": "prompt"}, "source_image": {"in": "file", "field": "image[]"}}},
    ),
    _entry(
        "sfx", "audio.generate", aliases=["sfx"], required=["prompt"], recommended="async",
        props={"prompt": {"type": "string"}, "duration": {"type": "number"}},
        sync={"method": "POST", "path": "/v1/audio/generate", "content_type": "application/json", "model": "sfx",
              "fields": {"prompt": {"in": "body", "field": "prompt"}, "duration": {"in": "body", "field": "duration"}}},
        async_={"kind": "media_job", "submit": {"method": "POST", "path": "/gateway/v1/media/jobs", "content_type": "application/json",
                                                "body": {"intent": "audio.generate", "request": "<>"}, "model": "sfx"},
                "fields": {"prompt": {"in": "body", "field": "prompt"}, "duration": {"in": "body", "field": "duration"}}},
    ),
    _entry(
        "ltx", "video.generate", aliases=["video"], required=["prompt"], recommended="async",
        props={"prompt": {"type": "string"}, "image": {"type": "string"}},
        async_={"kind": "video", "submit": {"method": "POST", "path": "/v1/videos", "content_type": "application/json", "model": "video-ltx"},
                "fields": {"prompt": {"in": "body", "field": "prompt"}, "image": {"in": "body", "field": "input_reference"}}},
    ),
]
ALIASES = {"operations": {"speech": {"stable": [{"alias": "tts"}, {"alias": "tts-fast"}]}}}


class Core:
    """Fake core: records calls, answers from a route table, supports job progression."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.routes: dict[tuple[str, str], Any] = {}
        self.polls: dict[str, list[dict[str, Any]]] = {}
        self.stored: list[tuple[str, str, int]] = []
        self.assets: dict[str, bytes] = {}
        self.read_calls: list[tuple[str, Any]] = []
        self.authed = True

    async def call(self, request, method, path, **kwargs):
        self.calls.append((method, path, kwargs))
        queue = self.polls.get(path)
        if queue:
            return httpx.Response(200, json=queue.pop(0) if len(queue) > 1 else queue[0])
        reply = self.routes.get((method, path))
        if callable(reply):
            reply = reply(kwargs)
        if reply is None:
            return httpx.Response(404, json={"error": {"message": f"no route {method} {path}", "code": "not_found"}})
        return reply

    def store_asset(self, request, auth, content, kind, suffix):
        self.stored.append((kind, suffix, len(content)))
        asset_id = f"{kind}_{'a' * 64}"
        media_type = {".png": "image/png", ".jpg": "image/jpeg", ".webp": "image/webp"}.get(suffix, "x")
        return {"asset_id": asset_id, "url": f"https://gw.test/v1/assets/{asset_id}/content?sig=x", "media_type": media_type, "size_bytes": len(content)}

    def read_asset(self, request, auth, asset_id):
        self.read_calls.append((asset_id, auth))
        return self.assets.get(asset_id)


# An MCP client without a key is a script, not a browser: it sends no Origin (tests/conftest.py adds one otherwise).
SCRIPT = {"x-test-browser-sends-no-origin": "1"}


def _build_env(catalog, **deps_extra):
    core = Core()

    def authenticate(request, _path):
        if request.headers.get("authorization") != "Bearer good":
            return JSONResponse({"error": {"message": "Missing API key."}}, status_code=401)
        return SimpleNamespace(identity="k")

    deps = McpDeps(authenticate=authenticate, call=core.call, catalog=lambda: catalog, aliases=lambda: ALIASES,
                   store_asset=core.store_asset, read_asset=core.read_asset,
                   read_preview_asset=core.read_asset, public_base_url=lambda r: "https://gw.test", poll_interval=0.0,
                   allowed_origins=lambda r: ["https://gw.test"], **deps_extra)
    app = FastAPI()
    mcp_server.register_mcp_routes(app, deps)
    return SimpleNamespace(core=core, client=TestClient(app))


@pytest.fixture()
def env():
    return _build_env(CATALOG)


H = {"authorization": "Bearer good"}


def rpc(env, method, params=None, *, headers=None, modern=False, id_=1):
    params = dict(params or {})
    hdrs = dict(H)
    if modern:
        params["_meta"] = META
        hdrs.update({"mcp-protocol-version": MODERN, "mcp-method": method})
        if method == "tools/call":
            hdrs["mcp-name"] = params["name"]
    elif method != "initialize":
        hdrs["mcp-protocol-version"] = "2025-11-25"  # sent after initialize since 2025-06-18
    hdrs.update(headers or {})
    return env.client.post("/mcp", json={"jsonrpc": "2.0", "id": id_, "method": method, "params": params}, headers=hdrs)


def call(env, name, arguments, **kw):
    resp = rpc(env, "tools/call", {"name": name, "arguments": arguments}, **kw)
    assert resp.status_code == 200, resp.text
    return resp.json()["result"]


# ---------------------------------------------------------------- transport


def test_missing_key_is_401_with_resource_metadata_challenge(env):
    resp = env.client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, headers=SCRIPT)
    assert resp.status_code == 401
    assert resp.headers["www-authenticate"] == (
        'Bearer resource_metadata="https://gw.test/.well-known/oauth-protected-resource/mcp"')


def test_presented_but_rejected_token_gets_invalid_token_and_scope():
    deps = McpDeps(authenticate=lambda r, p: JSONResponse({"error": {"message": "no"}}, status_code=401),
                   call=None, catalog=lambda: [], aliases=lambda: {}, store_asset=None, read_asset=None,
                   public_base_url=lambda r: "https://gw.test", scopes=("mcp",),
                   authorization_servers=lambda r: ["https://gw.test"])
    app = FastAPI()
    mcp_server.register_mcp_routes(app, deps)
    client = TestClient(app)
    bare = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, headers=SCRIPT)
    assert bare.headers["www-authenticate"] == (
        'Bearer resource_metadata="https://gw.test/.well-known/oauth-protected-resource/mcp", scope="mcp"')
    stale = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                        headers={"authorization": "Bearer old"})
    assert stale.headers["www-authenticate"].startswith('Bearer error="invalid_token", error_description=')
    assert 'scope="mcp"' in stale.headers["www-authenticate"]
    body = client.get("/.well-known/oauth-protected-resource").json()
    assert body["authorization_servers"] == ["https://gw.test"] and body["scopes_supported"] == ["mcp"]
    assert "offline_access" not in body["scopes_supported"]


def test_protected_resource_metadata_names_header_bearer_only(env):
    body = env.client.get("/.well-known/oauth-protected-resource/mcp").json()
    assert body["resource"] == "https://gw.test/mcp"
    assert body["bearer_methods_supported"] == ["header"]


def test_foreign_origin_is_403_and_listed_origin_passes(env):
    assert rpc(env, "ping", headers={"origin": "https://evil.example"}).status_code == 403
    assert rpc(env, "ping", headers={"origin": "https://GW.test"}).status_code == 200


def test_dns_rebinding_page_cannot_vouch_for_itself_with_host(env):
    # A rebinding page controls both Host and Origin; only the list counts.
    headers = {"origin": "http://evil.example", "host": "evil.example"}
    assert rpc(env, "ping", headers=headers).status_code == 403


def test_get_and_delete_are_405_because_there_is_no_stream(env):
    assert env.client.get("/mcp", headers=H).status_code == 405
    assert env.client.delete("/mcp", headers=H).headers["allow"] == "POST"


def test_garbage_body_is_a_parse_error(env):
    resp = env.client.post("/mcp", content=b"{nope", headers=H)
    assert resp.status_code == 400 and resp.json()["error"]["code"] == mcp_server.PARSE_ERROR


# ------------------------------------------------------------- legacy era


def test_modern_request_without_required_meta_is_400_invalid_params(env):
    headers = {**H, "mcp-protocol-version": MODERN, "mcp-method": "tools/list"}
    for meta in (None, {"io.modelcontextprotocol/clientCapabilities": {}},
                 {"io.modelcontextprotocol/protocolVersion": MODERN}):
        params = {} if meta is None else {"_meta": meta}
        resp = env.client.post("/mcp", headers=headers,
                               json={"jsonrpc": "2.0", "id": 7, "method": "tools/list", "params": params})
        assert resp.status_code == 400, meta
        assert resp.json()["error"]["code"] == mcp_server.INVALID_PARAMS and resp.json()["id"] == 7


def test_modern_era_has_no_initialize_or_ping(env):
    for method in ("initialize", "ping"):
        resp = rpc(env, method, modern=True)
        assert resp.status_code == 404 and resp.json()["error"]["code"] == mcp_server.METHOD_NOT_FOUND


def test_modern_results_name_the_server_in_meta(env):
    result = rpc(env, "tools/list", modern=True).json()["result"]
    assert result["_meta"]["io.modelcontextprotocol/serverInfo"]["name"] == "azizam"


def test_batches_are_refused_outside_2025_03_26(env):
    batch = [{"jsonrpc": "2.0", "id": 1, "method": "ping"}]
    resp = env.client.post("/mcp", json=batch, headers={**H, "mcp-protocol-version": "2025-11-25"})
    assert resp.status_code == 400 and resp.json()["error"]["code"] == mcp_server.INVALID_REQUEST
    mixed = env.client.post("/mcp", json=[{"jsonrpc": "2.0", "id": 1, "method": "ping"}, {"id": 2}], headers=H)
    assert [r.get("error", {}).get("code") for r in mixed.json()] == [None, mcp_server.INVALID_REQUEST]


def test_2025_03_26_results_carry_text_only(env):
    resp = env.client.post("/mcp", headers=H, json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                                     "params": {"name": "capabilities", "arguments": {}}})
    result = resp.json()["result"]
    assert "structuredContent" not in result
    assert [c["type"] for c in result["content"]] == ["text"]


def test_legacy_initialize_negotiates_and_mints_no_session(env):
    resp = rpc(env, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "c", "version": "1"}})
    result = resp.json()["result"]
    assert result["protocolVersion"] == "2025-06-18"
    assert result["capabilities"] == {"tools": {"listChanged": False}}
    assert "mcp-session-id" not in resp.headers
    assert "resultType" not in result


def test_legacy_initialize_with_unknown_version_gets_our_newest_legacy(env):
    result = rpc(env, "initialize", {"protocolVersion": "1999-01-01"}).json()["result"]
    assert result["protocolVersion"] == "2025-11-25"


def test_notification_is_202_without_body(env):
    resp = env.client.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"}, headers=H)
    assert resp.status_code == 202 and resp.content == b""


def test_legacy_tools_list_has_the_three_meta_tools_and_the_two_rename_tools(env):
    tools = rpc(env, "tools/list", headers={"mcp-protocol-version": "2025-06-18"}).json()["result"]["tools"]
    assert [t["name"] for t in tools] == [
        "capabilities", "run", "job", "view_asset", "rename_app", "rename_key", "requests", "retention",
    ]
    assert all(t["inputSchema"]["type"] == "object" for t in tools)


def test_request_history_and_retention_tools_have_scoped_schemas(env):
    tools = {tool["name"]: tool for tool in rpc(env, "tools/list").json()["result"]["tools"]}

    requests = tools["requests"]["inputSchema"]
    assert requests["properties"]["action"]["enum"] == ["list", "get", "delete", "delete_all"]
    assert requests["properties"]["record_id"]["type"] == "string"
    assert requests["additionalProperties"] is False

    retention = tools["retention"]["inputSchema"]
    assert retention["properties"]["action"]["enum"] == ["mine_get", "mine_set"]
    assert retention["properties"]["keep"]["type"] == "boolean"
    assert retention["properties"]["retention"]["type"] == "string"
    assert retention["properties"]["parts"]["items"]["type"] == "string"
    assert retention["additionalProperties"] is False

    view_asset = tools["view_asset"]["inputSchema"]
    assert view_asset["required"] == ["asset_id"]
    assert view_asset["properties"]["crop"]["minItems"] == 4
    assert view_asset["additionalProperties"] is False


def test_requests_tool_dispatches_to_personal_history_routes(env):
    env.core.routes.update({
        ("GET", "/gateway/v1/requests"): httpx.Response(
            200, json={"requests": [{"record_id": "r1"}], "next_cursor": None}),
        ("GET", "/gateway/v1/requests/r%2F1"): httpx.Response(200, json={"record_id": "r/1"}),
        ("DELETE", "/gateway/v1/requests/r%2F1"): httpx.Response(204),
        ("DELETE", "/gateway/v1/requests"): httpx.Response(200, json={"deleted": 1}),
    })

    listed = call(env, "requests", {"action": "list", "limit": 7, "cursor": "10:r0"})
    read = call(env, "requests", {"action": "get", "record_id": "r/1"})
    deleted = call(env, "requests", {"action": "delete", "record_id": "r/1"})
    deleted_all = call(env, "requests", {"action": "delete_all"})

    assert listed["structuredContent"]["requests"][0]["record_id"] == "r1"
    assert read["structuredContent"]["record_id"] == "r/1"
    assert deleted["structuredContent"] == {"deleted": "r/1"}
    assert deleted_all["structuredContent"]["deleted"] == 1
    assert env.core.calls == [
        ("GET", "/gateway/v1/requests", {"params": {"limit": 7, "cursor": "10:r0"}}),
        ("GET", "/gateway/v1/requests/r%2F1", {}),
        ("DELETE", "/gateway/v1/requests/r%2F1", {}),
        ("DELETE", "/gateway/v1/requests", {}),
    ]


def test_retention_tool_dispatches_setting_and_reports_permission_errors(env):
    env.core.routes[("GET", "/gateway/v1/me/retention")] = httpx.Response(
        200, json={"keep": True, "retention": "30d", "parts": ["accepted"]})
    env.core.routes[("PUT", "/gateway/v1/me/retention")] = httpx.Response(
        200, json={"keep": False, "retention": "30d", "parts": ["accepted"]})

    read = call(env, "retention", {"action": "mine_get"})
    saved = call(env, "retention", {
        "action": "mine_set", "keep": False, "retention": "30d", "parts": ["accepted"],
    })
    env.core.routes[("PUT", "/gateway/v1/me/retention")] = httpx.Response(
        403, json={"error": {"code": "privacy_permission_required"}})
    refused = call(env, "retention", {
        "action": "mine_set", "keep": False, "retention": "30d", "parts": ["accepted"],
    })

    assert read["structuredContent"]["keep"] is True
    assert saved["structuredContent"]["keep"] is False
    assert refused["isError"] is True
    assert refused["structuredContent"]["error"]["code"] == "privacy_permission_required"
    assert env.core.calls == [
        ("GET", "/gateway/v1/me/retention", {}),
        ("PUT", "/gateway/v1/me/retention", {"json": {
            "keep": False, "retention": "30d", "parts": ["accepted"],
        }}),
        ("PUT", "/gateway/v1/me/retention", {"json": {
            "keep": False, "retention": "30d", "parts": ["accepted"],
        }}),
    ]


def test_owner_only_stt_measurement_tool_is_not_listed_to_nonowners():
    state = {"owner": False}
    def authenticate(_request, _path):
        return SimpleNamespace(identity="k")

    deps = McpDeps(authenticate=authenticate, call=Core().call, catalog=lambda: CATALOG,
        aliases=lambda: ALIASES, store_asset=lambda *a: {}, read_asset=lambda *a: None,
        public_base_url=lambda r: "https://gw.test", stt_measurement=lambda *a: {},
        owner_visible=lambda _request, _auth: state["owner"])
    app = FastAPI()
    mcp_server.register_mcp_routes(app, deps)
    client = TestClient(app)
    response = client.post("/mcp", headers=H,
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert "stt_measurement" not in {tool["name"] for tool in response.json()["result"]["tools"]}
    state["owner"] = True
    owner_response = client.post("/mcp", headers=H,
        json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    assert "stt_measurement" in {tool["name"] for tool in owner_response.json()["result"]["tools"]}


def test_stt_measurement_mcp_settings_schema_exposes_native_audio_by_mode():
    tool = next(tool for tool in mcp_server.TOOLS if tool["name"] == "stt_measurement")
    settings = tool["inputSchema"]["properties"]["settings"]["properties"]
    assert "native_long_audio" not in settings
    assert "native_long_audio_offline" in settings
    assert "native_long_audio_streaming" in settings


def test_stt_measurement_description_carries_sample_rights_caveat():
    tool = next(tool for tool in mcp_server.TOOLS if tool["name"] == "stt_measurement")
    assert "Public hosting does not establish reuse rights" in tool["description"]
    assert "not-stated" in tool["description"]


def test_legacy_unknown_method_is_a_200_json_rpc_error(env):
    resp = rpc(env, "resources/list")
    assert resp.status_code == 200 and resp.json()["error"]["code"] == mcp_server.METHOD_NOT_FOUND


def test_batch_is_answered_in_order_and_notifications_dropped(env):
    resp = env.client.post("/mcp", headers=H, json=[
        {"jsonrpc": "2.0", "id": 1, "method": "ping"},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "ping"},
    ])
    assert [r["id"] for r in resp.json()] == [1, 2]


# ------------------------------------------------------------- modern era


def test_modern_discover_lists_versions_and_identity(env):
    result = rpc(env, "server/discover", modern=True).json()["result"]
    assert result["resultType"] == "complete"
    assert result["supportedVersions"][0] == MODERN
    assert result["_meta"]["io.modelcontextprotocol/serverInfo"]["name"] == "azizam"


def test_modern_request_needs_matching_headers(env):
    bad_method = rpc(env, "tools/list", modern=True, headers={"mcp-method": "tools/call"})
    assert bad_method.status_code == 400 and bad_method.json()["error"]["code"] == mcp_server.HEADER_MISMATCH
    bad_name = rpc(env, "tools/call", {"name": "run", "arguments": {}}, modern=True, headers={"mcp-name": "job"})
    assert bad_name.status_code == 400 and bad_name.json()["error"]["code"] == mcp_server.HEADER_MISMATCH
    bad_version = rpc(env, "tools/list", modern=True, headers={"mcp-protocol-version": "2025-06-18"})
    assert bad_version.status_code == 400 and bad_version.json()["error"]["code"] == mcp_server.HEADER_MISMATCH


def test_modern_base64_sentinel_in_mcp_name_is_decoded(env):
    sentinel = "=?base64?" + base64.b64encode(b"capabilities").decode() + "?="
    resp = rpc(env, "tools/call", {"name": "capabilities", "arguments": {}}, modern=True, headers={"mcp-name": sentinel})
    assert resp.status_code == 200


def test_modern_unsupported_version_lists_supported(env):
    meta = {**META, "io.modelcontextprotocol/protocolVersion": "2030-01-01"}
    resp = env.client.post("/mcp", headers={**H, "mcp-protocol-version": "2030-01-01", "mcp-method": "tools/list"},
                           json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {"_meta": meta}})
    err = resp.json()["error"]
    assert resp.status_code == 400 and err["code"] == mcp_server.UNSUPPORTED_VERSION
    assert "2026-07-28" in err["data"]["supported"] and err["data"]["requested"] == "2030-01-01"


def test_modern_unknown_method_is_404_with_32601(env):
    resp = rpc(env, "resources/list", modern=True)
    assert resp.status_code == 404 and resp.json()["error"]["code"] == mcp_server.METHOD_NOT_FOUND


def test_modern_results_carry_result_type_and_cache_hints(env):
    result = rpc(env, "tools/list", modern=True).json()["result"]
    assert result["resultType"] == "complete" and result["cacheScope"] == "private"


def test_unknown_tool_is_a_protocol_error(env):
    resp = rpc(env, "tools/call", {"name": "nope", "arguments": {}})
    assert resp.json()["error"]["code"] == mcp_server.INVALID_PARAMS


# ------------------------------------------------------------ availability and run tag


def test_capabilities_rows_carry_availability_when_the_host_has_a_health_record():
    async def availability(request, ids):
        assert "audio.generate.sfx" in ids or "sfx" in " ".join(ids)
        return {entry_id: {"available": entry_id.endswith("sfx"), "reason": "engine_down" if not entry_id.endswith("sfx") else None,
                           "last_healthy_at": 1_700_000_000} for entry_id in ids}

    env = _build_env(CATALOG, availability=availability)
    rows = {r["target"]: r for r in call(env, "capabilities", {})["structuredContent"]["workflows"]}
    assert rows["sfx"]["availability"]["available"] is True
    assert rows["ltx"]["availability"] == {"available": False, "reason": "engine_down", "last_healthy_at": 1_700_000_000}


def test_capabilities_rows_hold_none_when_the_host_has_no_record_or_it_fails(env):
    assert all(r.get("availability") is None for r in call(env, "capabilities", {})["structuredContent"]["workflows"])

    async def broken(request, ids):
        raise RuntimeError("probe table gone")

    rows = call(_build_env(CATALOG, availability=broken), "capabilities", {})["structuredContent"]["workflows"]
    assert rows and all(r.get("availability") is None for r in rows)


def test_run_sends_its_tag_as_a_header_and_a_run_without_one_sends_none(env):
    env.core.routes[("POST", "/v1/images/generations")] = lambda kw: _image_reply(kw["json"])
    call(env, "run", {"target": "image", "inputs": {"prompt": "a fish"}, "tag": "batch:7_a.b-c"})
    assert env.core.calls[-1][2]["headers"] == {"x-azizam-tag": "batch:7_a.b-c"}
    call(env, "run", {"target": "image", "inputs": {"prompt": "a fish"}})
    assert "headers" not in env.core.calls[-1][2] or "x-azizam-tag" not in env.core.calls[-1][2]["headers"]


@pytest.mark.parametrize("tag", ["", "x" * 65, "has space", "semi;colon", "naïve"])
def test_run_refuses_a_bad_tag_clearly_before_calling_core(env, tag):
    before = len(env.core.calls)
    result = call(env, "run", {"target": "image", "inputs": {"prompt": "a fish"}, "tag": tag})
    assert result["isError"] is True and "`tag`" in result["content"][0]["text"]
    assert len(env.core.calls) == before


def test_requests_list_passes_the_tag_filter_and_refuses_a_bad_one(env):
    env.core.routes[("GET", "/gateway/v1/requests")] = httpx.Response(200, json={"requests": [], "next_cursor": None})
    call(env, "requests", {"action": "list", "tag": "batch-1"})
    assert env.core.calls[-1][2]["params"]["tag"] == "batch-1"
    assert call(env, "requests", {"action": "list", "tag": "no good"})["isError"] is True


# ------------------------------------------------------------ capabilities


def test_capabilities_list_is_compact_and_includes_speech(env):
    result = call(env, "capabilities", {})
    rows = {r["target"]: r for r in result["structuredContent"]["workflows"]}
    assert {"krea", "qwen-edit", "sfx", "ltx", "speech"} <= set(rows)
    assert rows["speech"]["aliases"] == ["tts", "tts-fast"]
    assert rows["ltx"]["mode"] == "async"


def test_capabilities_filters_by_query_and_intent(env):
    rows = call(env, "capabilities", {"intent": "video.generate"})["structuredContent"]["workflows"]
    assert [r["target"] for r in rows] == ["ltx"]
    rows = call(env, "capabilities", {"query": "SFX"})["structuredContent"]["workflows"]
    assert [r["target"] for r in rows] == ["sfx"]


def test_capabilities_search_matches_words_in_any_order_and_explains_an_empty_result(env):
    def search(**args):
        result = call(env, "capabilities", args)["structuredContent"]
        return [row["target"] for row in result["workflows"]], result.get("note")

    every, note = search()
    assert note is None and len(every) > 4
    both, note = search(query="generate VIDEO")  # the text says "video.generate": the order does not matter
    assert both == ["ltx"] and note is None
    closest, note = search(query="a zebra sfx")  # "a" is in every description and must not match them all
    assert closest == ["sfx"] and "match the most" in note
    assert search(query="zebra") == ([], "Nothing matches the query. Leave it out to list everything.")
    none, note = search(intent="video.make")
    assert none == [] and note.startswith("No entry has the intent 'video.make'. Intents: ") and "video.generate" in note
    assert search(intent="video.generate", query="sfx")[0] == [], "the closest matches stay inside the asked intent"


def test_capabilities_target_returns_typed_inputs_with_route_fields(env):
    detail = call(env, "capabilities", {"target": "image"})["structuredContent"]
    assert detail["target"] == "krea"  # ambiguous alias: generate wins with no inputs
    assert detail["inputs"]["required"] == ["prompt"]
    assert detail["inputs"]["properties"]["n"]["maximum"] == 10
    assert "x-azizam-workflow-id" not in detail["inputs"]
    assert detail["modes_available"] == ["sync", "async"]


def test_capabilities_speech_describes_its_schema_and_voices(env):
    env.core.routes[("GET", "/v1/audio/voices")] = httpx.Response(200, json={"default_voice": "alloy", "voices": [{"voice_id": "alloy", "name": "Alloy"}]})
    detail = call(env, "capabilities", {"target": "tts"})["structuredContent"]
    assert detail["inputs"]["required"] == ["input"] and detail["voices"] == {"default": "alloy", "ids": ["alloy"]}


def test_unknown_target_lists_valid_ones(env):
    result = call(env, "capabilities", {"target": "gpt-image-9"})
    assert result["isError"] is True
    assert "krea" in result["structuredContent"]["targets"]


def test_hidden_workflows_and_names_are_not_listed_or_resolved():
    """The same visibility check discovery uses: a hidden item is absent, not merely refused later."""
    seen = []

    def visible(_request, _auth, entry):
        seen.append(dict(entry))
        return entry["id"] not in {"audio.generate.sfx", "tts-fast"}

    def authenticate(request, _path):
        return SimpleNamespace(identity="k")

    deps = McpDeps(authenticate=authenticate, call=Core().call, catalog=lambda: CATALOG, aliases=lambda: ALIASES,
                   store_asset=lambda *a: {}, read_asset=lambda *a: None, public_base_url=lambda r: "https://gw.test",
                   poll_interval=0.0, allowed_origins=lambda r: ["https://gw.test"], visible=visible)
    app = FastAPI()
    mcp_server.register_mcp_routes(app, deps)
    hidden = SimpleNamespace(client=TestClient(app))
    rows = {r["target"]: r for r in call(hidden, "capabilities", {})["structuredContent"]["workflows"]}
    assert "sfx" not in rows and {"krea", "qwen-edit", "speech"} <= set(rows)
    assert rows["speech"]["aliases"] == ["tts"]
    assert {"id": "audio.generate.sfx", "intent": "audio.generate"} in seen
    assert {"id": "tts-fast", "operation": "speech"} in seen
    # A hidden workflow cannot be described either: it is an unknown target.
    result = call(hidden, "capabilities", {"target": "sfx"})
    assert result["isError"] is True and "sfx" not in result["structuredContent"]["targets"]


# --------------------------------------------------------------------- run


def _image_reply(body):
    return httpx.Response(200, json={"data": [{"url": f"https://gw.test/v1/assets/img_{'b' * 64}/content?sig=1"}]})


def _png(size=(96, 64), *, transparent=False, color=(30, 120, 220)):
    image = Image.new("RGBA" if transparent else "RGB", size,
                      (*color, 255) if transparent else color)
    if transparent:
        image.putpixel((0, 0), (240, 20, 30, 0))
    output = io.BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


def _split_color_png():
    image = Image.new("RGB", (1600, 800), "red")
    ImageDraw.Draw(image).rectangle((800, 0, 1599, 799), fill="blue")
    output = io.BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


def _image_blocks(result):
    return [item for item in result["content"] if item.get("type") == "image"]


def test_run_sync_image_builds_the_core_request_and_links_the_result(env):
    env.core.routes[("POST", "/v1/images/generations")] = lambda kw: _image_reply(kw["json"])
    result = call(env, "run", {"target": "image", "inputs": {"prompt": "a fish", "width": 512, "height": 512, "steps": 4, "n": 2}})
    method, path, kwargs = env.core.calls[-1]
    assert (method, path) == ("POST", "/v1/images/generations")
    assert kwargs["json"] == {
        "model": "krea", "prompt": "a fish", "n": 2, "size": "512x512", "response_format": "url",
        "extensions": {"com.azizam.workflow": {"steps": 4}},
    }
    assert result["structuredContent"]["status"] == "succeeded"
    link = result["content"][1]
    assert link["type"] == "resource_link" and link["uri"].startswith("https://gw.test/v1/assets/img_")
    assert result["structuredContent"]["assets"][0]["asset_id"] == f"img_{'b' * 64}"


@pytest.mark.parametrize("version", mcp_server.SUPPORTED_VERSIONS)
def test_generated_image_has_a_bounded_preview_and_keeps_its_signed_link(env, version):
    raw = _png((1024, 512))
    asset_id = f"img_{'a' * 64}"
    env.core.assets[asset_id] = raw
    env.core.routes[("POST", "/v1/images/generations")] = httpx.Response(
        200, json={"data": [{"b64_json": base64.b64encode(raw).decode("ascii")}]})

    result = call(env, "run", {"target": "krea", "inputs": {"prompt": "a fish"}},
                  modern=version == MODERN, headers={"mcp-protocol-version": version})
    image = _image_blocks(result)
    assert len(image) == 1
    assert image[0]["mimeType"] == "image/jpeg"
    preview_bytes = base64.b64decode(image[0]["data"], validate=True)
    assert len(preview_bytes) <= mcp_server.MCP_PREVIEW_MAX_BYTES
    with Image.open(io.BytesIO(preview_bytes)) as preview:
        assert max(preview.size) <= mcp_server.MCP_PREVIEW_MAX_SIDE

    serialized = json.dumps(result)
    assert "https://gw.test/v1/assets/" in serialized and "sig=x" in serialized
    assert "reduced previews" in serialized.lower()
    if version == mcp_server.OLDEST_VERSION:
        assert "structuredContent" not in result
        assert not any(item["type"] == "resource_link" for item in result["content"])
    else:
        assert result["structuredContent"]["assets"][0]["url"].endswith("?sig=x")
        assert any(item["type"] == "resource_link" for item in result["content"])


def test_preview_preserves_alpha_and_strips_source_metadata():
    raw = _png(transparent=True)
    preview = mcp_server._reduced_image_preview(raw, "image/png")
    assert preview is not None
    assert preview.media_type == "image/png" and len(preview.content) <= mcp_server.MCP_PREVIEW_MAX_BYTES
    with Image.open(io.BytesIO(preview.content)) as image:
        assert image.mode == "RGBA" and image.getpixel((0, 0))[3] == 0
        assert not image.info
    assert mcp_server._reduced_image_preview(b"<svg></svg>", "image/svg+xml") is None


def test_completed_job_returns_a_reduced_image_preview(env):
    raw = _png((640, 480))
    asset_id = f"img_{'a' * 64}"
    env.core.assets[asset_id] = raw
    env.core.polls["/gateway/v1/media/jobs/mj_image"] = [{"status": "succeeded"}]
    env.core.routes[("GET", "/gateway/v1/media/jobs/mj_image/content")] = httpx.Response(
        200, content=raw, headers={"content-type": "image/png"})

    result = call(env, "job", {"job_id": "mj_image"})
    assert result["structuredContent"]["status"] == "succeeded"
    assert len(_image_blocks(result)) == 1
    assert any(item["type"] == "resource_link" for item in result["content"])
    assert env.core.read_calls[0][1] is not None


def test_preview_read_uses_the_authenticated_caller_and_keeps_links_when_denied():
    raw = _png()
    core = Core()
    seen = []

    def authenticate(request, _path):
        return SimpleNamespace(identity=request.headers["authorization"].removeprefix("Bearer "))

    def read_asset(request, auth, asset_id):
        seen.append((auth.identity, asset_id))
        return raw if auth.identity == "owner" else None

    deps = McpDeps(authenticate=authenticate, call=core.call, catalog=lambda: CATALOG, aliases=lambda: ALIASES,
                   store_asset=core.store_asset, read_asset=read_asset, read_preview_asset=read_asset,
                   public_base_url=lambda r: "https://gw.test")
    app = FastAPI()
    mcp_server.register_mcp_routes(app, deps)
    client = TestClient(app)
    core.routes[("POST", "/v1/images/generations")] = httpx.Response(
        200, json={"data": [{"url": f"https://gw.test/v1/assets/img_{'a' * 64}/content?sig=x",
                             "media_type": "image/png"}]})
    request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
               "params": {"name": "run", "arguments": {"target": "krea", "inputs": {"prompt": "x"}}}}

    owner = client.post("/mcp", headers={"authorization": "Bearer owner", "mcp-protocol-version": "2025-11-25"},
                        json=request).json()["result"]
    other = client.post("/mcp", headers={"authorization": "Bearer other", "mcp-protocol-version": "2025-11-25"},
                        json=request).json()["result"]
    assert len(_image_blocks(owner)) == 1
    assert _image_blocks(other) == []
    assert any(item["type"] == "resource_link" for item in other["content"])
    assert seen == [("owner", f"img_{'a' * 64}"), ("other", f"img_{'a' * 64}")]
    assert [path for _, path, _ in core.calls] == ["/v1/images/generations", "/v1/images/generations"]


def test_preview_skips_invalid_or_oversized_assets_without_losing_links(env):
    asset_id = f"img_{'c' * 64}"
    url = f"https://gw.test/v1/assets/{asset_id}/content?sig=x"
    env.core.routes[("POST", "/v1/images/generations")] = httpx.Response(
        200, json={"data": [{"asset_id": asset_id, "url": url, "media_type": "image/png",
                             "size_bytes": mcp_server.MCP_PREVIEW_SOURCE_MAX_BYTES + 1}]})
    result = call(env, "run", {"target": "krea", "inputs": {"prompt": "x"}})
    assert _image_blocks(result) == []
    assert result["structuredContent"]["assets"][0]["url"] == url
    assert env.core.read_calls == []

    env.core.routes[("POST", "/v1/images/generations")] = httpx.Response(
        200, json={"data": [{"asset_id": asset_id, "url": url, "media_type": "image/png"}]})
    env.core.assets[asset_id] = b"not a raster image"
    corrupt = call(env, "run", {"target": "krea", "inputs": {"prompt": "x"}})
    assert _image_blocks(corrupt) == []
    assert any(item["type"] == "resource_link" for item in corrupt["content"])


def test_preview_count_is_bounded(env):
    raw = _png()
    items = []
    for digit in "abcdef":
        asset_id = f"img_{digit * 64}"
        url = f"https://gw.test/v1/assets/{asset_id}/content?sig=x"
        env.core.assets[asset_id] = raw
        items.append({"asset_id": asset_id, "url": url, "media_type": "image/png"})
    env.core.routes[("POST", "/v1/images/generations")] = httpx.Response(200, json={"data": items})

    result = call(env, "run", {"target": "krea", "inputs": {"prompt": "six images"}})
    blocks = _image_blocks(result)
    assert len(blocks) == mcp_server.MCP_PREVIEW_MAX_COUNT
    assert sum(len(base64.b64decode(block["data"])) for block in blocks) <= mcp_server.MCP_PREVIEW_TOTAL_IMAGE_BYTES
    assert len(env.core.read_calls) == mcp_server.MCP_PREVIEW_MAX_COUNT
    assert len([item for item in result["content"] if item["type"] == "resource_link"]) == 6


def test_preview_identifies_its_asset_when_an_earlier_preview_is_unavailable(env):
    first, second = (f"img_{digit * 64}" for digit in "ab")
    env.core.assets[second] = _png()
    env.core.routes[("POST", "/v1/images/generations")] = httpx.Response(
        200, json={"data": [
            {"asset_id": asset_id, "url": f"https://gw.test/v1/assets/{asset_id}/content?sig=x",
             "media_type": "image/png"}
            for asset_id in (first, second)
        ]})
    result = call(env, "run", {"target": "krea", "inputs": {"prompt": "two images"}})
    content = result["content"]
    position = next(index for index, item in enumerate(content) if item.get("type") == "image")
    assert content[position - 1] == {"type": "text", "text": f"Reduced preview for asset {second}."}
    assert len(_image_blocks(result)) == 1


def test_preview_total_raw_bytes_are_bounded(monkeypatch, env):
    raw = _png()
    items = []
    for digit in "abcd":
        asset_id = f"img_{digit * 64}"
        url = f"https://gw.test/v1/assets/{asset_id}/content?sig=x"
        env.core.assets[asset_id] = raw
        items.append({"asset_id": asset_id, "url": url, "media_type": "image/png"})
    env.core.routes[("POST", "/v1/images/generations")] = httpx.Response(200, json={"data": items})
    monkeypatch.setattr(mcp_server, "_reduced_image_preview", lambda *_args: mcp_server.ImagePreview(
        "image/jpeg", b"x" * (150 * 1024), 1000, 1000, 768, 768, None))

    result = call(env, "run", {"target": "krea", "inputs": {"prompt": "large previews"}})
    blocks = _image_blocks(result)
    assert len(blocks) == 3
    assert sum(len(base64.b64decode(block["data"])) for block in blocks) <= mcp_server.MCP_PREVIEW_TOTAL_IMAGE_BYTES


@pytest.mark.parametrize("version", mcp_server.SUPPORTED_VERSIONS)
def test_view_asset_returns_full_and_original_pixel_crop_previews(env, version):
    raw = _split_color_png()
    asset_id = f"img_{'d' * 64}"
    env.core.assets[asset_id] = raw

    def view(crop=None):
        args = {"asset_id": asset_id}
        if crop is not None:
            args["crop"] = crop
        return call(env, "view_asset", args, modern=version == MODERN,
                    headers={"mcp-protocol-version": version})

    full = view()
    left = view([0, 0, 800, 800])
    right = view([800, 0, 1600, 800])
    blocks = [_image_blocks(result)[0] for result in (full, left, right)]
    details = [json.loads(result["content"][0]["text"]) for result in (full, left, right)]
    assert details[0]["preview"]["crop"] is None
    assert details[1]["preview"]["crop"] == [0, 0, 800, 800]
    assert details[2]["preview"]["crop"] == [800, 0, 1600, 800]
    assert details[0]["preview"]["source_width"] == 1600
    assert details[0]["preview"]["width"] == 768 and details[0]["preview"]["height"] == 384
    assert all(len(base64.b64decode(block["data"])) <= mcp_server.MCP_PREVIEW_MAX_BYTES for block in blocks)
    with Image.open(io.BytesIO(base64.b64decode(blocks[1]["data"]))) as image:
        assert image.size == (768, 768) and image.getpixel((384, 384))[0] > 200
    with Image.open(io.BytesIO(base64.b64decode(blocks[2]["data"]))) as image:
        assert image.size == (768, 768) and image.getpixel((384, 384))[2] > 200
    source_b64 = base64.b64encode(raw).decode("ascii")
    assert all(source_b64 not in item["text"] for result in (full, left, right)
               for item in result["content"] if item["type"] == "text")
    assert all("url" not in detail and "data" not in detail for detail in details)


@pytest.mark.parametrize(("crop", "message"), [
    ([-1, 0, 10, 10], "non-negative"),
    ([0, 0, 0, 10], "positive width/height"),
    ([0, 0, 1601, 10], "outside the image's original pixel bounds"),
    ([0, 0, 1.5, 10], "four integer pixel coordinates"),
])
def test_view_asset_rejects_invalid_crop_bounds(env, crop, message):
    asset_id = f"img_{'e' * 64}"
    env.core.assets[asset_id] = _png((1600, 800))
    result = call(env, "view_asset", {"asset_id": asset_id, "crop": crop})
    assert result["isError"] is True
    assert message in result["structuredContent"]["error"]
    assert _image_blocks(result) == []


def test_view_asset_unavailable_or_unauthorized_asset_returns_no_image_or_identifier():
    core = Core()
    deps = McpDeps(authenticate=lambda _request, _path: SimpleNamespace(identity="other"),
                   call=core.call, catalog=lambda: CATALOG, aliases=lambda: ALIASES,
                   store_asset=core.store_asset, read_asset=core.read_asset,
                   read_preview_asset=lambda _request, _auth, _asset_id: None,
                   public_base_url=lambda _request: "https://gw.test")
    app = FastAPI()
    mcp_server.register_mcp_routes(app, deps)
    client = TestClient(app)
    asset_id = f"img_{'f' * 64}"
    result = client.post("/mcp", headers={**H, "mcp-protocol-version": "2025-11-25"}, json={
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "view_asset", "arguments": {"asset_id": asset_id}},
    }).json()["result"]
    assert result["isError"] is True and _image_blocks(result) == []
    assert "missing, unavailable to this caller" in result["structuredContent"]["error"]
    assert asset_id not in json.dumps(result)
    assert core.calls == []


def test_preview_fails_closed_without_bounded_reader():
    core = Core()
    read_calls = []
    raw = _png()

    def unbounded_read(_request, _auth, asset_id):
        read_calls.append(asset_id)
        return raw

    deps = McpDeps(authenticate=lambda _request, _path: SimpleNamespace(identity="k"),
                   call=core.call, catalog=lambda: CATALOG, aliases=lambda: ALIASES,
                   store_asset=core.store_asset, read_asset=unbounded_read,
                   public_base_url=lambda _request: "https://gw.test")
    app = FastAPI()
    mcp_server.register_mcp_routes(app, deps)
    client = TestClient(app)
    core.routes[("POST", "/v1/images/generations")] = httpx.Response(
        200, json={"data": [{"b64_json": base64.b64encode(raw).decode("ascii")}]})
    generated = client.post("/mcp", headers={**H, "mcp-protocol-version": "2025-11-25"}, json={
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "run", "arguments": {"target": "krea", "inputs": {"prompt": "x"}}},
    }).json()["result"]
    asset_id = generated["structuredContent"]["assets"][0]["asset_id"]
    assert _image_blocks(generated) == [] and read_calls == []
    assert any(item["type"] == "resource_link" for item in generated["content"])
    viewed = client.post("/mcp", headers={**H, "mcp-protocol-version": "2025-11-25"}, json={
        "jsonrpc": "2.0", "id": 2, "method": "tools/call",
        "params": {"name": "view_asset", "arguments": {"asset_id": asset_id}},
    }).json()["result"]
    assert viewed["isError"] and _image_blocks(viewed) == []
    assert "unavailable" in viewed["structuredContent"]["error"]
    assert read_calls == []


@pytest.mark.parametrize("size_bytes", [None, 1])
def test_preview_uses_bounded_reader_when_size_is_missing_or_underreported(size_bytes):
    core = Core()
    bounded_calls = []
    unbounded_calls = []
    asset_id = f"img_{'b' * 64}"
    item = {"asset_id": asset_id, "url": f"https://gw.test/v1/assets/{asset_id}/content?sig=x",
            "media_type": "image/png"}
    if size_bytes is not None:
        item["size_bytes"] = size_bytes

    def bounded_read(_request, _auth, requested_id):
        bounded_calls.append(requested_id)
        return None  # models a bounded reader rejecting an oversized stored source

    def unbounded_read(_request, _auth, requested_id):
        unbounded_calls.append(requested_id)
        return _png()

    deps = McpDeps(authenticate=lambda _request, _path: SimpleNamespace(identity="k"),
                   call=core.call, catalog=lambda: CATALOG, aliases=lambda: ALIASES,
                   store_asset=core.store_asset, read_asset=unbounded_read,
                   read_preview_asset=bounded_read, public_base_url=lambda _request: "https://gw.test")
    app = FastAPI()
    mcp_server.register_mcp_routes(app, deps)
    client = TestClient(app)
    core.routes[("POST", "/v1/images/generations")] = httpx.Response(200, json={"data": [item]})
    result = client.post("/mcp", headers={**H, "mcp-protocol-version": "2025-11-25"}, json={
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "run", "arguments": {"target": "krea", "inputs": {"prompt": "x"}}},
    }).json()["result"]
    assert _image_blocks(result) == []
    assert any(item["type"] == "resource_link" for item in result["content"])
    assert bounded_calls == [asset_id] and unbounded_calls == []


def test_run_never_returns_inline_base64(env):
    env.core.routes[("POST", "/v1/images/generations")] = httpx.Response(
        200, json={"data": [{"b64_json": base64.b64encode(PNG).decode()}]})
    result = call(env, "run", {"target": "krea", "inputs": {"prompt": "x"}})
    assert env.core.stored == [("img", ".png", len(PNG))]
    assert "b64" not in json.dumps(result) and "iVBOR" not in json.dumps(result)
    assert any(item["type"] == "resource_link" for item in result["content"])
    assert any("No image pixels" in item.get("text", "") for item in result["content"])


def test_run_rejects_unknown_missing_and_mistyped_inputs_before_calling_core(env):
    result = call(env, "run", {"target": "krea", "inputs": {"width": "big", "bogus": 1}})
    problems = result["structuredContent"]["invalid_inputs"]
    assert result["isError"] is True and env.core.calls == []
    assert any("bogus" in p for p in problems) and any("prompt" in p for p in problems) and any("width" in p for p in problems)


def test_run_range_violation_is_reported(env):
    result = call(env, "run", {"target": "krea", "inputs": {"prompt": "x", "steps": 99}})
    assert result["isError"] and "at most 20" in result["structuredContent"]["error"]


def test_run_refuses_a_gateway_managed_input_instead_of_ignoring_it(env):
    result = call(env, "run", {"target": "krea", "inputs": {"prompt": "x", "seed": 1}})
    out = result["structuredContent"]
    assert result["isError"] and out["error"] == "The gateway sets input 'seed' itself. Remove it and try again."
    assert out["layer"] == "request" and out["input"] == "seed"


def test_run_needs_both_width_and_height(env):
    result = call(env, "run", {"target": "krea", "inputs": {"prompt": "x", "width": 512}})
    assert result["isError"] and "together" in result["structuredContent"]["error"]


def test_run_mode_not_offered_is_an_error(env):
    result = call(env, "run", {"target": "ltx", "mode": "sync", "inputs": {"prompt": "x"}})
    assert result["isError"] and "not available" in result["structuredContent"]["error"]


def test_core_errors_pass_through_with_status_and_code(env):
    env.core.routes[("POST", "/v1/images/generations")] = httpx.Response(
        403, json={"error": {"message": "profile may not run this", "code": "policy_denied", "type": "permission_error"}})
    result = call(env, "run", {"target": "krea", "inputs": {"prompt": "x"}})
    out = result["structuredContent"]
    assert result["isError"] and out["http_status"] == 403 and out["code"] == "policy_denied" and "profile" in out["error"]


def test_run_image_edit_sends_multipart_with_the_asset_bytes(env):
    asset = f"img_{'c' * 64}"
    env.core.assets[asset] = PNG
    env.core.routes[("POST", "/v1/images/edits")] = lambda kw: _image_reply(kw)
    call(env, "run", {"target": "qwen-edit", "inputs": {"prompt": "red hat", "source_image": f"https://gw.test/v1/assets/{asset}/content?sig=1"}})
    _, _, kwargs = env.core.calls[-1]
    assert kwargs["data"]["model"] == "qwen-edit" and kwargs["data"]["response_format"] == "url"
    assert [part for part, _ in kwargs["files"]] == ["image[]"]
    _, (name, content, mime) = kwargs["files"][0]
    assert content == PNG and mime == "image/png"


def test_ambiguous_alias_with_an_image_input_resolves_to_the_edit_workflow(env):
    asset = f"img_{'d' * 64}"
    env.core.assets[asset] = PNG
    env.core.routes[("POST", "/v1/images/edits")] = lambda kw: _image_reply(kw)
    call(env, "run", {"target": "image", "inputs": {"prompt": "hat", "source_image": asset}})
    assert env.core.calls[-1][1] == "/v1/images/edits"


def test_run_accepts_a_data_uri_and_refuses_external_urls(env):
    env.core.routes[("POST", "/v1/images/edits")] = lambda kw: _image_reply(kw)
    uri = "data:image/png;base64," + base64.b64encode(PNG).decode()
    ok = call(env, "run", {"target": "qwen-edit", "inputs": {"prompt": "x", "source_image": uri}})
    assert not ok.get("isError")
    bad = call(env, "run", {"target": "qwen-edit", "inputs": {"prompt": "x", "source_image": "https://example.com/a.png"}})
    assert bad["isError"] and "only data URIs" in bad["structuredContent"]["error"]
    assert "public http(s) URLs" not in bad["structuredContent"]["error"]  # no fetcher wired: the URL form is not offered


def _fetcher(seen, *, refuse=None):
    async def fetch(request, auth, url):
        seen.append(url)
        if refuse:
            raise refuse
        return PNG, "image/png"
    return fetch


def test_run_fetches_a_public_url_input_through_the_safe_fetcher():
    from gateway import media_fetch  # noqa: F401
    seen = []
    env = _build_env(CATALOG, fetch_url=_fetcher(seen))
    env.core.routes[("POST", "/v1/images/edits")] = lambda kw: _image_reply(kw)
    ok = call(env, "run", {"target": "qwen-edit", "inputs": {"prompt": "x", "source_image": "https://example.com/a.png"}})
    assert not ok.get("isError"), ok
    assert seen == ["https://example.com/a.png"]
    _, content, mime = env.core.calls[-1][2]["files"][0][1]
    assert content == PNG and mime == "image/png"


def test_run_names_the_input_when_the_fetcher_refuses_the_url():
    from gateway import media_fetch
    seen = []
    env = _build_env(CATALOG, fetch_url=_fetcher(seen, refuse=media_fetch.MediaFetchError("media URL resolves to a blocked network address")))
    out = call(env, "run", {"target": "qwen-edit", "inputs": {"prompt": "x", "source_image": "http://internal.example/a.png"}})
    assert out["isError"] and "'source_image'" in out["structuredContent"]["error"]
    assert "blocked network" not in out["structuredContent"]["error"]
    assert not [c for c in env.core.calls if c[1] == "/v1/images/edits"]


def test_a_gateway_signed_asset_url_still_reads_the_asset_not_the_fetcher():
    seen = []
    env = _build_env(CATALOG, fetch_url=_fetcher(seen))
    asset = f"img_{'f' * 64}"
    env.core.assets[asset] = PNG
    env.core.routes[("POST", "/v1/images/edits")] = lambda kw: _image_reply(kw)
    call(env, "run", {"target": "qwen-edit", "inputs": {"prompt": "x", "source_image": f"https://gw.test/v1/assets/{asset}/content?sig=1"}})
    assert seen == [] and env.core.read_calls[-1][0] == asset


def test_run_missing_or_foreign_asset_is_an_error(env):
    asset = f"img_{'e' * 64}"
    result = call(env, "run", {"target": "qwen-edit", "inputs": {"prompt": "x", "source_image": asset}})
    out = result["structuredContent"]
    assert result["isError"] and out["error"] == (
        "No file with this id is available to this key (input 'source_image'). Upload it with the key you are using.")
    assert "expired" not in out["error"] and asset not in out["error"] and out["asset_id"] == asset


def test_core_error_without_a_message_is_unknown_not_a_code(env):
    env.core.routes[("POST", "/v1/images/generations")] = httpx.Response(500, json={"error": {"code": "boom_code"}})
    out = call(env, "run", {"target": "krea", "inputs": {"prompt": "x"}})["structuredContent"]
    assert out["error"] == "We couldn't tell where this request stopped. Try again."
    assert out["code"] == "boom_code" and out["layer"] == "unknown" and out["http_status"] == 500


def test_run_speech_returns_a_stored_audio_link(env):
    env.core.routes[("POST", "/v1/audio/speech")] = httpx.Response(200, content=b"ID3" + b"\x00" * 20, headers={"content-type": "audio/mpeg"})
    result = call(env, "run", {"target": "tts-fast", "inputs": {"input": "hello", "voice": "alloy"}})
    _, _, kwargs = env.core.calls[-1]
    assert kwargs["json"] == {"model": "tts-fast", "input": "hello", "voice": "alloy", "response_format": "mp3"}
    assert env.core.stored == [("aud", ".mp3", 23)]
    assert result["content"][1]["type"] == "resource_link"


def test_run_async_media_job_waits_then_returns_links(env):
    env.core.routes[("POST", "/gateway/v1/media/jobs")] = httpx.Response(202, json={"job_id": "mj_1", "status": "queued"})
    env.core.polls["/gateway/v1/media/jobs/mj_1"] = [{"status": "queued"}, {"status": "running", "progress": 40}, {"status": "succeeded"}]
    env.core.routes[("GET", "/gateway/v1/media/jobs/mj_1/content")] = httpx.Response(
        200, json={"data": [{"url": f"https://gw.test/v1/assets/aud_{'f' * 64}/content?sig=1", "asset_id": f"aud_{'f' * 64}", "media_type": "audio/wav"}]})
    result = call(env, "run", {"target": "sfx", "inputs": {"prompt": "door", "duration": 3}, "wait_seconds": 5})
    submit = env.core.calls[0]
    assert submit[2]["json"] == {"intent": "audio.generate", "request": {"model": "sfx", "prompt": "door", "duration": 3}}
    out = result["structuredContent"]
    assert out["status"] == "succeeded" and out["job_id"] == "mj_1" and out["assets"][0]["kind"] == "audio"


def test_finished_job_whose_delivery_is_refused_says_the_render_finished(env):
    env.core.routes[("POST", "/v1/videos")] = httpx.Response(200, json={"id": "video_7", "status": "queued"})
    env.core.polls["/v1/videos/video_7"] = [{"id": "video_7", "status": "completed", "progress": 100}]
    env.core.routes[("GET", "/v1/videos/video_7/content")] = httpx.Response(
        403, json={"error": {"code": "prompt_not_accessible", "message": "This prompt is not available to you."}})
    result = call(env, "run", {"target": "video", "inputs": {"prompt": "waves"}, "wait_seconds": 5})
    out = result["structuredContent"]
    assert result["isError"]
    assert out["error"].startswith("The render finished, but the gateway refused to deliver it: This prompt is not available to you.")
    assert "call `job` with job_id video_7" in out["error"] and "do not start the render over" in out["error"]
    assert out["stage"] == "delivery" and out["job_status"] == "succeeded" and out["job_id"] == "video_7"
    assert out["code"] == "prompt_not_accessible" and out["http_status"] == 403
    again = call(env, "job", {"job_id": "video_7"})["structuredContent"]
    assert again["stage"] == "delivery" and again["job_id"] == "video_7"


def test_run_slow_job_returns_a_job_id_after_wait(env):
    env.core.routes[("POST", "/v1/videos")] = httpx.Response(200, json={"id": "video_9", "status": "queued"})
    env.core.polls["/v1/videos/video_9"] = [{"id": "video_9", "status": "in_progress", "progress": 10}]
    out = call(env, "run", {"target": "video", "inputs": {"prompt": "waves"}, "wait_seconds": 0})["structuredContent"]
    assert out["status"] == "running" and out["job_id"] == "video_9" and out["progress"] == 10 and "next" in out
    assert env.core.calls[0][2]["json"] == {"model": "video-ltx", "prompt": "waves"}


@pytest.mark.parametrize("facts,advised", [
    ({}, True), ({"error_category": "upstream", "retryable": False}, True), ({"error_category": "authorization", "retryable": False}, False)])
def test_a_job_whose_work_broke_says_not_to_retry_from_words(env, facts, advised):
    env.core.routes[("POST", "/v1/videos")] = httpx.Response(200, json={"id": "video_9", "status": "queued"})
    env.core.polls["/v1/videos/video_9"] = [{"id": "video_9", "status": "in_progress"},
                                            {"id": "video_9", "status": "failed", "error": {"message": "no"}, **facts}]
    started = call(env, "run", {"target": "video", "inputs": {"prompt": "waves"}, "wait_seconds": 0})["structuredContent"]
    assert started["next"] == "Call `job` with this job_id to keep waiting (set wait_seconds)."
    failed = call(env, "job", {"job_id": "video_9"})["structuredContent"]
    assert failed["status"] == "failed"
    assert failed.get("next") == (mcp_server.AFTER_A_FAILED_JOB if advised else None)


def test_run_slow_job_waits_until_positive_deadline(monkeypatch):
    async def scenario():
        core = Core()
        core.routes[("POST", "/v1/videos")] = httpx.Response(
            200, json={"id": "video_9", "status": "queued"})
        core.polls["/v1/videos/video_9"] = [
            {"id": "video_9", "status": "in_progress", "progress": 10}]
        now = [100.0]
        sleeps = asyncio.Queue()

        async def controlled_sleep(delay):
            assert delay > 0, "S6: polling must not busy-loop"
            wake = asyncio.get_running_loop().create_future()
            await sleeps.put((delay, wake))
            await wake

        # Rebind this module's references, never mutate global asyncio/time.
        monkeypatch.setattr(mcp_server, "time", SimpleNamespace(monotonic=lambda: now[0]))
        monkeypatch.setattr(mcp_server, "asyncio", SimpleNamespace(
            sleep=controlled_sleep, wait_for=asyncio.wait_for,
            TimeoutError=asyncio.TimeoutError, to_thread=asyncio.to_thread))
        deps = McpDeps(
            authenticate=lambda request, path: SimpleNamespace(identity="k"),
            call=core.call, catalog=lambda: CATALOG, aliases=lambda: ALIASES,
            store_asset=core.store_asset, read_asset=core.read_asset,
            public_base_url=lambda request: "https://gw.test", poll_interval=1.0)
        app = FastAPI()
        mcp_server.register_mcp_routes(app, deps)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://gw.test"
        ) as client:
            task = asyncio.create_task(client.post("/mcp", headers={**H, "mcp-protocol-version": "2025-11-25"}, json={
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "run", "arguments": {
                    "target": "video", "inputs": {"prompt": "waves"}, "wait_seconds": 5}}}))
            try:
                delay, wake = await asyncio.wait_for(sleeps.get(), timeout=10)
                assert delay == 1.0
                assert now[0] == 100.0 and not task.done()
                now[0] = 104.999
                wake.set_result(None)
                delay, wake = await asyncio.wait_for(sleeps.get(), timeout=10)
                assert delay == pytest.approx(0.001)
                assert not task.done(), "S6: running job returned before its requested deadline"
                now[0] = 105.0
                wake.set_result(None)
                response = await asyncio.wait_for(task, timeout=10)
                assert response.status_code == 200
                result = response.json()["result"]
                assert not result.get("isError", False)
                out = result["structuredContent"]
                assert (out["status"], out["job_id"], out["progress"], out["target"]) == (
                    "running", "video_9", 10, "ltx")
                assert out["next"] == "Call `job` with this job_id to keep waiting (set wait_seconds)."
                assert core.calls == [
                    ("POST", "/v1/videos", {"json": {"model": "video-ltx", "prompt": "waves"}}),
                    ("GET", "/v1/videos/video_9", {}),
                    ("GET", "/v1/videos/video_9", {}),
                    ("GET", "/v1/videos/video_9", {}),
                ]
                assert core.stored == []
                assert sleeps.empty()
            finally:
                if not task.done():
                    task.cancel()
                await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), timeout=10)

    asyncio.run(scenario())


def test_job_returns_a_finished_video_as_a_stored_link(env):
    env.core.polls["/v1/videos/video_9"] = [{"id": "video_9", "status": "completed"}]
    env.core.routes[("GET", "/v1/videos/video_9/content")] = httpx.Response(200, content=MP4, headers={"content-type": "video/mp4"})
    result = call(env, "job", {"job_id": "video_9"})
    assert result["structuredContent"]["status"] == "succeeded"
    assert env.core.stored == [("vid", ".mp4", len(MP4))]
    assert result["content"][1]["mimeType"] == "x"  # from the fake store; real store reports video/mp4


def test_job_failure_reports_the_core_reason(env):
    env.core.polls["/gateway/v1/media/jobs/mj_2"] = [{"status": "failed", "error": "out of memory"}]
    out = call(env, "job", {"job_id": "mj_2"})["structuredContent"]
    assert out["status"] == "failed" and out["error"] == "out of memory"


def test_job_cancel_uses_the_family_route(env):
    env.core.routes[("DELETE", "/v1/videos/video_3")] = httpx.Response(200, json={})
    env.core.polls["/v1/videos/video_3"] = [{"id": "video_3", "status": "failed", "error": {"message": "cancelled"}}]
    call(env, "job", {"job_id": "video_3", "cancel": True})
    assert ("DELETE", "/v1/videos/video_3") in [(m, p) for m, p, _ in env.core.calls]


def test_job_unknown_id_is_a_tool_error(env):
    result = call(env, "job", {"job_id": "mj_missing"})
    assert result["isError"] and result["structuredContent"]["http_status"] == 404


def test_wait_seconds_is_bounded(env):
    result = call(env, "run", {"target": "krea", "inputs": {"prompt": "x"}, "wait_seconds": 9999})
    assert result["isError"] and "wait_seconds" in result["structuredContent"]["error"]


def test_an_unexpected_failure_becomes_a_tool_error_without_a_traceback(env):
    async def boom(request, method, path, **kwargs):
        raise RuntimeError("secret internal detail")

    env.core.call = boom
    # the deps hold the bound method from fixture time, so rebuild the app with the failing call
    deps = McpDeps(authenticate=lambda r, p: SimpleNamespace(), call=boom, catalog=lambda: CATALOG, aliases=lambda: ALIASES,
                   store_asset=env.core.store_asset, read_asset=env.core.read_asset, public_base_url=lambda r: "https://gw.test")
    app = FastAPI()
    mcp_server.register_mcp_routes(app, deps)
    resp = TestClient(app).post("/mcp", headers=SCRIPT, json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                              "params": {"name": "run", "arguments": {"target": "krea", "inputs": {"prompt": "x"}}}})
    result = resp.json()["result"]
    assert result["isError"] is True and "secret" not in json.dumps(result)
    assert "error" not in resp.json()
    assert result["content"][0] == {
        "type": "text", "text": "the adapter hit an unexpected error; see the gateway log"}


def test_admission_refusal_keeps_safe_reasons_and_actions(env):
    from gateway.resource_admission_http import advise_route_admission, admission_http_response
    decision = advise_route_admission(intent="image.generate", service_available=False,
                                     service_reasons=("private other-person capacity: 98765",))
    refusal = admission_http_response(decision, wait_deadline=456)
    env.core.routes[("POST", "/gateway/v1/media/jobs")] = httpx.Response(503, json=refusal.body)
    result = call(env, "run", {"target": "krea", "mode": "async", "inputs": {"prompt": "x"}})
    assert result["isError"] is True
    payload = result["structuredContent"]
    assert payload["code"] == "resource_admission_denied"
    assert payload["decision"] == refusal.body["error"]["decision"]
    assert payload["decision"]["next_actions"][0]["deadline"] == 456
    assert "other-person" not in json.dumps(result)
    assert "98765" not in json.dumps(result)


def test_job_waits_through_unknown_nonterminal_state_and_exposes_phases(env):
    env.core.polls['/gateway/v1/media/jobs/mj_1'] = [
        {'status': 'cancel_requested'},
        {'status': 'canceled', 'started_at': 10, 'finished_at': 20, 'attempt_number': 1},
    ]
    out = call(env, 'job', {'job_id': 'mj_1', 'wait_seconds': 5})['structuredContent']
    assert out['status'] == 'canceled'
    assert (out['started_at'], out['finished_at'], out['attempt_number']) == (10, 20, 1)


@pytest.mark.parametrize("version", mcp_server.SUPPORTED_VERSIONS)
@pytest.mark.parametrize("status", [400, 403, 429, 500])
def test_execution_errors_have_plain_message_and_preserve_details(env, version, status):
    env.core.routes[("POST", "/v1/images/generations")] = httpx.Response(
        status, json={"error": {"message": "generation refused", "code": "generation_failed"}})
    resp = rpc(env, "tools/call",
               {"name": "run", "arguments": {"target": "krea", "inputs": {"prompt": "x"}}},
               modern=version == MODERN, headers={"mcp-protocol-version": version}, id_=42)
    body = resp.json()
    assert resp.status_code == 200 and body["id"] == 42
    assert "error" not in body
    result = body["result"]
    assert result["isError"] is True
    assert result["content"][0] == {"type": "text", "text": "generation refused"}
    payload = json.loads(result["content"][1]["text"])
    assert payload["http_status"] == status and payload["code"] == "generation_failed"
    if version == mcp_server.OLDEST_VERSION:
        assert "structuredContent" not in result
    else:
        assert result["structuredContent"] == payload


@pytest.mark.parametrize("name", [None, "", "missing", [], {}])
def test_invalid_tool_names_are_protocol_errors(env, name):
    resp = rpc(env, "tools/call", {"name": name, "arguments": {}})
    assert resp.status_code == 200
    assert resp.json()["error"]["code"] == mcp_server.INVALID_PARAMS
    assert "result" not in resp.json() and env.core.calls == []


@pytest.mark.parametrize("modern", [False, True])
@pytest.mark.parametrize("arguments", [None, False, 0, "", [], ["x"], "x"])
def test_non_object_arguments_are_protocol_errors(env, modern, arguments):
    resp = rpc(env, "tools/call", {"name": "capabilities", "arguments": arguments}, modern=modern)
    assert resp.status_code == 200
    assert resp.json()["error"]["code"] == mcp_server.INVALID_PARAMS
    assert "result" not in resp.json() and env.core.calls == []


def test_omitted_arguments_are_still_supported(env):
    resp = rpc(env, "tools/call", {"name": "capabilities"})
    assert resp.status_code == 200
    assert "error" not in resp.json() and not resp.json()["result"].get("isError")


@pytest.mark.parametrize("tool", ["run", "job"])
@pytest.mark.parametrize("error", ["out of memory", None])
def test_failed_jobs_are_tool_errors_with_plain_messages(env, tool, error):
    env.core.routes[("POST", "/gateway/v1/media/jobs")] = httpx.Response(200, json={"job_id": "mj_2"})
    env.core.polls["/gateway/v1/media/jobs/mj_2"] = [{"status": "failed", "error": error}]
    args = {"job_id": "mj_2"} if tool == "job" else {
        "target": "krea", "mode": "async", "inputs": {"prompt": "x"}, "wait_seconds": 0}
    result = call(env, tool, args)
    assert result["isError"] is True
    assert result["content"][0] == {"type": "text", "text": error or "failed"}
    assert result["structuredContent"]["job_id"] == "mj_2"
    assert result["structuredContent"]["status"] == "failed"


@pytest.mark.parametrize("status", ["queued", "running", "canceled"])
def test_non_failed_job_states_are_not_tool_errors(env, status):
    env.core.polls["/gateway/v1/media/jobs/mj_2"] = [{"status": status}]
    result = call(env, "job", {"job_id": "mj_2"})
    assert not result.get("isError")
    assert result["structuredContent"]["status"] == status


def test_input_validation_error_has_plain_message(env):
    result = call(env, "run", {})
    assert result["isError"] is True
    assert result["content"][0] == {"type": "text", "text": "`target` is required"}
    assert env.core.calls == []


# ------------------------------------------------------------- rename tools


def _renaming_env(rename):
    deps = McpDeps(authenticate=lambda request, _path: SimpleNamespace(identity="k"), call=None, catalog=lambda: [],
                   aliases=lambda: {}, store_asset=None, read_asset=None, public_base_url=lambda r: "https://gw.test",
                   rename=rename)
    app = FastAPI()
    mcp_server.register_mcp_routes(app, deps)
    return SimpleNamespace(client=TestClient(app))


def test_the_rename_tools_declare_their_arguments_and_are_idempotent_writes():
    tools = {tool["name"]: tool for tool in mcp_server.TOOLS}

    for name, required in (("rename_app", ["app", "name"]), ("rename_key", ["app", "key", "name"])):
        schema = tools[name]["inputSchema"]
        assert schema["required"] == required and schema["additionalProperties"] is False
        assert schema["properties"]["name"]["maxLength"] == 80
        assert tools[name]["annotations"] == {
            "readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False}


def test_a_rename_call_reaches_the_gateway_with_the_callers_auth_and_returns_its_answer():
    seen = []

    def rename(request, auth, tool, args):
        seen.append((auth.identity, tool, args))
        return {"status": "renamed", "app": {"id": "app_1", "name": args["name"]}}

    result = call(_renaming_env(rename), "rename_app", {"app": "Laptop", "name": "Work laptop"})

    assert seen == [("k", "rename_app", {"app": "Laptop", "name": "Work laptop"})]
    assert "isError" not in result
    assert result["structuredContent"] == {"status": "renamed", "app": {"id": "app_1", "name": "Work laptop"}}


@pytest.mark.parametrize("tool, arguments, message", [
    ("rename_app", {"name": "X"}, "`app` is required"),
    ("rename_app", {"app": "Laptop"}, "`name` is required"),
    ("rename_app", {"app": "Laptop", "name": "  "}, "`name` is required"),
    ("rename_app", {"app": "Laptop", "name": 3}, "`name` is required"),
    ("rename_key", {"app": "Laptop", "name": "X"}, "`key` is required"),
    ("rename_key", {"app": "Laptop", "key": "Editor", "name": "X", "extra": 1}, "unknown argument 'extra'"),
])
def test_a_rename_call_with_bad_arguments_is_a_tool_error_that_never_reaches_the_gateway(tool, arguments, message):
    def rename(*_args):
        raise AssertionError("the adapter must refuse before it asks the gateway")

    result = call(_renaming_env(rename), tool, arguments)

    assert result["isError"] is True and message in result["structuredContent"]["error"]


def test_a_refusal_from_the_gateway_is_a_tool_error_with_its_words_and_code():
    def rename(*_args):
        raise mcp_server.CallError("Another app already has that name. Choose a different name.", code="app_name_taken")

    result = call(_renaming_env(rename), "rename_app", {"app": "Laptop", "name": "Phone"})

    assert result["isError"] is True
    assert result["structuredContent"] == {"status": "error", "code": "app_name_taken",
                                           "error": "Another app already has that name. Choose a different name."}


def test_an_unexpected_failure_in_the_gateway_leaks_nothing():
    def rename(*_args):
        raise RuntimeError("secret path /var/lib/azizam")

    result = call(_renaming_env(rename), "rename_app", {"app": "Laptop", "name": "Phone"})

    assert result["isError"] is True and "secret path" not in json.dumps(result)


def test_a_host_without_renaming_says_so():
    result = call(_renaming_env(None), "rename_key", {"app": "Laptop", "key": "Editor", "name": "Notes"})

    assert result["isError"] is True and "does not offer renaming" in result["structuredContent"]["error"]


RUN_ROUTE_ENTRY = _entry(
    "mux", "video.edit", required=["source_video"], props={"source_video": {"type": "string"}},
    sync={"method": "POST", "path": "/gateway/v1/workflows/video.edit.mux/run", "content_type": "application/json",
          "fields": {"source_video": {"in": "body", "field": "source_video"}}},
)


def test_run_waits_when_a_sync_route_answers_with_a_queued_job():
    env = _build_env([RUN_ROUTE_ENTRY])
    env.core.routes[("POST", "/gateway/v1/workflows/video.edit.mux/run")] = httpx.Response(
        202, json={"job_id": "mj_9", "status": "queued", "disposition": "new"})
    env.core.polls["/gateway/v1/media/jobs/mj_9"] = [{"status": "queued"}, {"status": "succeeded"}]
    env.core.routes[("GET", "/gateway/v1/media/jobs/mj_9/content")] = httpx.Response(
        200, json={"data": [{"url": f"https://gw.test/v1/assets/vid_{'e' * 64}/content?sig=1", "asset_id": f"vid_{'e' * 64}", "media_type": "video/mp4"}]})
    out = call(env, "run", {"target": "mux", "inputs": {"source_video": "x"}, "wait_seconds": 5})["structuredContent"]
    assert out["status"] == "succeeded" and out["job_id"] == "mj_9" and out["assets"][0]["kind"] == "video"


def test_run_reports_a_queued_sync_job_as_not_finished_when_the_wait_ends():
    env = _build_env([RUN_ROUTE_ENTRY])
    env.core.routes[("POST", "/gateway/v1/workflows/video.edit.mux/run")] = httpx.Response(
        202, json={"job_id": "mj_9", "status": "queued", "disposition": "new"})
    env.core.polls["/gateway/v1/media/jobs/mj_9"] = [{"status": "running", "progress": 5}]
    out = call(env, "run", {"target": "mux", "inputs": {"source_video": "x"}, "wait_seconds": 0})["structuredContent"]
    assert out["status"] == "running" and out["job_id"] == "mj_9" and not out.get("assets")


@pytest.mark.parametrize("tool", ["run", "job"])
def test_a_running_answer_tells_waiting_from_making_and_how_long_it_usually_takes(env, tool):
    env.core.routes[("POST", "/v1/videos")] = httpx.Response(200, json={"id": "video_9", "status": "queued"})
    job = {"id": "video_9", "status": "queued", "progress": 0, "phase": "waiting", "queue_position": 2, "typical_seconds": 90}
    env.core.polls["/v1/videos/video_9"] = [job]
    ask = {"run": {"target": "video", "inputs": {"prompt": "waves"}, "wait_seconds": 0}, "job": {"job_id": "video_9"}}[tool]
    out = call(env, tool, ask)["structuredContent"]
    assert (out["phase"], out["queue_position"], out["typical_seconds"]) == ("waiting", 2, 90)
    assert "progress" not in out and "elapsed_seconds" not in out        # 0 is no reading

    env.core.polls["/v1/videos/video_9"] = [{**job, "status": "in_progress", "progress": 40, "phase": "making",
                                             "making_started_at": 1000, "elapsed_seconds": 12, "queue_position": None}]
    out = call(env, tool, ask)["structuredContent"]
    assert (out["phase"], out["making_started_at"], out["elapsed_seconds"], out["progress"]) == ("making", 1000, 12, 40)


def test_a_run_without_an_answer_says_to_look_before_it_is_started_again(env):
    def no_answer(_kwargs):
        raise asyncio.TimeoutError

    env.core.routes[("POST", "/gateway/v1/media/jobs")] = no_answer
    result = call(env, "run", {"target": "sfx", "inputs": {"prompt": "door", "duration": 3}})
    assert result["isError"]
    assert "No answer yet. The first run may still be going: check `requests` before you start it again." in json.dumps(result)



# --------------------------------------------- row-compiled operation contracts

# Captured from the pre-refactor speech capability/result formatter at the pinned base.
_SPEECH_DETAIL_WIRE = "{\"content\":[{\"type\":\"text\",\"text\":\"{\\\"target\\\":\\\"speech\\\",\\\"intent\\\":\\\"audio.speech\\\",\\\"aliases\\\":[\\\"tts\\\",\\\"tts-fast\\\"],\\\"description\\\":\\\"Text to speech through the OpenAI-style speech route.\\\",\\\"inputs\\\":{\\\"type\\\":\\\"object\\\",\\\"properties\\\":{\\\"input\\\":{\\\"type\\\":\\\"string\\\",\\\"description\\\":\\\"Text to speak.\\\"},\\\"voice\\\":{\\\"type\\\":\\\"string\\\",\\\"description\\\":\\\"Voice name or custom voice id. Optional.\\\"},\\\"model\\\":{\\\"type\\\":\\\"string\\\",\\\"description\\\":\\\"Speech alias or engine, e.g. tts, tts-fast, tts-quality.\\\"},\\\"speed\\\":{\\\"type\\\":\\\"number\\\",\\\"minimum\\\":0.25,\\\"maximum\\\":4.0},\\\"instructions\\\":{\\\"type\\\":\\\"string\\\",\\\"description\\\":\\\"Style hint, for engines that take one.\\\"},\\\"response_format\\\":{\\\"type\\\":\\\"string\\\",\\\"enum\\\":[\\\"mp3\\\",\\\"wav\\\",\\\"opus\\\",\\\"aac\\\",\\\"flac\\\"],\\\"default\\\":\\\"mp3\\\"}},\\\"required\\\":[\\\"input\\\"],\\\"additionalProperties\\\":false},\\\"outputs\\\":[{\\\"name\\\":\\\"audio\\\",\\\"media_type\\\":\\\"audio/mpeg\\\"}],\\\"mode\\\":\\\"sync\\\",\\\"voices\\\":{\\\"default\\\":\\\"alloy\\\",\\\"ids\\\":[\\\"alloy\\\"]}}\"}],\"structuredContent\":{\"target\":\"speech\",\"intent\":\"audio.speech\",\"aliases\":[\"tts\",\"tts-fast\"],\"description\":\"Text to speech through the OpenAI-style speech route.\",\"inputs\":{\"type\":\"object\",\"properties\":{\"input\":{\"type\":\"string\",\"description\":\"Text to speak.\"},\"voice\":{\"type\":\"string\",\"description\":\"Voice name or custom voice id. Optional.\"},\"model\":{\"type\":\"string\",\"description\":\"Speech alias or engine, e.g. tts, tts-fast, tts-quality.\"},\"speed\":{\"type\":\"number\",\"minimum\":0.25,\"maximum\":4.0},\"instructions\":{\"type\":\"string\",\"description\":\"Style hint, for engines that take one.\"},\"response_format\":{\"type\":\"string\",\"enum\":[\"mp3\",\"wav\",\"opus\",\"aac\",\"flac\"],\"default\":\"mp3\"}},\"required\":[\"input\"],\"additionalProperties\":false},\"outputs\":[{\"name\":\"audio\",\"media_type\":\"audio/mpeg\"}],\"mode\":\"sync\",\"voices\":{\"default\":\"alloy\",\"ids\":[\"alloy\"]}}}"
_SPEECH_RUN_WIRE = "{\"content\":[{\"type\":\"text\",\"text\":\"{\\\"status\\\":\\\"succeeded\\\",\\\"target\\\":\\\"speech\\\",\\\"assets\\\":[{\\\"asset_id\\\":\\\"aud_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\\\",\\\"url\\\":\\\"https://gw.test/v1/assets/aud_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/content?sig=x\\\",\\\"media_type\\\":\\\"x\\\",\\\"size_bytes\\\":23,\\\"kind\\\":\\\"x\\\",\\\"name\\\":\\\"speech.mp3\\\"}]}\"},{\"type\":\"resource_link\",\"uri\":\"https://gw.test/v1/assets/aud_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/content?sig=x\",\"name\":\"speech.mp3\",\"mimeType\":\"x\",\"size\":23}],\"structuredContent\":{\"status\":\"succeeded\",\"target\":\"speech\",\"assets\":[{\"asset_id\":\"aud_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\",\"url\":\"https://gw.test/v1/assets/aud_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/content?sig=x\",\"media_type\":\"x\",\"size_bytes\":23,\"kind\":\"x\",\"name\":\"speech.mp3\"}]}}"
_SPEECH_LIST_WIRE = "{\"target\":\"speech\",\"intent\":\"audio.speech\",\"aliases\":[\"tts\",\"tts-fast\"],\"description\":\"Text to speech.\",\"typical_seconds\":null,\"mode\":\"sync\"}"


def _mcp_frontend_document():
    from pathlib import Path
    import yaml
    return yaml.safe_load((Path(__file__).resolve().parents[1] / "registry" / "protocol_frontends.yml").read_text())


def test_mcp_speech_capabilities_and_result_keep_exact_wire_bytes(env):
    env.core.routes[("GET", "/v1/audio/voices")] = httpx.Response(
        200, json={"default_voice": "alloy", "voices": [{"voice_id": "alloy", "name": "Alloy"}]})
    detail = call(env, "capabilities", {"target": "tts"})
    assert json.dumps(detail, separators=(",", ":")) == _SPEECH_DETAIL_WIRE
    row = next(row for row in call(env, "capabilities", {})["structuredContent"]["workflows"]
               if row["target"] == "speech")
    assert json.dumps(row, separators=(",", ":")) == _SPEECH_LIST_WIRE
    env.core.routes[("POST", "/v1/audio/speech")] = httpx.Response(
        200, content=b"ID3" + b"\x00" * 20, headers={"content-type": "audio/mpeg"})
    result = call(env, "run", {"target": "tts-fast", "inputs": {"input": "hello", "voice": "alloy"}})
    assert json.dumps(result, separators=(",", ":")) == _SPEECH_RUN_WIRE


@pytest.mark.parametrize("target,inputs,mode,model", [
    ("speech", {"input": "hello", "model": ""}, "auto", "tts"),
    ("speech", {"input": "hello", "model": "chosen"}, "sync", "chosen"),
    ("tts-fast", {"input": "hello", "model": "ignored"}, "async", "tts-fast"),
])
def test_mcp_speech_keeps_model_precedence_and_legacy_mode(env, target, inputs, mode, model):
    env.core.routes[("POST", "/v1/audio/speech")] = httpx.Response(
        200, content=b"ID3" + b"\x00" * 20, headers={"content-type": "audio/mpeg"})
    result = call(env, "run", {"target": target, "inputs": inputs, "mode": mode})
    assert not result.get("isError")
    assert env.core.calls[-1][2]["json"] == {"model": model, "input": "hello", "response_format": "mp3"}
    # Legacy speech listings deliberately do not join intent-filtered workflow lists.
    assert call(env, "capabilities", {"intent": "audio.speech"})["structuredContent"]["workflows"] == []


def test_mcp_targets_are_immutable_and_do_not_retain_mutable_input_data():
    import copy
    from dataclasses import FrozenInstanceError
    document = _mcp_frontend_document()
    compiled = mcp_server.compile_mcp_registry(document)
    target = compiled.targets[0]
    original = target.input_schema_json
    with pytest.raises(FrozenInstanceError):
        target.target = "changed"
    next(row for row in document["records"][0]["registered_routes"] if row.get("mcp"))["mcp"]["input_schema"].clear()
    decoded = json.loads(target.input_schema_json)
    decoded.clear()
    assert target.input_schema_json == original
    assert copy.deepcopy(compiled) == compiled


def test_every_served_openai_route_has_an_mcp_exposure_decision():
    import copy
    document = _mcp_frontend_document()
    rows = [row for record in document["records"]
            if record.get("protocol") == "openai" and record.get("enabled") is not False
            for row in record.get("registered_routes", [])]
    assert rows
    assert all(("mcp" in row) != ("mcp_not_exposed" in row) for row in rows)
    assert all(row.get("mcp") or isinstance(row.get("mcp_not_exposed"), str) and row["mcp_not_exposed"].strip()
               for row in rows)
    mcp_server.compile_mcp_registry(document)
    missing = copy.deepcopy(document)
    row = next(row for record in missing["records"] if record.get("protocol") == "openai"
               for row in record["registered_routes"] if row.get("mcp_not_exposed"))
    del row["mcp_not_exposed"]
    with pytest.raises(ValueError, match="mcp_not_exposed"):
        mcp_server.compile_mcp_registry(missing)


def test_new_row_supplies_a_target_and_route_without_a_code_branch(monkeypatch, env):
    import copy
    document = _mcp_frontend_document()
    row = copy.deepcopy(next(row for row in document["records"][0]["registered_routes"] if row.get("mcp")))
    row.update(canonical="/v1/test-echo", intent="test.echo", operation="test_echo")
    row["mcp"].update(target="test-echo", description="Echo.", summary="Echo.", defaults={},
                      response_kind="json_result", outputs=[{"name": "echo", "media_type": "application/json"}])
    row["mcp"].pop("choices", None)
    document["records"][0]["registered_routes"].append(row)
    compiled = mcp_server.compile_mcp_registry(document)
    monkeypatch.setattr(mcp_server, "load_mcp_registry", lambda: compiled)
    env.core.routes[("POST", "/v1/test-echo")] = httpx.Response(200, json={"echo": "hello"})
    result = call(env, "run", {"target": "test-echo", "inputs": {"input": "hello"}})
    assert result["structuredContent"]["result"] == {"echo": "hello"}
    assert env.core.calls[-1] == ("POST", "/v1/test-echo", {"json": {"input": "hello"}})


@pytest.mark.parametrize("change,match", [
    ({"target": "transcription"}, "duplicate MCP target"),
    ({"mode": "async"}, "unsupported body or mode"),
    ({"response_kind": "python_handler"}, "unsupported response kind"),
    ({"unexpected": True}, "unknown fields"),
])
def test_mcp_compiler_rejects_ambiguous_or_unsupported_metadata(change, match):
    document = _mcp_frontend_document()
    row = next(row for row in document["records"][0]["registered_routes"] if row.get("mcp"))
    row["mcp"].update(change)
    with pytest.raises(ValueError, match=match):
        mcp_server.compile_mcp_registry(document)


def test_mcp_transcription_uses_caller_owned_bytes_and_forces_non_streaming(env):
    asset_id = "aud_" + "a" * 64
    raw = b"ID3" + b"\x00" * 20
    env.core.assets[asset_id] = raw
    env.core.routes[("POST", "/v1/audio/transcriptions")] = httpx.Response(200, json={"text": "hello"})
    result = call(env, "run", {"target": "transcription", "inputs": {"file": asset_id, "stream": True}})
    assert result["structuredContent"] == {
        "status": "succeeded", "target": "transcription", "assets": [], "result": {"text": "hello"}}
    assert [(asset, auth.identity) for asset, auth in env.core.read_calls] == [(asset_id, "k")]
    method, path, kwargs = env.core.calls[-1]
    assert (method, path) == ("POST", "/v1/audio/transcriptions")
    assert kwargs["data"] == {"model": "stt", "response_format": "json", "stream": "false"}
    assert kwargs["files"] == [("file", ("input.mp3", raw, "audio/mpeg"))]


@pytest.mark.parametrize("value", [
    "/tmp/recording.mp3", "https://example.test/recording.mp3", "file:///tmp/audio.mp3",
    "https://example.test/aud_" + "a" * 64, "prefix-aud_" + "a" * 64,
    "aud_" + "a" * 64 + "/suffix", "img_" + "a" * 64,
])
def test_mcp_transcription_refuses_paths_urls_and_partial_ids_before_dispatch(env, value):
    result = call(env, "run", {"target": "transcription", "inputs": {"file": value}})
    assert result["isError"]
    assert not env.core.calls and not env.core.read_calls


AUDIO = b"ID3" + b"\x00" * 20


def _audio_fetcher(seen, *, refuse=None):
    async def fetch(request, auth, url):
        seen.append(url)
        if refuse:
            raise refuse
        return AUDIO, "audio/mpeg"
    return fetch


def test_mcp_transcription_fetches_a_public_url_through_the_safe_fetcher():
    seen = []
    env = _build_env(CATALOG, fetch_url=_audio_fetcher(seen))
    env.core.routes[("POST", "/v1/audio/transcriptions")] = httpx.Response(200, json={"text": "from url"})
    result = call(env, "run", {"target": "transcription", "inputs": {"file": "https://example.com/talk.mp3"}})
    assert not result.get("isError"), result
    assert seen == ["https://example.com/talk.mp3"] and not env.core.read_calls
    assert env.core.calls[-1][2]["files"] == [("file", ("input.mp3", AUDIO, "audio/mpeg"))]


@pytest.mark.parametrize("value", ["ftp://example.com/a.mp3", "file:///tmp/a.mp3", "/tmp/a.mp3"])
def test_mcp_transcription_refuses_non_http_values_even_with_a_fetcher(value):
    seen = []
    env = _build_env(CATALOG, fetch_url=_audio_fetcher(seen))
    result = call(env, "run", {"target": "transcription", "inputs": {"file": value}})
    assert result["isError"] and not seen and not env.core.calls


def test_mcp_transcription_names_the_input_when_the_fetcher_refuses_the_url():
    from gateway import media_fetch
    err = media_fetch.MediaFetchError("media URL resolves to a blocked network address")
    env = _build_env(CATALOG, fetch_url=_audio_fetcher([], refuse=err))
    result = call(env, "run", {"target": "transcription", "inputs": {"file": "http://internal.example/a.mp3"}})
    assert result["isError"] and "'file'" in result["structuredContent"]["error"]
    assert "blocked network" not in result["structuredContent"]["error"] and not env.core.calls


def test_mcp_transcription_asset_id_still_reads_the_asset_not_the_fetcher():
    seen = []
    env = _build_env(CATALOG, fetch_url=_audio_fetcher(seen))
    asset_id = "aud_" + "a" * 64
    env.core.assets[asset_id] = AUDIO
    env.core.routes[("POST", "/v1/audio/transcriptions")] = httpx.Response(200, json={"text": "x"})
    result = call(env, "run", {"target": "transcription", "inputs": {"file": asset_id}})
    assert not result.get("isError") and seen == [] and env.core.read_calls[-1][0] == asset_id


@pytest.mark.parametrize("asset_id", ["aud_" + "b" * 64, "aud_" + "c" * 64])
def test_mcp_transcription_missing_or_foreign_asset_is_refused_before_dispatch(env, asset_id):
    # The owner-scoped read contract returns None for either absence or foreign ownership.
    result = call(env, "run", {"target": "transcription", "inputs": {"file": asset_id}})
    assert result["isError"] and not env.core.calls
    assert [(asset, auth.identity) for asset, auth in env.core.read_calls] == [(asset_id, "k")]


def test_mcp_transcription_accepts_bounded_audio_data_uri(env):
    raw = b"ID3" + b"\x00" * 20
    env.core.routes[("POST", "/v1/audio/transcriptions")] = httpx.Response(200, json={"text": "inline"})
    result = call(env, "run", {"target": "transcription", "inputs": {
        "file": "data:audio/mpeg;base64," + base64.b64encode(raw).decode("ascii")}})
    assert not result.get("isError") and not env.core.read_calls
    assert env.core.calls[-1][2]["files"][0][1][1] == raw


@pytest.mark.parametrize("uri", ["data:image/png;base64,AAAA", "data:audio/mpeg,plain", "data:audio/mpeg;base64,%%%"])
def test_mcp_transcription_refuses_invalid_data_uri_before_dispatch(env, uri):
    result = call(env, "run", {"target": "transcription", "inputs": {"file": uri}})
    assert result["isError"] and not env.core.calls and not env.core.read_calls


def test_mcp_transcription_bounds_encoded_data_before_decoding(monkeypatch):
    def decode(_value, **_kwargs):
        pytest.fail("oversized encoded input must be rejected before decoding")
    monkeypatch.setattr(mcp_server, "base64", SimpleNamespace(b64decode=decode))
    spec = {"field": "file", "asset_prefix": "aud_", "media_prefix": "audio/", "max_bytes": 3}
    with pytest.raises(mcp_server.CallError, match="byte limit"):
        asyncio.run(mcp_server._mcp_file(None, None, None, "data:audio/mpeg;base64," + "A" * 8, spec))


def test_mcp_transcription_refuses_async_before_read_or_dispatch(env):
    result = call(env, "run", {"target": "transcription", "mode": "async",
                               "inputs": {"file": "aud_" + "a" * 64}})
    assert result["isError"] and "mode" in result["structuredContent"]["error"]
    assert not env.core.calls and not env.core.read_calls


def test_mcp_capabilities_hint_names_http_operations_and_root_health(env):
    hint = call(env, "capabilities", {})["structuredContent"]["hint"]
    assert "Speech and transcription" in hint and "OpenAI-shaped" in hint and "GET /health" in hint


def test_mcp_declared_job_profile_handles_an_opaque_id_without_prefix(env):
    env.core.routes[("POST", "/v1/videos")] = httpx.Response(202, json={"id": "opaque-123"})
    env.core.polls["/v1/videos/opaque-123"] = [{"status": "running"}]
    out = call(env, "run", {"target": "video", "inputs": {"prompt": "waves"}, "wait_seconds": 0})["structuredContent"]
    assert out["job_id"] == "opaque-123" and out["job_profile"] == "video"
    assert out["next_arguments"] == {"job_id": "opaque-123", "job_profile": "video"}
    assert not any(path.startswith("/gateway/v1/media/jobs/") for _, path, _ in env.core.calls)
    env.core.routes[("DELETE", "/v1/videos/opaque-123")] = httpx.Response(200, json={})
    call(env, "job", {**out["next_arguments"], "cancel": True})
    assert ("DELETE", "/v1/videos/opaque-123") in [(method, path) for method, path, _ in env.core.calls]


def test_mcp_legacy_job_id_resolution_refuses_ambiguous_cancel_without_mutating(env):
    for path in ("/v1/videos/shared", "/gateway/v1/media/jobs/shared"):
        env.core.polls[path] = [{"status": "running"}]
    result = call(env, "job", {"job_id": "shared", "cancel": True})
    assert result["isError"] and "ambiguous" in result["structuredContent"]["error"]
    assert env.core.calls and all(method == "GET" for method, _, _ in env.core.calls)


@pytest.mark.parametrize("status", [401, 403, 500])
def test_mcp_job_resolution_never_falls_back_after_a_non_404_error(env, status):
    first = mcp_server.load_mcp_registry().jobs[0]
    path = first.poll[1].format(job_id="opaque")
    env.core.routes[("GET", path)] = httpx.Response(status, json={"error": {"message": "refused", "code": "refused"}})
    result = call(env, "job", {"job_id": "opaque", "cancel": True})
    assert result["isError"] and result["structuredContent"]["http_status"] == status
    assert env.core.calls == [("GET", path, {})]


def test_mcp_job_id_is_encoded_as_one_route_segment():
    assert mcp_server._job_paths("video", "../other?x=y")["poll"] == ("GET", "/v1/videos/..%2Fother%3Fx%3Dy")



@pytest.mark.parametrize("raw", [MP4, b"format-without-a-magic-signature"])
def test_mcp_transcription_leaves_ambiguous_owned_audio_validation_to_http(env, raw):
    asset_id = "aud_" + "d" * 64
    env.core.assets[asset_id] = raw
    env.core.routes[("POST", "/v1/audio/transcriptions")] = httpx.Response(200, json={"text": "audio"})
    result = call(env, "run", {"target": "transcription", "inputs": {"file": asset_id}})
    assert not result.get("isError")
    upload = env.core.calls[-1][2]["files"][0][1]
    assert upload[1] == raw and upload[2] == "application/octet-stream"


def test_mcp_transcription_preserves_audio_mp4_uri_media_type(env):
    env.core.routes[("POST", "/v1/audio/transcriptions")] = httpx.Response(200, json={"text": "audio"})
    result = call(env, "run", {"target": "transcription", "inputs": {
        "file": "data:audio/mp4;base64," + base64.b64encode(MP4).decode("ascii")}})
    assert not result.get("isError")
    upload = env.core.calls[-1][2]["files"][0][1]
    assert upload[1] == MP4 and upload[2] == "audio/mp4"

def test_benchmark_control_does_not_replace_an_active_or_starting_probe():
    # Isolate the actual handler and its local state without creating a benchmark app.
    import ast
    from pathlib import Path
    import time

    path = Path(__file__).resolve().parents[1] / "bench" / "server.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    app = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "gateway_app")
    initial = ("cpu_start", "lag", "probe", "before", "request_path", "active", "starting")
    setup = [
        node for node in app.body if isinstance(node, ast.Assign)
        and isinstance(node.targets[0], ast.Name) and node.targets[0].id in initial
    ]
    handler = next(node for node in app.body if isinstance(node, ast.AsyncFunctionDef) and node.name == "control")
    handler.decorator_list = []
    factory = ast.parse("def isolated():\n    return control\n")
    factory.body[0].body[:0] = [*setup, handler]
    ast.fix_missing_locations(factory)

    async def exercise():
        entered, release = asyncio.Event(), asyncio.Event()
        made = []
        async def wait_for_probe():
            await asyncio.Event().wait()
        async def in_thread(fn, *args):
            if not entered.is_set():
                entered.set()
                await release.wait()
            return fn(*args)
        def make_probe(coro):
            task = asyncio.create_task(coro)
            made.append(task)
            return task
        async def dispatch(action):
            async def body():
                return {"action": action, "path": "synthetic"}
            return await control(SimpleNamespace(json=body))
        env = dict(
            Request=object, time=time, JSONResponse=JSONResponse,
            asyncio=SimpleNamespace(to_thread=in_thread, create_task=make_probe, CancelledError=asyncio.CancelledError),
            writer=SimpleNamespace(flush=lambda: None), snapshot=lambda path: {"metrics": 0},
            status_endpoint=SimpleNamespace(_CACHE={}), probe_loop=wait_for_probe,
        )
        exec(compile(factory, str(path), "exec"), env)
        control = env["isolated"]()
        first = asyncio.create_task(dispatch("start"))
        try:
            await entered.wait()
            overlap = await dispatch("start")
            release.set()
            assert await first == {"started": True}
            duplicate = await dispatch("start")
            assert getattr(overlap, "status_code", None) == 400
            assert getattr(duplicate, "status_code", None) == 400
            assert len(made) == 1
            await dispatch("stop")
            assert made[0].cancelled()
            assert await dispatch("start") == {"started": True}
            await dispatch("stop")
            assert made[1].cancelled()
        finally:
            release.set()
            await asyncio.gather(first, return_exceptions=True)
            for task in made:
                task.cancel()
            await asyncio.gather(*made, return_exceptions=True)

    asyncio.run(exercise())


@pytest.mark.parametrize("word", ["transcribe", "speech", "transcription", "recorded", "stt"])
def test_capabilities_search_finds_the_transcription_target_by_what_it_does(env, word):
    rows = call(env, "capabilities", {"query": word})["structuredContent"]["workflows"]
    assert "transcription" in [row["target"] for row in rows]
# ---- view_asset on a video: one contact sheet of evenly spaced frames ----

def _make_test_video(path, seconds=3):
    import subprocess
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi",
                    "-i", f"testsrc=duration={seconds}:size=320x180:rate=10", "-pix_fmt", "yuv420p", str(path)],
                   check=True, timeout=60)
    return path.read_bytes()


@pytest.fixture
def test_video(tmp_path):
    import shutil
    if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
        pytest.skip("ffmpeg is not installed")
    return _make_test_video(tmp_path / "clip.mp4")


def test_view_asset_video_returns_one_bounded_contact_sheet_with_frame_times(env, test_video):
    asset_id = f"vid_{'a' * 64}"
    env.core.assets[asset_id] = test_video
    result = call(env, "view_asset", {"asset_id": asset_id})
    assert not result.get("isError"), result
    blocks = _image_blocks(result)
    assert len(blocks) == 1
    data = base64.b64decode(blocks[0]["data"])
    assert len(data) <= mcp_server.MCP_PREVIEW_MAX_BYTES
    with Image.open(io.BytesIO(data)) as image:
        assert max(image.size) <= mcp_server.MCP_PREVIEW_MAX_SIDE
    detail = json.loads(result["content"][0]["text"])
    video = detail["contact_sheet"]
    times = video["frame_times_seconds"]
    assert len(times) == mcp_server.MCP_VIDEO_FRAME_COUNT
    assert times == sorted(set(times)) and 0 < times[0] and times[-1] < video["duration_seconds"]
    assert abs(video["duration_seconds"] - 3) < 0.5
    assert video["size_bytes"] == len(test_video)


def test_view_asset_video_refuses_crop_and_oversize(env, test_video, monkeypatch):
    asset_id = f"vid_{'b' * 64}"
    env.core.assets[asset_id] = test_video
    refused = call(env, "view_asset", {"asset_id": asset_id, "crop": [0, 0, 10, 10]})
    assert refused["isError"] and "images only" in refused["structuredContent"]["error"]
    monkeypatch.setattr(mcp_server, "MCP_VIDEO_SOURCE_MAX_BYTES", len(test_video) - 1)
    big = call(env, "view_asset", {"asset_id": asset_id})
    assert big["isError"] and "too large" in big["structuredContent"]["error"]
    assert _image_blocks(big) == []


def test_view_asset_video_of_another_caller_is_refused_like_an_image():
    core = Core()
    deps = McpDeps(authenticate=lambda _request, _path: SimpleNamespace(identity="other"),
                   call=core.call, catalog=lambda: CATALOG, aliases=lambda: ALIASES,
                   store_asset=core.store_asset, read_asset=core.read_asset,
                   read_preview_asset=lambda _request, _auth, _asset_id: None,
                   public_base_url=lambda _request: "https://gw.test")
    app = FastAPI()
    mcp_server.register_mcp_routes(app, deps)
    client = TestClient(app)
    asset_id = f"vid_{'c' * 64}"
    result = client.post("/mcp", headers={**H, "mcp-protocol-version": "2025-11-25"}, json={
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "view_asset", "arguments": {"asset_id": asset_id}},
    }).json()["result"]
    assert result["isError"] is True and _image_blocks(result) == []
    assert "missing, unavailable to this caller" in result["structuredContent"]["error"]
    assert asset_id not in json.dumps(result)


def test_view_asset_video_without_ffmpeg_or_with_garbage_is_a_clear_error(env, monkeypatch):
    asset_id = f"vid_{'d' * 64}"
    env.core.assets[asset_id] = b"not a video"
    garbage = call(env, "view_asset", {"asset_id": asset_id})
    assert garbage["isError"] and _image_blocks(garbage) == []

    def missing(*_args, **_kwargs):
        raise FileNotFoundError("ffprobe")

    monkeypatch.setattr(mcp_server.off_loop_spawn, "run", lambda *a, **k: _raise_async(missing))
    absent = call(env, "view_asset", {"asset_id": asset_id})
    assert absent["isError"] and "ffmpeg" in absent["structuredContent"]["error"]


async def _raise_async(fn):
    fn()
