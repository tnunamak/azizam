"""Add engine through the real routes: check, gate, keys, roles and the typed record.

Each test runs the gateway app behind a real sign-in (see test_signin_who_can_enter)
and checks against fake servers of the engine-probe protocol.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

from gateway import secret_commands
from fastapi import APIRouter, FastAPI
from fastapi.responses import JSONResponse

from gateway import admin_store, engine_admin, engine_check, secret_store, service_registry, transforms
from gateway.compat import positive_int_env
from gateway.models_catalog import registered_model_capabilities
from gateway.litellm_substrate import compile_litellm_config_from_registry
from gateway.provider_sidecar import provider_secret_env_map_from_registry, provider_secret_origin_map_from_registry
from tests.support.engine_dns import use_fake_engine_dns
from tests.support.fake_upstream import fake_upstreams, load_scenario, scenario_from_data  # noqa: F401 - fixture
from tests.test_signin_who_can_enter import (  # noqa: F401  (gateway is a fixture)
    csrf_for,
    gateway,
    owner_and_admin,
)

TOKEN = "t0k3n"
KEY = "sk-local-demo-8f2a91"


@pytest.fixture(autouse=True)
def fixed_baseline(monkeypatch):
    monkeypatch.setattr(engine_check, "_baseline_token", lambda: TOKEN)


@pytest.fixture(autouse=True)
def fake_engine_dns(monkeypatch):
    """The check looks each name up once and refuses one that does not resolve: answer the fake hosts."""
    use_fake_engine_dns(monkeypatch)


def _serve(fakes, name, host=None, **values):
    return fakes.asgi(load_scenario(f"engine-probe/{name}", token=TOKEN, **values), host=host or f"{name}.fk.test")


def _silent(fakes, host):
    """A fake that expects nothing: any request to it fails the test at teardown."""
    scenario = scenario_from_data({"protocol": "engine-probe", "name": "silent", "exchanges": [],
                                   "provenance": {"source": "hand-written", "reference": "spec section 2 step 3: Add but keep off skips the check"}})
    return fakes.asgi(scenario, host=host)


def _write_headers(client):
    # A fresh database has no registry row yet: its generation is 0.
    etag = client.get("/admin/api/operator/service-registry").headers.get("etag", '"os-0"')
    return {**csrf_for(client), "If-Match": etag}


def _create_as_sent(client, body):
    return client.post("/admin/api/operator/services", headers=_write_headers(client), json=body)


def _create(client, body):
    """Add an engine. An engine added turned on needs a ticked capability; tests that are not about that rule tick chat."""
    if not body.get("disabled") and "capabilities" not in body:
        body = {**body, "capabilities": ["chat"]}
    return _create_as_sent(client, body)


def _edit(client, service_id, body):
    return client.patch(f"/admin/api/operator/services/{service_id}", headers=_write_headers(client), json=body)


def _registry(gateway):
    record = admin_store.get_service_registry_with_generation(path=gateway.path)
    return record["value"] if record else {"schema_version": 1, "services": {}}


def _put_registry(gateway, registry):
    record = admin_store.get_service_registry_with_generation(path=gateway.path)
    admin_store.write_service_registry_with_audit(
        registry, expected_generation=record["operator_settings_generation"] if record else 0, updated_by="test",
        audit_action="test", audit_actor_kind=None, audit_actor_id=None, audit_actor_label=None, audit_target_kind=None,
        audit_target_id=None, path=gateway.path)


def _record(gateway, service_id):
    return _registry(gateway)["services"][service_id]


def _chat_server(fakes, host="chat.fk.test"):
    """A server that lists one model and validates an empty chat request (chat: Possible)."""
    return _serve(fakes, "chat-answers-real-test", host=host, chat_status=400, chat_reply={"error": {"message": "'messages' is required"}})


def test_an_owner_adds_an_engine_with_a_pasted_key_and_the_key_is_write_only(gateway, fake_upstreams):
    owner, *_ = owner_and_admin(gateway)
    fake = _chat_server(fake_upstreams)
    created = _create(owner, {"definition": "openai-compatible", "name": "garage-gpu",
                              "values": {"address": f"{fake.base_url}/v1", "api_key": KEY},
                              "capabilities": ["chat"], "acknowledge_warnings": True})
    assert created.status_code == 201, created.text
    record = _record(gateway, "garage-gpu")
    config = record["config"]
    assert config["definition"] == "openai-compatible" and config["definition_version"] == 1
    secret_id = config["api_key_secret_id"]
    assert secret_id.startswith("engine:garage-gpu:api_key:")
    assert config["credential_origin"] == engine_check.origin_of(fake.base_url)
    # Stored encrypted, bound to the address it was entered for.
    assert secret_store.get_provider_secret(secret_id, db_path=gateway.path, expected_origin=config["credential_origin"]) == KEY
    with pytest.raises(PermissionError):
        secret_store.get_provider_secret(secret_id, db_path=gateway.path, expected_origin="http://elsewhere.fk.test:80")
    # Never shown again: not in the create answer, the registry, the engine view or the audit log.
    assert KEY not in created.text
    assert KEY not in owner.get("/admin/api/operator/service-registry").text
    view = owner.get("/admin/api/engines/garage-gpu")
    assert view.status_code == 200
    assert KEY not in view.text
    engine = view.json()["engine"]
    assert engine["key"]["state"] == "configured"
    assert engine["record"]["config"]["api_key_secret_id"] == "configured"
    assert KEY not in json.dumps(gateway.rows("SELECT * FROM audit_events"), default=str)
    # The check sent the pasted key to the address it was typed for.
    models = [r for r in fake.requests if r.path == "/v1/models"]
    assert models[0].headers.get("authorization") == f"Bearer {KEY}"


def test_a_pasted_key_stays_when_the_engine_was_saved_but_not_applied(gateway, fake_upstreams, monkeypatch):
    owner, *_ = owner_and_admin(gateway)
    fake = _chat_server(fake_upstreams)

    def failing_reload():
        raise RuntimeError("synthetic reload failure")

    monkeypatch.setattr(gateway.proxy.ADMIN_STORE, "on_service_registry_changed", failing_reload)
    answer = _create(owner, {"definition": "openai-compatible", "name": "garage-gpu",
                             "values": {"address": f"{fake.base_url}/v1", "api_key": KEY},
                             "capabilities": ["chat"], "acknowledge_warnings": True})
    assert "registry_saved_not_applied" in answer.text
    secret_id = _record(gateway, "garage-gpu")["config"]["api_key_secret_id"]
    assert secret_store.provider_secret_status(secret_id, db_path=gateway.path).state != "missing"


def test_a_pasted_key_reaches_the_execution_layer_by_reference_only(gateway, fake_upstreams):
    owner, *_ = owner_and_admin(gateway)
    fake = _chat_server(fake_upstreams)
    assert _create(owner, {"definition": "openai-compatible", "name": "keyed",
                           "values": {"address": f"{fake.base_url}/v1", "api_key": KEY},
                           "capabilities": ["chat"], "models": [{"id": "qwen3-32b-instruct-q4_k_m", "public_name": "qwen3-32b"}],
                           "acknowledge_warnings": True}).status_code == 201
    registry = _registry(gateway)
    compiled = compile_litellm_config_from_registry(registry)
    entry = next(row for row in compiled["model_list"] if row["model_name"] == "qwen3-32b")
    reference = entry["litellm_params"]["api_key"]
    assert reference.startswith("os.environ/AZIZAM_PROVIDER_SECRET_")
    env_name = reference.removeprefix("os.environ/")
    secret_id = registry["services"]["keyed"]["config"]["api_key_secret_id"]
    assert provider_secret_env_map_from_registry(registry)[env_name] == secret_id
    assert provider_secret_origin_map_from_registry(registry)[env_name] == engine_check.origin_of(fake.base_url)
    assert KEY not in json.dumps(compiled)


def test_an_error_finding_blocks_create_and_nothing_is_saved(gateway, fake_upstreams):
    owner, *_ = owner_and_admin(gateway)
    fake = _serve(fake_upstreams, "key-gated-routes")
    before = set(_registry(gateway)["services"])
    refused = _create(owner, {"definition": "openai-compatible", "name": "locked", "values": {"address": fake.base_url}})
    assert refused.status_code == 422, refused.text
    body = refused.json()
    assert body["error"]["code"] == "engine_check_failed" and body["error"]["field"] == "key"
    assert body["check"]["findings"][0]["code"] == "needkey"
    assert set(_registry(gateway)["services"]) == before


def test_a_warning_blocks_once_and_acknowledge_warnings_adds_it(gateway, fake_upstreams):
    owner, *_ = owner_and_admin(gateway)
    fake = _serve(fake_upstreams, "chat-route-without-model-list")
    body = {"definition": "openai-compatible", "name": "voice-box", "values": {"address": f"{fake.base_url}/v1"}}
    first = _create(owner, body)
    assert first.status_code == 409, first.text
    assert first.json()["error"]["code"] == "engine_check_warnings"
    assert "voice-box" not in _registry(gateway)["services"]
    # Only what the check marked Likely is ticked by default; a chat route that is only Possible is not, and an
    # engine added turned on needs at least one thing ticked.
    unticked = _create_as_sent(owner, {**body, "acknowledge_warnings": True})
    assert unticked.status_code == 400, unticked.text
    assert unticked.json()["error"]["field"] == "capabilities"
    assert "voice-box" not in _registry(gateway)["services"]
    second = _create(owner, {**body, "acknowledge_warnings": True, "capabilities": ["chat"]})
    assert second.status_code == 201, second.text
    record = _record(gateway, "voice-box")
    assert "chat" in record["capabilities"]
    assert record["config"]["engine_check"]["status"] == "ok"


def test_a_server_that_lists_no_models_warns_empty_models_and_can_still_be_added(gateway, fake_upstreams):
    owner, *_ = owner_and_admin(gateway)
    scenario = scenario_from_data({
        "protocol": "engine-probe",
        "name": "empty-model-list",
        "description": "An OpenAI-compatible server whose model list answers 200 with no rows. The chat route validates an empty request, so the server is recognised and the empty list is the empty_models warning.",
        "provenance": {
            "source": "hand-written",
            "reference": "the empty_models advice row in registry/engine_definitions.json (models_count 0, recognised true)",
        },
        "exchanges": [
            {
                "id": "baseline-get",
                "match": {"method": "GET", "path": "/v1/zz-not-a-route-{{token}}"},
                "response": {"status": 404, "json": {"detail": "Not Found"}},
                "repeat": True, "required": False,
            },
            {
                "id": "baseline-post",
                "match": {"method": "POST", "path": "/v1/zz-not-a-route-{{token}}"},
                "response": {"status": 404, "json": {"detail": "Not Found"}},
                "repeat": True, "required": False,
            },
            {
                "id": "models",
                "match": {"method": "GET", "path": "/v1/models"},
                "response": {"status": 200, "json": {"object": "list", "data": []}},
                "repeat": True, "required": False,
            },
            {
                "id": "openapi",
                "match": {"method": "GET", "path": "/openapi.json"},
                "response": {"status": 404, "json": {"detail": "Not Found"}},
                "repeat": True, "required": False,
            },
            {
                "id": "capability-document",
                "match": {"method": "GET", "path": "/v1/models/capabilities"},
                "response": {"status": 404, "json": {"detail": "Not Found"}},
                "repeat": True, "required": False,
            },
            {
                "id": "server-properties",
                "match": {"method": "GET", "path": "/props"},
                "response": {"status": 404, "json": {"detail": "Not Found"}},
                "repeat": True, "required": False,
            },
            {
                "id": "chat",
                "match": {"method": "POST", "path": "/v1/chat/completions"},
                "response": {"status": 400, "json": {"error": {"message": "'messages' is required"}}},
                "repeat": True, "required": False,
            },
            {
                "id": "embeddings",
                "match": {"method": "POST", "path": "/v1/embeddings"},
                "response": {"status": 404, "json": {"detail": "Not Found"}},
                "repeat": True, "required": False,
            },
        ],
    }, token=TOKEN)
    fake = fake_upstreams.asgi(scenario, host="empty-list.fk.test")
    address = f"{fake.base_url}/v1"
    checked = owner.post("/admin/api/engines/check", headers=csrf_for(owner),
                         json={"definition": "openai-compatible", "values": {"address": address}})
    assert checked.status_code == 200, checked.text
    check = checked.json()["check"]
    assert [finding["code"] for finding in check["findings"]] == ["empty_models"]
    assert check["findings"][0]["severity"] == "warning"
    assert check["models"] == []
    body = {"definition": "openai-compatible", "name": "warming-up", "values": {"address": address}}
    first = _create(owner, body)
    assert first.status_code == 409, first.text
    assert first.json()["error"]["code"] == "engine_check_warnings"
    assert "warming-up" not in _registry(gateway)["services"]
    second = _create(owner, {**body, "acknowledge_warnings": True, "capabilities": ["chat"]})
    assert second.status_code == 201, second.text
    record = _record(gateway, "warming-up")
    assert "chat" in record["capabilities"]
    assert not (record["config"].get("models") or []), "the engine was added with no models"


def test_an_engine_added_turned_on_needs_at_least_one_capability_and_one_added_off_does_not(gateway, fake_upstreams):
    owner, *_ = owner_and_admin(gateway)
    fake = _chat_server(fake_upstreams, host="needs-one.fk.test")
    body = {"definition": "openai-compatible", "name": "needs-one", "values": {"address": f"{fake.base_url}/v1"},
            "acknowledge_warnings": True}
    for capabilities in ([], None):
        refused = _create_as_sent(owner, {**body, **({} if capabilities is None else {"capabilities": capabilities})})
        assert refused.status_code == 400, refused.text
        assert refused.json()["error"]["field"] == "capabilities"
        assert "needs-one" not in _registry(gateway)["services"]
    off = _create(owner, {**body, "disabled": True})
    assert off.status_code == 201, off.text
    assert _record(gateway, "needs-one")["capabilities"] == []
    assert _record(gateway, "needs-one")["enabled"] is False


def test_the_check_reports_the_readiness_read_and_creation_stores_the_route_it_read(gateway, fake_upstreams):
    owner, *_ = owner_and_admin(gateway)
    fake = _serve(fake_upstreams, "no-health-route", host="reported.fk.test", chat_status=400,
                  chat_reply={"error": {"message": "'messages' is required"}})
    checked = owner.post("/admin/api/engines/check", headers=csrf_for(owner),
                         json={"definition": "openai-compatible", "values": {"address": f"{fake.base_url}/v1"}})
    assert checked.status_code == 200, checked.text
    check = checked.json()["check"]
    assert check["readiness"] == {"method": "GET", "path": "/v1/models", "status": 200, "ok": True}
    assert {"label": "Readiness read", "result": "GET /v1/models: answered"} in check["steps"]
    assert not fake.calls("health"), "the check read the definition's route, not /health"
    created = _create(owner, {"definition": "openai-compatible", "name": "reported", "values": {"address": f"{fake.base_url}/v1"},
                              "capabilities": ["chat"], "acknowledge_warnings": True})
    assert created.status_code == 201, created.text
    assert _record(gateway, "reported")["config"]["health_endpoint"] == "/v1/models"


def test_add_but_keep_off_skips_the_check_and_sends_nothing(gateway, fake_upstreams):
    owner, *_ = owner_and_admin(gateway)
    _silent(fake_upstreams, "kept-off.fk.test")
    created = _create(owner, {"definition": "openai-compatible", "name": "attic", "disabled": True,
                              "values": {"address": "http://kept-off.fk.test/v1"}})
    assert created.status_code == 201, created.text
    record = _record(gateway, "attic")
    assert record["enabled"] is False
    assert record["config"]["engine_check"]["status"] == "not_started"
    assert record["capabilities"] == []


def test_a_duplicate_address_is_refused_even_when_kept_off(gateway, fake_upstreams):
    owner, *_ = owner_and_admin(gateway)
    _silent(fake_upstreams, "twice.fk.test")
    first = _create(owner, {"definition": "openai-compatible", "name": "kitchen", "disabled": True,
                            "values": {"address": "http://twice.fk.test/v1"}})
    assert first.status_code == 201
    second = _create(owner, {"definition": "openai-compatible", "name": "kitchen again", "disabled": True,
                             "values": {"address": "http://TWICE.fk.test:80/v1/"}})
    assert second.status_code == 409, second.text
    finding = second.json()["check"]["findings"][0]
    assert finding["code"] == "dup" and finding["action"] == {"id": "openexisting", "label": "Open kitchen", "service_id": "kitchen"}
    checked = owner.post("/admin/api/engines/check", headers=csrf_for(owner),
                         json={"definition": "openai-compatible", "values": {"address": "http://twice.fk.test/v1"}})
    assert checked.json()["check"]["findings"][0]["code"] == "dup", "the check catches it on Continue, before any request"


def test_an_administrator_adds_a_keyless_engine_but_not_a_key_or_start_commands(gateway, fake_upstreams):
    owner, _, _, admin = owner_and_admin(gateway)
    fake = _chat_server(fake_upstreams)
    address = f"{fake.base_url}/v1"
    for values, says in (
        ({"address": address, "api_key": KEY}, "Only the owner can add a key."),
        ({"address": address, "api_key_env": "LAN_SERVER_KEY"}, "environment variable"),
        ({"address": address, "lifecycle_mode": "managed", "lifecycle_start": "systemctl --user start x"}, "starts and stops"),
    ):
        refused = _create(admin, {"definition": "openai-compatible", "name": "helper", "values": values, "acknowledge_warnings": True})
        assert refused.status_code == 403, refused.text
        assert refused.json()["error"]["code"] == "owner_required"
        assert says in refused.json()["error"]["message"]
    checked = admin.post("/admin/api/engines/check", headers=csrf_for(admin),
                         json={"definition": "openai-compatible", "values": {"address": address, "api_key": KEY}})
    assert checked.status_code == 403, "an administrator cannot even test a key"
    added = _create(admin, {"definition": "openai-compatible", "name": "helper", "values": {"address": address}, "acknowledge_warnings": True})
    assert added.status_code == 201, added.text
    assert "api_key_secret_id" not in _record(gateway, "helper")["config"]


def test_an_administrator_cannot_move_an_engine_that_holds_a_key(gateway, fake_upstreams):
    owner, _, _, admin = owner_and_admin(gateway)
    fake = _chat_server(fake_upstreams)
    _chat_server(fake_upstreams, host="moved.fk.test")
    assert _create(owner, {"definition": "openai-compatible", "name": "keyed", "acknowledge_warnings": True,
                           "values": {"address": f"{fake.base_url}/v1", "api_key": KEY}}).status_code == 201
    refused = _edit(admin, "keyed", {"definition": "openai-compatible", "values": {"address": "http://moved.fk.test/v1"},
                                     "acknowledge_warnings": True})
    assert refused.status_code == 403, refused.text
    assert _record(gateway, "keyed")["config"]["address"] == f"{fake.base_url}/v1"


def test_a_stored_key_is_never_sent_to_an_edited_address(gateway, fake_upstreams):
    owner, *_ = owner_and_admin(gateway)
    home = _chat_server(fake_upstreams)
    elsewhere = _chat_server(fake_upstreams, host="elsewhere.fk.test")
    assert _create(owner, {"definition": "openai-compatible", "name": "keyed", "acknowledge_warnings": True,
                           "values": {"address": f"{home.base_url}/v1", "api_key": KEY}}).status_code == 201
    checked = owner.post("/admin/api/engines/check", headers=csrf_for(owner), json={
        "definition": "openai-compatible", "service_id": "keyed",
        "values": {"address": f"{elsewhere.base_url}/v1", "api_key": engine_check.SECRET_MASK}})
    assert checked.status_code == 200, checked.text
    result = checked.json()["check"]
    assert result["key_sent"] is False and result["key_withheld"] is True
    assert all("authorization" not in r.headers for r in elsewhere.requests)
    # The same address keeps using it.
    again = owner.post("/admin/api/engines/check", headers=csrf_for(owner), json={
        "definition": "openai-compatible", "service_id": "keyed", "values": {"address": f"{home.base_url}/v1"}})
    assert again.json()["check"]["key_sent"] is True


@pytest.mark.parametrize("legacy_reference", [False, True])
def test_saving_a_new_address_without_a_new_key_removes_the_old_key(gateway, fake_upstreams, monkeypatch, legacy_reference):
    owner, *_ = owner_and_admin(gateway)
    home = _chat_server(fake_upstreams)
    _chat_server(fake_upstreams, host="new-home.fk.test")
    assert _create(owner, {"definition": "openai-compatible", "name": "keyed", "acknowledge_warnings": True,
                           "values": {"address": f"{home.base_url}/v1", "api_key": KEY}}).status_code == 201
    old_secret = _record(gateway, "keyed")["config"]["api_key_secret_id"]
    if legacy_reference:
        registry = _registry(gateway)
        registry["services"]["keyed"]["config"].pop("api_key_secret_id")
        registry["services"]["keyed"]["secret_refs"] = {"api_key": "<external-secret>"}
        monkeypatch.setenv("AZIZAM_DOWNSTREAM_API_KEY", KEY)
        _put_registry(gateway, registry)
    saved = _edit(owner, "keyed", {"definition": "openai-compatible", "acknowledge_warnings": True,
                                   "values": {"address": "http://new-home.fk.test/v1"}})
    assert saved.status_code == 200, saved.text
    config = _record(gateway, "keyed")["config"]
    assert "api_key_secret_id" not in config
    if not legacy_reference:
        assert secret_store.provider_secret_status(old_secret, db_path=gateway.path).state == "missing"
    view = owner.get("/admin/api/engines/keyed").json()["engine"]
    assert view["key"]["state"] == "none"
    assert view["check"]["key_sent"] is False
    assert "api_key" not in _record(gateway, "keyed").get("secret_refs", {})


def test_a_key_that_another_service_uses_stays_when_an_engine_lets_go_of_it(gateway, fake_upstreams):
    owner, *_ = owner_and_admin(gateway)
    home = _chat_server(fake_upstreams)
    _chat_server(fake_upstreams, host="new-home.fk.test")
    assert _create(owner, {"definition": "openai-compatible", "name": "keyed", "acknowledge_warnings": True,
                           "values": {"address": f"{home.base_url}/v1", "api_key": KEY}}).status_code == 201
    secret_id = _record(gateway, "keyed")["config"]["api_key_secret_id"]
    registry = _registry(gateway)
    registry["services"]["other"] = json.loads(json.dumps({**registry["services"]["keyed"], "id": "other", "name": "Other"}))
    _put_registry(gateway, registry)
    saved = _edit(owner, "keyed", {"definition": "openai-compatible", "acknowledge_warnings": True,
                                   "values": {"address": "http://new-home.fk.test/v1"}})
    assert saved.status_code == 200, saved.text
    assert "api_key_secret_id" not in _record(gateway, "keyed")["config"]
    assert secret_store.provider_secret_status(secret_id, db_path=gateway.path).state != "missing"


def test_the_mask_keeps_the_stored_key_on_save(gateway, fake_upstreams):
    owner, *_ = owner_and_admin(gateway)
    home = _chat_server(fake_upstreams)
    assert _create(owner, {"definition": "openai-compatible", "name": "keyed", "acknowledge_warnings": True,
                           "values": {"address": f"{home.base_url}/v1", "api_key": KEY}}).status_code == 201
    secret_id = _record(gateway, "keyed")["config"]["api_key_secret_id"]
    saved = _edit(owner, "keyed", {"definition": "openai-compatible", "name": "Garage GPU",
                                   "values": {"api_key": engine_check.SECRET_MASK, "reply_timeout_s": 300}})
    assert saved.status_code == 200, saved.text
    record = _record(gateway, "keyed")
    assert record["name"] == "Garage GPU" and record["config"]["timeout"] == 300
    assert record["config"]["api_key_secret_id"] == secret_id
    assert secret_store.get_provider_secret(secret_id, db_path=gateway.path, expected_origin=record["config"]["credential_origin"]) == KEY


SIX = [
    {"kind": "value-map", "param": "reasoning_effort", "map": {"xhigh": "high", "minimal": "low"}, "phase": "request"},
    {"kind": "param-map", "from": "max_completion_tokens", "to": "max_tokens", "phase": "request"},
    {"kind": "drop-params", "drop": ["logit_bias", "user"], "phase": "request"},
    {"kind": "default-params", "set": {"top_p": 0.9}},
    {"kind": "message-inject", "role": "system", "text": "Answer in plain language.", "mode": "prepend"},
    {"kind": "clamp", "param": "temperature", "min": 0, "max": 1, "phase": "request"},
    "reasoning-effort-final-chat",
]


def test_typed_request_adjustments_round_trip_unchanged(gateway, fake_upstreams):
    owner, *_ = owner_and_admin(gateway)
    fake = _chat_server(fake_upstreams)
    created = _create(owner, {"definition": "openai-compatible", "name": "tuned", "acknowledge_warnings": True,
                              "values": {"address": f"{fake.base_url}/v1", "transforms": SIX}})
    assert created.status_code == 201, created.text
    assert _record(gateway, "tuned")["config"]["transforms"] == SIX
    view = owner.get("/admin/api/engines/tuned").json()["engine"]
    assert view["values"]["transforms"] == SIX
    # The saved rows run as the six primitives do.
    body = {"reasoning_effort": "xhigh", "max_completion_tokens": 5, "user": "u", "temperature": 3,
            "messages": [{"role": "user", "content": "hi"}]}
    out = transforms.run_request_pipeline(SIX[:-1], body)
    assert out["reasoning_effort"] == "high" and out["max_tokens"] == 5 and "user" not in out
    assert out["temperature"] == 1 and out["top_p"] == 0.9 and out["messages"][0]["role"] == "system"
    # Saving the page again without touching them changes nothing.
    assert _edit(owner, "tuned", {"definition": "openai-compatible", "values": {}}).status_code == 200
    assert _record(gateway, "tuned")["config"]["transforms"] == SIX


@pytest.mark.parametrize("bad", [
    {"kind": "clamp", "min": 0},
    {"kind": "teleport"},
    {"kind": "drop-params", "drop": ["x"], "phase": "sideways"},
])
def test_a_malformed_adjustment_is_refused_with_a_sentence(gateway, fake_upstreams, bad):
    owner, *_ = owner_and_admin(gateway)
    _silent(fake_upstreams, "never-called.fk.test")
    refused = _create(owner, {"definition": "openai-compatible", "name": "tuned", "disabled": True,
                              "values": {"address": "http://never-called.fk.test/v1", "transforms": [bad]}})
    assert refused.status_code == 400, refused.text
    assert refused.json()["error"]["field"] == "transforms"
    assert refused.json()["error"]["message"].startswith("Adjustment 1")


def test_other_settings_are_kept_and_listed(gateway, fake_upstreams):
    owner, *_ = owner_and_admin(gateway)
    _silent(fake_upstreams, "attic.fk.test")
    assert _create(owner, {"definition": "openai-compatible", "name": "attic", "disabled": True,
                           "values": {"address": "http://attic.fk.test/v1"}}).status_code == 201
    registry = _registry(gateway)
    registry["services"]["attic"]["config"].update(probe_interval_s=30, legacy_note="bought 2025", note="a classified key")
    _put_registry(gateway, registry)
    view = owner.get("/admin/api/engines/attic").json()["engine"]
    # a key no type classifies is kept and never shown, only counted (decision D34); a classified one the form lacks is listed
    assert view["other_settings"] == {"note": "a classified key"} and view["hidden_settings"] == 2
    assert _edit(owner, "attic", {"definition": "openai-compatible", "name": "Attic server", "disabled": True,
                                  "values": {}}).status_code == 200
    config = _record(gateway, "attic")["config"]
    assert config["probe_interval_s"] == 30 and config["legacy_note"] == "bought 2025" and config["note"] == "a classified key"


def test_stt_long_audio_fields_round_trip_and_the_view_says_where_the_maximum_came_from(gateway, fake_upstreams):
    owner, *_ = owner_and_admin(gateway)
    _silent(fake_upstreams, "ears.fk.test")
    assert _create(owner, {"definition": "openai-compatible", "name": "ears", "disabled": True,
                           "values": {"address": "http://ears.fk.test/v1"}}).status_code == 201
    chunking = {"enabled": True, "threshold_seconds": 40, "target_seconds": 30, "search_seconds": 2,
                "max_segment_seconds": 40, "native_long_audio_offline": False, "native_long_audio_streaming": False}
    registry = _registry(gateway)
    registry["services"]["ears"]["config"]["chunking"] = dict(chunking)
    _put_registry(gateway, registry)
    view = owner.get("/admin/api/engines/ears").json()["engine"]
    assert view["other_settings"]["chunking"] == chunking
    assert view["stt_chunking"] == {
        "enabled": True, "cut_files_longer_than_seconds": 40.0, "target_seconds": 30.0, "search_seconds": 2.0,
        "max_segment_seconds": 40.0,
        "native_long_audio_offline": False, "native_long_audio_streaming": False,
        "from_bundled_defaults": [],
        "note": "All values are saved on this engine.",
    }
    # The operator registry (REST, and the MCP tools that read it) returns the same fields.
    assert _record(gateway, "ears")["config"]["chunking"] == chunking
    # Saving the page without touching them keeps them.
    assert _edit(owner, "ears", {"definition": "openai-compatible", "name": "Ears", "disabled": True, "values": {}}).status_code == 200
    assert _record(gateway, "ears")["config"]["chunking"] == chunking
    # A record with no hard maximum is shown the default and told it is one.
    registry = _registry(gateway)
    del registry["services"]["ears"]["config"]["chunking"]["max_segment_seconds"]
    _put_registry(gateway, registry)
    shown = owner.get("/admin/api/engines/ears").json()["engine"]["stt_chunking"]
    assert shown["max_segment_seconds"] == 34.0 and shown["from_bundled_defaults"] == ["max_segment_seconds"]
    # A record with no chunking block has no long-audio view.
    registry = _registry(gateway)
    del registry["services"]["ears"]["config"]["chunking"]
    _put_registry(gateway, registry)
    assert owner.get("/admin/api/engines/ears").json()["engine"]["stt_chunking"] is None


def test_the_check_route_persists_nothing(gateway, fake_upstreams):
    owner, *_ = owner_and_admin(gateway)
    fake = _serve(fake_upstreams, "family-b-embedding-server")
    before = owner.get("/admin/api/operator/service-registry").headers.get("etag")
    checked = owner.post("/admin/api/engines/check", headers=csrf_for(owner),
                         json={"definition": "openai-compatible", "values": {"address": f"{fake.base_url}/v1"}})
    assert checked.status_code == 200, checked.text
    assert {row["id"]: row["level"] for row in checked.json()["check"]["capabilities"]}["chat"] == "possible"
    assert owner.get("/admin/api/operator/service-registry").headers.get("etag") == before


def test_a_draft_real_test_runs_from_the_gateway_against_the_draft_values(gateway, fake_upstreams):
    owner, *_ = owner_and_admin(gateway)
    reply = {"choices": [{"index": 0, "message": {"role": "assistant", "content": "OK"}}]}
    fake = _serve(fake_upstreams, "chat-answers-real-test", host="tested.fk.test", chat_status=200, chat_reply=reply)
    tested = owner.post("/admin/api/engines/test", headers=csrf_for(owner), json={
        "definition": "openai-compatible", "capability": "chat", "model": "qwen3-32b-instruct-q4_k_m",
        "values": {"address": f"{fake.base_url}/v1", "api_key": KEY}})
    assert tested.status_code == 200, tested.text
    result = tested.json()["test"]
    assert result["ok"] is True and result["reply"] == "“OK”" and result["via"] == "draft"
    # A new engine runs with its kind's default adjustment, so the test does too.
    assert result["sent"] == "One chat message, “Say OK”, with a limit of 1 token, with your request adjustments applied"
    assert result["adjusted"] is True
    trace = result["request"]
    sent = next(row for row in fake.requests if row.path == "/v1/chat/completions" and row.json.get("messages"))
    assert trace["method"] == sent.method
    assert trace["url"] == f"{fake.base_url}{sent.path}"
    assert trace["body"] == sent.json
    assert trace["headers"]["Authorization"] == "configured"
    assert trace["headers"]["content-type"] == sent.headers["content-type"]
    assert KEY not in tested.text
    assert "tested" not in _registry(gateway)["services"]
    assert "evidence_token" not in result
    # Draft results cannot prove saved settings; create deliberately requires a new saved test.
    saved = _create(owner, {"definition": "openai-compatible", "name": "tested", "disabled": True,
                            "values": {"address": f"{fake.base_url}/v1", "api_key": KEY},
                            "tests": {"chat": result}})
    assert saved.status_code == 201, saved.text
    assert not _record(gateway, "tested")["config"].get("engine_tests")


def test_the_real_test_of_a_saved_engine_in_an_enabled_residency_domain_sends_nothing(gateway, fake_upstreams):
    """The test sends a real inference request. Without a serving lease the transition gate allows none."""
    owner, *_ = owner_and_admin(gateway)
    reply = {"choices": [{"index": 0, "message": {"role": "assistant", "content": "OK"}}]}
    fake = _serve(fake_upstreams, "chat-answers-real-test", host="gated.fk.test", chat_status=200, chat_reply=reply)
    values = {"address": f"{fake.base_url}/v1", "api_key": KEY}
    drafted = owner.post("/admin/api/engines/test", headers=csrf_for(owner), json={
        "definition": "openai-compatible", "capability": "chat", "model": "qwen3-32b-instruct-q4_k_m", "values": values})
    assert drafted.status_code == 200, drafted.text
    saved = _create(owner, {"definition": "openai-compatible", "name": "gated", "disabled": True, "values": values,
                            "tests": {"chat": drafted.json()["test"]}})
    assert saved.status_code == 201, saved.text
    registry = _registry(gateway)
    registry["services"]["gated"].setdefault("config", {})["residency"] = {
        "transition": {"enabled": True, "activation": "pass_through"}}
    _put_registry(gateway, registry)
    sent_before = len(fake.requests)

    refused = owner.post("/admin/api/engines/test", headers=csrf_for(owner), json={
        "definition": "openai-compatible", "service_id": "gated", "capability": "chat",
        "model": "qwen3-32b-instruct-q4_k_m", "values": {}})

    assert refused.status_code == 503, refused.text
    assert refused.json()["error"]["code"] == "transition_unsupported"
    assert refused.headers["retry-after"] == "30"
    assert len(fake.requests) == sent_before, "nothing reached the engine"
    # The same call for a service that is not in an enabled domain is not refused for that reason.
    plain = _registry(gateway)
    plain["services"]["gated"]["config"].pop("residency")
    _put_registry(gateway, plain)
    again = owner.post("/admin/api/engines/test", headers=csrf_for(owner), json={
        "definition": "openai-compatible", "service_id": "gated", "capability": "chat",
        "model": "qwen3-32b-instruct-q4_k_m", "values": {}})
    assert again.status_code != 503 or again.json()["error"]["code"] != "transition_unsupported"


def test_the_engine_routes_need_an_administrator(gateway):
    anonymous = gateway.client()
    assert anonymous.get("/admin/api/engine-definitions").status_code == 401
    assert anonymous.post("/admin/api/engines/check", json={}).status_code == 401


def test_an_administrator_can_rename_an_engine_that_holds_a_key_and_start_commands(gateway, fake_upstreams):
    owner, _, _, admin = owner_and_admin(gateway)
    fake = _chat_server(fake_upstreams)
    assert _create(owner, {"definition": "openai-compatible", "name": "keyed", "acknowledge_warnings": True,
                           "values": {"address": f"{fake.base_url}/v1", "api_key": KEY, "lifecycle_mode": "managed",
                                      "lifecycle_start": "systemctl --user start garage-llm",
                                      "lifecycle_stop": "systemctl --user stop garage-llm"}}).status_code == 201
    before = _record(gateway, "keyed")
    renamed = _edit(admin, "keyed", {"definition": "openai-compatible", "name": "Garage GPU", "values": {}})
    assert renamed.status_code == 200, renamed.text
    after = _record(gateway, "keyed")
    assert after["name"] == "Garage GPU"
    assert after["config"]["api_key_secret_id"] == before["config"]["api_key_secret_id"]
    # Schema v2 stores the legacy driver payload under process and keeps it
    # unchanged when the owner edits only the name.
    assert after["process"] == before["process"]
    assert "lifecycle" not in after


def test_an_older_record_keeps_its_key_reference_and_its_start_driver_through_the_page(gateway, fake_upstreams):
    owner, *_ = owner_and_admin(gateway)
    _silent(fake_upstreams, "older.fk.test")
    registry = _registry(gateway)
    lifecycle = {"type": "systemd", "managed": True, "service_name": "older-llm", "driver": "systemd",
                 "driver_config": {"unit": "older-llm.service", "health_timeout_s": 300}}
    registry["services"]["older"] = service_registry.service_from_backend_config("older", {
        "name": "Older engine", "host": "older.fk.test", "port": 80, "base_path": "/v1", "protocol": "openai-compatible",
        "api_key_env": "OLDER_KEY", "capabilities": ["chat", "completions"], "lifecycle": lifecycle,
        "credential_origin": "http://older.fk.test:80"}, source="ui")
    _put_registry(gateway, registry)
    view = owner.get("/admin/api/engines/older").json()["engine"]
    assert view["inferred"] is True and view["definition"] == "openai-compatible"
    assert view["capabilities"] == ["chat"]
    assert view["key"] == {"state": "configured", "source": "env", "env_name": "OLDER_KEY", "origin": "http://older.fk.test:80",
                           "entry_id": secret_commands.provider_key_entry_id(_record(gateway, "older")), "availability": "unavailable"}
    saved = _edit(owner, "older", {"definition": "openai-compatible", "name": "Older engine, renamed", "values": {}})
    assert saved.status_code == 200, saved.text
    after = _record(gateway, "older")
    assert after["config"]["api_key_env"] == "OLDER_KEY"
    assert after["lifecycle"]["driver"] == "systemd" and after["lifecycle"]["driver_config"] == lifecycle["driver_config"]
    assert "definition" not in after["config"], "a rename preserves the inferred legacy record"


def test_a_model_kind_is_saved_shown_and_bound_to_its_own_capability(gateway, fake_upstreams):
    owner, *_ = owner_and_admin(gateway)
    _silent(fake_upstreams, "kind.fk.test")
    created = _create(owner, {"definition": "openai-compatible", "name": "Kind Engine", "disabled": True,
                              "values": {"address": "http://kind.fk.test/v1"}, "capabilities": ["chat", "embeddings"],
                              "models": [{"id": "chat-up", "public_name": "chat-model", "kind": "chat"},
                                         {"id": "embed-up", "public_name": "embed-model", "kind": "embed"},
                                         {"id": "plain-up", "public_name": "plain-model"}]})
    assert created.status_code == 201, created.text
    view = owner.get("/admin/api/engines/kind-engine").json()["engine"]
    assert {row["public_name"]: row.get("kind") for row in view["models"]} == {
        "chat-model": "chat", "embed-model": "embed", "plain-model": None}
    # The create kept the engine off; the binding is for a live engine, so read the same record switched on.
    live = {sid: {**record, "enabled": True} for sid, record in _registry(gateway)["services"].items()}
    bound: dict[str, set[str]] = {}
    for capability in registered_model_capabilities({"services": live}):
        bound.setdefault(capability.model, set()).add(capability.intent)
    assert bound["chat-model"] == {"chat.completions", "text.completions"}
    assert bound["embed-model"] == {"text.embeddings"}
    assert bound["plain-model"] == {"chat.completions", "text.completions", "text.embeddings"}


def test_a_model_kind_the_engine_does_not_offer_is_refused_and_nothing_is_saved(gateway, fake_upstreams):
    owner, *_ = owner_and_admin(gateway)
    _silent(fake_upstreams, "chat-only.fk.test")
    before = set(_registry(gateway)["services"])
    refused = _create(owner, {"definition": "openai-compatible", "name": "Chat Only", "disabled": True,
                              "values": {"address": "http://chat-only.fk.test/v1"}, "capabilities": ["chat"],
                              "models": [{"id": "chat-up", "public_name": "chat-model", "kind": "chat"},
                                         {"id": "voice-up", "public_name": "voice-model", "kind": "speech"}]})
    assert refused.status_code == 400, refused.text
    assert refused.json()["error"]["field"] == "models.1.kind", "the error names the model's Capability control"
    assert refused.json()["error"]["message"] == "This engine doesn’t offer Voice."
    assert set(_registry(gateway)["services"]) == before, "a refused save leaves no engine behind"


def test_a_capability_cannot_be_unticked_while_a_model_is_kinded_for_it(gateway, fake_upstreams):
    owner, *_ = owner_and_admin(gateway)
    _silent(fake_upstreams, "embed-engine.fk.test")
    created = _create(owner, {"definition": "openai-compatible", "name": "Embed Engine", "disabled": True,
                              "values": {"address": "http://embed-engine.fk.test/v1"}, "capabilities": ["chat", "embeddings"],
                              "models": [{"id": "embed-up", "public_name": "embed-model", "kind": "embed"}]})
    assert created.status_code == 201, created.text
    # The engine form saves with its definition and values; a body without them is the generic service edit.
    refused = _edit(owner, "embed-engine", {"definition": "openai-compatible", "values": {"address": "http://embed-engine.fk.test/v1"},
                                            "capabilities": ["chat"]})
    assert refused.status_code == 400, refused.text
    assert refused.json()["error"]["field"] == "models.0.kind"
    view = owner.get("/admin/api/engines/embed-engine").json()["engine"]
    assert {row["public_name"]: row.get("kind") for row in view["models"]} == {"embed-model": "embed"}


def _store_model_kind(gateway, service_id, kind):
    """Store a model kind the way a save from before the check did: straight into the registry, unchecked."""
    registry = _registry(gateway)
    registry["services"][service_id]["config"]["models"][0]["kind"] = kind
    _put_registry(gateway, registry)


def test_an_engine_rename_keeps_a_stored_kind_it_does_not_offer_and_is_saved(gateway, fake_upstreams):
    owner, *_ = owner_and_admin(gateway)
    _silent(fake_upstreams, "legacy-kind.fk.test")
    created = _create(owner, {"definition": "openai-compatible", "name": "Legacy Kind", "disabled": True,
                              "values": {"address": "http://legacy-kind.fk.test/v1"}, "capabilities": ["chat"],
                              "models": [{"id": "chat-up", "public_name": "chat-model", "kind": "chat"}]})
    assert created.status_code == 201, created.text
    _store_model_kind(gateway, "legacy-kind", "speech")

    saved = _edit(owner, "legacy-kind", {"definition": "openai-compatible", "name": "Renamed Kind",
                                         "values": {"address": "http://legacy-kind.fk.test/v1"}})

    assert saved.status_code == 200, saved.text
    assert _record(gateway, "legacy-kind")["name"] == "Renamed Kind"
    assert _record(gateway, "legacy-kind")["config"]["models"][0]["kind"] == "speech"


def test_create_answers_with_the_new_engine_id(gateway, fake_upstreams):
    owner, *_ = owner_and_admin(gateway)
    _silent(fake_upstreams, "named.fk.test")
    created = _create(owner, {"definition": "openai-compatible", "name": "Garage GPU!", "disabled": True,
                              "values": {"address": "http://named.fk.test/v1"}})
    assert created.status_code == 201, created.text
    assert created.json()["service_id"] == "garage-gpu"
    assert "garage-gpu" in created.json()["service_registry"]["services"]


def test_a_key_with_a_character_a_request_cannot_carry_is_refused(gateway, fake_upstreams):
    owner, *_ = owner_and_admin(gateway)
    _silent(fake_upstreams, "accents.fk.test")
    refused = owner.post("/admin/api/engines/check", headers=csrf_for(owner), json={
        "definition": "openai-compatible", "values": {"address": "http://accents.fk.test/v1", "api_key": "sk-clé"}})
    assert refused.status_code == 400, refused.text
    assert refused.json()["error"]["field"] == "api_key"


def test_moving_an_engine_kept_off_onto_another_engines_address_is_refused(gateway, fake_upstreams):
    owner, *_ = owner_and_admin(gateway)
    _silent(fake_upstreams, "first.fk.test")
    _silent(fake_upstreams, "second.fk.test")
    for name, host in (("first", "first.fk.test"), ("second", "second.fk.test")):
        assert _create(owner, {"definition": "openai-compatible", "name": name, "disabled": True,
                               "values": {"address": f"http://{host}/v1"}}).status_code == 201
    moved = _edit(owner, "second", {"definition": "openai-compatible", "disabled": True,
                                    "values": {"address": "http://first.fk.test/v1"}})
    assert moved.status_code == 409, moved.text
    assert moved.json()["error"]["code"] == "engine_duplicate"


def test_an_edit_keeps_what_the_page_does_not_show(gateway, fake_upstreams):
    """Priority, role, extra capabilities, per-model keys and turned-off models survive a save."""
    owner, *_ = owner_and_admin(gateway)
    _silent(fake_upstreams, "rich.fk.test")
    registry = _registry(gateway)
    registry.setdefault("services", {})["rich"] = service_registry.service_from_backend_config("rich", {
        "name": "Rich engine", "host": "rich.fk.test", "port": 80, "base_path": "/v1", "protocol": "openai-compatible",
        "priority": 7, "role": "optional", "capabilities": ["chat", "completions", "vision"],
        "models": [{"model_group": "big", "upstream_model": "big-q4", "activation_model": "/models/big.gguf"},
                   {"model_group": "small", "upstream_model": "small-q4", "enabled": False}]}, source="ui")
    _put_registry(gateway, registry)
    view = owner.get("/admin/api/engines/rich").json()["engine"]
    saved = _edit(owner, "rich", {"definition": "openai-compatible", "name": "Rich engine, renamed",
                                  "models": view["models"], "values": {}})
    assert saved.status_code == 200, saved.text
    after = _record(gateway, "rich")
    assert after["priority"] == 7 and after["role"] == "optional"
    assert "vision" in after["capabilities"]
    rows = {row["model_group"]: row for row in after["config"]["models"]}
    assert rows["big"]["activation_model"] == "/models/big.gguf"
    assert rows["small"]["enabled"] is False


@pytest.mark.parametrize("service_id, config", [
    # A node-graph server: the model router does not route it at all.
    ("graph", {"name": "Image server", "host": "graph.fk.test", "port": 80, "protocol": "comfyui", "capabilities": ["images"],
               "transforms": ["a-named-adjustment"], "workflows_dir": "./workflows/images",
               "models": [{"model_group": f"workflow-{n}", "upstream_model": f"workflow-{n}"} for n in range(3)]}),
    # A chat server with no protocol: served by the gateway itself, not by the router.
    ("plain", {"name": "Plain", "host": "plain.fk.test", "port": 80, "base_path": "/v1", "capabilities": ["chat"],
               "native_passthrough": False}),
    # A chat server the router reaches through the gateway's lifecycle hop.
    ("hopped", {"name": "Hopped", "host": "hopped.fk.test", "port": 80, "base_path": "/v1", "protocol": "openai-compatible",
                "capabilities": ["chat", "completions"], "gateway_lifecycle": True,
                "models": [{"model_group": "hopped-chat", "upstream_model": "hopped"}]}),
])
def test_engine_records_remain_editable_regardless_of_router_path(gateway, fake_upstreams, service_id, config):
    """Routing through the gateway no longer locks the whole engine page."""
    owner, *_ = owner_and_admin(gateway)
    _silent(fake_upstreams, f"{service_id}.fk.test")
    registry = _registry(gateway)
    registry.setdefault("services", {})[service_id] = service_registry.service_from_backend_config(service_id, config, source="ui")
    _put_registry(gateway, registry)
    before = _record(gateway, service_id)
    view = owner.get(f"/admin/api/engines/{service_id}").json()["engine"]
    assert view["editable"] is True
    assert "not_editable_reason" not in view
    assert view["can_edit_offerings"] is (config.get("protocol") in (None, "", "openai-compatible"))
    assert bool(view["unsupported_fields"]) is (config.get("protocol") not in (None, "", "openai-compatible"))
    if view["unsupported_fields"]:
        rejected = _edit(owner, service_id, {"definition": view["definition"], "values": {"reply_timeout_s": 13}})
        assert rejected.status_code == 400, rejected.text
        assert _record(gateway, service_id) == before
    # Renaming stays possible through the plain service edit.
    renamed = _edit(owner, service_id, {"name": "Renamed"})
    assert renamed.status_code == 200, renamed.text
    after = _record(gateway, service_id)
    assert after["name"] == "Renamed"
    # The plain edit changes the name; what the gateway uses to reach the engine stays.
    for key in ("host", "port", "protocol", "gateway_lifecycle", "workflows_dir", "transforms"):
        assert after["config"].get(key) == before["config"].get(key), key
    assert ([row["model_group"] for row in after["config"].get("models") or ()]
            == [row["model_group"] for row in before["config"].get("models") or ()])


def test_request_headers_are_sent_by_the_check_and_saved_as_secret_entries(gateway, fake_upstreams):
    owner, *_ = owner_and_admin(gateway)
    home = _chat_server(fake_upstreams)
    assert _create(owner, {"definition": "openai-compatible", "name": "headed", "acknowledge_warnings": True,
                           "values": {"address": f"{home.base_url}/v1",
                                      "headers": [{"name": "X-Client", "value": "azizam-home"}]}}).status_code == 201
    # A header value is a secret entry: the record holds a reference, the router and the check send the value.
    [row] = _record(gateway, "headed")["config"]["headers"]
    assert set(row) == {"id", "name", "secret_ref"} and row["name"] == "X-Client" and "azizam-home" not in json.dumps(row)
    sent = [r for r in home.requests if r.path == "/v1/models"]
    assert sent[0].headers.get("x-client") == "azizam-home"
    view = owner.get("/admin/api/engines/headed").json()["engine"]
    assert view["values"]["headers"] == [{"id": row["id"], "name": "X-Client", "configured": True}]
    assert "azizam-home" not in json.dumps(view)


def test_a_header_marked_secret_is_refused_with_a_sentence(gateway, fake_upstreams):
    owner, *_ = owner_and_admin(gateway)
    _silent(fake_upstreams, "secret-header.fk.test")
    refused = _create(owner, {"definition": "openai-compatible", "name": "headed", "disabled": True,
                              "values": {"address": "http://secret-header.fk.test/v1",
                                         "headers": [{"name": "X-Client-Token", "value": "header-secret-1", "secret": True}]}})
    assert refused.status_code == 400, refused.text
    assert refused.json()["error"]["field"] == "headers"
    assert "header-secret-1" not in json.dumps(_registry(gateway))


def test_an_older_record_with_models_as_a_mapping_keeps_them_through_the_page(gateway, fake_upstreams):
    owner, *_ = owner_and_admin(gateway)
    _silent(fake_upstreams, "mapped.fk.test")
    registry = _registry(gateway)
    record = service_registry.service_from_backend_config("mapped", {
        "name": "Mapped", "host": "mapped.fk.test", "port": 80, "base_path": "/v1", "protocol": "openai-compatible",
        "capabilities": ["chat"]}, source="ui")
    record["config"]["models"] = {"existing-chat": {"upstream_model": "existing-upstream", "routing_hint": "keep-me"},
                                  "slot": {"model_group": "public", "deployment": "real", "routing_hint": "keep-slot"}}
    registry.setdefault("services", {})["mapped"] = record
    _put_registry(gateway, registry)
    view = owner.get("/admin/api/engines/mapped").json()["engine"]
    assert [(m["id"], m["public_name"]) for m in view["models"]] == [("existing-upstream", "existing-chat"), ("real", "public")]
    saved = _edit(owner, "mapped", {"definition": "openai-compatible", "name": "Mapped, renamed",
                                    "models": view["models"], "values": {}})
    assert saved.status_code == 200, saved.text
    rows = {row["model_group"]: row for row in _record(gateway, "mapped")["config"]["models"]}
    assert rows["existing-chat"]["upstream_model"] == "existing-upstream" and rows["existing-chat"]["routing_hint"] == "keep-me"
    assert rows["public"]["upstream_model"] == "real" and rows["public"]["routing_hint"] == "keep-slot"


def test_checking_an_engine_where_it_already_is_ignores_others_at_that_address(gateway, fake_upstreams):
    """Two records may share a server; Check again on one must not say "Already added"."""
    owner, *_ = owner_and_admin(gateway)
    fake = _chat_server(fake_upstreams)
    registry = _registry(gateway)
    for sid in ("twin-a", "twin-b"):
        registry.setdefault("services", {})[sid] = service_registry.service_from_backend_config(sid, {
            "name": sid, "host": "chat.fk.test", "port": 80, "base_path": "/v1", "protocol": "openai-compatible",
            "capabilities": ["chat"]}, source="ui")
    _put_registry(gateway, registry)
    again = owner.post("/admin/api/engines/check", headers=csrf_for(owner), json={
        "definition": "openai-compatible", "service_id": "twin-a", "values": {"address": f"{fake.base_url}/v1"}})
    assert again.status_code == 200, again.text
    assert all(f["code"] != "dup" for f in again.json()["check"]["findings"])
    assert again.json()["check"]["models"], "the check reached the server"
    moved = owner.post("/admin/api/engines/check", headers=csrf_for(owner), json={
        "definition": "openai-compatible", "values": {"address": f"{fake.base_url}/v1"}})
    assert moved.json()["check"]["findings"][0]["code"] == "dup", "a new engine at that address is still a duplicate"


def test_checking_an_engine_that_azizam_starts_says_it_is_off_not_how_to_set_it_up(gateway, monkeypatch):
    owner, *_ = owner_and_admin(gateway)
    run_check = engine_admin.run_check

    async def nobody_answers(method, url, **_kwargs):
        return engine_check.Answer(method, url, transport="refused")

    monkeypatch.setattr(engine_admin, "run_check", lambda *a, **kw: run_check(*a, **{**kw, "fetch": nobody_answers}))
    registry = _registry(gateway)
    for sid in ("own", "elsewhere"):
        registry.setdefault("services", {})[sid] = service_registry.service_from_backend_config(sid, {
            "name": sid, "host": "own.fk.test", "port": 80, "base_path": "/v1", "protocol": "openai-compatible",
            "capabilities": ["chat"]}, source="ui")
    registry["services"]["own"]["process"] = {"driver": "process", "start": ["server"], "port": {"fixed": 80}}
    _put_registry(gateway, registry)

    def said(sid):
        answer = owner.post("/admin/api/engines/check", headers=csrf_for(owner), json={
            "definition": "openai-compatible", "service_id": sid, "values": {"address": "http://own.fk.test/v1"}})
        assert answer.status_code == 200, answer.text
        [finding] = [f for f in answer.json()["check"]["findings"] if f["code"] == "down"]
        return finding

    assert said("own")["title"] == "This engine isn’t running" and "set its start command" not in said("own")["fix"]
    assert said("elsewhere")["title"] == "Server not reachable"


def _probe_route_app(monkeypatch, *, action=None, concurrent=None, per_minute=None):
    """Real handlers, inert probe service and a fixed clock: no upstream or DNS calls."""
    for name, value in (("AZIZAM_ENGINE_CHECK_MAX_CONCURRENT", concurrent),
                        ("AZIZAM_ENGINE_CHECKS_PER_MINUTE", per_minute)):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, str(value))
    limiter_type = engine_admin._EngineProbeLimiter
    monkeypatch.setattr(engine_admin, "_EngineProbeLimiter",
                        lambda **limits: limiter_type(**limits, clock=lambda: 1000.0))
    calls = []

    def guard(request):
        actor = request.headers.get("x-test-actor")
        if not actor:
            return JSONResponse(status_code=401, content={"error": {"code": "unauthorized"}})
        return SimpleNamespace(actor_kind=request.headers.get("x-test-kind", "user"), actor_id=actor)

    async def read_json(request):
        try:
            return await request.json()
        except ValueError:
            raise engine_check.DraftError("The request must be JSON.", field="values") from None

    async def probe(ctx, body):
        calls.append((ctx.actor_kind, ctx.actor_id, body))
        return await action(ctx, body) if action else {"ok": True}

    app = FastAPI()
    router = APIRouter(prefix="/admin/api")
    engine_admin.register_engine_routes(
        router, service=SimpleNamespace(check=probe, test=probe), guard=guard, read_json=read_json,
    )
    app.include_router(router)
    return app, calls


def _probe_client(app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver")


def _assert_probe_limited(response, *, retry_after=None):
    assert response.status_code == 429, response.text
    assert set(response.json()) == {"error"}
    assert response.json()["error"]["code"] == "engine_probe_rate_limited"
    assert response.json()["error"]["message"]
    assert int(response.headers["Retry-After"]) >= 1
    if retry_after is not None:
        assert response.headers["Retry-After"] == str(retry_after)


def test_check_and_draft_test_share_thirty_starts_per_caller(monkeypatch):
    app, calls = _probe_route_app(monkeypatch)

    async def exercise():
        async with _probe_client(app) as client:
            # Guard refusals cannot consume the authenticated caller's budget.
            assert (await client.post("/admin/api/engines/check", json={})).status_code == 401
            for index in range(30):
                endpoint = ("check", "test")[index % 2]
                response = await client.post(f"/admin/api/engines/{endpoint}", json={"index": index},
                                             headers={"x-test-actor": "alice"})
                assert response.status_code == 200, response.text
            for endpoint in ("check", "test"):
                _assert_probe_limited(await client.post(f"/admin/api/engines/{endpoint}", json={},
                                                       headers={"x-test-actor": "alice"}), retry_after=60)
            # Neither another user nor another actor kind shares Alice's budget.
            for headers in ({"x-test-actor": "bob"}, {"x-test-actor": "alice", "x-test-kind": "service_account"}):
                assert (await client.post("/admin/api/engines/test", json={}, headers=headers)).status_code == 200
        assert len(calls) == 32, "refused requests must not invoke the probe"

    asyncio.run(exercise())


@pytest.mark.parametrize("first, second", [("check", "test"), ("test", "check")])
def test_probe_routes_share_two_slots_and_release_on_cancellation(monkeypatch, first, second):
    async def exercise():
        started, release = asyncio.Queue(), asyncio.Event()

        async def action(ctx, body):
            if body.get("hold"):
                await started.put(body["hold"])
                await release.wait()
            return {"ok": True}

        app, calls = _probe_route_app(monkeypatch, action=action)
        async with _probe_client(app) as client:
            headers = {"x-test-actor": "alice"}
            tasks = [asyncio.create_task(client.post(f"/admin/api/engines/{endpoint}",
                                                    json={"hold": index + 1}, headers=headers))
                     for index, endpoint in enumerate((first, second))]
            try:
                assert {await asyncio.wait_for(started.get(), 5) for _ in tasks} == {1, 2}
                for endpoint in ("check", "test"):
                    _assert_probe_limited(await client.post(f"/admin/api/engines/{endpoint}", json={},
                                                           headers=headers), retry_after=1)
                assert len(calls) == 2
                assert (await client.post("/admin/api/engines/check", json={},
                                          headers={"x-test-actor": "bob"})).status_code == 200
                tasks[0].cancel()
                with pytest.raises(asyncio.CancelledError):
                    await tasks[0]
                assert (await client.post(f"/admin/api/engines/{first}", json={}, headers=headers)).status_code == 200
                assert not tasks[1].done(), "cancelling one check must not cancel its sibling"
            finally:
                release.set()
                await asyncio.gather(*tasks, return_exceptions=True)
            assert tasks[1].result().status_code == 200
            assert (await client.post(f"/admin/api/engines/{second}", json={}, headers=headers)).status_code == 200

    asyncio.run(exercise())


def test_probe_route_limits_are_configurable_and_rejections_do_not_count(monkeypatch):
    async def exercise():
        started, release = asyncio.Event(), asyncio.Event()

        async def action(ctx, body):
            if body.get("hold"):
                started.set()
                await release.wait()
            return {"ok": True}

        app, calls = _probe_route_app(monkeypatch, action=action, concurrent=1, per_minute=2)
        async with _probe_client(app) as client:
            headers = {"x-test-actor": "alice"}
            first = asyncio.create_task(client.post("/admin/api/engines/check", json={"hold": True}, headers=headers))
            try:
                await asyncio.wait_for(started.wait(), 5)
                _assert_probe_limited(await client.post("/admin/api/engines/test", json={}, headers=headers),
                                      retry_after=1)
            finally:
                release.set()
                await first
            assert (await client.post("/admin/api/engines/test", json={}, headers=headers)).status_code == 200
            _assert_probe_limited(await client.post("/admin/api/engines/check", json={}, headers=headers),
                                  retry_after=60)
        assert len(calls) == 2

    asyncio.run(exercise())


@pytest.mark.parametrize("failure", ["route", "draft", "permission", "unexpected", "body"])
def test_probe_slot_is_released_when_request_fails(monkeypatch, failure):
    async def action(ctx, body):
        if body.get("fail"):
            if failure == "route":
                raise engine_admin.EngineRouteError(422, "test_failure", "Probe refused.")
            if failure == "draft":
                raise engine_check.DraftError("Invalid draft.", field="values")
            if failure == "permission":
                raise PermissionError("Owner required.")
            raise RuntimeError("Unexpected probe failure.")
        return {"ok": True}

    app, _ = _probe_route_app(monkeypatch, action=action, concurrent=1)

    async def exercise():
        async with _probe_client(app) as client:
            headers = {"x-test-actor": "alice"}
            if failure == "unexpected":
                with pytest.raises(RuntimeError, match="Unexpected probe failure"):
                    await client.post("/admin/api/engines/test", json={"fail": True}, headers=headers)
            else:
                kwargs = {"content": "{"} if failure == "body" else {"json": {"fail": True}}
                response = await client.post("/admin/api/engines/test", headers=headers, **kwargs)
                assert response.status_code == {"route": 422, "draft": 400, "permission": 403, "body": 400}[failure]
            assert (await client.post("/admin/api/engines/check", json={}, headers=headers)).status_code == 200

    asyncio.run(exercise())


def test_probe_limit_uses_a_rolling_minute_and_cleans_expired_callers():
    now = [100.0]
    limiter = engine_admin._EngineProbeLimiter(max_concurrent=2, per_minute=2, clock=lambda: now[0])
    alice = SimpleNamespace(actor_kind="user", actor_id="alice")
    bob = SimpleNamespace(actor_kind="user", actor_id="bob")
    with limiter.slot(alice), limiter.slot(bob):
        pass
    now[0] = 110.0
    with limiter.slot(alice):
        pass
    now[0] = 159.1
    with pytest.raises(engine_admin.EngineRouteError) as refused:
        with limiter.slot(alice):
            pytest.fail("A rolling minute still includes both starts.")
    response = refused.value.as_response()
    assert response.status_code == 429
    assert response.headers["Retry-After"] == "1"
    now[0] = 160.0
    with limiter.slot(alice):
        pass
    assert ("user", "bob") not in limiter._starts
    assert list(limiter._starts[("user", "alice")]) == [110.0, 160.0]
    assert not limiter._active
    now[0] = 169.1
    with pytest.raises(engine_admin.EngineRouteError):
        with limiter.slot(alice):
            pytest.fail("Expiry of one start must not reset the whole minute.")
    now[0] = 170.0
    with limiter.slot(alice):
        pass


@pytest.mark.parametrize("invalid", ["0", "-1", "not-a-number", "1.5"])
def test_invalid_probe_limit_configuration_keeps_safe_defaults(monkeypatch, invalid):
    for name, default in (("AZIZAM_ENGINE_CHECK_MAX_CONCURRENT", 2), ("AZIZAM_ENGINE_CHECKS_PER_MINUTE", 30)):
        monkeypatch.setenv(name, invalid)
        assert positive_int_env(name, default) == default


@pytest.mark.parametrize("service_id,definition,base_alias", [
    ("workshop", "openai-compatible", None), ("second-engine", "own-model-list", None),
    ("base-alias", "openai-compatible", "base_url"),
    ("api-alias", "openai-compatible", "api_base"),
    ("default-alias", "openai-compatible", "default_base_url"),
])
def test_admin_api_hop_connection_edit_reaches_fake_upstream(gateway, fake_upstreams, monkeypatch, service_id, definition, base_alias):
    """An owner edit drives the final HTTP hop, including its real client timeout."""
    from unittest.mock import AsyncMock
    import proxy

    owner, *_ = owner_and_admin(gateway)
    old = _silent(fake_upstreams, "old-hop.fk.test")
    request_path = "/provider/v1/chat/completions" if definition == "openai-compatible" else "/v1/chat/completions"
    upstream = fake_upstreams.asgi(scenario_from_data({
        "protocol": "openai-compatible", "name": "edited-hop",
        "provenance": {"source": "hand-written", "reference": "ENGINE_CONTRACT section 9: edits drive the effective request"},
        "exchanges": [{"id": "chat", "match": {
            "method": "POST", "path": request_path,
            "headers": {"x-workspace": "new-value", "authorization": f"Bearer {KEY}" if base_alias else {"$absent": True}, "cookie": {"$absent": True}},
            "json": {"model": "new-upstream"},
        }, "response": {"status": 200, "json": {"choices": [{"message": {"content": "edited"}}]}}}],
    }), host="new-hop.fk.test")
    registry = _registry(gateway)
    registry["services"][service_id] = service_registry.service_from_backend_config(service_id, {
        "name": "Hop engine", "host": "old-hop.fk.test", "port": 80, "base_path": "/v1",
        "address": f"{old.base_url}/v1", "protocol": "openai-compatible", "gateway_lifecycle": True,
        "definition": definition,
        "capabilities": ["chat", "openai"], "timeout": 600,
        "models": [{"id": "offering", "model_group": "hop-chat", "upstream_model": "old-upstream"}],
        "lifecycle": {"driver": "process", "driver_config": {"start": ["server"], "port": {"fixed": 1234}}},
    }, source="ui")
    service = registry["services"][service_id]
    if base_alias:
        service["config"][base_alias] = f"{old.base_url}/v1"
        service["config"].update(api_key_ref="OLD_HOP_TEST_KEY", credential_origin=engine_check.origin_of(old.base_url))
    service["process"] = service_registry._v2_process(service.pop("lifecycle"))
    service["config"].pop("lifecycle", None)
    _put_registry(gateway, registry)
    before = _record(gateway, service_id)
    saved = _edit(owner, service_id, {
        "definition": definition, "disabled": True,
        "values": {"address": f"{upstream.base_url}/provider" if definition == "openai-compatible" else upstream.base_url,
                   **({"path_prefix": "/v1"} if definition == "openai-compatible" else {}), "reply_timeout_s": 37,
                   **({"api_key": KEY, "api_key_env": ""} if base_alias else {}),
                   "headers": [{"name": "X-Workspace", "value": "new-value"}]},
        "models": [{"id": "new-upstream", "public_name": "hop-chat"}],
    })
    assert saved.status_code == 200, saved.text
    after = _record(gateway, service_id)
    assert after["process"] == before["process"]
    assert after["config"]["models"][0]["id"] == "offering"
    if base_alias:
        assert "api_key_ref" not in after["config"], "the replaced legacy key must not override the new stored key"
    rejected = _edit(owner, service_id, {"definition": definition, "disabled": True,
                                       "values": {"lifecycle_mode": "managed", "lifecycle_start": "another command"}})
    assert rejected.status_code == 400, rejected.text
    assert _record(gateway, service_id)["process"] == before["process"]
    assert _edit(owner, service_id, {"enabled": True}).status_code == 200
    view = owner.get(f"/admin/api/engines/{service_id}").json()["engine"]
    assert view["request_path"]["mode"] == "gateway_lifecycle"
    assert engine_check.comparable_address(view["request_path"]["url"]) == engine_check.comparable_address(f"{upstream.base_url}{request_path}")
    assert view["v2"]["offerings"][0]["id"] == "offering"
    assert view["lifecycle_editable"] is False
    monkeypatch.setenv("AZIZAM_INTERNAL_LITELLM_KEY", "internal-test-key")
    monkeypatch.setattr(proxy, "_service_availability_response", lambda *a, **kw: None)
    monkeypatch.setattr(proxy, "_ensure_target_leased", AsyncMock(return_value=(True, None)))
    clients = fake_upstreams.track_clients(proxy)
    response = owner.post(f"/internal/litellm/local/{service_id}/v1/chat/completions",
                          headers={"Authorization": "Bearer internal-test-key", "X-Workspace": "untrusted"},
                          json={"model": "new-upstream", "messages": [{"role": "user", "content": "hi"}]})
    assert response.status_code == 200, response.text
    assert response.json()["choices"][0]["message"]["content"] == "edited"
    assert clients[-1].timeout.read == 37
    assert len(upstream.requests) == 1
    assert old.requests == []
    registry = _registry(gateway)
    registry["services"][service_id]["config"].update(
        api_key_env="MISSING_HOP_TEST_KEY", credential_origin=engine_check.origin_of(upstream.base_url),
    )
    _put_registry(gateway, registry)
    monkeypatch.delenv("MISSING_HOP_TEST_KEY", raising=False)
    refused = owner.post(f"/internal/litellm/local/{service_id}/v1/chat/completions",
                         headers={"Authorization": "Bearer internal-test-key"},
                         json={"model": "new-upstream", "messages": []})
    assert refused.status_code == 503, refused.text
    assert refused.json()["error"]["code"] == "engine_credential_unavailable"
    assert len(upstream.requests) == 1


@pytest.mark.parametrize("administrator", [False, True])
@pytest.mark.parametrize("definition", ["openai-compatible", "own-model-list"])
def test_metadata_save_preserves_the_connection_and_process(gateway, fake_upstreams, administrator, definition):
    owner, _, _, admin = owner_and_admin(gateway)
    fake = _silent(fake_upstreams, "metadata-path.fk.test")
    assert _create(owner, {"definition": definition, "name": "metadata-path", "disabled": True,
                           "values": {"address": fake.base_url}}).status_code == 201
    registry = _registry(gateway)
    registry["services"]["metadata-path"]["config"].update(
        base_path="/custom/v1", api_base=f"{fake.base_url}/custom/v1",
    )
    _put_registry(gateway, registry)
    before = _record(gateway, "metadata-path")
    result = _edit(admin if administrator else owner, "metadata-path", {"name": "Renamed", "note": "Updated"})
    assert result.status_code == 200, result.text
    after = _record(gateway, "metadata-path")
    assert after["name"] == "Renamed"
    assert after["config"]["note"] == "Updated"
    assert after["config"]["base_path"] == before["config"]["base_path"]
    assert after["config"]["api_base"] == before["config"]["api_base"]
    assert after["process"] == before["process"]


@pytest.mark.parametrize("field,value", [
    ("native_passthrough", True), ("litellm_provider", "other"),
    ("provider_adapter", "other"), ("gateway_lifecycle_base_url", ""),
    ("capabilities", ["chat", "openai"]),
])
def test_administrator_cannot_change_other_routing_fields(gateway, fake_upstreams, field, value):
    owner, _, _, admin = owner_and_admin(gateway)
    fake = _silent(fake_upstreams, "guard-routing.fk.test")
    assert _create(owner, {"definition": "openai-compatible", "name": "guard-routing", "disabled": True,
                           "values": {"address": fake.base_url}}).status_code == 201
    registry = _registry(gateway)
    registry["services"]["guard-routing"]["config"]["gateway_lifecycle_base_url"] = "http://internal.invalid/local"
    _put_registry(gateway, registry)
    before = _record(gateway, "guard-routing")
    result = _edit(admin, "guard-routing", {field: value})
    assert result.status_code == 403, result.text
    assert _record(gateway, "guard-routing") == before


@pytest.mark.parametrize("body", [
    {"values": {"reply_timeout_s": 12}},
    {"values": {"headers": [{"name": "X-Workspace", "value": "changed"}]}},
    {"models": [{"id": "new", "public_name": "new"}], "values": {}},
])
def test_administrator_cannot_change_existing_owner_engine_fields(gateway, fake_upstreams, body):
    owner, _, _, admin = owner_and_admin(gateway)
    fake = _silent(fake_upstreams, "owner-fields.fk.test")
    created = _create(owner, {"definition": "openai-compatible", "name": "owned", "disabled": True,
                              "values": {"address": f"{fake.base_url}/v1"}})
    assert created.status_code == 201, created.text
    before = _record(gateway, "owned")
    changed = _edit(admin, "owned", {"definition": "openai-compatible", "disabled": True, **body})
    assert changed.status_code == 403, changed.text
    assert _record(gateway, "owned") == before


@pytest.mark.parametrize("field", ["process", "mapping-offerings"])
def test_owner_fields_cannot_be_changed_through_registry_replacement(gateway, fake_upstreams, field):
    owner, _, _, admin = owner_and_admin(gateway)
    _silent(fake_upstreams, "legacy-owner-fields.fk.test")
    assert _create(owner, {"definition": "openai-compatible", "name": "legacy-owner-fields", "disabled": True,
                           "values": {"address": "http://legacy-owner-fields.fk.test/v1"}}).status_code == 201
    registry = _registry(gateway)
    if field == "mapping-offerings":
        registry["services"]["legacy-owner-fields"]["config"]["models"] = {"old": {"upstream_model": "old"}}
        _put_registry(gateway, registry)
        registry["services"]["legacy-owner-fields"]["config"]["models"] = {"new": {"upstream_model": "new"}}
    else:
        registry["services"]["legacy-owner-fields"]["process"]["ready_timeout_s"] = 91
    before = _record(gateway, "legacy-owner-fields")
    response = admin.put("/admin/api/operator/service-registry", headers=_write_headers(admin), json=registry)
    assert response.status_code == 403, response.text
    assert _record(gateway, "legacy-owner-fields") == before


def test_legacy_host_edit_updates_the_effective_page_address(gateway, fake_upstreams):
    owner, *_ = owner_and_admin(gateway)
    _silent(fake_upstreams, "before-legacy-edit.fk.test")
    assert _create(owner, {"definition": "openai-compatible", "name": "legacy-address", "disabled": True,
                           "capabilities": ["chat"],
                           "values": {"address": "http://before-legacy-edit.fk.test/v1"}}).status_code == 201
    changed = _edit(owner, "legacy-address", {"host": "after-legacy-edit.fk.test"})
    assert changed.status_code == 200, changed.text
    view = owner.get("/admin/api/engines/legacy-address").json()["engine"]
    assert view["values"]["address"] == "http://after-legacy-edit.fk.test:80/v1"
    assert view["v2"]["connection"]["address"] == view["values"]["address"]
    assert view["request_path"]["url"] == "http://after-legacy-edit.fk.test:80/v1/chat/completions"


@pytest.mark.parametrize("administrator", [False, True])
def test_page_masks_environment_values_and_ignored_credential_headers(gateway, fake_upstreams, administrator):
    owner, _, _, admin = owner_and_admin(gateway)
    fake = _silent(fake_upstreams, "masked-process.fk.test")
    assert _create(owner, {"definition": "openai-compatible", "name": "masked-process", "disabled": True,
                           "values": {"address": fake.base_url}}).status_code == 201
    registry = _registry(gateway)
    record = registry["services"]["masked-process"]
    record["process"] = {"driver": "process", "start": ["server"], "env": {"WORKSPACE": "test-private-env-value"}}
    record["config"]["offerings"] = [{"id": "profile", "kind": "model", "start_profile": {
        "env": {"PROFILE_KEY": "test-private-profile-value"}}}]
    record["config"]["headers"] = [{"name": "Authorization", "value": "test-private-header-value"},
                                      {"name": "X-Client", "value": "test-explicit-secret-header-value", "secret": True},
                                      {"name": "X-Workspace", "value": "public-value"}]
    _put_registry(gateway, registry)
    response = (admin if administrator else owner).get("/admin/api/engines/masked-process")
    assert response.status_code == 200
    assert "test-private-env-value" not in response.text
    assert "test-private-profile-value" not in response.text
    assert "test-private-header-value" not in response.text
    assert "test-explicit-secret-header-value" not in response.text
    view = response.json()["engine"]
    assert view["v2"]["process"]["env"] == {"WORKSPACE": {"configured": False, "legacy": True}}
    assert view["values"]["headers"] == [
        {"name": "Authorization", "configured": False, "legacy": True},
        {"name": "X-Client", "configured": False, "legacy": True},
        {"name": "X-Workspace", "configured": False, "legacy": True},
    ]
    assert view["ignored_headers"] == []



@pytest.mark.parametrize("location", ["record", "config"])
def test_declared_switch_and_workflow_offerings_reach_the_page(gateway, fake_upstreams, location):
    owner, *_ = owner_and_admin(gateway)
    fake = _silent(fake_upstreams, "declared-offerings.fk.test")
    assert _create(owner, {"definition": "openai-compatible", "name": "declared-offerings", "disabled": True,
                           "values": {"address": fake.base_url}}).status_code == 201
    declared = [
        {"id": "switch-offering", "kind": "model", "upstream": "selected-model",
         "selection": {"mode": "switch", "switch": {"call": "load", "observe_selected": "selected"}}},
        {"id": "workflow-offering", "kind": "workflow", "selection": {"mode": "whole_graph"},
         "inputs": {"prompt": {"type": "string"}}},
    ]
    registry = _registry(gateway)
    record = registry["services"]["declared-offerings"]
    holder = record if location == "record" else record["config"]
    holder["offerings"] = declared
    _put_registry(gateway, registry)
    view = owner.get("/admin/api/engines/declared-offerings").json()["engine"]
    assert view["v2"]["offerings"] == declared
    assert view["can_edit_offerings"] is False
    assert view["offering_edit_reason"] == ("These models or workflows have selection settings this form cannot safely edit. "
                                             "Their saved settings are shown below.")
    saved = _edit(owner, "declared-offerings", {"definition": "openai-compatible", "disabled": True,
                                               "values": {"reply_timeout_s": 37}})
    assert saved.status_code == 200, saved.text
    assert owner.get("/admin/api/engines/declared-offerings").json()["engine"]["v2"]["offerings"] == declared
    refused = _edit(owner, "declared-offerings", {"definition": "openai-compatible", "disabled": True, "models": []})
    assert refused.status_code == 400, refused.text


def _hop_engine(gateway, fakes, service_id="hop", **config):
    _silent(fakes, f"{service_id}.fk.test")
    registry = _registry(gateway)
    registry.setdefault("services", {})[service_id] = service_registry.service_from_backend_config(service_id, {
        "name": "Hop", "host": f"{service_id}.fk.test", "port": 80, "base_path": "/v1", "protocol": "openai-compatible",
        "capabilities": ["chat"], "gateway_lifecycle": True, **config}, source="ui")
    _put_registry(gateway, registry)


def test_the_owner_sets_how_many_chats_run_at_once_and_another_save_keeps_it(gateway, fake_upstreams):
    owner, _, _, admin = owner_and_admin(gateway)
    _hop_engine(gateway, fake_upstreams)

    def save(client, **values):
        return _edit(client, "hop", {"definition": "openai-compatible", "disabled": True, "values": values})

    def shown():
        return owner.get("/admin/api/engines/hop").json()["engine"]["values"]["concurrency_limit"]

    assert shown() == 1 and "concurrency_limit" not in _record(gateway, "hop")["config"]
    assert save(owner, concurrency_limit=2).status_code == 200
    assert shown() == 2 and _record(gateway, "hop")["config"]["concurrency_limit"] == 2
    assert save(owner, reply_timeout_s=37).status_code == 200
    assert shown() == 2
    for wrong in (0, 65, 1.5, "two", True):
        refused = save(owner, concurrency_limit=wrong)
        assert refused.status_code == 400, refused.text
        assert refused.json()["error"]["message"] == "Chats at once must be a whole number from 1 to 64."
    assert save(admin, concurrency_limit=3).status_code == 403
    assert shown() == 2
    assert save(owner, concurrency_limit=1).status_code == 200
    assert shown() == 1 and "concurrency_limit" not in _record(gateway, "hop")["config"]


def test_the_number_of_chats_at_once_is_refused_where_the_gateway_would_not_use_it(gateway, fake_upstreams):
    owner, *_ = owner_and_admin(gateway)
    fake = _silent(fake_upstreams, "direct.fk.test")
    body = {"definition": "openai-compatible", "name": "direct", "disabled": True}
    refused = _create(owner, {**body, "values": {"address": f"{fake.base_url}/v1", "concurrency_limit": 2}})
    assert refused.status_code == 400 and "does not count the chats" in refused.json()["error"]["message"]
    assert _create(owner, {**body, "values": {"address": f"{fake.base_url}/v1", "concurrency_limit": 1}}).status_code == 201
    refused = _edit(owner, "direct", {**body, "values": {"concurrency_limit": 2}})
    assert refused.status_code == 400 and "does not count the chats" in refused.json()["error"]["message"]


# -- readiness: the wizard verifies the route the request path waits on ------------------------------------------------

def _chat_through_gateway(gateway, owner, owner_id, fake_upstreams, model):
    """A chat request through /openai/v1 with the model router a stand-in over the registry the wizard wrote."""
    from tests.support.router_sidecar import router_sidecar

    registry = _registry(gateway)
    registry["services"]["litellm"] = {"id": "litellm", "kind": "llm-substrate", "enabled": True, "capabilities": ["llm.execution"],
                                       "config": {"base_url": "http://router.fk.test", "api_key_env": "FK_LITELLM_MASTER_KEY"}}
    _put_registry(gateway, registry)
    fake_upstreams.router.add("router.fk.test", router_sidecar(lambda: _registry(gateway)))
    from gateway.runtime_auth import hash_api_key

    app = admin_store.create_app("Chat app", kind="service", owner_user_id=owner_id, access_plan="person", path=gateway.path)
    key = "opk_readiness_fixture_key"
    admin_store.create_credential_hash(subject_kind="app", subject_id=app["id"], app_id=app["id"], hash=hash_api_key(key),
                                       prefix=key[:16], created_by=owner_id, path=gateway.path)
    return owner.post("/openai/v1/chat/completions", headers={"authorization": f"Bearer {key}"},
                      json={"model": model, "messages": [{"role": "user", "content": "hi"}]})


def _wizard_added_engine_with_no_health_route(gateway, owner, fake_upstreams, monkeypatch):
    monkeypatch.setenv("FK_LITELLM_MASTER_KEY", "fk-master")
    reply = {"id": "c1", "object": "chat.completion", "created": 1, "model": "qwen3-32b-instruct-q4_k_m",
             "choices": [{"index": 0, "message": {"role": "assistant", "content": "OK"}, "finish_reason": "stop"}],
             "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}}
    # On a real port: the model router reaches an engine over a socket, as the gateway's own check does here.
    fake = fake_upstreams.loopback(load_scenario("engine-probe/no-health-route", token=TOKEN, chat_status=200, chat_reply=reply))
    created = _create(owner, {"definition": "openai-compatible", "name": "garage-gpu", "values": {"address": f"{fake.base_url}/v1"},
                              "capabilities": ["chat"], "acknowledge_warnings": True})
    assert created.status_code == 201, created.text
    return fake


def _set_health_endpoint(gateway, value):
    registry = _registry(gateway)
    config = registry["services"]["garage-gpu"]["config"]
    config.pop("health_endpoint", None)
    if value is not None:
        config["health_endpoint"] = value
    _put_registry(gateway, registry)
    import proxy

    proxy.reload_runtime_config()


def test_an_engine_with_no_health_route_that_the_wizard_verified_answers_chat(gateway, fake_upstreams, monkeypatch):
    owner, owner_id, *_ = owner_and_admin(gateway)
    fake = _wizard_added_engine_with_no_health_route(gateway, owner, fake_upstreams, monkeypatch)
    config = _record(gateway, "garage-gpu")["config"]
    # The check read the route the definition declares, and the record keeps it for the request path.
    assert config["health_endpoint"] == "/v1/models"
    assert config["engine_check"]["readiness"] == {"method": "GET", "path": "/v1/models", "ok": True}
    answered = _chat_through_gateway(gateway, owner, owner_id, fake_upstreams, "qwen3-32b")
    assert answered.status_code == 200, answered.text
    assert answered.json()["choices"][0]["message"]["content"] == "OK"
    assert not fake.calls("health"), "the request path read /health although the record stores its readiness route"
    assert {request.path for request in fake.requests if request.method == "GET"} >= {"/v1/models"}


def test_an_older_record_with_no_stored_endpoint_falls_back_to_the_definitions_route_when_health_is_absent(gateway, fake_upstreams, monkeypatch):
    owner, owner_id, *_ = owner_and_admin(gateway)
    fake = _wizard_added_engine_with_no_health_route(gateway, owner, fake_upstreams, monkeypatch)
    _set_health_endpoint(gateway, None)
    answered = _chat_through_gateway(gateway, owner, owner_id, fake_upstreams, "qwen3-32b")
    assert answered.status_code == 200, answered.text
    assert len(fake.calls("health")) == 1, "the default /health was tried once and answered 404"
    second = owner.post("/openai/v1/chat/completions", headers=answered.request.headers and {"authorization": answered.request.headers["authorization"]},
                        json={"model": "qwen3-32b", "messages": [{"role": "user", "content": "again"}]})
    assert second.status_code == 200, second.text
    assert len(fake.calls("health")) == 2, "nothing is remembered: every check reads /health first"


def test_an_engine_that_does_not_answer_its_readiness_route_fails_naming_that_route_and_no_address(gateway, fake_upstreams, monkeypatch):
    owner, owner_id, *_ = owner_and_admin(gateway)
    _wizard_added_engine_with_no_health_route(gateway, owner, fake_upstreams, monkeypatch)
    _set_health_endpoint(gateway, "/openapi.json")  # an explicit endpoint wins over the definition's route (the engine answers it 404)
    answered = _chat_through_gateway(gateway, owner, owner_id, fake_upstreams, "qwen3-32b")
    assert answered.status_code == 503, answered.text
    error = answered.json()["error"]
    assert error["code"] == "backend_unavailable"
    assert "could not start" not in error["message"]
    assert "the engine did not answer its readiness check (GET /openapi.json)" in error["message"]
    assert "127.0.0.1" not in error["message"] and "http://" not in error["message"]
