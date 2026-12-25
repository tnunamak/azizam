"""An owner's inline image workflow saves, publishes, reloads and serves its own graph.

The reload runs the gateway's own two steps (``proxy._publish_runtime_config``): ``proxy._load_gateway_workflow_registry``
(the bundled workflows under the stored ones, read from ``proxy.ADMIN_DB_PATH``, pointed here at the test's database)
and ``image_graph_roles.check_registry``. A reload that raises is the gateway refusing the change after it was saved: the API answers 500 ``registry_not_applied``.
"""
from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import proxy
from gateway import admin_store, image_graph_roles, registry_layers, service_registry
from gateway.admin_api import create_admin_router
from gateway.admin_runtime import AdminSQLiteStore
from gateway.definition_store import DefinitionStore
from gateway.workflow_registry_store import WorkflowRegistryStore
from tests.registry_test_helpers import write_legacy_registry_for_test, write_service_registry_for_test
from tests.test_workflow_owner_api import FACTS_BODY, OWNER, _real_snapshot, os_n

ROOT = Path(__file__).resolve().parents[1]
BINDING = "comfyui"  # every shipped image graph's binding key
WORKFLOW_ID = "image.generate.krea2-turbo"  # a stock image workflow
INTENT = "image.generate"
MODEL = "krea2-turbo"
OWNER_MODEL = "owner-krea"
OWNER_ID = f"{INTENT}.{OWNER_MODEL}"
KREA = "workflows/images/krea2-turbo.json"
STEPS_NODE = "7"  # the graph's sampler
PROCESSOR = "10"  # the graph's background-removal node, named by the release manifest


def _gateway_reload():
    """The reload's workflow registry; graph roles that do not describe their graph raise."""
    registry = proxy._load_gateway_workflow_registry(strict=True)
    image_graph_roles.check_registry(registry, proxy.DERIVED._GRAPH_BINDING)
    return registry


@pytest.fixture
def client(tmp_path, monkeypatch):
    db = tmp_path / "admin.db"
    admin_store.init_db(db)
    write_service_registry_for_test(service_registry.normalize_service_registry({}), path=db)
    monkeypatch.setattr(proxy, "ADMIN_DB_PATH", db)
    assert proxy.DERIVED._GRAPH_BINDING == BINDING
    _gateway_reload()  # the shipped release reloads cleanly before any owner edit
    registry = WorkflowRegistryStore(path=db, definitions=DefinitionStore(tmp_path / "jobs.db"),
                                     build_snapshot=_real_snapshot, config=dict, on_changed=_gateway_reload)
    app = FastAPI()
    app.include_router(create_admin_router(AdminSQLiteStore(db), auth=lambda _request: OWNER,
                                           workflow_registry=registry))
    test_client = TestClient(app, raise_server_exceptions=False)
    test_client.db = db
    return test_client


def _inline(client, graph, processor=PROCESSOR):
    """The stock contract over ``graph``, whose cut-out step is ``processor`` (None: the binding names none)."""
    contract = client.get(f"/admin/api/workflows/{WORKFLOW_ID}").json()["workflow"]["contract"]
    binding = {**contract["bindings"][BINDING], "workflow": {"inline": graph}}
    roles = binding.pop("graph_roles")
    if processor is not None:
        binding["graph_roles"] = {**roles, "background": {**roles["background"], "processor": processor}}
    return {**contract, "bindings": {**contract["bindings"], BINDING: binding}}


def _bundled_graph() -> dict:
    return json.loads((ROOT / KREA).read_text(encoding="utf-8"))


def _save_and_publish(client, graph, processor) -> None:
    contract = {**_inline(client, graph, processor), "id": OWNER_ID}
    saved = client.post("/admin/api/workflows", json={"contract": contract, "facts": FACTS_BODY})
    assert saved.status_code == 201, saved.json()
    before = os_n(client)
    published = client.post(f"/admin/api/workflows/{OWNER_ID}/publish", json={"published": True},
                            headers={"If-Match": before})
    assert published.status_code == 200, published.json()
    assert os_n(client) != before  # the publish advanced the serving revision


def _request_cutout(tmp_path, registry, configure_engine):
    from tests.support.s7_parity_images_rig import observe

    def setup(rig):
        configure_engine(rig)
        rig.monkeypatch.setattr(proxy, "GATEWAY_WORKFLOW_REGISTRY", registry)

    return observe(tmp_path, "/v1/images/generations", {"json_body": {
        "model": OWNER_MODEL, "prompt": "a red fox", "response_format": "b64_json",
        "background": "transparent"}}, setup, row=False)


def test_an_owner_inline_workflow_publishes_and_serves_its_own_cutout(client, tmp_path):
    from tests.support.s7_parity_images_facts import engine_bodies
    from tests.test_s7_parity_images import cutout_ok

    graph = _bundled_graph()
    graph[STEPS_NODE]["inputs"]["steps"] = 13
    processor = "11"
    graph[processor] = graph.pop(PROCESSOR)
    graph.pop("_meta")  # the binding alone names the step
    _save_and_publish(client, graph, processor)

    entry = client.get(f"/admin/api/workflows/{OWNER_ID}").json()["workflow"]
    assert entry["contract"]["bindings"][BINDING]["workflow"] == {"inline": graph}
    assert entry["published"] is True
    registry = _gateway_reload()
    obs = _request_cutout(tmp_path, registry, cutout_ok)

    assert obs.status == 200, (obs.body, obs.extra)
    assert obs.headers["x-image-background-removal"] == "true"
    submitted = [json.loads(body["text"])["prompt"] for body in engine_bodies(obs, "/prompt") if body.get("kind") == "json"]
    assert submitted, obs.engine
    prompt = submitted[0]
    assert prompt[STEPS_NODE]["inputs"]["steps"] == 13
    assert prompt["9"]["inputs"]["images"] == [processor, 0]
    assert prompt[processor]["inputs"]["image"] == graph["9"]["inputs"]["images"]


def test_an_owner_inline_workflow_without_cutout_metadata_reports_it_is_unsupported(client, tmp_path):
    from tests.support.s7_parity_images_facts import engine_bodies
    from tests.test_s7_parity_images import ok

    graph = _bundled_graph()
    graph.pop("_meta")
    _save_and_publish(client, graph, None)

    registry = _gateway_reload()
    obs = _request_cutout(tmp_path, registry, ok)

    assert obs.status == 200, (obs.body, obs.extra)
    assert obs.headers["x-image-background-removal"] == "false"
    assert obs.headers["x-image-background-removal-source"] == "workflow_unsupported"
    submitted = [json.loads(body["text"])["prompt"] for body in engine_bodies(obs, "/prompt") if body.get("kind") == "json"]
    assert submitted, obs.engine
    assert submitted[0]["9"]["inputs"]["images"] == graph["9"]["inputs"]["images"]


@pytest.mark.parametrize("marker", [{}, {"overrides": WORKFLOW_ID}], ids=["unmarked", "legacy-marker"])
def test_reload_serves_the_release_over_a_kept_legacy_inline_workflow(client, marker):
    release = _gateway_reload().get(WORKFLOW_ID).manifest
    graph = _bundled_graph()
    graph[STEPS_NODE]["inputs"]["steps"] = 13
    manifest = _inline(client, graph)
    write_legacy_registry_for_test({"workflows": {WORKFLOW_ID: {registry_layers.REPLACE_KEY: {
        "manifest": manifest, "source": "ui", "published": True, **marker,
    }}}}, path=client.db)
    stored = admin_store.get_service_registry_json_with_generation(path=client.db)

    registry = _gateway_reload()

    assert registry.get(WORKFLOW_ID).manifest == release
    assert admin_store.get_service_registry_json_with_generation(path=client.db) == stored


def _with_inline(registry, graph):
    """``registry`` with the stock record's graph replaced inline, bypassing the owner API's checks."""
    record = next(r for r in registry.records() if r.identity.id == WORKFLOW_ID)
    manifest = copy.deepcopy(record.manifest)
    manifest["bindings"][BINDING]["workflow"] = {"inline": graph}
    registry.add_manifest(manifest, source_path=record.source_path, replace=True, facts=record.facts)
    return registry


def test_an_invalid_inline_graph_is_refused_and_never_falls_back_to_the_bundled_file(client, monkeypatch):
    registry = _gateway_reload()
    monkeypatch.setattr(proxy, "GATEWAY_WORKFLOW_REGISTRY", _with_inline(registry, {"1": {"inputs": {}}}))

    assert proxy._load_graph_workflow_outcome(MODEL, INTENT) == (None, True)
    assert proxy.load_graph_workflow(MODEL, intent=INTENT) is None
    assert proxy.graph_workflow_refused(MODEL, intent=INTENT)


def test_an_inline_graph_is_found_by_its_record_not_by_a_file_name(client, monkeypatch):
    registry = _gateway_reload()
    graph = _bundled_graph()
    monkeypatch.setattr(proxy, "GATEWAY_WORKFLOW_REGISTRY", _with_inline(registry, graph))

    from gateway.workflow_run import plain
    assert plain(proxy._graph_workflow_artifact_for_model(MODEL, INTENT)[1].inline) == graph
    # The name fallback matches file stems; an inline graph has none, so a name no record owns finds nothing.
    assert proxy._graph_workflow_artifact_for_model("not-a-workflow") is None


def test_an_empty_inline_graph_is_refused_and_never_falls_back_to_the_bundled_file(client, monkeypatch):
    registry = _gateway_reload()
    monkeypatch.setattr(proxy, "GATEWAY_WORKFLOW_REGISTRY", _with_inline(registry, {}))

    assert proxy._load_graph_workflow_outcome(MODEL, INTENT) == (None, True)
