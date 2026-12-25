"""The facts a video request is checked and sized against, read from a workflow manifest (CODE_TO_DATA S7, section 2).

A video manifest carries one optional section named after its capability: the role each size, length and picture input
plays, the size and length limits, the frame grid, which workflow takes over for a picture or a long clip, what a request
must supply, and how a long clip is joined. This module reads that section into frozen types and applies the two numeric
rules that used to live in ``proxy.py``: the frame grid (``seconds_to_length``) and the size clamp (``resolve_size``). It
names no model, engine or workflow; the manifest is the only place those numbers live.

``proxy._seconds_to_length`` and ``proxy._parse_size_clamped`` are the old copies. They stay until the old create path
goes (V5c), and the tests hold the two to the same answers over a sweep, so there is one rule with two readers, not two
rules.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from types import MappingProxyType, SimpleNamespace
from typing import Any
from pathlib import Path

import json
import math

import jsonschema
import yaml

from gateway import config_layers as layers, domain_rows, video_subject
from gateway.workflow_identity import compatibility_name


_REGISTRY_DIR = Path(__file__).resolve().parent.parent / "registry"
BUNDLED_PATH = _REGISTRY_DIR / "video_grid.yml"
SCHEMA_PATH = _REGISTRY_DIR / "video_grid.schema.json"



def _checked_fact_rules(document: Mapping[str, Any]) -> Mapping[str, Any]:
    """Reject an incomplete projection before it can produce missing video facts."""
    source = document.get("workflow_fact_source") or {}
    facts = source.get("facts") or {}
    required = {"size": ("default", "max", "multiple", "may_turn"),
                "length": ("min_seconds", "max_seconds"), "grid": ("fps", "step", "offset")}
    for group, names in required.items():
        fields = facts.get(group)
        if not isinstance(fields, Mapping):
            raise ValueError(f"workflow_fact_source.facts.{group}: missing group")
        for name in names:
            rule = fields.get(name)
            path = f"workflow_fact_source.facts.{group}.{name}"
            if not isinstance(rule, Mapping):
                raise ValueError(f"{path}: missing rule")
            for key in ("key", "default"):
                if key not in rule:
                    raise ValueError(f"{path}.{key}: missing field")
    step = facts["grid"]["step"]["default"]
    if type(step) is not int or step <= 0:
        raise ValueError("workflow_fact_source.facts.grid.step.default must be a positive integer")
    return facts

def _load_document(path: Path) -> dict[str, Any]:
    """Read and validate the defaults and wire reasons together."""
    try:
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
        checked = document
        if isinstance(document, dict):
            reasons = document.get("stride_reasons")
            if isinstance(reasons, dict):
                by_step = reasons.get("by_step")
                if isinstance(by_step, dict):
                    if any(type(step) is not int or step <= 0 for step in by_step):
                        raise ValueError("stride_reasons.by_step keys must be positive integers (not bools)")
                    checked = {
                        **document,
                        "stride_reasons": {
                            **reasons,
                            "by_step": {str(step): reason for step, reason in by_step.items()},
                        },
                    }
        schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
        jsonschema.Draft202012Validator(schema).validate(checked)
        _checked_fact_rules(document)
        defaults = document["grid_defaults"]
        for key in ("length_step", "length_offset", "minimum_side"):
            if type(defaults[key]) is not int:
                raise ValueError(f"grid_defaults.{key} must be an exact integer (not bool or float)")
        if any(type(side) is not int for side in defaults["size_when_unparsed"]):
            raise ValueError("grid_defaults.size_when_unparsed must contain exact integers (not bools or floats)")
    except (OSError, UnicodeError, ValueError, TypeError, yaml.YAMLError, jsonschema.ValidationError) as error:
        raise ValueError(f"{path}: invalid video grid registry: {error}") from error
    return document


def _stride_reasons(document: dict[str, Any]) -> dict[str, Any]:
    return {
        "default": document["stride_reasons"]["default"],
        "by_step": dict(document["stride_reasons"]["by_step"]),
    }


def load_stride_reasons(path: Path = BUNDLED_PATH) -> dict[str, Any]:
    """Read validated wire reasons, preserving integer step keys for callers."""
    return _stride_reasons(_load_document(path))


_DOCUMENT = _load_document(BUNDLED_PATH)
_STRIDE_REASONS = _stride_reasons(_DOCUMENT)
_GRID_DEFAULTS = MappingProxyType(_DOCUMENT["grid_defaults"])
_LENGTH_STEP = _GRID_DEFAULTS["length_step"]
_LENGTH_OFFSET = _GRID_DEFAULTS["length_offset"]


def stride_reason(step: int | None) -> str:
    """Published duration-adjustment reason for the frame grid used by a request."""
    return _STRIDE_REASONS["by_step"].get(step, _STRIDE_REASONS["default"])


DEFAULT_SIZE_WHEN_UNPARSED = tuple(_GRID_DEFAULTS["size_when_unparsed"])
MINIMUM_SIDE = _GRID_DEFAULTS["minimum_side"]
SEED_FIELDS: tuple[str, ...] = tuple(_DOCUMENT["seed_fields"])
DEFAULT_SIZE_MULTIPLE = _DOCUMENT["workflow_fact_source"]["facts"]["size"]["multiple"]["default"]


@dataclass(frozen=True)
class SizeSpec:
    default: str        # "WxH", used when the request sends no size
    max: str            # "WxH", a larger request is clamped to it, never refused
    multiple: int = DEFAULT_SIZE_MULTIPLE
    may_turn: bool = False


@dataclass(frozen=True)
class LengthSpec:
    min_seconds: float
    max_seconds: float
    default_seconds: float | None = None


@dataclass(frozen=True)
class GridSpec:
    """The frame count of a clip is ``step * k + offset``. ``fps`` is the rate when the request sends none."""

    fps: float
    step: int = _LENGTH_STEP
    offset: int = _LENGTH_OFFSET
    min_frames: int | None = None
    max_frames: int | None = None


@dataclass(frozen=True)
class ChainFacts:
    """A workflow that joins segments: the graph template that builds the chain, and the longest segment it takes.
    An older manifest says ``chain: true`` and names no template; its row does, with ``builder``."""

    template: str | None = None
    segment_seconds: float | None = None


@dataclass(frozen=True)
class VideoManifest:
    roles: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    size: SizeSpec | None = None
    length: LengthSpec | None = None
    grid: GridSpec | None = None
    variants: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    requires: frozenset[str] = frozenset()
    select_subject: bool = False
    chain: ChainFacts | None = None


def video_facts(entry: Any) -> VideoManifest | None:
    """The typed section of a registry entry (anything with a ``contract`` mapping) or of a contract mapping itself.
    ``None`` when the manifest has none. The section is the one named by the manifest's own capability."""
    contract = entry if isinstance(entry, Mapping) else getattr(entry, "contract", None)
    if not isinstance(contract, Mapping):
        return None
    raw = contract.get(contract.get("capability"))
    if not isinstance(raw, Mapping):
        return None
    size, length, grid, chain = raw.get("size"), raw.get("length"), raw.get("grid"), raw.get("chain")
    joined = chain if isinstance(chain, Mapping) else {}
    return VideoManifest(
        roles=MappingProxyType(dict(raw.get("roles") or {})),
        size=SizeSpec(default=size["default"], max=size["max"], multiple=int(size.get("multiple", DEFAULT_SIZE_MULTIPLE)),
                      may_turn=size.get("may_turn") is True) if size else None,
        length=LengthSpec(
            min_seconds=length["min_seconds"], max_seconds=length["max_seconds"],
            default_seconds=length.get("default_seconds")) if length else None,
        grid=GridSpec(
            fps=grid["fps"], step=int(grid.get("step", _LENGTH_STEP)), offset=int(grid.get("offset", _LENGTH_OFFSET)),
            min_frames=grid.get("min_frames"), max_frames=grid.get("max_frames")) if grid else None,
        variants=MappingProxyType(dict(raw.get("variants") or {})),
        requires=frozenset(raw.get("requires") or ()),
        select_subject=video_subject.subject_roles(contract) is not None,
        chain=ChainFacts(template=joined.get("template"), segment_seconds=joined.get("segment_seconds")) if chain else None,
    )


def reference_variants(
    manifest: VideoManifest,
    get_workflow: Callable[[str], Any | None],
    reference_input: Callable[[Any], str | None],
    facts_for: Callable[[Any], VideoManifest | None] = video_facts,
) -> list[tuple[Any, VideoManifest]]:
    """Variants whose declared role is the input carried by the create protocol's reference field.

    Share this relation between registry validation and request selection so a checked registry cannot select two
    variants. Missing workflows or sections retain the selector's existing fallback behavior.
    """
    eligible = []
    for role, workflow_id in manifest.variants.items():
        candidate = get_workflow(workflow_id)
        if candidate is None:
            continue
        candidate_manifest = facts_for(candidate)
        if candidate_manifest is None:
            continue
        candidate_input = reference_input(candidate)
        if candidate_input is not None and candidate_manifest.roles.get(role, role) == candidate_input \
                and all(candidate is not chosen for chosen, _ in eligible):   # two roles may name one workflow
            eligible.append((candidate, candidate_manifest))
    return eligible


def check_video_variants(records: Iterable[Any]) -> None:
    """Reject ambiguous reference variants after all registry records have loaded, before publishing the registry.

    Pass the complete registry's records (not a filtered public catalog). The check reads contracts and the current
    async request maps, just like create selection; it neither changes manifests nor depends on workflow spellings.
    """
    from gateway.workflow_openapi import reference_input

    by_id = {record.id: record for record in records}

    def reference_target(entry: Any) -> str | None:
        record = SimpleNamespace(id=entry.id, intent=entry.contract["intent"], contract=entry.contract)
        return reference_input(record, "async")

    for entry in by_id.values():
        manifest = video_facts(entry)
        if manifest is None:
            continue
        eligible = reference_variants(manifest, by_id.get, reference_target)
        if len(eligible) > 1:
            raise ValueError(f"{entry.id}: multiple variants accept the reference: {sorted(item.id for item, _ in eligible)!r}")


def seconds_to_length(seconds: float, frame_rate: float, *, step: int = _LENGTH_STEP, offset: int = _LENGTH_OFFSET) -> int:
    """The nearest frame count of the form ``step * k + offset`` for ``seconds`` at ``frame_rate``.

    Rounds to the nearest k, not down, so 3 s at 24 fps with step 8 and offset 1 gives 73 frames (3.0417 s). Python's
    ``round`` decides ties (banker's rounding); that is the rule the old create code used, kept exactly. Callers compare
    ``length / frame_rate`` with ``seconds`` to decide whether the duration was adjusted.
    """
    frames = max(1, int(round(seconds * frame_rate)))
    k = max(1, int(round((frames - offset) / float(step))))
    return k * step + offset


def frame_count(seconds: float, frame_rate: float | None, grid: GridSpec) -> int:
    """The frame count sent to the engine: the grid length at the request's rate (or the grid's), within the declared bounds."""
    length = seconds_to_length(seconds, frame_rate or grid.fps, step=grid.step, offset=grid.offset)
    if grid.min_frames is not None:
        length = max(length, grid.min_frames)
    if grid.max_frames is not None:
        length = min(length, grid.max_frames)
    return length


def _named_size(text: str) -> tuple[int, int] | None:
    """The (width, height) that ``WxH`` text names, with the x in either case; None for any other text."""
    try:
        width, height = (int(side) for side in (text or "").lower().split("x"))
    except ValueError:
        return None
    return (width, height) if min(width, height) > 0 else None


def parse_size(text: str) -> tuple[int, int]:
    """``WxH`` to (width, height), with the x in either case. Anything else, or a side of zero or less, is not a size: it
    gives the registry's ``size_when_unparsed``, not the workflow's own default."""
    return _named_size(text) or DEFAULT_SIZE_WHEN_UNPARSED


def _nearest(numerator: int, denominator: int) -> int:
    """The whole number nearest to the fraction, the smaller one on a tie. Integers only, so no side depends on rounding error."""
    return -((denominator - 2 * numerator) // (2 * denominator))


def size_fits(width: int | float, height: int | float, largest: tuple[int, int], *, may_turn: bool = False) -> bool:
    """A rectangle fits either the declared bounds or, when offered, their turned counterpart."""
    mw, mh = largest
    return (width <= mw and height <= mh) or (may_turn and width <= mh and height <= mw)


def resolve_size(requested: str | None, size: SizeSpec) -> tuple[int, int]:
    """The size a run uses: the request's (or the default when it sends none), each side floored to the multiple with the
    registry minimum-side floor. A size is adjusted, never refused.

    A size over the largest keeps its shape: the side that is furthest over takes the limit, and the other follows at the
    nearest multiple (the smaller of two equally near). Text that names no size has no shape to keep, so each side is cut."""
    text = requested or size.default
    width, height = parse_size(text)
    largest = parse_size(size.max)
    named = _named_size(text)
    if size.may_turn and named and (height - width) * (largest[1] - largest[0]) < 0:  # the other way up than the limit
        largest = largest[::-1]
    multiple = max(1, int(size.multiple))
    if named and (width > largest[0] or height > largest[1]):
        most = [max(1, side // multiple) for side in largest]      # the largest sides, counted in multiples
        if width * largest[1] >= height * largest[0]:              # wider than the limit's own shape
            columns, rows = most[0], min(most[1], _nearest(most[0] * height, width))
        else:
            columns, rows = min(most[0], _nearest(most[1] * width, height)), most[1]
        width, height = columns * multiple, rows * multiple
    width, height = min(width, largest[0]), min(height, largest[1])
    return max(MINIMUM_SIDE, (width // multiple) * multiple), max(MINIMUM_SIDE, (height // multiple) * multiple)


def workflow_config(config: Mapping[str, Any]) -> Mapping[str, Any]:
    """The limits an owner wrote for a workflow, by its name; a release ships none."""
    source = _DOCUMENT["workflow_fact_source"]
    return (config.get(source["section"]) or {}).get(source["table"]) or {}


def workflow_row(contract: Mapping[str, Any]) -> dict[str, Any]:
    """One manifest's facts under the names a configured row gives them; empty without a section."""
    facts = video_facts(contract)
    if facts is None:
        return {}
    bindings = (binding for binding in (contract.get("bindings") or {}).values() if isinstance(binding, Mapping))
    row: dict[str, Any] = {"file": next((binding["workflow"] for binding in bindings if binding.get("workflow")), None)}
    if facts.size:
        row.update(default_size=facts.size.default, max_size=facts.size.max, size_multiple=facts.size.multiple)
        if facts.size.may_turn:
            row["may_turn"] = True
    if facts.length:
        row.update(min_seconds=facts.length.min_seconds, max_seconds=facts.length.max_seconds)
        if facts.length.default_seconds is not None:
            row["default_seconds"] = facts.length.default_seconds
    if facts.grid:
        row.update(frame_rate=facts.grid.fps, length_step=facts.grid.step, length_offset=facts.grid.offset)
        if facts.grid.max_frames is not None:
            row["max_length"] = facts.grid.max_frames
    if domain_rows.IMAGE in facts.requires:
        row["requires_input_reference"] = True
    if "extensions" in facts.requires or "source" in facts.requires:
        row["requires_extensions"] = True
    if "source" in facts.requires:
        row["source_video_input"] = facts.roles.get("source")
    if facts.chain:
        if facts.chain.template is not None:
            row["builder"] = facts.chain.template
        if facts.chain.segment_seconds is not None:
            row["chain_segment_seconds"] = facts.chain.segment_seconds
    return row


# What the graph is and what the model takes. A manifest that says one of these has the last word on it.
_MANIFEST_DECIDES = ("file", "requires_input_reference", "requires_extensions", "source_video_input",
                     "size_multiple", "may_turn", "length_step", "length_offset")
_VARIANT_KEYS = ((domain_rows.IMAGE, "i2v_workflow"), ("long", "chain_workflow"))


def _names(contract: Mapping[str, Any]) -> tuple[str, ...]:
    """The names a row can be written under, the most exact first."""
    workflow_id = str(contract.get("id") or "")
    own = workflow_id.removeprefix(f"{contract.get('intent')}.")
    return workflow_id, f"{contract.get('capability')}-{own}", compatibility_name(contract)


def _owner_row(contract: Mapping[str, Any], config: Mapping[str, Any]) -> Mapping[str, Any]:
    rows = workflow_config(config)
    return next((rows[name] for name in _names(contract) if name in rows), {})


def _over(contract: Mapping[str, Any], owner: Mapping[str, Any]) -> dict[str, Any]:
    """The one place that decides between a workflow and its owner's row: each limit the row names wins, the rest stays.

    A raised limit ends where the inputs of the graph end (their ``maximum``), because a run checks those again."""
    row = workflow_row(contract)
    if not row or not owner:
        final = {**row, **owner}
        if "may_turn" in owner and not row.get("may_turn"):
            final["may_turn"] = False
        return final
    final = {**row, **owner, **{key: row[key] for key in _MANIFEST_DECIDES if key in row}}
    if "may_turn" in owner and not row.get("may_turn"):
        final["may_turn"] = False
    roles, inputs = video_facts(contract).roles, contract.get("inputs") or {}
    width, height, frames, rate = ((inputs.get(roles.get(role, role)) or {}).get("maximum", math.inf)
                                   for role in ("width", "height", "length", "frame_rate"))
    if "frame_rate" in final:
        final["frame_rate"] = min(final["frame_rate"], rate)
    if "max_length" in final:           # a longer request is shortened to it, so the seconds need no bound of their own
        final["max_length"] = min(final["max_length"], frames)
    elif "max_seconds" in final and frames < final["max_seconds"] * final.get("frame_rate", 0):
        final["max_seconds"] = math.floor(100 * frames / final["frame_rate"]) / 100
    if "max_size" in final:
        if final.get("may_turn"):
            bound_width, bound_height = parse_size(row["max_size"])
            width, height = min(width, bound_width), min(height, bound_height)
        asked = parse_size(final["max_size"])
        if asked[0] > width or asked[1] > height:
            final["max_size"] = f"{min(asked[0], width)}x{min(asked[1], height)}"
    return final


def configured_row(contract: Mapping[str, Any], config: Mapping[str, Any]) -> dict[str, Any]:
    """One workflow's row as it counts: its manifest's facts with the owner's limits over them. Empty with neither."""
    return _over(contract, _owner_row(contract, config))


def configured_manifest(contract: Mapping[str, Any], config: Mapping[str, Any],
                        workflow_id: Callable[[str], str | None]) -> VideoManifest | None:
    """The same as typed facts, for a route that reads those. ``workflow_id`` gives the id behind a workflow's name.
    A manifest without a section has its owner's row alone, and None without one."""
    found, owner = video_facts(contract), _owner_row(contract, config)
    if not owner:
        return found
    row = _over(contract, owner)
    base = found or VideoManifest(select_subject=video_subject.subject_roles(contract) is not None)
    limits = configured_facts(row)
    variants = {role: workflow_id(owner[key]) for role, key in _VARIANT_KEYS if owner.get(key)}
    required = {what for what, key in ((domain_rows.IMAGE, "requires_input_reference"), ("extensions", "requires_extensions"),
                                       ("source", "source_video_input")) if owner.get(key)}
    return replace(
        base, size=limits.size, length=replace(limits.length, default_seconds=row.get("default_seconds")),
        grid=replace(limits.grid, min_frames=base.grid.min_frames if base.grid else None, max_frames=row.get("max_length")),
        variants=MappingProxyType({**base.variants, **{role: found_id for role, found_id in variants.items() if found_id}}),
        requires=base.requires | required,
        chain=ChainFacts(row["builder"], row.get("chain_segment_seconds")) if row.get("builder") else base.chain)


# What a row could say about the graph before a manifest could. Nothing reads these keys; the rest of the row counts.
_NOT_READ = ("node_roles", "subject_select")


def row_problems(section: Mapping[str, Any], context: Mapping[str, Any]) -> list[layers.Problem]:
    """What an owner has to know about their rows. Nothing here refuses a row: a part that does not count is named."""
    table = _DOCUMENT["workflow_fact_source"]["table"]
    rows = section.get(table)
    if not isinstance(rows, Mapping) or not rows:
        return []
    saved = (context.get("registry") or {}).get("workflows")
    contracts = None                    # without the registry, as at import, nothing can be said about a workflow
    if isinstance(saved, Mapping):
        from gateway.discovery import bundled_workflow_manifests   # that module reads this one
        contracts = [*bundled_workflow_manifests().values(), *(
            record["manifest"] for record in saved.values() if isinstance(record, Mapping) and isinstance(record.get("manifest"), Mapping))]
    problems = []
    for name, row in rows.items():
        if not isinstance(row, Mapping):
            continue

        def tell(code: str, message: str) -> None:
            problems.append(layers.Problem(layers.join_pointer([table, name]), code, layers.DANGLING, message))

        for key in _NOT_READ:
            if key in row:
                tell("belongs_in_manifest", (
                    f"{key} is not read here any more; the rest of this row still counts. Say it in the workflow's own "
                    "manifest: bind each input to its nodes in `bindings.<engine>.map`, name the size, length and picture "
                    "inputs in `video.roles`, and name the nodes that pick a person in `graph_roles.subject`."))
        if contracts is None:
            continue
        contract = next((contract for contract in contracts if name in _names(contract)), None)
        if contract is None:
            tell("workflow_gone", (
                "There is no workflow of this name. A row only changes the limits of a workflow; it cannot be one. Save the "
                "workflow with its graph and its manifest under Workflows, and this row counts for it."))
            continue
        final = _over(contract, row)
        for key, value in row.items():
            if key in ("file", *_NOT_READ) or final[key] == value:
                continue
            why = ("follows from its graph and is said in its manifest" if key in _MANIFEST_DECIDES
                   else "is as far as its inputs go: to go further, save a copy whose inputs have a higher `maximum`")
            tell("workflow_decides", f"{key} is {value} here, but {final[key]} counts for this workflow. That {why}.")
    return problems


def workflow_rows(records: Iterable[Any], config: Mapping[str, Any] = MappingProxyType({})) -> dict[str, dict[str, Any]]:
    """The row of every workflow whose manifest has a section, by its public name. The first record of a name keeps it,
    as the name lookup does. A variant is named the same way, so a manifest is all a new workflow needs."""
    contracts = {record.id: record.contract for record in records}
    rows: dict[str, dict[str, Any]] = {}
    for contract in contracts.values():
        facts = video_facts(contract)
        name = compatibility_name(contract)
        if facts is None or name in rows:
            continue
        rows[name] = configured_row(contract, config)
        for role, key in _VARIANT_KEYS:
            if facts.variants.get(role) in contracts:
                rows[name].setdefault(key, compatibility_name(contracts[facts.variants[role]]))
    return rows


def workflow_table(records: Iterable[Any], config: Mapping[str, Any]) -> dict[str, Any]:
    """Every video workflow by name, as ``configured_row`` gives it, and an owner's row that belongs to none of them."""
    records = list(records)
    known = {name for record in records if video_facts(record) is not None for name in _names(record.contract)}
    return {**workflow_rows(records, config),
            **{name: row for name, row in workflow_config(config).items() if name not in known}}


def configured_facts(config: Mapping[str, Any]) -> VideoManifest:
    """The limits of a row, with the shipped default for each one it leaves out."""
    raw = {group: {name: config.get(rule["key"], rule["default"]) for name, rule in fields.items()}
           for group, fields in _checked_fact_rules(_DOCUMENT).items()}
    # video_facts reads the facts block named by an entry's capability; this projection has no entry, so it names its own block.
    return video_facts({"capability": "configured", "configured": raw})
