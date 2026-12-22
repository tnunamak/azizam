"""Configured decision protocols reach the public dispatch and model catalog."""
import asyncio
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from gateway import admin_store
from gateway.admin_api import AdminContext
from gateway.admin_runtime import AdminSQLiteStore
from gateway.provider_admin import create_provider_admin_router
from tests.support.access import identity, plan_for

def test_custom_decision_provider_reaches_dispatch_and_discovery(monkeypatch):
    import proxy

    registry = {"services": {"custom-decider": {
        "id": "custom-decider", "kind": "provider", "enabled": True,
        "capabilities": ["typesafe-systemone"],
        "config": {
            "remote_provider": True, "provider_id": "custom-decider",
            "protocol": "typesafe-systemone", "base_url": "https://decider.test/v1",
            "api_key_env": "CUSTOM_DECIDER_TEST_KEY",
            "credential_origin": "https://decider.test",
            "models": [{"id": "custom-decider/selected"},
                       {"id": "stated", "max_state_tokens": 8192, "release_date": "2026-09-15"},
                       {"id": "custom-decider/disabled", "enabled": False}],
        },
    }}}
    access = identity(plan_for("decision-plan", paid=["custom-decider"]), app_id="synthetic-app").access
    auth = proxy.AuthContext(identity=identity(access, app_id="synthetic-app"))
    monkeypatch.setenv("CUSTOM_DECIDER_TEST_KEY", "synthetic-decision-key")
    monkeypatch.setattr(proxy, "ADMIN_STORE", SimpleNamespace(
        get_service_registry=lambda: registry,
        get_provider_admin_state=lambda: {"providers": {}},
    ))
    seen = []

    async def dispatch(_auth, _access, body, request_id, **context):
        seen.append((body["model"], request_id, context["registry"]))
        return "remote-dispatch"

    monkeypatch.setattr(proxy.decision_provider_execution, "systemone", dispatch)
    assert asyncio.run(proxy._dispatch_decision(
        auth, access, {"model": "custom-decider/selected"}, "req-custom",
    )) == "remote-dispatch"
    assert seen == [("custom-decider/selected", "req-custom", registry)]
    models = proxy._remote_decision_models(auth)
    assert [(model.id, model.backend, model.remote) for model in models] == [
        ("custom-decider/selected", "custom-decider", True),
        ("custom-decider/stated", "custom-decider", True),
    ]
    # A model shows the limit and date its record states. With none stated there is no limit, and an empty date, as the
    # published shape requires the field.
    silent, stated = (model.view() for model in models)
    assert "max_state_tokens" not in silent["capabilities"]["limits"] and silent["release_date"] == ""
    assert stated["capabilities"]["limits"]["max_state_tokens"] == 8192 and stated["release_date"] == "2026-09-15"
    assert "release_date" not in stated["capabilities"]


def test_a_price_edit_keeps_the_stated_limit_and_date(tmp_path, monkeypatch):
    db = tmp_path / "admin.db"
    monkeypatch.setattr(admin_store, "DB_PATH", db)
    store = AdminSQLiteStore(db)
    store.init_db()
    owner = AdminContext(subject="test-owner", roles=frozenset({"owner"}))
    app = FastAPI()
    app.include_router(create_provider_admin_router(store, auth=lambda _request: owner))
    client = TestClient(app)
    row = {"id": "test/decider", "upstream_model": "test/decider", "enabled": True,
           "price": {"input_usd_per_million_tokens": "3.00", "output_usd_per_million_tokens": "15.00"}}
    facts = {"max_state_tokens": 8192, "release_date": "2026-09-15"}
    created = client.post("/admin/api/providers", json={
        "preset_id": "openrouter", "provider_id": "cloud-test", "key_mode": "secret",
        "api_key": "synthetic-provider-key-4f2a", "models": [{**row, **facts}]})
    assert created.status_code == 201, created.json()

    def put(models):
        response = client.put("/admin/api/providers/cloud-test/models", json={"models": models})
        stored = store.get_service_registry()["services"]["cloud-test"]["config"]["models"]
        return response, {key: stored[0][key] for key in facts if key in stored[0]}

    response, kept = put([row])  # The Providers page sends no limit or date.
    assert response.status_code == 200 and kept == facts
    response, kept = put([{**row, "max_state_tokens": 0}])
    assert response.status_code == 400 and kept == facts
    response, kept = put([{**row, "max_state_tokens": None, "release_date": None}])
    assert response.status_code == 200 and kept == {}
