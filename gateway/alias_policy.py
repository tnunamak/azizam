"""Pure request-target resolution from service-declared alias policy data.

This module owns the value-only policy path used to resolve a public model
name to one service-scoped base and optional alias overlay.  It deliberately
has no access to gateway startup, stores, registry recovery, or network clients.
"""
from __future__ import annotations

import copy
from dataclasses import dataclass, replace
from typing import Any, Mapping, Sequence

from gateway.model_routes import ModelRouteIndex, RouteEdge, compile_model_routes, is_local_service, model_records


@dataclass(frozen=True)
class ResolvedRequestTarget:
    """The one data-derived request-policy target for a public model name."""

    requested_model: str
    logical_service_id: str
    base_model_id: str
    base_transform_specs: tuple[str | dict[str, Any], ...]
    alias_overlay_specs: tuple[str | dict[str, Any], ...]
    routes: tuple[RouteEdge, ...] = ()
    # The levels the base record of a local model lists. Empty for one that lists none, and for a plan's or a paid
    # provider's model: that one refuses a level it lacks, and raising a level there would spend someone's money.
    reasoning_efforts: tuple[str, ...] = ()


class AliasPolicyResolutionError(ValueError):
    """A required public alias has no single declared logical policy."""


def service_model_records(service_cfg: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """Normalize the supported in-memory model-record shapes."""
    raw_models = service_cfg.get("models")
    if isinstance(raw_models, Mapping):
        return [
            {"id": model_id, **dict(raw)}
            if isinstance(raw, Mapping)
            else {"id": model_id, "upstream_model": raw}
            for model_id, raw in raw_models.items()
        ]
    if isinstance(raw_models, (list, tuple)):
        return [raw for raw in raw_models if isinstance(raw, Mapping)]
    return []


def transform_specs(raw: Any) -> list[str | dict[str, Any]]:
    """Keep the declared request-transform specs without interpreting them."""
    if not isinstance(raw, (list, tuple)):
        return []
    return [
        _copy_transform_value(spec)
        for spec in raw
        if (isinstance(spec, str) and spec) or isinstance(spec, Mapping)
    ]


def _copy_transform_value(value: Any) -> Any:
    # Snapshots freeze mappings and lists recursively; request transforms need
    # an independent mutable copy, just as they do for an ordinary config.
    if isinstance(value, Mapping):
        return {key: _copy_transform_value(child) for key, child in value.items()}
    if isinstance(value, (list, tuple)):
        return [_copy_transform_value(child) for child in value]
    return copy.deepcopy(value)


def per_backend_transform_specs(
    service_id: str,
    *,
    model_name: str = "",
    runtime_config: Mapping[str, Any],
) -> list[str | dict[str, Any]]:
    """Return service then exact-public-model transform specs from data."""
    if not service_id:
        return []
    backends = runtime_config.get("backends")
    if not isinstance(backends, Mapping):
        return []
    service_cfg = backends.get(service_id)
    if not isinstance(service_cfg, Mapping):
        return []
    specs = transform_specs(service_cfg.get("transforms"))
    if not model_name:
        return specs
    normalized_model = _normalize_model_id(model_name)
    for item in service_model_records(service_cfg):
        public_names = (item.get("model_group"), item.get("id"))
        if any(_normalize_model_id(str(name or "")) == normalized_model for name in public_names):
            specs.extend(transform_specs(item.get("transforms")))
            break
    return specs


def resolve_request_target(
    requested_model: Any,
    *,
    runtime_config: Mapping[str, Any],
    service_id: str | None = None,
    required: bool = False,
    aliases_only: bool = False,
    route_index: ModelRouteIndex | None = None,
) -> ResolvedRequestTarget | None:
    """Resolve a public model to one service-scoped base and alias overlay."""
    if not isinstance(requested_model, str) or not requested_model:
        return None
    backends = runtime_config.get("backends")
    if not isinstance(backends, Mapping):
        backends = {}
    candidates = [service_id] if service_id else list(backends)
    normalized_requested = _normalize_model_id(requested_model)
    matches: list[tuple[str, Mapping[str, Any], Mapping[str, Any]]] = []
    for candidate_service_id in candidates:
        if not candidate_service_id:
            continue
        service_cfg = backends.get(candidate_service_id)
        if not isinstance(service_cfg, Mapping):
            continue
        records = service_model_records(service_cfg)
        by_id = {
            str(record.get("id") or "").strip(): record
            for record in records
            if str(record.get("id") or "").strip()
        }
        matching_records = [
            record
            for record in records
            if service_id is not None or record.get("execution_only") is not True
            if not aliases_only or record.get("base_model_id") not in (None, "")
            if normalized_requested in {
                _normalize_model_id(str(record.get("id") or "")),
                _normalize_model_id(str(record.get("model_group") or "")),
            }
        ]
        if not matching_records:
            continue
        if len(matching_records) != 1:
            raise AliasPolicyResolutionError(
                f"model {requested_model!r} is ambiguous within service {candidate_service_id!r}"
            )
        alias = matching_records[0]
        alias_id = str(alias.get("id") or "").strip()
        base_id = str(alias.get("base_model_id") or alias_id).strip()
        base = by_id.get(base_id)
        if base is None:
            raise AliasPolicyResolutionError(
                f"model {requested_model!r} in service {candidate_service_id!r} "
                f"has no declared base policy {base_id!r}"
            )
        matches.append((str(candidate_service_id), alias, base))
    index = route_index or compile_model_routes({sid: {"config": cfg} for sid, cfg in backends.items()})
    if not aliases_only and (service_id is None or not matches):
        edge = index.pins.get(requested_model)
        if edge is not None and (service_id is None or service_id == edge.service_id):
            owner_sid, owner_mid = index.pin_owners[requested_model]
            owner = next(row for row in service_model_records(backends[owner_sid]) if row.get("id") == owner_mid)
            return ResolvedRequestTarget(requested_model, owner_sid, owner_mid,
                                         tuple(transform_specs(owner.get("transforms"))), (), (edge,),
                                         _local_levels(backends[owner_sid], owner))
    if not matches:
        if required:
            raise AliasPolicyResolutionError(
                f"model {requested_model!r} has no declared logical alias policy"
            )
        return None
    if len(matches) != 1:
        services = sorted(service for service, _, _ in matches)
        raise AliasPolicyResolutionError(
            f"model {requested_model!r} has ambiguous logical alias policies in {services}"
        )
    logical_service_id, alias, base = matches[0]
    alias_id = str(alias.get("id") or "").strip()
    base_id = str(alias.get("base_model_id") or alias_id).strip()
    return ResolvedRequestTarget(
        requested_model=requested_model,
        logical_service_id=logical_service_id,
        base_model_id=base_id,
        base_transform_specs=tuple(transform_specs(base.get("transforms"))),
        alias_overlay_specs=tuple(transform_specs(alias.get("policy_overlay"))),
        routes=index.by_model.get((logical_service_id, base_id), (RouteEdge(f"{logical_service_id}/{base_id}", logical_service_id, base_id),)),
        reasoning_efforts=_local_levels(backends[logical_service_id], base),
    )


def _local_levels(service: Mapping[str, Any], record: Mapping[str, Any]) -> tuple[str, ...]:
    return tuple(record.get("reasoning_efforts") or ()) if is_local_service(service) else ()


def request_adjustments(
    target: ResolvedRequestTarget, service_specs: Sequence[str | dict[str, Any]],
) -> list[str | dict[str, Any]]:
    """A request's adjustments in order: the service's, the model's, the name's.

    Settling the level stands first and runs in the final phase, so it sees what the name asked for and every other
    final adjustment sees the settled level.
    """
    settle = ["settle-reasoning-effort"] if target.reasoning_efforts else []
    return [*settle, *service_specs, *target.base_transform_specs, *target.alias_overlay_specs]


def resolve_public_target(snapshot: Any, requested_model: Any) -> ResolvedRequestTarget | None:
    """Resolve a request's model name against a registry snapshot, as chat dispatch does.

    A name that no record declares may still be a dynamic model alias; it then
    resolves as its owner, keeping the name the caller sent. Raises
    ``AliasPolicyResolutionError`` like ``resolve_request_target``.
    """
    runtime = {"backends": {sid: row.get("config") or {} for sid, row in snapshot.services.items()}}
    target = resolve_request_target(requested_model, runtime_config=runtime, route_index=snapshot.model_routes)
    if target is None and isinstance(requested_model, str):
        alias_owner = snapshot.names.owner("model_alias", requested_model)
        if alias_owner is not None and alias_owner.id != requested_model:
            target = resolve_request_target(alias_owner.id, runtime_config=runtime, route_index=snapshot.model_routes)
            if target is not None:
                target = replace(target, requested_model=requested_model)
    return target


def enters_route_dispatch(snapshot: Any, target: ResolvedRequestTarget) -> bool:
    """True when ``target`` runs through the route dispatcher: a declared route group, or a model of a connected plan.

    Any other target is an ordinary singleton with no private deployment, served by its own executor.
    """
    service = snapshot.services[target.logical_service_id]
    config = service.get("config") or {}
    base = next(row for row in model_records(config) if row.get("id") == target.base_model_id)
    source = config.get("credential_source") or {}
    return "routes" in base or source.get("kind") in {"connection", "cli-session"}


def _normalize_model_id(model_name: str) -> str:
    return (model_name or "").strip().lower()
