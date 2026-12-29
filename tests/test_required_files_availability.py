"""A workflow whose declared nodes or model files its engine does not list is not available: `required_file_missing`.

The judge is the owner's engine check (`workflow_requirements.judge_by_names`), by file name. The listing reads the
engine's node list from a kept copy (`gateway.engine_inventory`), never from the engine: these tests fill that copy
through its seam (`engine_inventory.store`) and no test here opens a connection.
"""

from __future__ import annotations

import asyncio
import copy
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import proxy  # noqa: E402
from gateway import availability, availability_reasons, engine_check, engine_inventory  # noqa: E402
from gateway.workflow_requirements import judge_by_names, validate_workflow_requirements  # noqa: E402

NOW = 1_700_000_000.0
ENGINE = "eng"
GRAPH_WORKFLOW = "image.generate.krea2-turbo"   # a shipped manifest; its own requires block is what is judged


def _plain_workflow(records, engine):
    """A shipped workflow on the same engine whose bindings declare no files or nodes. It is chosen from the manifests, so a
    manifest that gains a requires block never turns this control into a judged workflow."""
    for workflow_id in sorted(records):
        record = records[workflow_id]
        bindings = record.contract.get("bindings") or {}
        if engine in record.supported_backends and isinstance(bindings, dict) and bindings and not any(
                isinstance(spec, dict) and spec.get("requires") for spec in bindings.values()):
            return workflow_id
    raise AssertionError("no shipped workflow on the engine declares nothing")

REQUIRES = {
    "custom_nodes": ["NodeA"],
    "models": [
        {"role": "diffusion_model", "path": "unet/model-q8.gguf"},
        {"role": "vae", "path": "vae/vae.safetensors"},
    ],
}


def node_list(classes=("KSampler", "NodeA"), **combos: list[str]) -> dict:
    """A node list as an engine answers it: each node with its inputs; a combo input offers file names, never a folder."""
    body = {name: {"input": {"required": {}}} for name in classes}
    for index, (input_name, names) in enumerate(combos.items()):
        body[f"Loader{index}"] = {"input": {"required": {input_name: [list(names), {}]}}}
    return body


NODES_URL = "http://engine.invalid/nodes"


def kept(body: dict, *, fetched_at: float = NOW, url: str = NODES_URL) -> engine_inventory.NodeInventory:
    inventory = engine_inventory.from_node_list(body, fetched_at=fetched_at, url=url)
    assert inventory is not None
    return inventory


ALL_THERE = node_list(unet_name=["model-q8.gguf"], vae_name=["vae.safetensors"])


def record(requires: dict | None, *, backend: str = ENGINE, workflow_id: str = "wf"):
    contract = {"bindings": {backend: {"requires": requires}}} if requires is not None else {"bindings": {backend: {}}}
    return SimpleNamespace(id=workflow_id, contract=contract, supported_backends=[backend], manifest={})


@pytest.fixture(autouse=True)
def clean_cache():
    engine_inventory.reset()
    yield
    engine_inventory.reset()


# ----------------------------------------------------------------------------------------------- the judge, by name


def test_everything_present_lacks_nothing():
    assert availability.required_files_missing(REQUIRES, kept(ALL_THERE)) == []


def test_a_missing_node_is_named():
    body = node_list(classes=("KSampler",), unet_name=["model-q8.gguf"], vae_name=["vae.safetensors"])
    assert availability.required_files_missing(REQUIRES, kept(body)) == [{"kind": "custom_node", "name": "NodeA"}]


def test_a_missing_model_file_is_named_by_role_and_file():
    body = node_list(unet_name=["model-q8.gguf"], vae_name=["another.safetensors"])
    assert availability.required_files_missing(REQUIRES, kept(body)) == [{"kind": "model", "name": "vae:vae.safetensors"}]


@pytest.mark.parametrize("listed", [
    "model-q8.gguf",                  # the node list offers the bare file name, not the manifest's `unet/` folder
    "unet_gguf/model-q8.gguf",        # the engine's folder differs from the manifest's folder prefix
    "nested\\other\\model-q8.gguf",   # a name written the way a Windows install writes it
])
def test_a_file_listed_under_another_folder_still_counts_as_present(listed):
    body = node_list(unet_name=[listed], vae_name=["vae.safetensors"])
    assert availability.required_files_missing(REQUIRES, kept(body)) == []


def test_a_name_that_only_looks_alike_is_missing():
    body = node_list(unet_name=["model-q8.gguf.part", "x-model-q8.gguf"], vae_name=["vae.safetensors"])
    assert availability.required_files_missing(REQUIRES, kept(body)) == [{"kind": "model", "name": "diffusion_model:model-q8.gguf"}]


def test_a_pinned_hash_counts_as_present_by_name_and_absent_by_name_is_missing():
    # A list of names cannot check a hash (the engine check calls such a file "not confirmed"). The hash alone never marks
    # a workflow; a name the list does not offer still does.
    pinned = {"models": [{"role": "vae", "path": "vae/vae.safetensors", "sha256": "ab" * 32}]}
    assert availability.required_files_missing(pinned, kept(node_list(vae_name=["vae.safetensors"]))) == []
    assert availability.required_files_missing(pinned, kept(node_list(vae_name=["other.safetensors"]))) == [
        {"kind": "model", "name": "vae:vae.safetensors"}]
    # The engine check keeps its own, stricter words for the same file.
    offerings = engine_check.workflow_offerings(
        [{"id": "w", "bindings": {"b": {"requires": pinned}}}], "b", ["KSampler"], ["vae.safetensors"])
    assert offerings["unavailable"][0]["missing"][0]["reason"].startswith("matching model artifact with expected hash")


def test_a_pattern_requirement_matches_any_listed_name():
    requires = {"models": [{"role": "lora", "pattern": "*.lora.safetensors"}]}
    assert availability.required_files_missing(requires, kept(node_list(lora_name=["a/b.lora.safetensors"]))) == []
    assert availability.required_files_missing(requires, kept(node_list(lora_name=["b.safetensors"]))) == [
        {"kind": "model", "name": "lora:*.lora.safetensors"}]


def test_nothing_declared_and_unreadable_requirements_lack_nothing():
    inventory = kept(ALL_THERE)
    for requires in (None, {}, {"services": ["x"]}, {"models": [{"role": "vae"}]}, {"models": "not a list"}):
        assert availability.required_files_missing(requires, inventory) == []


def test_the_filtered_judge_agrees_with_the_unfiltered_judge():
    """`judge_by_names` keeps only the names that can satisfy a requirement; the verdict is the one the cross product gives."""
    names = ["a/one.bin", "two.bin", "deep/er/three.bin", "one.bin.bak", "four\\one.bin"]
    for requires in (
        {"models": [{"role": "r", "path": "x/one.bin"}, {"role": "s", "path": "three.bin"}, {"role": "t", "path": "nine.bin"}]},
        {"models": [{"role": "r", "path": "x/one.bin"}, {"role": "s", "pattern": "t*.bin"}]},
        {"custom_nodes": ["N"], "models": [{"role": "r", "path": "deep/er/three.bin"}]},
    ):
        names_clean = [n.replace("\\", "/") for n in names]
        roles = {m["role"] for m in requires.get("models", [])}
        full = {"node_classes": ["K"],
                "models": [{"role": r, "path": n, "name": n.rsplit("/", 1)[-1]} for r in sorted(roles) for n in names_clean]}
        expected = validate_workflow_requirements({"requires": requires}, full).missing
        assert judge_by_names(requires, ["K"], names_clean).missing == expected


# ------------------------------------------------------------------------------- the owner's workflow view


def lacking_row(**kw):
    return availability.workflow_availability(
        record(REQUIRES), service_records={"services": {ENGINE: {"enabled": True, "config": {}}}},
        evidence={ENGINE: {"status": "ok", "available": True, "observed_at_s": 900, "last_success_at_s": 900}}, **kw)


def test_the_owner_view_says_what_is_missing_beside_the_closed_code():
    body = node_list(classes=("KSampler",), unet_name=["model-q8.gguf"], vae_name=["vae.safetensors"])
    row = lacking_row(inventories={ENGINE: kept(body)})
    assert row["available"] is False
    assert row["reason_code"] == "required_file_missing"
    assert row["reason_code"] in availability_reasons.REASONS
    assert row["missing"] == [{"kind": "custom_node", "name": "NodeA"}]
    assert "NodeA" in row["reason"]
    assert row["last_healthy_at"] == 900


def test_the_owner_view_is_available_when_all_is_there():
    row = lacking_row(inventories={ENGINE: kept(ALL_THERE)})
    assert row["available"] is True and "reason_code" not in row and "missing" not in row


@pytest.mark.parametrize("inventories", [None, {}, {"another-engine": None}])
def test_the_owner_view_fails_open_without_a_list(inventories):
    body = node_list(classes=("KSampler",))
    assert lacking_row(inventories=inventories) == lacking_row()
    assert lacking_row(inventories={ENGINE: kept(body)})["available"] is False   # the same engine with a list is judged


def test_a_down_engine_keeps_its_own_reason_even_when_files_are_missing():
    body = node_list(classes=("KSampler",))
    down = availability.workflow_availability(
        record(REQUIRES), service_records={"services": {ENGINE: {"enabled": True, "name": "Engine", "config": {}}}},
        evidence={ENGINE: {"status": "down", "available": False, "observed_at_s": 900}},
        inventories={ENGINE: kept(body)})
    assert down["available"] is False
    assert "reason_code" not in down and "missing" not in down
    assert down["reason"] == "Engine is down."


def test_a_workflow_that_can_run_on_two_engines_is_lacking_only_when_both_lack():
    two = SimpleNamespace(id="wf", supported_backends=["a", "b"], manifest={}, contract={"bindings": {
        "a": {"requires": REQUIRES}, "b": {"service": "b-service", "requires": REQUIRES}}})
    services = {"services": {sid: {"enabled": True, "config": {}} for sid in ("a", "b-service")}}
    evidence = {sid: {"status": "ok", "available": True, "observed_at_s": 900} for sid in ("a", "b-service")}
    lacks = kept(node_list(classes=("KSampler",)))

    def row(inventories):
        return availability.workflow_availability(two, service_records=services, evidence=evidence, inventories=inventories)

    assert row({"a": lacks, "b-service": lacks})["reason_code"] == "required_file_missing"
    assert row({"a": lacks, "b-service": kept(ALL_THERE)})["available"] is True
    assert row({"a": lacks})["available"] is True       # the other engine has no list: not judged


def test_workflow_uses_the_complete_healthy_alternative_in_either_order():
    two = SimpleNamespace(id="wf", supported_backends=["a", "b"], manifest={}, contract={"bindings": {
        "a": {"requires": {"custom_nodes": ["NodeA"]}},
        "b": {"requires": {"custom_nodes": ["NodeB"]}},
    }})
    services = {"services": {sid: {"enabled": True, "config": {}} for sid in ("a", "b")}}
    health = {sid: {"status": "ok", "available": True, "observed_at_s": at, "last_success_at_s": at}
              for sid, at in (("a", 900), ("b", 901))}
    lacks = kept(node_list(("KSampler",)))

    def row(a, b, evidence=health):
        return availability.workflow_availability(two, service_records=services, evidence=evidence,
                                                  inventories={"a": a, "b": b})

    assert row(lacks, kept(node_list(("NodeB",)))) == {"available": True, "reason": None, "last_healthy_at": 901}
    assert row(kept(node_list(("NodeA",))), lacks) == {"available": True, "reason": None, "last_healthy_at": 900}
    both = row(lacks, lacks)
    assert both["reason_code"] == "required_file_missing"
    assert both["missing"] == [{"kind": "custom_node", "name": "NodeA"}]
    b_down = {**health, "b": {"status": "down", "available": False, "observed_at_s": 901}}
    assert row(lacks, kept(node_list(("NodeB",))), b_down)["reason_code"] == "required_file_missing"



# ------------------------------------------------------------------------------- the model list


def entry_state(workflow, *, inventories, evidence=None, engine=ENGINE, fresh=True):
    services = {"services": {engine: {"enabled": True, "config": {}}}}
    return proxy._model_entry_availability(
        {"id": "m", "azizam_workflow_id": workflow.id}, by_name={}, workflows={workflow.id: workflow},
        workflow_ids_by_model={}, service_records=services,
        evidence=evidence if evidence is not None else {engine: {"status": "up"}}, snapshot_fresh=fresh,
        inventories=inventories)


def test_the_model_list_names_the_reason_and_what_is_missing():
    body = node_list(classes=("KSampler",), unet_name=["model-q8.gguf"])
    state = entry_state(record(REQUIRES), inventories={ENGINE: kept(body)})
    assert state == {"state": "unavailable", "reason": "required_file_missing", "missing": [
        {"kind": "custom_node", "name": "NodeA"}, {"kind": "model", "name": "vae:vae.safetensors"}]}
    assert state["reason"] in availability_reasons.REASONS


def test_the_model_list_is_available_when_all_is_there_and_when_no_list_is_known():
    assert entry_state(record(REQUIRES), inventories={ENGINE: kept(ALL_THERE)}) == {"state": "available"}
    for inventories in (None, {}):
        assert entry_state(record(REQUIRES), inventories=inventories) == {"state": "available"}


def test_the_model_list_uses_either_healthy_workflow_binding_with_all_files():
    bindings = ("invented-engine-first", "invented-engine-second")
    two = SimpleNamespace(
        id="wf", supported_backends=list(bindings), manifest={},
        contract={"bindings": {backend: {"requires": REQUIRES} for backend in bindings}},
    )
    services = {"services": {backend: {"enabled": True, "config": {}} for backend in bindings}}
    evidence = {backend: {"status": "up"} for backend in bindings}
    complete = kept(ALL_THERE)
    lacking = kept(node_list(classes=("KSampler",)))

    def state(first, second, health=evidence):
        return proxy._model_entry_availability(
            {"id": "m", "azizam_workflow_id": two.id}, by_name={}, workflows={two.id: two},
            workflow_ids_by_model={}, service_records=services, evidence=health,
            snapshot_fresh=True, inventories=dict(zip(bindings, (first, second))),
        )

    assert state(lacking, complete) == {"state": "available"}
    assert state(complete, lacking) == {"state": "available"}
    assert state(lacking, lacking) == {"state": "unavailable", "reason": "required_file_missing", "missing": [
        {"kind": "custom_node", "name": "NodeA"},
        {"kind": "model", "name": "diffusion_model:model-q8.gguf"},
        {"kind": "model", "name": "vae:vae.safetensors"}]}
    # Health is judged per binding: the complete list on a down engine does not make the workflow available.
    first_down = {**evidence, bindings[0]: {"status": "down"}}
    assert state(complete, lacking, first_down)["state"] == "unavailable"
    assert state(lacking, complete, first_down) == {"state": "available"}


def test_a_down_engine_keeps_backend_unavailable_in_the_model_list():
    body = node_list(classes=("KSampler",))
    state = entry_state(record(REQUIRES), inventories={ENGINE: kept(body)}, evidence={ENGINE: {"status": "down"}})
    assert state == {"state": "unavailable", "reason": "backend_unavailable"}


def test_an_engine_that_is_not_measured_keeps_its_unknown_state():
    body = node_list(classes=("KSampler",))
    assert entry_state(record(REQUIRES), inventories={ENGINE: kept(body)}, fresh=False) == {
        "state": "unknown", "reason": "health_unknown"}


def test_a_workflow_with_no_requirements_is_never_marked():
    body = node_list(classes=("KSampler",))
    assert entry_state(record(None), inventories={ENGINE: kept(body)}) == {"state": "available"}


def test_the_lists_of_a_person_say_what_is_missing_and_never_offer_it_as_ready():
    from gateway import workflows_catalog
    from gateway.capabilities import Capability
    capability = Capability(intent="image.generate", backend=ENGINE, model="m", workflow="wf")

    def listed(inventories, status="up"):
        [row] = availability.project_capabilities(
            [capability], service_records={"services": {ENGINE: {"enabled": True, "config": {}}}},
            evidence={ENGINE: {"status": status}}, workflow_records=[record(REQUIRES)], inventories=inventories)
        return row.availability, workflows_catalog._availability([row])

    lacking = {ENGINE: kept(node_list(classes=("KSampler",), unet_name=["model-q8.gguf"]))}
    for shown in listed(lacking):
        assert (shown["available"], shown["status"], shown["reason_code"]) == (False, "unavailable", "required_file_missing")
        assert [item["name"] for item in shown["missing"]] == ["NodeA", "vae:vae.safetensors"]
    for inventories in ({ENGINE: kept(ALL_THERE)}, {}, None):
        assert all(shown["available"] and "missing" not in shown for shown in listed(inventories))
    assert all("missing" not in shown for shown in listed(lacking, status="down"))   # a down engine keeps its own reason
    # an engine that is off and starts for a request is not judged by its last list
    for status, judged in (("ready", True), ("busy", True), ("idle", False)):
        projection = availability.AvailabilityProjection(ENGINE, True, True, None, status, "", True, {}, idle_startable=True)
        services = {"services": {ENGINE: {"enabled": True, "config": {}}}}
        assert bool(availability._with_missing_files(projection, record(REQUIRES), services, lacking).missing) is judged


# ---------------------------------------------- the catalog's projection, for a workflow that can run on two engines


ENGINES = ("invented-engine-one", "invented-engine-two")
ANSWERING, OTHER = ENGINES
LACKING = node_list(classes=("KSampler",), unet_name=["model-q8.gguf"])   # NodeA and the vae are missing


def catalog_rows(order, inventories, health, *, off=(), one_row_per_engine=False):
    """The capability on the answering engine, through the real projection and the catalog formatter: the raw
    availability and the catalog's row. ``order`` is the order of the workflow's bindings; ``off`` engines are turned off
    in the registry."""
    from gateway import workflows_catalog
    from gateway.capabilities import Capability
    two = SimpleNamespace(id="wf", supported_backends=list(order), manifest={},
                          contract={"bindings": {backend: {"requires": REQUIRES} for backend in order}})
    services = {"services": {engine: {"enabled": engine not in off, "config": {}} for engine in ENGINES}}
    capabilities = [Capability(intent="image.generate", backend=engine, model="m", workflow="wf")
                    for engine in (order if one_row_per_engine else (ANSWERING,))]
    rows = availability.project_capabilities(capabilities, service_records=services, evidence=health,
                                             workflow_records=[two], inventories=inventories)
    row = next(row for row in rows if row.backend == ANSWERING)
    return row.availability, workflows_catalog._availability(rows)


@pytest.mark.parametrize("order", [ENGINES, ENGINES[::-1]])
@pytest.mark.parametrize("other_list", ["complete", "absent"])
@pytest.mark.parametrize("how", ["down", "off"])
@pytest.mark.parametrize("one_row_per_engine", [False, True])
def test_the_catalog_names_what_the_only_answering_engine_lacks(order, other_list, how, one_row_per_engine):
    inventories = {ANSWERING: kept(LACKING), **({OTHER: kept(ALL_THERE)} if other_list == "complete" else {})}
    health = {ANSWERING: {"status": "up"}, **({OTHER: {"status": "down"}} if how == "down" else {})}
    for shown in catalog_rows(order, inventories, health, off=(OTHER,) if how == "off" else (),
                              one_row_per_engine=one_row_per_engine):
        assert (shown["available"], shown["status"], shown["reason_code"]) == (False, "unavailable", "required_file_missing")
        assert [item["name"] for item in shown["missing"]] == ["NodeA", "vae:vae.safetensors"]


@pytest.mark.parametrize("order", [ENGINES, ENGINES[::-1]])
def test_the_catalog_keeps_a_ready_alternative_with_the_files_or_with_no_list_read(order):
    up = {engine: {"status": "up"} for engine in ENGINES}
    for inventories in ({ANSWERING: kept(LACKING), OTHER: kept(ALL_THERE)}, {ANSWERING: kept(LACKING)}):
        for shown in catalog_rows(order, inventories, up):
            assert shown["available"] is True and "missing" not in shown


@pytest.mark.parametrize("order", [ENGINES, ENGINES[::-1]])
def test_an_alternative_that_starts_on_demand_keeps_its_treatment(order, monkeypatch):
    real = availability.project_service

    def idle_other(service_id, **kwargs):
        if service_id == OTHER:
            return availability.AvailabilityProjection(OTHER, True, True, None, "idle", "", True, {}, idle_startable=True)
        return real(service_id, **kwargs)

    monkeypatch.setattr(availability, "project_service", idle_other)
    for shown in catalog_rows(order, {ANSWERING: kept(LACKING)}, {ANSWERING: {"status": "up"}}):
        assert shown["available"] is True and "missing" not in shown


@pytest.mark.parametrize("order", [ENGINES, ENGINES[::-1]])
def test_a_name_that_only_a_down_engine_lacks_is_not_given_as_the_reason(order):
    """Both lists lack something; only the answering engine's list is the reason, in either order."""
    other_lacks = node_list(unet_name=["model-q8.gguf"], vae_name=["other.safetensors"])   # only the vae
    answering_lacks = node_list(classes=("KSampler",), unet_name=["model-q8.gguf"], vae_name=["vae.safetensors"])
    inventories = {ANSWERING: kept(answering_lacks), OTHER: kept(other_lacks)}
    for shown in catalog_rows(order, inventories, {ANSWERING: {"status": "up"}, OTHER: {"status": "down"}}):
        assert shown["missing"] == [{"kind": "custom_node", "name": "NodeA"}]
    # Both answering: one real list, the first binding's, as before.
    up = {engine: {"status": "up"} for engine in ENGINES}
    first = (answering_lacks if order[0] == ANSWERING else other_lacks)
    expected = availability.required_files_missing(REQUIRES, kept(first))
    for shown in catalog_rows(order, inventories, up):
        assert shown["missing"] == expected


@pytest.mark.parametrize("order", [ENGINES, ENGINES[::-1]])
def test_models_names_the_missing_file_before_an_engine_that_is_down(order):
    """One row per engine, as Models gets them: the row that is down can come first."""
    from gateway import models_catalog
    from gateway.capabilities import Capability
    missing = {"available": False, "status": "unavailable", "reason_code": "required_file_missing",
               "missing": [{"kind": "vae", "name": "vae.safetensors"}]}
    down = {"available": False, "status": "unavailable", "reason": "down"}
    rows = [Capability(intent="image.generate", backend=engine, model="m", workflow="wf",
                       availability=missing if engine == ANSWERING else down) for engine in order]
    assert models_catalog._availability(rows, target=None) == missing
    assert models_catalog._availability([row for row in rows if row.backend == OTHER], target=None) == down


def test_the_owners_words_about_a_pause_go_before_a_missing_file():
    """One engine is paused by the owner, the other answers but lacks a file: every page gives the owner's words."""
    from gateway import model_presentation, models_catalog
    pause = {"operator_hold": {"state": "maintenance", "public": True, "reason": "Paused for the film night",
                               "since": "2026-12-28T20:00:00+00:00"}}
    health = {ANSWERING: {"status": "up"}, OTHER: pause}
    for order, one_row in ((ENGINES, True), (ENGINES[::-1], True), (ENGINES, False)):
        for shown in catalog_rows(order, {ANSWERING: kept(LACKING)}, health, one_row_per_engine=one_row):
            assert (shown["available"], shown["message"]) == (False, "Paused for the film night"), (order, one_row)
            assert "missing" not in shown and shown["reason_code"] == "unavailable_held"
    two = SimpleNamespace(id="wf", supported_backends=list(ENGINES), manifest={},
                          contract={"bindings": {engine: {"requires": REQUIRES} for engine in ENGINES}})
    row = availability.workflow_availability(
        two, service_records={"services": {engine: {"enabled": True, "config": {}} for engine in ENGINES}},
        evidence=health, inventories={ANSWERING: kept(LACKING)})
    assert (row["available"], row["reason"]) == (False, "Paused for the film night") and "missing" not in row
    # Two workflows of one model or one kind, each on its own engine: the pages choose between their reasons.
    from gateway import workflows_catalog
    from gateway.capabilities import Capability
    held = availability.project_service(OTHER, service_records={OTHER: {"config": {}}}, evidence=health).to_public_dict()
    lacks = {"available": False, "status": "unavailable", "reason_code": "required_file_missing",
             "missing": [{"kind": "vae", "name": "vae.safetensors"}]}
    composed = {**held, "reason_code": "unavailable_held", "evidence": {"source": "dependencies", "kind": "required"}}
    for pair in ((held, lacks), (lacks, held), (composed, lacks), (lacks, composed)):
        rows = [Capability(intent="image.generate", backend="b", model="m", workflow="wf", availability=item) for item in pair]
        assert models_catalog._availability(rows, target=None)["message"] == held["message"]
        assert workflows_catalog._availability(rows)["message"] == held["message"]
        [home] = model_presentation.group_product_capabilities([
            {"capability": "image", "status": item["status"], "available": False, "reason_code": item["reason_code"],
             "use_names": [], "availability": item} for item in pair])
        assert home["availability"].get("message") == held["message"]


def test_both_engines_down_keep_the_health_reason():
    down = {engine: {"status": "down"} for engine in ENGINES}
    for shown in catalog_rows(ENGINES, {ANSWERING: kept(LACKING), OTHER: kept(ALL_THERE)}, down):
        assert shown["available"] is False and "missing" not in shown
        assert shown.get("reason_code") != "required_file_missing"


# -------------------------------------------------------- the real projection functions, with the cache seam only


@pytest.fixture
def listing(monkeypatch, tmp_path):
    """`proxy._annotate_model_availability` over the shipped workflows with a registry that names the engine, and no
    network: the kept node list is the only thing that says what the engine holds."""
    records = {r.id: r for r in proxy.GATEWAY_WORKFLOW_REGISTRY.records()}
    engine = next(iter(records[GRAPH_WORKFLOW].supported_backends))
    plain = _plain_workflow(records, engine)
    registry = {"services": {engine: {"enabled": True, "config": {}}}}
    monkeypatch.setattr(proxy.ADMIN_STORE, "get_service_registry", lambda: registry)
    # The listing reads the receipt store beside the status snapshot; another test's receipts for this engine must not
    # turn a snapshot that says "down" into "serving".
    monkeypatch.setattr(proxy.receipt_store, "DB_PATH", tmp_path / "no-receipts.db")
    monkeypatch.setattr(proxy, "_operator_service_availability_overrides", lambda: {})
    monkeypatch.setattr(proxy, "_model_service_ids_index", lambda _registry: {})
    monkeypatch.setattr(engine_inventory, "fetch_node_list", lambda _source: (_ for _ in ()).throw(AssertionError("fetch")))
    monkeypatch.setattr(proxy, "_engine_inventory_sources", lambda: {engine: engine_inventory.Source(NODES_URL)})
    snapshot = {"generated_at": 1, "backends": [{"service_id": engine, "status": "up"}]}

    def run(entries=None):
        data = entries or [{"id": "graph-model", "azizam_workflow_id": GRAPH_WORKFLOW},
                           {"id": "plain-model", "azizam_workflow_id": plain}]
        return {item["id"]: item.get("azizam_availability")
                for item in proxy._annotate_model_availability(copy.deepcopy(data), only_available=False,
                                                               status_payload=snapshot)}

    return SimpleNamespace(engine=engine, records=records, run=run, snapshot=snapshot, plain=plain)


def live_shaped(engine_names: dict[str, list[str]] | None = None, *, with_vae: bool = True) -> dict:
    """The names the live engine's node list offers for the shipped workflow: bare file names. The engine has no add-on:
    the optional cut-out step is not a thing the workflow needs."""
    return node_list(("KSampler",), unet_name=["krea2_turbo_int8_convrot.safetensors"], clip_name=["qwen3vl_4b_fp8_scaled.safetensors"],
                     vae_name=["qwen_image_vae.safetensors"] if with_vae else [], **(engine_names or {}))


def test_the_shipped_workflow_stays_available_with_a_live_shaped_list(listing):
    engine_inventory.store(listing.engine, kept(live_shaped(), fetched_at=__import__("time").time()))
    assert listing.run() == {"graph-model": {"state": "available"}, "plain-model": {"state": "available"}}
    row = availability.workflow_availability(
        listing.records[GRAPH_WORKFLOW], service_records={"services": {listing.engine: {"enabled": True, "config": {}}}},
        evidence={listing.engine: {"status": "ok", "available": True}}, records=listing.records,
        inventories=engine_inventory.fresh_all())
    assert row["available"] is True


def test_the_shipped_workflow_lists_as_missing_through_both_real_projections(listing):
    import time
    engine_inventory.store(listing.engine, kept(live_shaped(with_vae=False), fetched_at=time.time()))
    expected = {"kind": "model", "name": "vae:qwen_image_vae.safetensors"}

    listed = listing.run()
    assert listed["graph-model"]["state"] == "unavailable"
    assert listed["graph-model"]["reason"] == "required_file_missing"
    assert listed["graph-model"]["missing"] == [expected]
    assert listed["plain-model"] == {"state": "available"}            # declares nothing, so nothing is lacking

    # `?available=true` leaves it out, as for any other unavailable name
    kept_ids = [i["id"] for i in proxy._annotate_model_availability(
        [{"id": "graph-model", "azizam_workflow_id": GRAPH_WORKFLOW}], only_available=True, status_payload=listing.snapshot)]
    assert kept_ids == []

    owner = asyncio.run(_owner_view(listing))
    assert owner[GRAPH_WORKFLOW]["available"] is False
    assert owner[GRAPH_WORKFLOW]["reason_code"] == "required_file_missing"
    assert owner[GRAPH_WORKFLOW]["missing"] == [expected]


async def _owner_view(listing):
    """`proxy._mcp_availability`, the owner workflow view, with the engine's health read from the snapshot only."""
    async def evidence(_capabilities, _service_records):
        return {listing.engine: {"status": "ok", "available": True, "observed_at_s": 900, "last_success_at_s": 900}}

    with patch.object(proxy, "_gateway_capabilities_for_auth_context", lambda _auth: []), \
            patch.object(proxy, "_auth_context_from_scope", lambda _request: None), \
            patch.object(proxy, "_capabilities_availability_evidence", evidence):
        return await proxy._mcp_availability(SimpleNamespace(), [GRAPH_WORKFLOW, listing.plain])


def test_refresh_restores_workflow_availability_without_reset(listing):
    source = engine_inventory.Source("http://engine.invalid/nodes")
    expected = {"kind": "model", "name": "vae:qwen_image_vae.safetensors"}
    inventories = iter((live_shaped(with_vae=False), live_shaped()))
    reads = []

    def fetch(requested_source):
        reads.append(requested_source)
        if len(reads) == 3:
            raise TimeoutError("fixture fetch failed")
        return next(inventories)

    def available_ids():
        return [row["id"] for row in proxy._annotate_model_availability(
            [{"id": "graph-model", "azizam_workflow_id": GRAPH_WORKFLOW}],
            only_available=True, status_payload=listing.snapshot)]

    assert engine_inventory.refresh_all({listing.engine: source}, fetch=fetch) == {listing.engine: None}
    public = listing.run()["graph-model"]
    assert public["state"] == "unavailable"
    assert public["reason"] == "required_file_missing"
    assert public["missing"] == [expected]
    owner = asyncio.run(_owner_view(listing))[GRAPH_WORKFLOW]
    assert owner["available"] is False
    assert owner["reason_code"] == "required_file_missing"
    assert owner["missing"] == [expected]
    assert available_ids() == []

    assert engine_inventory.refresh_all({listing.engine: source}, fetch=fetch) == {listing.engine: None}
    assert reads == [source, source]
    assert listing.run()["graph-model"] == {"state": "available"}
    owner = asyncio.run(_owner_view(listing))[GRAPH_WORKFLOW]
    assert owner["available"] is True
    assert "reason_code" not in owner and "missing" not in owner   # no stale reason from the first reading
    assert available_ids() == ["graph-model"]

    recovered = engine_inventory.fresh(listing.engine)
    assert recovered is not None
    engine_inventory.refresh_all({listing.engine: source}, fetch=fetch)
    assert engine_inventory.fresh(listing.engine) == recovered
    assert reads == [source, source, source]
    assert listing.run()["graph-model"] == {"state": "available"}
    owner = asyncio.run(_owner_view(listing))[GRAPH_WORKFLOW]
    assert owner["available"] is True
    assert "reason_code" not in owner and "missing" not in owner   # no stale reason from the first reading
    assert available_ids() == ["graph-model"]


def test_the_listing_forgets_the_old_engine_as_soon_as_its_address_changes(listing, monkeypatch):
    import time
    engine_inventory.store(listing.engine, kept(live_shaped(with_vae=False), fetched_at=time.time()))
    assert listing.run()["graph-model"]["reason"] == "required_file_missing"
    monkeypatch.setattr(proxy, "_engine_inventory_sources",
                        lambda: {listing.engine: engine_inventory.Source("http://other.invalid/nodes")})
    assert listing.run()["graph-model"] == {"state": "available"}


def test_a_stale_list_and_an_unreadable_list_leave_the_listing_as_it_was(listing):
    import time
    baseline = listing.run()
    lacking = kept(live_shaped(with_vae=False), fetched_at=time.time(), url="http://engine.invalid/nodes")
    # stale: read longer ago than the limit
    engine_inventory.store(listing.engine, kept(
        live_shaped(with_vae=False), fetched_at=time.time() - engine_inventory.MAX_AGE_S - 1))
    assert listing.run() == baseline
    # a fresh list does mark it, so the two cases above were the age
    engine_inventory.store(listing.engine, lacking)
    assert listing.run()["graph-model"]["reason"] == "required_file_missing"
    # a read that fails after that keeps the earlier list until it is stale, then the listing is as it was
    report = engine_inventory.refresh_all({listing.engine: engine_inventory.Source("http://engine.invalid/nodes")},
                                          fetch=lambda _source: (_ for _ in ()).throw(OSError("down")))
    assert report == {listing.engine: "OSError"}
    assert listing.run()["graph-model"]["reason"] == "required_file_missing"
    engine_inventory.reset()
    assert listing.run() == baseline


def test_a_down_engine_keeps_its_reason_through_the_real_listing(listing):
    import time
    engine_inventory.store(listing.engine, kept(live_shaped(with_vae=False), fetched_at=time.time()))
    listing.snapshot["backends"][0]["status"] = "down"
    assert listing.run()["graph-model"] == {"state": "unavailable", "reason": "backend_unavailable"}


# ------------------------------------------------------------------ the kept lists: never a fetch on a listing


def test_a_list_that_is_not_a_node_list_is_not_kept():
    for body in (None, [], {}, {"error": "x"}, {"Node": {"no_input": 1}}, "text"):
        assert engine_inventory.from_node_list(body, fetched_at=NOW) is None
    report = engine_inventory.refresh_all({"e": engine_inventory.Source("http://engine.invalid/n")},
                                          fetch=lambda _s: {"error": "not a list"}, now=NOW)
    assert report == {"e": "ValueError"} and engine_inventory.fresh_all(now=NOW) == {}


def test_the_age_limit_and_a_clock_that_moved_back():
    engine_inventory.store("e", kept(ALL_THERE, fetched_at=NOW))
    assert engine_inventory.fresh("e", now=NOW + engine_inventory.MAX_AGE_S - 1) is not None
    assert engine_inventory.fresh("e", now=NOW + engine_inventory.MAX_AGE_S) is None
    assert engine_inventory.fresh("e", now=NOW - 5) is None
    assert engine_inventory.fresh("missing", now=NOW) is None


def test_refresh_keeps_an_earlier_list_on_failure_and_drops_a_moved_or_removed_engine():
    source = engine_inventory.Source("http://one.invalid/nodes")
    assert engine_inventory.refresh_all({"e": source}, fetch=lambda _s: ALL_THERE, now=NOW) == {"e": None}
    assert engine_inventory.fresh("e", now=NOW) is not None
    engine_inventory.refresh_all({"e": source}, fetch=lambda _s: (_ for _ in ()).throw(TimeoutError()), now=NOW + 1)
    assert engine_inventory.fresh("e", now=NOW + 1) is not None
    # the address changed: the old engine's list is not the new one's
    moved = engine_inventory.Source("http://two.invalid/nodes")
    engine_inventory.refresh_all({"e": moved}, fetch=lambda _s: (_ for _ in ()).throw(TimeoutError()), now=NOW + 2)
    assert engine_inventory.fresh("e", now=NOW + 2) is None
    engine_inventory.refresh_all({"e": source}, fetch=lambda _s: ALL_THERE, now=NOW + 3)
    engine_inventory.refresh_all({}, fetch=lambda _s: ALL_THERE, now=NOW + 4)
    assert engine_inventory.fresh_all(now=NOW + 4) == {}


def test_the_loop_reads_in_the_background_and_stops():
    async def go():
        stop, seen = asyncio.Event(), []

        def fetch(source):
            seen.append(source.url)
            return ALL_THERE

        task = asyncio.create_task(engine_inventory.run_loop(
            stop, lambda: {"e": engine_inventory.Source("http://e.invalid/n")}, fetch=fetch, every_s=0.01, first_after_s=0.0))
        for _ in range(200):
            await asyncio.sleep(0.01)
            if len(seen) >= 2:
                break
        stop.set()
        await asyncio.wait_for(task, 10)
        return seen

    assert len(asyncio.run(go())) >= 2
    assert engine_inventory.fresh("e") is not None


def test_the_loop_reads_again_at_once_when_woken_and_soon_while_an_engine_has_no_list():
    async def go(answers, *, every_s, unread_every_s, wake):
        stop, reads = asyncio.Event(), []

        def fetch(_source):
            reads.append(1)
            answer = answers[min(len(reads), len(answers)) - 1]
            if answer is None:
                raise OSError("off")
            return answer

        task = asyncio.create_task(engine_inventory.run_loop(
            stop, lambda: {"e": engine_inventory.Source("http://e.invalid/n")}, fetch=fetch,
            every_s=every_s, unread_every_s=unread_every_s, first_after_s=0.0))
        for _ in range(500):
            await asyncio.sleep(0.01)
            if len(reads) == 1 and wake:
                await asyncio.to_thread(engine_inventory.wake)
            if len(reads) >= 2:
                break
        stop.set()
        await asyncio.wait_for(task, 10)
        engine_inventory.wake()         # no loop runs: nothing happens
        return len(reads)

    assert asyncio.run(go([ALL_THERE], every_s=3600, unread_every_s=3600, wake=True)) >= 2
    engine_inventory.reset()
    assert asyncio.run(go([None, ALL_THERE], every_s=3600, unread_every_s=0.01, wake=False)) >= 2
    assert engine_inventory.fresh("e") is not None


def test_where_a_list_is_read_is_the_engine_definitions_data():
    probe = engine_inventory.node_list_probe("node-graph")
    assert probe is not None and probe["offers"] == "node"
    assert engine_inventory.node_list_probe("openai-compatible") is None
    sources = engine_inventory.sources_for([("g", "node-graph", "http://host.invalid:1234/prefix"),
                                            ("o", "openai-compatible", "http://other.invalid"),
                                            ("n", "node-graph", "")])
    assert sources == {"g": engine_inventory.Source("http://host.invalid:1234" + probe["path"], probe["cap_bytes"])}


def test_the_gateway_names_its_graph_engines_sources_from_the_registry(monkeypatch):
    sources = proxy._engine_inventory_sources()
    assert all(isinstance(key, str) and source.url.startswith("http") for key, source in sources.items())


def test_the_closed_set_holds_the_code_and_the_doc_lists_it():
    assert "required_file_missing" in availability_reasons.REASONS
    text = (ROOT / "docs" / "api" / "MODEL_METADATA.md").read_text()
    assert "`required_file_missing`" in text.split("### Reason codes", 1)[1]
