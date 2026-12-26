"""What an install offers, on Home and in GET /v1/models, for three installs: nothing connected, only chat, everything.

A kind of work no registered engine can do is not offered; the list says beside it what is missing. Only the registry
decides that. An engine that is stopped, busy, turned off, paused or not measured is still an engine of this install, so
nothing leaves the list while it restarts.
"""

from __future__ import annotations

import copy
import time
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

import proxy
from gateway import availability, home_api, model_presentation
from tests.registry_test_helpers import deployment_config, seed_registry_from_backends
from tests.support.gateway import _APP_KEY, use_admin_db

CHAT = {"small-chat": {
    "name": "Small chat", "host": "127.0.0.1", "port": 40999, "protocol": "openai-compatible", "base_path": "/v1",
    "capabilities": ["chat", "completions"], "models": [{"id": "tiny", "model_group": "tiny"}]}}
EVERYTHING = deployment_config()["backends"]
GRAPH = proxy.DERIVED._GRAPH_BINDING
FOLLOW_LOADED = {"current", "current-fast"}
GRAPH_KINDS = {"image", "video", "music", "sfx"}
NOT_CONNECTED = {"state": "unavailable", "reason": "engine_not_connected"}


class Install:
    def __init__(self, monkeypatch, tmp_path, backends):
        for name in ("config", "VIDEO_ALIASES", "AUDIO_ALIASES", "REGISTRY_APPLY_PROBLEM"):
            monkeypatch.setattr(proxy, name, getattr(proxy, name))
        path = use_admin_db(monkeypatch, tmp_path)
        if backends:
            seed_registry_from_backends(path, {"backends": copy.deepcopy(backends)})
        proxy.reload_runtime_config()
        self.snapshot = {"generated_at": int(time.time()), "backends": []}
        monkeypatch.setattr(proxy, "_cached_status_payload_for_availability", lambda: self.snapshot)
        monkeypatch.setattr(proxy, "_litellm_models_payload", AsyncMock(side_effect=lambda *_a, **_k: {
            "object": "list", "data": [{"id": "tiny", "object": "model", "created": 1, "owned_by": "x"}] if backends else []}))
        monkeypatch.setattr(proxy, "_model_list_served_declarations", AsyncMock(return_value=set()))
        monkeypatch.setattr(proxy, "_annotate_model_context_windows", AsyncMock())
        monkeypatch.setattr(proxy.receipt_store, "DB_PATH", tmp_path / "no-receipts.db")

    def health(self, **states):
        self.snapshot = {"generated_at": int(time.time()),
                         "backends": [{"service_id": key.replace("_", "-"), "status": value} for key, value in states.items()]}

    def models(self, query=""):
        response = TestClient(proxy.app).get("/v1/models" + query, headers={"authorization": f"Bearer {_APP_KEY['key']}"})
        assert response.status_code == 200, response.text
        return response.json()

    def ids(self):
        return {entry["id"] for entry in self.models()["data"]}

    def home(self):
        registry, base = proxy._gateway_catalog_base()
        rows = home_api._capability_rows(
            proxy._gateway_catalog_finish(registry, base, []), {}, proxy._workflow_availability_services(registry),
            proxy._gateway_aliases_provider(), proxy.GATEWAY_WORKFLOW_REGISTRY.records())
        return {row["capability"]: row for row in model_presentation.group_product_capabilities(rows)}


@pytest.fixture
def install(monkeypatch, tmp_path):
    return lambda backends: Install(monkeypatch, tmp_path, backends)


def workflow_names():
    """The names of the open workflows; one that needs its owner's setup first is never listed."""
    return {entry["id"] for entry in proxy._build_workflow_model_entries()
            if not proxy._closed_workflow_reason(entry["azizam_workflow_id"])}


def test_with_nothing_connected_the_list_is_empty_and_says_what_is_missing(install):
    listed = install({}).models()
    assert listed["data"] == []
    assert listed["azizam_needs_engine"]["models"] == sorted(workflow_names() | FOLLOW_LOADED)
    assert "Add engine" in listed["azizam_needs_engine"]["message"]


def test_with_only_chat_the_list_has_chat_and_no_picture_video_or_music_model(install):
    chat = install(CHAT)
    listed = chat.models()
    assert {entry["id"] for entry in listed["data"]} == {"tiny"} | FOLLOW_LOADED
    assert listed["azizam_needs_engine"]["models"] == sorted(workflow_names())
    home = chat.home()
    assert home["chat"]["reason_code"] != "engine_not_connected"
    assert {kind for kind, row in home.items() if row["reason_code"] == "engine_not_connected"} == GRAPH_KINDS
    assert all(home[kind]["available"] is False for kind in GRAPH_KINDS)
    # What was never connected is no fault: the summary speaks of chat alone.
    assert model_presentation.product_status_summary(list(home.values()))["counts"]["total"] == 1


def test_with_everything_connected_nothing_leaves_the_list(install):
    everything = install(EVERYTHING)
    listed = everything.models()
    assert workflow_names() | FOLLOW_LOADED <= {entry["id"] for entry in listed["data"]}
    assert "azizam_needs_engine" not in listed
    assert not [row for row in everything.home().values() if row["reason_code"] == "engine_not_connected"]


@pytest.mark.parametrize("state", ["up", "down", "stopped", "starting", "busy", "degraded", "unknown"])
def test_the_list_keeps_its_names_whatever_the_health_of_the_engine(install, state):
    everything = install(EVERYTHING)
    before = everything.ids()
    everything.health(**{GRAPH: state})
    assert everything.ids() == before
    everything.snapshot = {}  # just after a restart of the gateway: nothing is measured
    assert everything.ids() == before


def test_an_engine_the_owner_turned_off_is_still_an_engine_of_this_install(install):
    off = copy.deepcopy(EVERYTHING)
    off[GRAPH]["enabled"] = False
    listed = {entry["id"]: entry for entry in install(off).models()["data"]}
    assert workflow_names() <= set(listed)
    assert {listed[name]["azizam_availability"]["reason"] for name in workflow_names()} == {"service_disabled"}


def test_an_engine_under_any_id_serves_the_workflows_and_lends_them_its_health(install):
    renamed = {**CHAT, "studio-two": copy.deepcopy(EVERYTHING[GRAPH])}
    studio = install(renamed)
    studio.health(studio_two="up")
    listed = {entry["id"]: entry for entry in studio.models()["data"]}
    assert workflow_names() <= set(listed)
    assert {listed[name]["azizam_availability"]["state"] for name in workflow_names()} == {"available"}
    studio.health(studio_two="down")
    listed = {entry["id"]: entry for entry in studio.models()["data"]}
    assert {listed[name]["azizam_availability"]["reason"] for name in workflow_names()} == {"backend_unavailable"}
    assert not [row for row in studio.home().values() if row["reason_code"] == "engine_not_connected"]


def test_every_surface_gives_the_same_answer_for_one_workflow(install):
    install(CHAT)
    registry = proxy._workflow_availability_services(proxy.ADMIN_STORE.get_service_registry())
    records = {record.id: record for record in proxy.GATEWAY_WORKFLOW_REGISTRY.records()}
    for record in records.values():
        if GRAPH not in record.supported_backends:
            continue
        assert availability.needs_engine(record, registry, records)
        row = availability.workflow_availability(record, service_records=registry, evidence={}, records=records)
        assert (row["available"], row["reason_code"]) == (False, "engine_not_connected")


def test_a_workflow_built_on_one_without_an_engine_needs_one_too():
    from types import SimpleNamespace
    base = SimpleNamespace(id="base", supported_backends=["graph"], contract={})
    built = SimpleNamespace(id="built", supported_backends=["gateway"],
                            contract={"bindings": {"gateway": {"requires": {"workflows": ["base"]}}}})
    records = {"base": base, "built": built}
    assert availability.needs_engine(built, {"workflow_engines": {"graph": {"base": ""}}}, records)
    assert not availability.needs_engine(built, {"workflow_engines": {"graph": {"base": "studio"}}}, records)


def test_a_name_with_one_connected_alternative_keeps_that_alternatives_state(install):
    """An alias over two operations: one has no engine, the other's engine is down. The name stays, as down."""
    install(CHAT)
    names = sorted(workflow_names())
    entry = {"id": "both", "azizam_resolves_to": {"images": names[0], "chat": "tiny"}}
    records = proxy.ADMIN_STORE.get_service_registry()
    judged = proxy._model_entry_availability(
        entry, by_name={"tiny": ["small-chat"]}, workflows={r.id: r for r in proxy.GATEWAY_WORKFLOW_REGISTRY.records()},
        workflow_ids_by_model={e["id"]: e["azizam_workflow_id"] for e in proxy._build_workflow_model_entries()},
        service_records=proxy._workflow_availability_services(records), evidence={"small-chat": {"status": "down"}},
        snapshot_fresh=True)
    assert judged["reason"] == "backend_unavailable"
    entry["azizam_resolves_to"].pop("chat")
    assert proxy._annotate_model_availability([dict(entry)], only_available=False)[0]["azizam_availability"] == NOT_CONNECTED


@pytest.mark.parametrize("backends, titles", [({}, set()), (CHAT, {"Chat completion"})])
def test_the_example_commands_name_only_models_of_this_install(install, backends, titles):
    import firehose_render

    install(backends)
    rows = proxy._quick_test_rows()
    html = firehose_render._render_quick_test(rows)
    shipped = {row["title"] for row in firehose_render_examples()}
    assert {title for title in shipped if f"<summary>{title}</summary>" in html} == titles


def test_the_example_commands_know_the_workflows_of_a_full_install(install):
    install(EVERYTHING)
    assert workflow_names() & {row["id"] for row in proxy._quick_test_rows()}


def firehose_render_examples():
    from gateway.models_catalog import status_example_rows
    return status_example_rows()
