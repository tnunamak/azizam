"""An owner adds a picture workflow and its edit and mask partners as data alone: the binding names the cut-out step, the
partners name the model they serve, and generate, edit, edit with a mask and variations use them."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

import proxy
from gateway import registry_snapshot
from gateway.discovery import WorkflowRegistry
from gateway.manifests import Provenance
from gateway.workflow_projections import SnapshotRegistry
from gateway.workflow_registry_store import facts_record
from tests import test_adapter_differential as base
from tests.support.s7_parity_images_facts import engine_bodies
from tests.support.s7_parity_images_rig import observe
from tests.test_s7_parity_images import cutout_ok, edit_ok, variation_ok

ROOT = Path(__file__).resolve().parents[1]
GEN, EDIT, VARY = "/v1/images/generations", "/v1/images/edits", "/v1/images/variations"
PICTURE = {"image": ("in.png", base._png(), "image/png")}
MASK = {"mask": ("mask.png", base._png((255, 255, 255)), "image/png")}


def _owned(source: str, name: str, step: tuple[str, str], **fields) -> dict:
    """An owner's stored record: the shipped ``source`` over an inline graph with no ``_meta``, whose cut-out node is renamed
    (``step``: the old and the new id), and which marks its own saved file so a prompt tells whose graph it is."""
    original = registry_snapshot.bundled_release().workflows[source]
    contract = copy.deepcopy(original.contract)
    binding = contract["bindings"][proxy.DERIVED._GRAPH_BINDING]
    graph = json.loads((ROOT / binding["workflow"]).read_text())
    graph.pop("_meta")
    old, new = step
    graph[new] = graph.pop(old)
    graph[binding["selectors"]["image"]["node"]]["inputs"]["filename_prefix"] = name
    binding["workflow"] = {"inline": graph}
    binding["graph_roles"]["background"]["processor"] = new
    contract.pop("edit_of", None)
    contract.update(id=f"{original.intent}.{name}", compatibility_name=name, **fields)
    return {"manifest": contract, "policy": facts_record(registry_snapshot._facts_of(original.facts)), "published": True}


def _serving(configure_engine):
    stored = {}
    for record in (
        _owned("image.generate.krea2-turbo", "painter", ("10", "cutout")),
        _owned("image.edit.qwen-image-2.1-edit", "retouch", ("11", "scissors"), edit_of=["painter"]),
        _owned("image.edit.qwen-image-2.1-edit", "patch", ("11", "scissors"), inpaint_of=["painter"]),
        # Serves a model the release has an edit workflow for, and comes after that one by id.
        _owned("image.edit.qwen-image-2.1-edit", "sharp-editor", ("11", "scissors"), edit_of=["qwen-image-2.1"]),
    ):
        stored[record["manifest"]["id"]] = record
    stored["image.edit.patch"]["manifest"]["bindings"][proxy.DERIVED._GRAPH_BINDING]["mask_to_source_alpha"] = True

    def setup(rig):
        configure_engine(rig)
        snapshot = registry_snapshot.build({"workflows": stored}, registry_snapshot.bundled_release(), generation=2)
        assert set(stored) <= set(snapshot.workflows)
        registry = WorkflowRegistry()
        for record in SnapshotRegistry(snapshot).records():
            registry.add_manifest(record.contract, source_path=record.source_path, facts=record.facts,
                                  provenance=Provenance(record.identity.trusted, record.identity.source))
        proxy.image_graph_roles.check_registry(registry, proxy.DERIVED._GRAPH_BINDING)
        rig.monkeypatch.setattr(proxy.GATEWAY_REGISTRY_PROVIDER, "_snapshot", snapshot)
        rig.monkeypatch.setattr(proxy, "GATEWAY_WORKFLOW_REGISTRY", registry)
    return setup


def _prompt(tmp_path, path, request, configure_engine, row) -> dict:
    seen = observe(tmp_path, path, request, _serving(configure_engine), row=row)
    assert seen.status == 200, (seen.body, seen.extra)
    sent, = [json.loads(body["text"])["prompt"] for body in engine_bodies(seen, "/prompt") if body.get("kind") == "json"]
    return sent


def _form(files, **data):
    return {"data": {"model": "painter", "response_format": "b64_json", **data}, "files": files}


@pytest.mark.parametrize("row", [False, True], ids=["route", "row"])
def test_a_picture_uses_the_cutout_step_its_binding_names(tmp_path, row):
    request = {"json_body": {"model": "painter", "prompt": "a red fox", "response_format": "b64_json", "background": "transparent"}}
    prompt = _prompt(tmp_path, GEN, request, cutout_ok, row)
    assert prompt["9"]["inputs"]["filename_prefix"] == "painter"
    assert prompt["9"]["inputs"]["images"] == ["cutout", 0]


@pytest.mark.parametrize("row", [False, True], ids=["route", "row"])
@pytest.mark.parametrize(("path", "request_", "engine", "partner"), [
    (EDIT, _form(PICTURE, prompt="make the fox blue", background="opaque"), edit_ok, "retouch"),
    (EDIT, _form({**PICTURE, **MASK}, prompt="make the fox blue", background="opaque"), edit_ok, "patch"),
    (VARY, _form(PICTURE), variation_ok, "retouch"),
], ids=["edit", "mask", "variation"])
def test_an_edit_of_the_model_runs_the_partner_that_declares_it(tmp_path, path, request_, engine, partner, row):
    prompt = _prompt(tmp_path, path, request_, engine, row)
    assert prompt["10"]["inputs"]["filename_prefix"] == partner


@pytest.mark.parametrize("row", [False, True], ids=["route", "row"])
@pytest.mark.parametrize(("path", "request_", "engine"), [
    (EDIT, _form(PICTURE, model="qwen-image-2.1", prompt="make the fox blue", background="opaque"), edit_ok),
    (VARY, _form(PICTURE, model="qwen-image-2.1"), variation_ok),
], ids=["edit", "variation"])
def test_the_owners_editor_of_a_shipped_model_is_not_replaced_by_the_shipped_one(tmp_path, path, request_, engine, row):
    prompt = _prompt(tmp_path, path, request_, engine, row)
    assert prompt["10"]["inputs"]["filename_prefix"] == "sharp-editor"


@pytest.mark.parametrize("row", [False, True], ids=["route", "row"])
@pytest.mark.parametrize("model", ["krea2-turbo", "ideogram-4.6"])
@pytest.mark.parametrize(("path", "files"), [(EDIT, PICTURE), (EDIT, {**PICTURE, **MASK}), (VARY, PICTURE)],
                         ids=["edit", "mask", "variation"])
def test_a_model_that_takes_no_picture_is_not_found_for_an_edit(tmp_path, path, files, model, row):
    prompt = {} if path == VARY else {"prompt": "make the fox blue"}  # a variation takes no prompt
    seen = observe(tmp_path, path, _form(files, model=model, **prompt), edit_ok, row=row)
    assert seen.status == 404, (seen.body, seen.extra)
    error = json.loads(seen.body["text"])["error"]
    assert error["code"] == "model_not_found"
    assert error["message"] == f"Model '{model}' is not available for image editing."
    assert not engine_bodies(seen, "/prompt")
