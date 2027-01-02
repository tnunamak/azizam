"""Saved copies follow the actual graph's files, not an old release declaration."""

import copy
import json
from types import SimpleNamespace

import pytest

from gateway import availability, binding_descriptors, discovery, engine_inventory, workflow_graph_files


@pytest.fixture
def saved_graph(monkeypatch, tmp_path):
    binding = next(key for key, descriptor in binding_descriptors.cached_shipped_binding_descriptors().items()
                   if "workflow" in binding_descriptors.template_fields(descriptor, {}))
    graph = tmp_path / "graph.json"
    graph.write_text(json.dumps({"1": {"class_type": "SyntheticLoader",
                                       "inputs": {"file": "current.bin"}}}), encoding="utf-8")
    base = {"id": "release.fixture", "bindings": {binding: {
        "workflow": str(graph), "requires": {"models": [{"role": "weights", "path": "current.bin"}]}}}}
    workflow_graph_files._release.cache_clear()
    monkeypatch.setattr(discovery, "bundled_workflow_manifests", lambda: {base["id"]: base})
    saved = copy.deepcopy(base)
    saved["id"] = "owner.fixture"
    saved["bindings"][binding]["requires"]["models"] = [
        {"role": "weights", "path": "retired.bin"}, {"role": "extra", "path": "owner-extra.bin"}]
    yield binding, saved, base, graph
    workflow_graph_files._release.cache_clear()


@pytest.mark.parametrize(("present", "missing"), [
    ("retired.bin", [{"kind": "model", "name": "weights:current.bin"}]),
    ("current.bin", []),
])
def test_saved_workflow_uses_the_current_graph(saved_graph, present, missing):
    binding, saved, _, _ = saved_graph
    record = SimpleNamespace(id=saved["id"], contract=saved, supported_backends=[binding])
    inventory = engine_inventory.from_node_list(
        {"SyntheticLoader": {"input": {"required": {"file": [[present, "owner-extra.bin"], {}]}}}},
        fetched_at=1, url="http://fixture.invalid/nodes")
    assert inventory is not None
    inventories = {binding: inventory}
    services = {"services": {binding: {"enabled": True, "config": {}}}}
    assert availability._binding_file_gaps(record, inventories, services) == [(binding, missing)]
    assert availability.lacking_files(saved, inventories) == missing


def test_owner_extra_and_release_answer_are_preserved(saved_graph):
    binding, saved, base, _ = saved_graph
    inventory = engine_inventory.from_node_list(
        {"SyntheticLoader": {"input": {"required": {"file": [["current.bin"], {}]}}}},
        fetched_at=1, url="http://fixture.invalid/nodes")
    inventories = {binding: inventory}
    assert availability.lacking_files(saved, inventories) == [{"kind": "model", "name": "extra:owner-extra.bin"}]
    assert availability.lacking_files(base, inventories) == []


def test_file_identity_invalidates_cached_graph(saved_graph):
    binding, saved, _, graph = saved_graph
    spec = saved["bindings"][binding]
    before = workflow_graph_files.effective_requires(saved, binding, spec)
    hits = workflow_graph_files._file_names.cache_info().hits
    assert workflow_graph_files.effective_requires(saved, binding, spec) == before
    assert workflow_graph_files._file_names.cache_info().hits > hits
    graph.write_text(json.dumps({"1": {"class_type": "SyntheticLoader",
                                       "inputs": {"file": "different-length.bin"}}}), encoding="utf-8")
    after = workflow_graph_files.effective_requires(saved, binding, spec)
    assert any(item["path"] == "different-length.bin" for item in after["models"])
