"""Subject selection for character replace (SCAIL-2 + SAM 3.1).

SCAIL-2 replaces the people that SAM 3 tracks in the driving video. With the
text prompt `person` SAM 3 tracks every person it finds, background people
included, so a clip with two men and a crowd gave a reference with one identity
and four tracked people. Targeting now works in three ways:

* default: replace the largest tracked person (index 0, tracks sorted by area at
  their first frame), and warn when more than one person was tracked;
* `subject_index`: pick another tracked person by that order;
* `source_point_x` / `source_point_y`: a point (0 to 1, from the top left) on the
  person in the first frame. SAM 3 segments that point and tracks only that person.

Picking the person is not enough. The reference character must also look like it
belongs where that person is, so `add_reference_fit` rescales and places it (see
there). Measured on a two-man clip: without it the model drew a large extra
woman next to the man and left him in place; with it she replaced him.

Nothing here talks to ComfyUI. The route applies these helpers to the graph.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Mapping

# The nodes of the graph this module edits are named by the workflow's binding (``graph_roles.subject`` in its manifest),
# not constants: the graph file can change its node ids without a code change.
ROLE_KEYS = (
    "first_frame_node", "track_node", "color_mask_node", "probe_node", "point_detect_node", "sam_model_node",
    "reference_raw_node", "reference_text_node", "reference_detect_node", "reference_cropped_node", "fit_canvas_node",
)

# The request inputs that pick a person. The fit is an input of the same step, so a page shows the four together or not at all.
PICK_INPUTS = ("source_point_x", "source_point_y", "subject_index")
PERSON_INPUTS = (*PICK_INPUTS, "reference_fit")

# The ids `add_reference_fit` gives its own nodes, besides the fit canvas (a role). A role or a graph node must not use them.
_FRAGMENTS = json.loads(
    (Path(__file__).resolve().parent.parent / "registry/graph_fragments/video_reference_fit.json").read_text(encoding="utf-8")
)
FIT_IDS = tuple(node_id for node_id in _FRAGMENTS["fit"] if not node_id.startswith("${"))


def _fragment(name: str, values: Mapping[str, Any]) -> dict[str, Any]:
    """Instantiate ordered graph data without mutating the cached template."""
    def bind(value: Any) -> Any:
        if isinstance(value, str) and value.startswith("${") and value.endswith("}"):
            return values[value[2:-1]]
        if isinstance(value, dict):
            return {bind(key): bind(item) for key, item in value.items()}
        if isinstance(value, list):
            return [bind(item) for item in value]
        return value

    return bind(_FRAGMENTS[name])


_SCORES = re.compile(r"'scores':\s*\[([^\]]*)\]")


class SubjectError(ValueError):
    def __init__(self, message: str, param: str):
        super().__init__(message)
        self.param = param


class SubjectRoleError(ValueError):
    """The workflow's node roles do not fit its graph: a manifest problem, found when the manifest is checked."""


def _object(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def binding_roles(contract: Mapping[str, Any], binding: Any) -> dict[str, Any] | None:
    """The nodes one binding names for subject selection, or None when it names none. The two size nodes are the ones its
    map gives the width and height inputs to, so a manifest names each node once."""
    roles = _object(_object(binding).get("graph_roles"))
    if "subject" not in roles:
        return None
    named = _object(_object(contract.get(contract.get("capability"))).get("roles"))
    targets = [_object(binding.get("map")).get(named.get(side, side)) for side in ("width", "height")]
    first = [_object(found[0]).get("node") if isinstance(found, (list, tuple)) and found else None for found in targets]
    return {**_object(roles["subject"]), "size_node": first}


def subject_roles(contract: Mapping[str, Any]) -> dict[str, Any] | None:
    """The subject selection nodes of a manifest: what both video routes edit its graph with. None: it selects nobody."""
    found = (binding_roles(contract, binding) for binding in _object(contract.get("bindings")).values())
    return next((roles for roles in found if roles is not None), None)


def route_picks(contract: Mapping[str, Any]) -> bool:
    """True when picking the person is the route's work: the manifest names the nodes, keeps a pick input out of its graph,
    or has the older switch ``select_subject``, which says so without the nodes. A workflow whose graph takes an input of
    the same name, and has none of these, does its own pick."""
    bindings = [_object(binding) for binding in _object(contract.get("bindings")).values()]
    left_to_route = any(name in PICK_INPUTS for binding in bindings for name in binding.get("edge_only_inputs") or ())
    switched = _object(contract.get(contract.get("capability"))).get("select_subject")
    return bool(left_to_route or switched) or subject_roles(contract) is not None


def joins_segments(contract: Mapping[str, Any]) -> bool:
    """True for a workflow that builds a long clip from segments. Its graph is built, not filled, and no step picks a person."""
    return bool(_object(contract.get(contract.get("capability"))).get("chain"))


def pick_unserved(contract: Mapping[str, Any]) -> bool:
    """True when a person input this workflow declares cannot do its work: the route has to pick and has no nodes to do it
    with, or the clip is joined from segments."""
    return joins_segments(contract) or (route_picks(contract) and subject_roles(contract) is None)


def asked_pick(block: Mapping[str, Any]) -> str | None:
    """The input with which this request picks a person, or None. ``subject_index`` 0 is the default, not a pick."""
    return next((name for name in PICK_INPUTS if name in block and (name != "subject_index" or explicit_selection(block))), None)


def refuse_unserved_pick(contract: Mapping[str, Any], block: Mapping[str, Any]) -> None:
    """Refuse a request that picks a person in a workflow that cannot: its video would show the wrong person replaced.
    ``contract`` is that of the workflow that runs, after the switch to a variant for a picture or a long clip."""
    asked = asked_pick(block)
    if asked is None:
        return
    if joins_segments(contract):
        raise SubjectError(
            "This workflow cannot pick a person in a clip that is joined from segments, as a long clip or one with shots is. "
            "Leave out subject_index, source_point_x and source_point_y, or ask for one short clip without shots.", asked)
    takes_it = asked in (contract.get("inputs") or {}) or subject_roles(contract) is not None
    if not takes_it or pick_unserved(contract):
        raise SubjectError(
            "This workflow cannot pick a person, because it does not say which nodes of its graph find and follow one. "
            "Leave out subject_index, source_point_x and source_point_y, or ask the owner to name those nodes in "
            "graph_roles.subject, in the binding of this workflow.", asked)


def check_binding(contract: Mapping[str, Any], binding: Mapping[str, Any], graph: Mapping[str, Any] | None) -> None:
    """Refuse a binding whose subject selection cannot work. Without its graph only the names are checked."""
    roles = binding_roles(contract, binding) or {}
    unknown = sorted(set(roles) - {*ROLE_KEYS, "size_node"})
    if unknown or "size_node" in _object(binding["graph_roles"]["subject"]):
        raise SubjectRoleError(f"graph_roles.subject: unknown key {unknown or ['size_node']}")
    if not all(isinstance(node, str) for node in roles["size_node"]):
        raise SubjectRoleError("subject select needs a width and a height input, each bound to a node of the graph")
    check_roles(roles, graph)


def check_roles(roles: Mapping[str, Any], graph: Mapping[str, Any] | None) -> None:
    """Refuse a subject-select workflow whose roles are missing, or name a node the graph does not hold.

    ``point_detect_node`` and ``fit_canvas_node`` are ids for nodes that the edits add, so they must not be in the graph.
    """
    missing = [key for key in ROLE_KEYS if not isinstance(roles.get(key), str)]
    size = roles.get("size_node")
    if missing or not (isinstance(size, list) and len(size) == 2):
        raise SubjectRoleError(f"subject select needs the node roles {sorted(missing) or ['size_node']}")
    added = {"point_detect_node", "fit_canvas_node"}
    if roles["point_detect_node"] == roles["fit_canvas_node"]:
        raise SubjectRoleError("point_detect_node and fit_canvas_node name the same node id (fit_canvas_node)")
    taken = sorted({*FIT_IDS} & ({*(graph or ())} | {roles[key] for key in added}))
    if taken:
        raise SubjectRoleError(f"node ids {taken} are generated by the reference fit, so the graph and the added roles must not use them")
    if graph is None:
        return
    absent = [key for key in ROLE_KEYS if key not in added and roles[key] not in graph]
    clashing = [key for key in added if roles[key] in graph]
    if absent or clashing:
        raise SubjectRoleError(f"node roles {sorted(absent)} name no node of the graph; {sorted(clashing)} name one that exists")


def explicit_selection(block: Mapping[str, Any]) -> bool:
    """True when the caller chose the person (an index other than the default, or a point)."""
    index = str(block.get("subject_index", "")).strip()
    return ("source_point_x" in block) or (index not in ("", "0"))


def _point(block: Mapping[str, Any]) -> tuple[float, float] | None:
    """The selection point as fractions, or None when the request names no point."""
    has_x, has_y = "source_point_x" in block, "source_point_y" in block
    if has_x != has_y:
        raise SubjectError("source_point_x and source_point_y go together", "source_point_x")
    if not has_x:
        return None
    for name in ("source_point_x", "source_point_y"):
        value = block[name]
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0.0 <= float(value) <= 1.0:
            raise SubjectError(f"{name} must be a number from 0 to 1", name)
    return float(block["source_point_x"]), float(block["source_point_y"])


def validate_selection(block: Mapping[str, Any]) -> None:
    """Check the request's person selection without touching a graph.

    The route calls this before it uploads the source video and the reference
    picture, so a selection it refuses leaves no files in the graph engine's
    input directory. `apply_point` reads the point through the same helper.
    """
    if "subject_index" in block and ("source_point_x" in block or "source_point_y" in block):
        raise SubjectError("send subject_index or a source point, not both", "subject_index")
    index_text = str(block.get("subject_index", "0")).strip()
    if not re.fullmatch(r"\d+(,\d+)*", index_text):
        raise SubjectError("subject_index must be a number like 0 or a list like 0,2", "subject_index")
    _point(block)


def apply_point(workflow: dict[str, Any], block: Mapping[str, Any], width: int, height: int,
                roles: Mapping[str, Any]) -> bool:
    """Rewire the graph to track only the person under a point. Return True if applied."""
    validate_selection(block)
    point = _point(block)
    if point is None:
        return False
    x = int(round(point[0] * (width - 1)))
    y = int(round(point[1] * (height - 1)))
    track_node, point_node, color_node = roles["track_node"], roles["point_detect_node"], roles["color_mask_node"]
    workflow.update(_fragment("point", {
        **roles, "positive_coords": json.dumps([{"x": x, "y": y}]),
    }))
    track = workflow[track_node]["inputs"]
    track.pop("conditioning", None)
    track["initial_mask"] = [point_node, 0]
    track["max_objects"] = 1
    workflow[color_node]["inputs"]["object_indices"] = "0"
    return True


def add_reference_fit(workflow: dict[str, Any], roles: Mapping[str, Any]) -> None:
    """Fit the reference character to the size and place of the person it replaces.

    SCAIL-2 reads the reference image as the character's look AND layout. The old
    graph centre-cropped the reference to the output frame, which cut the head and
    feet off a square portrait, and it left the character at whatever scale the
    image had. With other people in the clip the model then drew a large extra
    figure next to the person it should have replaced. This adds nodes that
    (1) cut the character out of the full reference with its SAM 3 mask, (2) scale it to the
    height of the selected person in the first frame, and (3) paste it at that
    person's position on a grey canvas of the output size. The fitted canvas then
    replaces the cropped reference for the CLIP vision features, the reference
    image and the reference mask.
    """
    g = workflow
    color, detect = roles["color_mask_node"], roles["reference_detect_node"]
    cropped, canvas_id = roles["reference_cropped_node"], roles["fit_canvas_node"]
    width_node, height_node = roles["size_node"]
    g.update(_fragment("fit", {
        **roles, "width_node": width_node, "height_node": height_node,
        "object_indices": g[color]["inputs"]["object_indices"],
        "sort_by": g[color]["inputs"]["sort_by"],
    }))
    # Use the fitted canvas wherever the cropped reference was used.
    canvas = [canvas_id, 0]
    for node in g.values():
        for key, value in node.get("inputs", {}).items():
            if value == [cropped, 0]:
                node["inputs"][key] = canvas
    g[detect]["inputs"]["image"] = canvas


def tracked_count(history_outputs: Mapping[str, Any] | None, probe_node: str) -> int | None:
    """Number of tracked people, read from the probe node's text (a repr of the
    SAM 3 track data that ends with one score per tracked object). ``probe_node`` is the workflow's role."""
    node = (history_outputs or {}).get(probe_node)
    texts = node.get("text") if isinstance(node, Mapping) else None
    if not texts:
        return None
    match = _SCORES.search(str(texts[0]))
    if not match:
        return None
    return len([part for part in match.group(1).split(",") if part.strip()])


def warnings_for(count: int | None, *, explicit: bool, subject: str) -> list[str]:
    if count is None:
        return []
    if count == 0:
        return [f"No person matching '{subject}' was found in the source video; the result may show no replacement. "
                "Try source_subject 'person', or source_point_x/source_point_y."]
    if count > 1 and not explicit:
        return [f"{count} people matched '{subject}' in the source video (background people count). "
                "Only the largest one (subject_index 0) was replaced. To pick another, set "
                "extensions.com.azizam.workflow.subject_index (0 = largest at first appearance, 1 = next, ...) or "
                "source_point_x/source_point_y (0 to 1, a point on the person in the first frame)."]
    return []
