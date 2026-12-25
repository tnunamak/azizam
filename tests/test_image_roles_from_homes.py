"""The image routes take every node role of a shipped image workflow from its data homes, not from the graph's _meta.

Homes: the map and the graph_roles of the manifest's binding. ``proxy._image_graph_roles`` merges them into the shape the
route code reads.
For each shipped graph the roles the routes read must not depend on the graph file's ``_meta`` block.
"""
from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

import proxy

ROOT = Path(__file__).resolve().parents[1]
# The keys the image routes read from a graph's roles.
READ = ("name", "prompt_node", "size_node", "seed_node", "batch_size_node", "image_node", "image_nodes",
        "background_removal")


def _shipped():
    found = []
    for record in proxy.GATEWAY_WORKFLOW_REGISTRY.records():
        binding = record.manifest.get("bindings", {}).get(proxy.DERIVED._GRAPH_BINDING) or {}
        path = binding.get("workflow")
        if isinstance(path, str) and path.startswith("workflows/images/") and ".ui" not in path:
            found.append(pytest.param(record.manifest, path, id=Path(path).stem))
    return found


SHIPPED = _shipped()


def _roles(manifest, path, graph_meta):
    graph = json.loads((ROOT / path).read_text())
    graph.pop("_meta")
    return proxy._image_graph_roles(copy.deepcopy(manifest), graph_meta, graph, Path(path).stem)


def test_every_shipped_image_workflow_names_its_cutout_step_in_its_manifest():
    assert len(SHIPPED) == 4
    for param in SHIPPED:
        manifest, _path = param.values
        assert "background" in manifest["bindings"][proxy.DERIVED._GRAPH_BINDING]["graph_roles"], manifest["id"]


@pytest.mark.parametrize(("manifest", "path"), SHIPPED)
def test_the_roles_the_routes_read_do_not_depend_on_the_graphs_meta_block(manifest, path):
    meta = json.loads((ROOT / path).read_text())["_meta"]
    with_meta = _roles(manifest, path, meta)
    without_meta = _roles(manifest, path, {})
    assert {key: with_meta.get(key) for key in READ} == {key: without_meta.get(key) for key in READ}


@pytest.mark.parametrize("family", ["name", "prompt", "size", "seed", "batch", "source", "background"])
def test_data_wins_when_graph_metadata_disagrees(family):
    path = ("workflows/images/qwen-image-2.1-edit.json" if family == "source"
            else "workflows/images/krea2-turbo.json")
    manifest = next(p.values[0] for p in SHIPPED if p.values[1] == path)
    meta = json.loads((ROOT / path).read_text())["_meta"]
    keys = {"name": ["name"], "prompt": ["prompt_node"], "size": ["size_node"],
            "seed": ["seed_node"], "batch": ["batch_size_node"],
            "source": ["image_node", "image_nodes"], "background": ["background_removal"]}[family]
    expected = _roles(manifest, path, meta)
    for key in keys:
        meta[key] = ["wrong-b", "wrong-a"] if key == "image_nodes" else "wrong"
    actual = _roles(manifest, path, meta)
    assert {k: actual.get(k) for k in keys} == {k: expected.get(k) for k in keys}
