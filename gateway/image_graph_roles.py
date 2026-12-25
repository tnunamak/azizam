"""Checks of the image-graph facts a manifest binding carries in ``graph_roles``, beside its input map.

This module does not read graph _meta or change a graph, registry or route.
Relative graph paths are resolved against the install containing the record's
manifests/workflows directory; in-memory records use this module's install.
"""
from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any, TYPE_CHECKING

if TYPE_CHECKING:
    from gateway.discovery import WorkflowRecord, WorkflowRegistry

_ROOT = Path(__file__).resolve().parents[1]
# The shipped background-removal processors give the cut-out picture on output 0. Do not infer output
# arity from graph links, or accept another output (for example a mask).
_BACKGROUND_IMAGE_SLOT = 0


def _fail(graph: str, key: str, reason: str) -> None:
    raise ValueError(f"{graph}: {key}: {reason}")


def _object(value: Any, graph: str, key: str, allowed: set[str],
            required: set[str] | None = None) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        _fail(graph, key, "must be an object")
    for name in value:
        if name not in allowed:
            _fail(graph, f"{key}.{name}", "unknown key")
    for name in sorted(required or ()):
        if name not in value:
            _fail(graph, f"{key}.{name}", "required key is missing")
    return value


def _mapping(value: Any) -> Mapping[str, Any]:
    """``value``, or an empty mapping where a malformed manifest or graph holds something else."""
    return value if isinstance(value, Mapping) else {}


def _inputs(node: Any) -> Mapping[str, Any]:
    return _mapping(_mapping(node).get("inputs"))


def _node(nodes: Mapping[str, Any], node_id: Any, graph: str, key: str) -> Mapping[str, Any]:
    if not isinstance(node_id, str) or not node_id or node_id.startswith("_"):
        _fail(graph, key, "must name a graph node")
    from gateway.engine_protocol.node_graph import node_type

    node = nodes.get(node_id)
    if not isinstance(node, Mapping) or not isinstance(node_type(node), str):
        _fail(graph, key, f"node {node_id!r} is missing")
    return node


def _graph_file(graph: str, record: WorkflowRecord) -> Path:
    source = record.source_path.resolve()
    if source.parent.name == "workflows" and source.parent.parent.name == "manifests":
        return source.parent.parent.parent / graph
    return _ROOT / graph


def _background(value: Any, graph: str, nodes: Mapping[str, Any] | None,
                manifest: Mapping[str, Any], binding: Mapping[str, Any]) -> None:
    value = _object(value, graph, "background", {"input", "output", "processor", "slot"},
                    {"output", "processor", "slot"})
    output = value["output"]
    outputs, selectors = _mapping(manifest.get("outputs")), _mapping(binding.get("selectors"))
    if (not isinstance(output, str) or not output or output not in outputs or output not in selectors):
        _fail(graph, "background.output", "must name a declared manifest output and selector")
    selector = selectors[output]
    if not isinstance(selector, Mapping):
        _fail(graph, "background.output", "selector must be an object")
    slot = value["slot"]
    if type(slot) is not int or slot != _BACKGROUND_IMAGE_SLOT:
        _fail(graph, "background.slot", "out of range for the supported background image output (0)")
    if not isinstance(value["processor"], str) or not value["processor"]:
        _fail(graph, "background.processor", "must name a graph node")
    if nodes is None:
        return
    sink = _node(nodes, selector.get("node"), graph, "background.output")
    processor = _node(nodes, value["processor"], graph, "background.processor")
    plain = _inputs(sink).get(background_sink_input(nodes, str(selector.get("node")), value))
    if not isinstance(plain, list) or len(plain) != 2:
        _fail(graph, "background.output", "selector node must consume an image link")
    _node(nodes, plain[0], graph, "background.output")
    if plain not in _inputs(processor).values():
        _fail(graph, "background.processor", "must process the selected output's plain image")


def _references(value: Any, graph: str, nodes: Mapping[str, Any] | None,
                manifest: Mapping[str, Any], binding_map: Mapping[str, Any]) -> None:
    if not isinstance(value, (list, tuple)) or not value:
        _fail(graph, "reference_order", "must list reference input names")
    inputs = _mapping(manifest.get("inputs"))
    seen = set()
    for index, name in enumerate(value):
        key = f"reference_order[{index}]"
        if not isinstance(name, str) or name not in inputs or name not in binding_map:
            _fail(graph, key, "input is missing from the manifest or its binding map")
        if name in seen:
            _fail(graph, key, f"input {name!r} is repeated")
        seen.add(name)
        if _mapping(inputs[name]).get("type") != "asset":
            _fail(graph, key, "must name an asset input")
        targets = binding_map[name]
        if not isinstance(targets, (list, tuple)) or not targets:
            _fail(graph, key, "reference input has no node targets")
        for target in targets:
            if not isinstance(target, Mapping):
                _fail(graph, key, "reference target must be an object")
            if nodes is None:
                continue
            node = _node(nodes, target.get("node"), graph, key)
            if not isinstance(target.get("input"), str) or target["input"] not in _inputs(node):
                _fail(graph, key, "reference target input is missing from its node")


def check_binding_roles(value: Any, graph: str, nodes: Mapping[str, Any] | None,
                        manifest: Mapping[str, Any], binding: Mapping[str, Any]) -> None:
    """Check the edge roles a graph binding carries beside its map and selectors. ``nodes`` is None when the graph is not
    at hand: then only the roles' own form is checked."""
    roles = _object(value, graph, "graph_roles", {"background", "reference_order", "subject"})
    if "background" in roles:
        _background(roles["background"], graph, nodes, manifest, binding)
    if "reference_order" in roles:
        _references(roles["reference_order"], graph, nodes, manifest, _mapping(binding.get("map")))
    if "subject" in roles:
        from gateway import video_subject

        video_subject.check_binding(manifest, binding, nodes)


def check_registry(registry: WorkflowRegistry, binding_key: str) -> None:
    """Refuse a registry in which a workflow's ``binding_key`` binding carries roles that do not describe its own graph.

    ``binding_key`` names the binding to read, so no engine name is spelled here."""
    for record in registry.records():
        binding = record.contract.get("bindings", {}).get(binding_key, {})
        if "graph_roles" not in binding:
            continue
        path = binding.get("workflow")
        try:
            nodes = (json.loads(_graph_file(path, record).read_text(encoding="utf-8")) if isinstance(path, str)
                     else (path or {}).get("inline"))
        except (OSError, ValueError) as exc:
            _fail(record.id, "graph_roles", f"graph cannot be read: {exc}")
        if not isinstance(nodes, Mapping):
            _fail(record.id, "graph_roles", "graph must be an object")
        check_binding_roles(binding["graph_roles"], record.id, nodes, record.contract, binding)


def background_sink_input(nodes: Mapping[str, Any], sink_id: str, role: Mapping[str, Any]) -> str | None:
    """A declared input wins; legacy roles identify the unique link shared with the processor."""
    if isinstance(role.get("input"), str):
        return role["input"]
    sink, processor = _inputs(nodes.get(sink_id)), _inputs(nodes.get(str(role.get("processor"))))
    matches = [name for name, value in sink.items()
               if isinstance(value, list) and len(value) == 2 and value in processor.values()]
    return matches[0] if len(matches) == 1 else None
