"""Published video limits: what a client may ask for, read from the workflows' manifests and the ``videos`` config.

The gateway enforces these in ``proxy.py``; this module only reports them so clients
(``/gateway/v1/capabilities``, ``x-azizam-workflows``) need not hard-code them.
"""

from __future__ import annotations

from functools import cache
from typing import Any, Iterable, Mapping

from gateway import video_grid
from gateway.discovery import bundled_workflow_manifests
from gateway.workflow_identity import compatibility_name

DEFAULT_MAX_TOTAL_SECONDS = 40.0
DEFAULT_CHAIN_SEGMENT_SECONDS = 8.0


def _number(value: Any) -> float | int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(value) if float(value).is_integer() else float(value)


def _chain_workflow(workflows: Mapping[str, Any], spec: Mapping[str, Any]) -> tuple[str, Mapping[str, Any]] | None:
    """The chain workflow a workflow's long requests run on (itself, or its ``chain_workflow``)."""
    if spec.get("builder"):
        return None  # itself a chain; handled by the caller
    target = spec.get("chain_workflow")
    chain = workflows.get(target) if isinstance(target, str) else None
    if isinstance(chain, Mapping) and chain.get("builder"):
        return str(target), chain
    return None


def video_limits(videos_cfg: Mapping[str, Any] | None) -> dict[str, dict[str, Any]]:
    """Per-workflow limits keyed by workflow id.

    * ``max_total_seconds`` - cap on the stitched length of a long video, source included
      (``videos.max_total_seconds``). Only workflows that can chain have it.
    * ``segment_seconds`` - longest single segment of that chain (``chain_segment_seconds``,
      per workflow, else the global default).
    * ``chain_workflow`` - the workflow that serves long requests, when it is not this one.
    * ``min_seconds`` / ``max_seconds`` - declared length range of a plain (non-chain) workflow.
    * ``frame_rate``, ``default_size``, ``max_size`` - as declared.
    """
    cfg = videos_cfg or {}
    workflows = cfg.get("workflows") or {}
    total = _number(cfg.get("max_total_seconds", DEFAULT_MAX_TOTAL_SECONDS))
    default_segment = _number(cfg.get("chain_segment_seconds", DEFAULT_CHAIN_SEGMENT_SECONDS))
    out: dict[str, dict[str, Any]] = {}
    for workflow_id, raw in workflows.items():
        if not isinstance(workflow_id, str) or not isinstance(raw, Mapping):
            continue
        limits: dict[str, Any] = {}
        is_chain = bool(raw.get("builder"))
        linked = _chain_workflow(workflows, raw)
        chain_spec = raw if is_chain else (linked[1] if linked else None)
        if chain_spec is not None:
            limits["max_total_seconds"] = total
            limits["segment_seconds"] = _number(chain_spec.get("chain_segment_seconds", default_segment))
            if linked:
                limits["chain_workflow"] = linked[0]
        if not is_chain:
            for key in ("min_seconds", "max_seconds"):
                value = _number(raw.get(key))
                if value is not None:
                    limits[key] = value
        for key in ("frame_rate",):
            value = _number(raw.get(key))
            if value is not None:
                limits[key] = value
        for key in ("default_size", "max_size"):
            if isinstance(raw.get(key), str):
                limits[key] = raw[key]
        if raw.get("may_turn") is True:
            limits["may_turn"] = True
        out[workflow_id] = limits
    return out


def workflow_video_limits(
    records: Iterable[Any], videos_cfg: Mapping[str, Any] | None
) -> dict[str, dict[str, Any]]:
    """The limits of every video workflow, by its public name and by its registry id."""
    records = list(records)
    cfg = videos_cfg or {}
    published = video_limits({**cfg, "workflows": video_grid.workflow_table(records, {"videos": cfg})})
    for record in records:
        limits = published.get(record.id) or published.get(compatibility_name(record.contract))
        if limits and video_grid.video_facts(record) is not None:
            published[record.id] = dict(limits)
    return published


def limits_for_workflow(
    published: Mapping[str, Mapping[str, Any]], workflow: str | None
) -> Mapping[str, Any]:
    """Limits for a workflow by its public name or its registry id; empty when it has none."""
    return published.get(workflow, {}) if workflow else {}


@cache
def _release_names() -> Mapping[str, str]:
    """The registry id of every video workflow the release ships, by its public name."""
    return {compatibility_name(contract): workflow_id for workflow_id, contract in bundled_workflow_manifests().items()
            if video_grid.video_facts(contract) is not None}


def workflow_id_for_video_key(key: str) -> str | None:
    """Registry workflow id for a shipped video workflow's public name, or for that id itself.

    Only the release's own manifests count: an owner's workflow that answers to a shipped name does not take that name
    in an access check. Any other name is None; it is not a workflow id guessed from its name.
    """
    names = _release_names()
    return key if key in names.values() else names.get(key)
