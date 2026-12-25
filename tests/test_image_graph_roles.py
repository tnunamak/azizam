"""The graph roles a manifest binding carries are checked against its own graph at the boot, at each reload and at a save."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from gateway import binding_descriptors, image_graph_roles
from gateway.discovery import WorkflowRegistry
from gateway.manifests import ErrorCollector

BINDING = "comfyui"  # every shipped image graph's binding key
ROOT = Path(__file__).resolve().parents[1]
NAMES = ["krea2-turbo", "qwen-image-2.1-edit", "seedvr2-upscale"]  # the shipped graphs that carry a _meta block
KREA, MULTI = "image.generate.krea2-turbo", "image.edit.qwen-image-2.1-edit"


@pytest.fixture
def corpus(tmp_path):
    # All mutations, including graph/manifest mutations, stay in private copies.
    manifests = tmp_path / "manifests/workflows"
    for name in NAMES:
        for relative in (f"workflows/images/{name}.json", f"manifests/workflows/{name}.yml"):
            target = tmp_path / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text((ROOT / relative).read_text())
    registry = WorkflowRegistry.from_directory(manifests, policy={})
    assert not registry.errors
    return registry, tmp_path


def _binding(registry, workflow_id):
    return next(r for r in registry.records() if r.id == workflow_id).contract["bindings"][BINDING]


def _refuses(registry, workflow_id, key):
    with pytest.raises(ValueError) as exc:
        image_graph_roles.check_registry(registry, BINDING)
    assert workflow_id in str(exc.value)
    assert key in str(exc.value)


def test_node_type_accessor_preserves_raw_values():
    from gateway.engine_protocol import node_graph

    for value in ("", "synthetic", 0, False, None, [], {}):
        node = {"class_type": value}
        assert node_graph.node_type(node) is value
        if isinstance(value, str):
            assert image_graph_roles._node({"n": node}, "n", "graph", "role") is node
        else:
            with pytest.raises(ValueError, match="node 'n' is missing"):
                image_graph_roles._node({"n": node}, "n", "graph", "role")


def test_the_shipped_roles_describe_their_graphs(corpus):
    registry, _ = corpus
    image_graph_roles.check_registry(registry, BINDING)
    assert all("graph_roles" in _binding(registry, record.id) for record in registry.records())


def test_the_shipped_roles_say_what_each_graphs_own_meta_block_says(corpus):
    registry, root = corpus
    for record in registry.records():
        binding = _binding(registry, record.id)
        meta = json.loads((root / binding["workflow"]).read_text())["_meta"]
        background = meta["background_removal"]
        output, = [name for name, selector in binding["selectors"].items() if selector["node"] == background["save_node"]]
        expected = {"background": {"input": "images", "output": output, "processor": background["rmbg_node"],
                                   "slot": background["transparent_image"][1]}}
        assert background["transparent_image"][0] == background["rmbg_node"]
        nodes = meta.get("image_nodes") or ([meta["image_node"]] if "image_node" in meta else [])
        if nodes:
            expected["reference_order"] = [
                name for node in nodes for name, targets in binding["map"].items()
                if any(target.get("node") == node and target.get("input") == "image" for target in targets)]
        assert binding["graph_roles"] == expected, record.id


def test_a_graph_that_cannot_be_read_is_refused_by_name(corpus):
    registry, root = corpus
    (root / "workflows/images/krea2-turbo.json").unlink()
    _refuses(registry, KREA, "graph cannot be read")


def test_missing_processor_node_is_refused(corpus):
    registry, _ = corpus
    _binding(registry, KREA)["graph_roles"]["background"]["processor"] = "missing"
    _refuses(registry, KREA, "background.processor")


def test_a_processor_that_does_not_cut_out_the_selected_picture_is_refused(corpus):
    registry, root = corpus
    graph = json.loads((root / "workflows/images/krea2-turbo.json").read_text())
    other = next(node for node, spec in graph.items()
                 if node != "10" and not node.startswith("_") and spec.get("inputs", {}).get("image") != graph["10"]["inputs"]["image"])
    _binding(registry, KREA)["graph_roles"]["background"]["processor"] = other
    _refuses(registry, KREA, "background.processor")


@pytest.mark.parametrize("slot", [-1, 999, True])
def test_invalid_background_slot_is_refused(corpus, slot):
    registry, _ = corpus
    _binding(registry, KREA)["graph_roles"]["background"]["slot"] = slot
    _refuses(registry, KREA, "background.slot")


@pytest.mark.parametrize("missing", ["output", "selector"])
def test_undeclared_background_output_is_refused(corpus, missing):
    registry, _ = corpus
    record = next(record for record in registry.records() if record.id == KREA)
    if missing == "output":
        record.contract["outputs"].pop("image")
    else:
        _binding(registry, KREA)["selectors"].pop("image")
    _refuses(registry, KREA, "background.output")


def test_missing_reference_order_input_is_refused(corpus):
    registry, _ = corpus
    _binding(registry, MULTI)["graph_roles"]["reference_order"][0] = "missing"
    _refuses(registry, MULTI, "reference_order")


def test_repeated_reference_order_input_is_refused(corpus):
    registry, _ = corpus
    _binding(registry, MULTI)["graph_roles"]["reference_order"].append("source_image")
    _refuses(registry, MULTI, "reference_order")


def test_an_unknown_role_is_refused(corpus):
    registry, _ = corpus
    _binding(registry, KREA)["graph_roles"]["surprise"] = {}
    _refuses(registry, KREA, "graph_roles.surprise")


@pytest.mark.parametrize("spoil", [
    lambda contract, binding, graph: 7,
    lambda contract, binding, graph: ["11"],
    lambda contract, binding, graph: {},
    lambda contract, binding, graph: {node: 7 for node in graph},
    lambda contract, binding, graph: {node: {**step, "inputs": 7} for node, step in graph.items() if node != "_meta"},
    lambda contract, binding, graph: {node: {**step, "inputs": []} for node, step in graph.items() if node != "_meta"},
    lambda contract, binding, graph: contract.update(inputs=7) or graph,
    lambda contract, binding, graph: contract["inputs"].update(source_image=7) or graph,
    lambda contract, binding, graph: contract.update(outputs=7) or graph,
    lambda contract, binding, graph: binding.update(selectors=7) or graph,
    lambda contract, binding, graph: binding.update(map=7) or graph,
    lambda contract, binding, graph: binding["map"].update(source_image=[{"node": "1", "input": ["image"]}]) or graph,
], ids=["graph is a number", "graph is a list", "graph is empty", "steps are numbers", "step inputs are a number",
        "step inputs are a list", "inputs", "one input", "outputs", "selectors", "map", "a target's input"])
@pytest.mark.parametrize("inline", [False, True], ids=["file", "inline"])
def test_a_save_of_a_malformed_workflow_is_refused_with_errors_and_never_crashes(corpus, spoil, inline):
    registry, root = corpus
    contract = json.loads(json.dumps(next(r for r in registry.records() if r.id == MULTI).contract))
    binding = contract["bindings"][BINDING]
    graph = spoil(contract, binding, json.loads((root / binding["workflow"]).read_text()))
    if inline:
        binding["workflow"] = {"inline": graph}
    errors = ErrorCollector()
    binding_descriptors.collect_binding_errors(contract, errors, templates=None if inline else {BINDING: graph})
    if not (inline and not isinstance(graph, dict)):  # an inline graph that is no object is the contract check's error
        assert errors.errors


def test_the_check_does_not_need_the_graphs_meta_block(corpus):
    registry, root = corpus
    for name in NAMES:
        path = root / f"workflows/images/{name}.json"
        graph = json.loads(path.read_text())
        graph.pop("_meta")
        path.write_text(json.dumps(graph))
    image_graph_roles.check_registry(registry, BINDING)
