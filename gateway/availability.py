"""Shared service availability projection.

The projection is intentionally engine-agnostic. Callers provide declared
service records, optional probe evidence, and recent request receipts; this
module reduces those facts into one UI/API state.
"""

from __future__ import annotations

import time
import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from gateway import availability_reasons, receipt_store, service_registry, workflow_graph_files
from gateway.availability_reasons import FILE_MISSING, NOT_CONNECTED
from gateway.capabilities import Capability, resolve_capability_targets
from gateway.discovery import WorkflowRecord
from gateway.workflow_view import requirements_of
from gateway.model_presentation import starts_on_demand

READY_STATUSES = frozenset({"ready", "up", "ok", "healthy", "available"})
STARTING_STATUSES = frozenset({"starting", "warming"})
BUSY_STATUSES = frozenset({"busy"})
DOWN_STATUSES = frozenset({"down", "failed", "unhealthy", "unavailable", "stopped"})
SUCCESS_RECEIPT_STATUSES = frozenset({"ok", "success", "succeeded", "completed", "200"})
FAILED_RECEIPT_STATUSES = frozenset(
    {"error", "failed", "timed_out", "timeout", "cancelled", "disconnected", "500", "502", "503", "504"}
)
RECENT_EVIDENCE_WINDOW_S = 15 * 60
# Twice the status snapshot interval: receipts newer than the cached map's build are in this window.
CURRENT_RECEIPT_WINDOW_S = 30

# Evidence time fields (epoch seconds; absent when not known, never invented):
# - ``observed_at_s``: when the check or request that produced this evidence
#   happened. A failed check is observed at its attempt time.
# - ``last_attempt_at_s``: the latest check or proven request of this source.
# - ``last_success_at_s``: the latest successful check or request of this
#   source that this process has seen. Absent means no success is known; it
#   does not mean that none happened.
EVIDENCE_TIME_FIELDS = ("observed_at_s", "last_attempt_at_s", "last_success_at_s")


@dataclass(frozen=True)
class AvailabilityProjection:
    service_id: str
    enabled: bool
    configured: bool
    up: bool | None
    status: str
    reason: str
    measured: bool
    evidence: dict[str, Any]
    idle_startable: bool = False
    # A gateway-composed workflow names the engine that limits it.
    engine: str | None = None
    # The ``{"kind", "name"}`` of each model file or node its engine lacks (``required_files_missing``).
    missing: tuple[Mapping[str, str], ...] = ()

    @property
    def available(self) -> bool:
        return self.status in {"ready", "idle"}

    @property
    def held(self) -> bool:
        """The owner keeps it out of use for now: neither a fault nor switched off for good."""
        return self.status == "unavailable" and (self.evidence.get("kind") == "maintenance" or "since" in self.evidence)

    @property
    def not_connected(self) -> bool:
        """No engine of this install can run it."""
        return self.evidence.get("kind") == NOT_CONNECTED

    @property
    def message(self) -> str | None:
        """The sentence the owner's mode gives everyone: why, and since when. The other reasons are not for callers."""
        return self.reason if self.status == "unavailable" and "since" in self.evidence else None

    @property
    def pause(self) -> dict[str, str]:
        """``message`` and, when an end is planned, ``resumes_at`` (ISO 8601, UTC). Empty when no mode keeps it out of use."""
        if not self.message:
            return {}
        resumes_at = self.evidence.get("resumes_at")
        return {"message": self.message, **({"resumes_at": resumes_at} if resumes_at else {})}

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "available": self.available,
            "status": self.status,
            "reason": self.reason,
            "measured": self.measured,
            "enabled": self.enabled,
            "configured": self.configured,
            "up": self.up,
            "idle_startable": self.idle_startable,
            "evidence": _public_evidence(self.evidence),
            **self.pause,
            **({"engine": self.engine} if self.engine else {}),
            **({"reason_code": NOT_CONNECTED} if self.not_connected else
               {"reason_code": composed_reason_code(self.status, self.enabled, self.configured, self.held)}
               if self.engine or self.held else {}),
            **({"reason_code": FILE_MISSING, "missing": [dict(item) for item in self.missing]} if self.missing else {}),
        }


def workflow_engine(service_records: Mapping[str, Any] | None, binding: str, workflow_id: str) -> str | None:
    """The id of the registered engine that runs ``workflow_id`` through ``binding``, or ``None`` when none is connected.

    A manifest names a binding, a word of the engine protocol; an engine is chosen by what it offers and may have any
    id. ``service_records["workflow_engines"]`` holds that choice, made by the selector requests use
    (``proxy._workflow_engines``): ``{binding: {workflow id: engine id, or "" for none}}``. A binding it does not list
    is a service id itself.
    """
    chosen = ((service_records or {}).get("workflow_engines") or {}).get(binding) or {}
    return chosen.get(workflow_id, binding) or None


def needs_engine(
    record: WorkflowRecord, service_records: Mapping[str, Any], records: Mapping[str, WorkflowRecord] | None = None,
) -> bool:
    """Whether this install has no engine that could run the workflow: the one answer Home and every list read.

    True when no binding of it has a connected engine, or when a workflow it is built on needs one.
    """
    return _needs_engine(record, service_records, records or {}, frozenset())


def _needs_engine(record: WorkflowRecord, service_records: Mapping[str, Any], records: Mapping[str, WorkflowRecord],
                  seen: frozenset[str]) -> bool:
    bindings = record.supported_backends
    if bindings and all(workflow_engine(service_records, binding, record.id) is None for binding in bindings):
        return True
    requirements = requirements_of(record.contract)
    needed = (requirements.get("workflows") or ()) if isinstance(requirements, Mapping) else ()
    seen = seen | {record.id}
    return any(_needs_engine(records[name], service_records, records, seen)
               for name in map(str, needed) if name in records and name not in seen)


def project_capability(
    capability: Capability,
    *,
    service_records: Mapping[str, Any],
    evidence: Mapping[str, Mapping[str, Any]],
    records: Mapping[str, WorkflowRecord],
    inventories: Mapping[str, Any] | None = None,
) -> AvailabilityProjection:
    """The state of one capability: of the engine that runs it, or of the engines a gateway-composed workflow needs."""
    record = records.get(capability.workflow or capability.resolved_workflow or "")
    if record is not None and needs_engine(record, service_records, records):
        return AvailabilityProjection(
            capability.backend, True, False, False, "unavailable", "No engine that can run it is connected.", True,
            {"source": "registry", "kind": NOT_CONNECTED},
        )
    requirements = requirements_of(record.contract) if record else None
    if capability.backend == "gateway" and isinstance(requirements, Mapping):
        projection = _project_required_dependencies(capability, requirements, records, service_records, evidence)
        for step in requirements.get("workflows") or ():
            judged = _with_missing_files(projection, records.get(str(step)), service_records, inventories, evidence)
            if judged is not projection:
                return judged
    else:
        engine = workflow_engine(service_records, capability.backend, record.id) if record else None
        projection = project_service(engine or capability.backend, service_records=service_records, evidence=evidence,
                                     fallback_capability=capability)
    return _with_missing_files(projection, record, service_records, inventories, evidence)


def project_capabilities(
    capabilities: Iterable[Capability],
    *,
    service_records: Mapping[str, Any] | None = None,
    evidence: Mapping[str, Mapping[str, Any]] | None = None,
    workflow_records: Iterable[WorkflowRecord] = (),
    inventories: Mapping[str, Any] | None = None,
) -> list[Capability]:
    """Stamp capability lifecycle/health from the shared projection.

    ``inventories`` are the engines' fresh node lists (``gateway.engine_inventory.fresh_all``): a workflow whose engine
    answers but lacks a file or node it needs is not available, and its row names what is missing.
    """

    service_records = service_records or {}
    evidence = evidence or {}
    records = {record.id: record for record in workflow_records}
    out: list[Capability] = []
    for capability in resolve_capability_targets(capabilities, service_records):
        if _capability_declares_unavailable(capability):
            out.append(replace(
                capability,
                lifecycle="stopped",
                health="unhealthy",
            ))
            continue
        projection = project_capability(capability, service_records=service_records, evidence=evidence, records=records,
                                        inventories=inventories)
        lifecycle, health = _capability_states(projection)
        out.append(replace(
            capability,
            lifecycle=lifecycle,
            health=health,
            availability=projection.to_public_dict(),
        ))
    return out


def _with_missing_files(projection: AvailabilityProjection, record: WorkflowRecord | None,
                        service_records: Mapping[str, Any], inventories: Mapping[str, Any] | None,
                        evidence: Mapping[str, Mapping[str, Any]] | None = None) -> AvailabilityProjection:
    """``projection``, or why its engine cannot run ``record``: a fresh list of an engine that runs lacks what it needs.

    An engine that is off is not judged by its last list. A file may have been added since, and only a request starts the
    engine, so an old list must not hide the choice that would start it.

    Health comes before the choice between engines, as in ``workflow_availability``: another engine the workflow can run
    on is no way to run it while it is known to be down or off, so neither its list nor its lack of one keeps the
    workflow available, and what it lacks is not named. An engine whose health is not known, or that starts on demand,
    still counts, with or without a list.
    """
    if record is None or not inventories or projection.status not in MODEL_LIST_SERVING_STATUSES - {"idle"}:
        return projection
    bindings = _binding_file_gaps(record, inventories, service_records)
    if len(bindings) > 1:
        services = _services_mapping(service_records)
        bindings = [(service_id, missing) for service_id, missing in bindings
                    if service_id == projection.service_id or not _known_out(service_id, service_records, evidence, services)]
    gaps = [missing for _, missing in bindings]
    if not gaps or not all(gaps):       # nothing is judged, or one way to run it has everything
        return projection
    if held := _held_engine(record, service_records, evidence):
        return held
    missing = gaps[0]
    names = ", ".join(item["name"] for item in missing)
    return replace(projection, status="unavailable", idle_startable=False, missing=tuple(missing),
                   reason=f"A model file or node it needs is missing on its engine: {names}.")


def _held_engine(record: WorkflowRecord, service_records: Mapping[str, Any],
                 evidence: Mapping[str, Mapping[str, Any]] | None) -> AvailabilityProjection | None:
    """The first engine of the workflow that the owner keeps out of use for now. Its words go before a missing file."""
    services = _services_mapping(service_records)
    states = (project_service(engine, service_records=service_records, evidence=evidence or {}, services=services)
              for engine in _engines_of(record, service_records) if engine in services)
    return next((state for state in states if state.held), None)


def _known_out(service_id: str, service_records: Mapping[str, Any], evidence: Mapping[str, Mapping[str, Any]] | None,
               services: Mapping[str, Any]) -> bool:
    """Whether the engine ``service_id`` is known now to be down or off: registered, and its projection unavailable."""
    return service_id in services and project_service(
        service_id, service_records=service_records, evidence=evidence or {}, services=services).status == "unavailable"


def _project_required_dependencies(
    capability: Capability,
    requirements: Mapping[str, Any],
    records: Mapping[str, WorkflowRecord],
    service_records: Mapping[str, Any],
    evidence: Mapping[str, Mapping[str, Any]],
) -> AvailabilityProjection:
    services = _services_mapping(service_records)
    dependencies: list[str] = [str(service) for service in requirements.get("services") or ()]
    for workflow_id in requirements.get("workflows") or ():
        record = records.get(str(workflow_id))
        if record is None or len(record.supported_backends) != 1:
            return AvailabilityProjection(
                capability.backend, True, False, None, "unknown",
                "A workflow it builds on is not set up to run on one engine.", False,
                {"source": "dependencies", "kind": "missing_workflow"},
            )
        backend = record.supported_backends[0]
        dependencies.append(workflow_engine(service_records, backend, record.id) or backend)
    dependencies = list(dict.fromkeys(dependencies))
    if not dependencies:
        return project_service(capability.backend, service_records=service_records,
                               evidence=evidence, fallback_capability=capability)

    # Only measured evidence counts. An on-demand engine with a fresh lifecycle
    # check that says "stopped" projects as idle (ready to start); one with no
    # check at all stays unknown rather than being assumed startable.
    projected = [project_service(service, service_records=service_records, evidence=evidence)
                 for service in dependencies]
    # A known failure wins over an unknown measurement; otherwise the least ready
    # required engine determines the composed workflow's state.
    priority = {"unavailable": 0, "degraded": 1, "busy": 2, "starting": 3,
                "unknown": 4, "idle": 5, "ready": 6}
    limiting = min(projected, key=lambda item: priority.get(item.status, 4))
    status = limiting.status
    composed_evidence: dict[str, Any] = {"source": "dependencies", "kind": "required",
                                         "services": list(dependencies)}
    composed_evidence.update({key: limiting.evidence[key] for key in ("since", "resumes_at") if key in limiting.evidence})
    # The composed state is only as fresh as its oldest dependency check.
    for field in EVIDENCE_TIME_FIELDS:
        values = [item.evidence.get(field) for item in projected]
        if values and all(_is_epoch(value) for value in values):
            composed_evidence[field] = min(values)
    return AvailabilityProjection(
        # Flags follow the limiting engine, so the reason code and the reason agree.
        capability.backend, limiting.enabled, limiting.configured,
        False if status == "unavailable" else None if status in {"idle", "starting", "unknown"} else True,
        status, _dependency_reason(limiting, services.get(limiting.service_id) or {}),
        all(item.measured for item in projected), composed_evidence,
        idle_startable=status == "idle", engine=limiting.service_id,
    )


def last_healthy_at(service_id: str | None, evidence: Mapping[str, Mapping[str, Any]] | None) -> int | None:
    """The latest time this service was seen answering (epoch seconds), or ``None`` when its evidence holds none.

    It reads ``last_success_at_s`` as it stands: absent means no success is known to this process, not that none happened.
    """
    value = ((evidence or {}).get(service_id or "") or {}).get("last_success_at_s")
    return int(value) if _is_epoch(value) else None


def workflow_availability(
    record: WorkflowRecord,
    *,
    service_records: Mapping[str, Any],
    evidence: Mapping[str, Mapping[str, Any]],
    records: Mapping[str, WorkflowRecord] | None = None,
    inventories: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """What a capability row says about whether its workflow can run now, from the shared health record.

    ``{"available": bool, "reason": str | None, "last_healthy_at": int | None}``. ``available`` is false only when the
    engine is known to be unreachable, off or not set up, or when a fresh node list of its engine lacks a model file or
    node the workflow declares (see below); an engine that is idle, busy, starting or not measured yet is
    available (the job waits or the engine starts). ``reason`` says why it is not, or that it is not measured yet.
    ``last_healthy_at`` is when the engine last answered, when the record knows. A workflow built on several engines
    follows the one that limits it; one that can run on several takes the best of them.

    ``inventories`` are the engines' fresh node lists by service id (``gateway.engine_inventory.fresh_all``). A workflow
    whose every binding is judged by one and lacks something there is not available: the row then also carries
    ``reason_code: "required_file_missing"`` and ``missing``, the ``{"kind", "name"}`` of each file or node. An engine that
    is down keeps its own reason, and a binding with no fresh list is not judged (fail open).
    """
    if needs_engine(record, service_records, records):
        return {"available": False, "reason": "No engine that can run it is connected.", "reason_code": NOT_CONNECTED,
                "last_healthy_at": None}
    services = _services_mapping(service_records)
    groups = _dependency_groups(record, records or {}, set(), service_records)
    direct = not isinstance(requirements_of(record.contract), Mapping) or not any(groups)
    bindings = _binding_file_gaps(record, inventories, service_records)
    if direct and bindings:
        bound = [service_id for service_id, _ in bindings if service_id in services]
        if bound:
            groups = [bound]
    if not any(groups):
        # Bindings commonly declare the files and nodes they need but no services; the engines they run on still decide.
        own = [engine for engine in _engines_of(record, service_records) if engine in services]
        groups = [own] if own else []
    if not any(groups):
        return {"available": True, "reason": "Not measured yet", "last_healthy_at": None}
    priority = {"unavailable": 0, "degraded": 1, "busy": 2, "starting": 3, "unknown": 4, "idle": 5, "ready": 6}
    rank = lambda item: priority.get(item.status, 4)
    projected: dict[str, AvailabilityProjection] = {}

    def service_view(service_id: str) -> AvailabilityProjection:
        if service_id not in projected:
            projected[service_id] = project_service(service_id, service_records=service_records,
                                                     evidence=evidence, services=services)
        return projected[service_id]

    # Each group is a set of interchangeable engines: the best one serves it. The worst served group limits the workflow.
    best = [max((service_view(service_id) for service_id in group), key=rank) for group in groups if group]
    pick = min(best, key=rank)
    serving_bindings = [(service_view(service_id), missing) for service_id, missing in bindings
                        if service_id in services and service_view(service_id).status in MODEL_LIST_SERVING_STATUSES]
    complete = [engine for engine, missing in serving_bindings if not missing]
    if direct and complete:
        pick = max(complete, key=rank)
    down = pick.status == "unavailable"
    reason = None if pick.status in {"ready", "idle", "busy"} else (
        _dependency_reason(pick, services.get(pick.service_id) or {}) if down else pick.reason)
    row = {"available": not down, "reason": reason, "last_healthy_at": last_healthy_at(pick.service_id, evidence)}
    if pick.status in MODEL_LIST_SERVING_STATUSES and serving_bindings and not complete:
        if held := next((view for service_id, _ in bindings
                         if service_id in services and (view := service_view(service_id)).held), None):
            return {**row, "available": False, "reason": held.reason}
        # Preserve configured binding order after ruling out all healthy alternatives.
        lacking = serving_bindings[0][1]
        names = ", ".join(item["name"] for item in lacking)
        row.update({"available": False, "reason": f"A model file or node it needs is missing on its engine: {names}.",
                    "reason_code": FILE_MISSING, "missing": lacking})
    return row


def required_files_missing(requires: Any, inventory: Any) -> list[dict[str, str]]:
    """The ``{"kind", "name"}`` of each model file or node of ``requires`` that a fresh node list positively lacks.

    ``[]`` when there is no list (``inventory`` is ``None``), when the block declares none and when it cannot be read.
    Files are judged by name, in any folder. A file that carries a required hash counts as present when a file of that
    name is listed: a list of names cannot check a hash, so the hash alone never marks a workflow.
    """
    if inventory is None or not isinstance(requires, Mapping) or not (requires.get("custom_nodes") or requires.get("models")):
        return []
    try:
        issues = inventory.missing(requires)
    except ValueError:
        return []
    return [{"kind": issue.kind, "name": issue.name} for issue in issues]


def missing_files_state(missing: list[dict[str, str]]) -> dict[str, Any]:
    """The listing value for a name whose engine lacks a file or node it needs: ``unavailable``, with the closed reason
    code and, beside it, what is missing."""
    return {"state": "unavailable", "reason": FILE_MISSING, "missing": missing}


def _engines_of(record: WorkflowRecord, service_records: Mapping[str, Any]) -> list[str]:
    """The connected engines that can run the workflow, one for each of its bindings."""
    found = (workflow_engine(service_records, binding, record.id) for binding in record.supported_backends)
    return [engine for engine in dict.fromkeys(found) if engine]


def _binding_file_gaps(record: WorkflowRecord, inventories: Mapping[str, Any] | None,
                       service_records: Mapping[str, Any]) -> list[tuple[str, list[dict[str, str]]]]:
    bindings = record.contract.get("bindings")
    if not isinstance(bindings, Mapping):
        return []
    out = []
    for key, spec in bindings.items():
        named = spec.get("service") if isinstance(spec, Mapping) else None
        service = str(named) if named else workflow_engine(service_records, str(key), record.id)
        if service is None:
            continue
        inventory = (inventories or {}).get(service)
        missing = (required_files_missing(workflow_graph_files.effective_requires(record.contract, str(key), spec, record),
                                          inventory) if inventory is not None else [])
        out.append((service, missing))
    return out


def lacking_files(contract: Mapping[str, Any], inventories: Mapping[str, Any] | None, record: WorkflowRecord | None = None) -> list[dict[str, str]]:
    """What the bindings of a workflow's ``contract`` lack, when every one of them is judged by a fresh node list and
    lacks something; else ``[]``. A workflow that can run on several engines runs where it is not lacking, so one binding that is not
    judged, or finds everything, keeps it available."""
    bindings = contract.get("bindings") if isinstance(contract.get("bindings"), Mapping) else {}
    if not inventories or not bindings:
        return []
    found: list[dict[str, str]] = []
    for key, spec in bindings.items():
        service_id = str(spec.get("service") or key) if isinstance(spec, Mapping) else str(key)
        inventory = inventories.get(service_id)
        missing = (required_files_missing(workflow_graph_files.effective_requires(contract, str(key), spec, record),
                                          inventory) if inventory is not None else [])
        if not missing:
            return []
        found += [item for item in missing if item not in found]
    return found


def _dependency_groups(record: WorkflowRecord, records: Mapping[str, WorkflowRecord], seen: set[str],
                       service_records: Mapping[str, Any]) -> list[list[str]]:
    """The engines a workflow needs, as groups of interchangeable engines: each required service is a group of one; a
    required workflow adds its own groups (recursively); a workflow with no requirements is one group of its backends."""
    requirements = requirements_of(record.contract)
    if not isinstance(requirements, Mapping):
        return [_engines_of(record, service_records)]
    groups = [[str(service)] for service in dict.fromkeys(requirements.get("services") or ())]
    for workflow_id in requirements.get("workflows") or ():
        needed = records.get(str(workflow_id))
        if needed is not None and needed.id not in seen:
            groups += _dependency_groups(needed, records, seen | {record.id}, service_records)
    return groups


# A name is servable when its service is ready, startable on demand, busy or degraded.
MODEL_LIST_SERVING_STATUSES = frozenset({"ready", "idle", "busy", "degraded"})


def model_availability(
    service_ids: Iterable[str],
    *,
    service_records: Mapping[str, Any],
    evidence: Mapping[str, Mapping[str, Any]],
    require_all: bool = False,
    services: Mapping[str, Mapping[str, Any]] | None = None,
    projected: dict[str, AvailabilityProjection] | None = None,
    overrides: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """The model-list availability of a name served by ``service_ids``, or ``None`` when no service is known.

    ``available`` when any service can serve it (ready, busy, degraded or startable on demand), ``unavailable`` only
    when every service is known to be down or turned off, else ``unknown``. A state other than ``available`` carries
    a ``reason`` (a code of ``gateway.availability_reasons``) and, when the gateway knows it, ``retry_after_s``.
    With ``require_all`` (a name that needs every service at once) the rule flips: ``unavailable`` when any service is
    down, ``available`` only when all are.

    A caller that judges many names in one request passes ``services`` (``services_mapping`` of the records) and a
    ``projected`` dict, both built once for that request, so each service is projected once. ``overrides`` are the
    operator's per-service availability settings (disabled, maintenance, draining).
    """

    if services is None:
        services = _services_mapping(service_records)
    if projected is None:
        projected = {}
    projections = []
    for service_id in dict.fromkeys(service_ids):
        if service_id not in projected:
            projected[service_id] = project_service(service_id, service_records=service_records,
                                                    evidence=evidence, services=services, overrides=overrides)
        projections.append(projected[service_id])
    if not projections:
        return None

    def serves(item: AvailabilityProjection) -> bool:
        return item.status in MODEL_LIST_SERVING_STATUSES

    if require_all:
        down = next((item for item in projections if item.status == "unavailable"), None)
        if down is not None:
            return not_usable("unavailable", down)
        if all(serves(item) for item in projections):
            return {"state": "available"}
        return not_usable("unknown", next(item for item in projections if not serves(item)))
    if any(serves(item) for item in projections):
        return {"state": "available"}
    if all(item.status == "unavailable" for item in projections):
        return not_usable("unavailable", projections[0])
    # Not every service is down: an engine that is starting says so; anything else is a missing reading.
    starting = next((item for item in projections if item.status == "starting"), None)
    return not_usable("unknown", starting or projections[0])


def unknown_state() -> dict[str, Any]:
    """The state of a name nothing is known about yet (no fresh reading)."""
    return {"state": "unknown", "reason": "health_unknown"}


def not_usable(state: str, item: AvailabilityProjection) -> dict[str, Any]:
    """The listing value for a name whose limiting service is ``item``: the state, the reason code, a known delay."""
    reason, retry_after_s = reason_of(item)
    return {"state": state, "reason": reason, **({"retry_after_s": retry_after_s} if retry_after_s else {}),
            **item.pause}


def reason_of(item: AvailabilityProjection) -> tuple[str, int | None]:
    """The reason code (``gateway.availability_reasons``) and delay in seconds, if known, for a service that cannot serve."""
    kind = item.evidence.get("kind")
    if item.status == "unavailable":
        if kind == "disabled":
            return "service_disabled", None
        if kind == "maintenance":
            delay = item.evidence.get("retry_after_s")
            return "service_maintenance", delay if isinstance(delay, int) and delay > 0 else None
        return "backend_unavailable", None
    if item.status == "starting":
        return "engine_transitioning", None
    return "health_unknown", None


def services_mapping(service_records: Mapping[str, Any]) -> dict[str, Mapping[str, Any]]:
    """The service records keyed by id, for a caller that projects many services from one registry."""
    return _services_mapping(service_records)


def with_holds(evidence: Mapping[str, Mapping[str, Any]], holds: Mapping[str, Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    """The evidence map with exactly these ``holds``: the marks of the engines a running mode keeps out of use. A hold a
    cached map still carries from before is taken out, so going back to normal shows at once."""
    out = {service_id: {key: value for key, value in row.items() if key != "operator_hold"} for service_id, row in evidence.items()}
    for service_id, mark in holds.items():
        out[service_id] = {**out.get(service_id, {}), "operator_hold": dict(mark)}
    return {service_id: row for service_id, row in out.items() if row}


def composed_reason_code(status: str, enabled: bool, configured: bool, held: bool = False) -> str:
    """Reason code for a composed workflow: an engine turned off, not set up or kept out of use is Off, not Down."""

    if status == "unavailable" and not enabled:
        return "unavailable_disabled"
    if status == "unavailable" and not configured:
        return "unavailable_unconfigured"
    return "unavailable_held" if held else status


def _dependency_reason(limiting: AvailabilityProjection, service: Mapping[str, Any]) -> str:
    """Plain-language reason naming the engine that limits a composed workflow."""

    if limiting.status == "ready":
        return "Every engine it needs is ready."
    config = service.get("config") if isinstance(service.get("config"), Mapping) else {}
    name = str(service.get("name") or config.get("name") or "An engine it needs").strip()
    kind = limiting.evidence.get("kind")
    if limiting.status == "unavailable":
        if kind == "disabled":
            return f"{name} is turned off."
        if kind == "unconfigured":
            return f"{name} is not set up."
        if kind == "maintenance":
            return limiting.reason
        return f"{name} is down."
    return {
        "idle": f"{name} starts when you make a request.",
        "starting": f"{name} is starting.",
        "busy": f"{name} is busy with other requests.",
        "degraded": f"{name} is answering with errors.",
    }.get(limiting.status, f"{name} has not been checked yet.")


def project_service(
    service_id: str,
    *,
    service_records: Mapping[str, Any] | None = None,
    evidence: Mapping[str, Mapping[str, Any]] | None = None,
    fallback_capability: Capability | None = None,
    services: Mapping[str, Mapping[str, Any]] | None = None,
    overrides: Mapping[str, Mapping[str, Any]] | None = None,
) -> AvailabilityProjection:
    if services is None:
        services = _services_mapping(service_records or {})
    has_service = service_id in services
    service = services.get(service_id) if has_service else {}
    enabled = bool(service.get("enabled", True)) if isinstance(service, Mapping) else True
    configured = _is_configured(service) if has_service and isinstance(service, Mapping) else bool(fallback_capability)
    idle_startable = _is_idle_startable(service) if has_service and isinstance(service, Mapping) else False
    picked = dict((evidence or {}).get(service_id) or {})
    # A live probe that reads its own route records can say the service is turned off or not set up.
    enabled = enabled and picked.get("enabled") is not False
    configured = configured and picked.get("configured") is not False
    # The operator's own setting: out of use for good (the same as turned off) or for now.
    override = (overrides or {}).get(service_id) or picked.pop("operator_hold", None)
    override_reason = availability_reasons.override_reason(override)
    enabled = enabled and override_reason != "service_disabled"

    if not enabled:
        return AvailabilityProjection(
            service_id, False, configured, False, "unavailable", "The service is disabled.", True,
            {"source": "registry", "kind": "disabled"},
        )
    if not configured:
        return AvailabilityProjection(
            service_id, enabled, False, False, "unavailable", "The service is not configured.", True,
            {"source": "registry", "kind": "unconfigured"},
        )
    if override_reason == "service_maintenance":
        return AvailabilityProjection(
            service_id, enabled, configured, False, "unavailable",
            availability_reasons.public_sentence(override) or "The service is out of use for now.", True,
            {"source": "operator", "kind": "maintenance",
             "retry_after_s": availability_reasons.override_retry_after_s(override),
             **({"since": override["since"]} if override.get("public") is True else {}),
             **({"resumes_at": end} if (end := availability_reasons.public_end(override)) else {})},
        )
    if picked and not (idle_startable and _evidence_unknown(picked)):
        projected = _from_evidence(service_id, enabled, configured, idle_startable, picked)
        if projected is not None:
            return projected
    if idle_startable and _observed_stopped(picked):
        return AvailabilityProjection(
            service_id, enabled, configured, None, "idle", "Ready to start.", False,
            {"source": "registry", "kind": "idle_startable"}, idle_startable=True,
        )
    if fallback_capability is not None:
        if fallback_capability.lifecycle == "warming":
            return AvailabilityProjection(
                service_id, enabled, configured, None, "starting", "The service is starting.", True,
                {"source": "capability", "kind": "lifecycle"},
            )
        if fallback_capability.health == "unhealthy" or fallback_capability.lifecycle == "stopped":
            return AvailabilityProjection(
                service_id, enabled, configured, False, "unavailable", "The service is unavailable.", True,
                {"source": "capability", "kind": "state"},
            )
    return AvailabilityProjection(
        service_id, enabled, configured, None, "unknown", "Not measured yet", False,
        {"source": None, "kind": "unknown"},
    )


def evidence_from_receipts(
    receipts: Iterable[Mapping[str, Any]],
    *,
    now_s: int | None = None,
    max_age_s: int = RECENT_EVIDENCE_WINDOW_S,
) -> dict[str, dict[str, Any]]:
    """Return latest safe request evidence per backend/service."""

    now_s = int(time.time() if now_s is None else now_s)
    out: dict[str, dict[str, Any]] = {}
    last_success: dict[str, int] = {}
    for receipt in receipts:
        metadata = receipt.get("metadata") if isinstance(receipt.get("metadata"), Mapping) else {}
        backend = str(metadata.get("service_id") or metadata.get("service-id") or receipt.get("backend") or "").strip()
        if not backend:
            continue
        timestamp = _receipt_timestamp_s(receipt)
        if timestamp is None or timestamp > now_s or now_s - timestamp > max_age_s:
            continue
        status = str(receipt.get("status") or "").strip().lower()
        if status not in SUCCESS_RECEIPT_STATUSES and status not in FAILED_RECEIPT_STATUSES:
            continue
        observed_at_ms = _receipt_timestamp_ms(receipt)
        success = status in SUCCESS_RECEIPT_STATUSES
        if not success and not _receipt_proves_backend_failure(receipt):
            continue
        if success:
            last_success[backend] = max(timestamp, last_success.get(backend, timestamp))
        current = out.get(backend)
        if current:
            current_ms = int(current.get("observed_at_ms") or 0)
            incoming_ms = int(observed_at_ms or 0)
            if current_ms > incoming_ms:
                continue
            if current_ms == incoming_ms and current.get("available") is False:
                continue
            if current_ms == incoming_ms and success:
                continue
        out[backend] = {
            "source": "request",
            "available": success,
            "status": "ready" if success else "unavailable",
            "reason": "Recent request succeeded" if success else "Most recent request failed",
            "observed_at_s": timestamp,
            "last_attempt_at_s": timestamp,
            "observed_at_ms": observed_at_ms,
            "request_id": receipt.get("request_id"),
            "receipt_status": status,
        }
    for backend, evidence in out.items():
        # Bounded by the receipts considered (the recent evidence window).
        if backend in last_success:
            evidence["last_success_at_s"] = last_success[backend]
    return out


# A receipt is dated by its last update, which can trail its creation by the length of a
# job. The scan looks this far before the evidence window so a long job still counts.
EVIDENCE_SCAN_SLACK_S = 6 * 3600

# The fields evidence_from_receipts reads, taken in SQL so a scan does not decode whole receipts.
_EVIDENCE_COLUMNS = (
    "json_extract(receipt_json, '$.request_id'), created_at, json_extract(receipt_json, '$.status'), "
    "json_extract(receipt_json, '$.metadata.service_id'), json_extract(receipt_json, '$.metadata.\"service-id\"'), "
    "json_extract(receipt_json, '$.backend'), json_extract(receipt_json, '$.updated_at_ms'), "
    "json_extract(receipt_json, '$.accepted_at_ms'), json_extract(receipt_json, '$.status_code'), "
    "json_extract(receipt_json, '$.metadata.status_code')"
)


def evidence_from_receipt_store(
    path: Path,
    *,
    now_s: int | None = None,
    max_age_s: int = RECENT_EVIDENCE_WINDOW_S,
    scan_limit: int = 5000,
) -> dict[str, dict[str, Any]]:
    """Read recent backend evidence without depending on page-sized feeds.

    Only receipts created in the evidence window (plus a slack for jobs that are
    still updating) are read, and only the fields evidence needs.
    """

    now_s = int(time.time() if now_s is None else now_s)
    rows: list[dict[str, Any]] = []
    with receipt_store.reader(path) as conn:
        for (request_id, created_at, status, service_id, service_dash, backend, updated_ms,
             accepted_ms, status_code, metadata_code) in conn.execute(
            f"SELECT {_EVIDENCE_COLUMNS} FROM receipts "
            # The unary plus keeps SQLite on the created_at index; without it the planner reads
            # and sorts every top-level receipt ever recorded.
            # A try that a backup model took over from is filed under the answer and still tells about its engine.
            "WHERE (+parent_request_id IS NULL"
            " OR json_valid(receipt_json) AND json_type(receipt_json, '$.metadata.model_step') = 'object') AND created_at >= ? "
            "ORDER BY created_at DESC, request_id DESC LIMIT ?",
            (now_s - max_age_s - EVIDENCE_SCAN_SLACK_S, int(scan_limit)),
        ):
            metadata = {key: value for key, value in (
                ("service_id", service_id), ("service-id", service_dash), ("status_code", metadata_code))
                if value is not None}
            payload: dict[str, Any] = {"request_id": request_id, "status": status, "metadata": metadata,
                                       "_stored_at": int(created_at)}
            for key, value in (("backend", backend), ("updated_at_ms", updated_ms),
                               ("accepted_at_ms", accepted_ms), ("status_code", status_code)):
                if value is not None:
                    payload[key] = value
            rows.append(payload)
    return evidence_from_receipts(rows, now_s=now_s, max_age_s=max_age_s)


def evidence_from_status_rows(
    rows: Iterable[Mapping[str, Any]],
    *,
    observed_at_s: int | None = None,
) -> dict[str, dict[str, Any]]:
    """Convert live status rows into shared service evidence.

    ``observed_at_s`` is the check time of the whole snapshot (its
    ``generated_at``). A row's own ``observed_at_s`` wins. Without either, the
    evidence carries no time: the current time is not the check time.
    """

    out: dict[str, dict[str, Any]] = {}
    for row in rows:
        service_id = str(row.get("service_id") or row.get("key") or row.get("name") or "").strip()
        raw = str(row.get("live_status") or row.get("status") or "").strip().lower()
        if not service_id or not raw or raw == "unknown":
            continue
        if raw in {"up", "healthy", "ok", "ready"}:
            available: bool | None = True
        elif raw in {"starting", "warming", "busy", "degraded", "stopped", "idle"}:
            available = None
        else:
            available = False
        evidence: dict[str, Any] = {
            "source": str(row.get("source") or "status"),
            "status": raw,
            "available": available,
        }
        checked_at = row.get("observed_at_s", observed_at_s)
        if _is_epoch(checked_at):
            evidence["observed_at_s"] = checked_at
            evidence["last_attempt_at_s"] = checked_at
            if available is True:
                evidence["last_success_at_s"] = checked_at
        kind = row.get("kind")
        if isinstance(kind, str) and kind.strip():
            evidence["kind"] = kind.strip()
        out[service_id] = evidence
    return out


def merge_evidence(
    *sources: Mapping[str, Mapping[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Merge evidence, keeping the newest per service when timestamps exist."""

    merged: dict[str, dict[str, Any]] = {}
    for source in sources:
        for service_id, evidence in source.items():
            incoming = dict(evidence)
            current = merged.get(str(service_id))
            if current is None or _evidence_newer(incoming, current):
                merged[str(service_id)] = incoming
    return merged


def availability_evidence_snapshot(
    *,
    service_records: Mapping[str, Any] | None = None,
    status_payload: Mapping[str, Any] | None = None,
    health_evidence: Mapping[str, Mapping[str, Any]] | None = None,
    live_evidence: Mapping[str, Mapping[str, Any]] | None = None,
    receipt_store_path: Path | None = None,
    now_s: int | None = None,
) -> dict[str, dict[str, Any]]:
    """Build the shared evidence map used by every availability surface.

    A service with live evidence is judged by that evidence alone. Its health and status rows are older readings of
    the same service, and a newest-wins merge would let one of them stand in for the probe. Request receipts still
    merge by time, so a request that failed after the probe answered is the newer fact.
    """

    live = dict(live_evidence or {})
    payload = status_payload if isinstance(status_payload, Mapping) else {}
    raw_backends = payload.get("backends")
    status_rows = raw_backends if isinstance(raw_backends, list) else []
    generated_at = payload.get("generated_at")
    # The snapshot's build time is its check time; ``now_s`` is not.
    observed_at = generated_at if _is_epoch(generated_at) else None
    status_evidence = evidence_from_status_rows(
        [row for row in status_rows if isinstance(row, Mapping)],
        observed_at_s=observed_at,
    )
    receipt_evidence = (
        evidence_from_receipt_store(receipt_store_path, now_s=now_s)
        if receipt_store_path is not None
        else {}
    )
    # A probe that finds the service off or not set up states configuration, which no request reading supersedes.
    receipt_evidence = {service_id: evidence for service_id, evidence in receipt_evidence.items()
                        if not _declares_off(live.get(service_id))}
    health = {service_id: evidence for service_id, evidence in (health_evidence or {}).items() if service_id not in live}
    status_only = {service_id: evidence for service_id, evidence in status_evidence.items() if service_id not in live}
    # The probe is the base. A receipt displaces it when the receipt is at least as new: merge_evidence keeps the
    # later source on a tie.
    return merge_evidence(live, health, status_only, receipt_evidence)


def evidence_with_current_receipts(
    snapshot_evidence: Mapping[str, Mapping[str, Any]],
    *,
    receipt_store_path: Path,
    now_s: int | None = None,
    max_age_s: int = CURRENT_RECEIPT_WINDOW_S,
) -> dict[str, dict[str, Any]]:
    """A cached evidence map with the requests made since it was built.

    The status snapshot is rebuilt on a timer, so a request that finished after the last build is not in its map. Home
    and the capability list would then disagree about a service that just answered. Receipts from the last
    ``max_age_s`` merge in by time, as in a fresh build; a service the probe found off or not set up keeps that
    reading, as in a fresh build.
    """

    current = evidence_from_receipt_store(receipt_store_path, now_s=now_s, max_age_s=max_age_s)
    current = {service_id: evidence for service_id, evidence in current.items()
               if not _declares_off(snapshot_evidence.get(service_id))}
    return merge_evidence(snapshot_evidence, current)


def _declares_off(evidence: Mapping[str, Any] | None) -> bool:
    return isinstance(evidence, Mapping) and (evidence.get("enabled") is False or evidence.get("configured") is False)


def _from_evidence(
    service_id: str,
    enabled: bool,
    configured: bool,
    idle_startable: bool,
    evidence: Mapping[str, Any],
) -> AvailabilityProjection | None:
    available = evidence.get("available")
    raw_status = str(evidence.get("status") or "").strip().lower()
    if available is True or raw_status in READY_STATUSES:
        return AvailabilityProjection(
            service_id, enabled, configured, True, "ready",
            str(evidence.get("reason") or "Service responded."), True, dict(evidence), idle_startable,
        )
    if raw_status in STARTING_STATUSES:
        return AvailabilityProjection(
            service_id, enabled, configured, None, "starting",
            str(evidence.get("reason") or "The service is starting."), True, dict(evidence), idle_startable,
        )
    if raw_status in BUSY_STATUSES:
        return AvailabilityProjection(
            service_id, enabled, configured, True, "busy",
            str(evidence.get("reason") or "The service is busy."), True, dict(evidence), idle_startable,
        )
    if raw_status == "degraded":
        return AvailabilityProjection(
            service_id, enabled, configured, True, "degraded",
            str(evidence.get("reason") or "The service is degraded."), True, dict(evidence), idle_startable,
        )
    if idle_startable and _observed_stopped(evidence) and evidence.get("source") != "request":
        return AvailabilityProjection(
            service_id, enabled, configured, None, "idle",
            "Ready to start.", False, dict(evidence), idle_startable=True,
        )
    if available is False or raw_status in DOWN_STATUSES:
        return AvailabilityProjection(
            service_id, enabled, configured, False, "unavailable",
            str(evidence.get("reason") or "The service is unavailable."), True, dict(evidence), idle_startable,
        )
    if available is None:
        return AvailabilityProjection(
            service_id, enabled, configured, None, "unknown",
            str(evidence.get("reason") or "Not measured yet"), False, dict(evidence), idle_startable,
        )
    return None


def _capability_states(projection: AvailabilityProjection) -> tuple[str, str]:
    if projection.status == "ready":
        return "warm", "healthy"
    if projection.status == "starting":
        return "warming", "degraded"
    if projection.status in {"busy", "degraded"}:
        return "warm", "degraded"
    if projection.status == "idle":
        return "stopped", "unknown"
    if projection.status == "unavailable":
        return "stopped", "unhealthy"
    return "unknown", "unknown"


def _capability_declares_unavailable(capability: Capability) -> bool:
    return (
        isinstance(capability.availability, Mapping)
        and capability.availability.get("available") is False
    )


def _services_mapping(service_records: Mapping[str, Any]) -> dict[str, Mapping[str, Any]]:
    raw = service_records.get("services") if isinstance(service_records.get("services"), Mapping) else service_records
    return {str(key): value for key, value in (raw or {}).items() if isinstance(value, Mapping)}


def _is_configured(service: Mapping[str, Any]) -> bool:
    config = service.get("config") if isinstance(service.get("config"), Mapping) else service
    if not isinstance(config, Mapping):
        return True
    if service.get("configured") is False or config.get("configured") is False:
        return False
    if service.get("missing") or config.get("missing"):
        return False
    return True


def _is_idle_startable(service: Mapping[str, Any]) -> bool:
    """Whether a request starts this service when it is stopped. Not when its model is pinned and systemd runs it: that
    driver then skips every start (``SystemdDriver.swap``), so callers are refused until someone starts it. The other
    drivers ignore the pin."""
    config = service.get("config") if isinstance(service.get("config"), Mapping) else service
    lifecycle = service_registry.legacy_lifecycle_from_service(service)
    if isinstance(lifecycle, Mapping):
        driver = str(lifecycle.get("driver") or lifecycle.get("type") or "external").strip().lower()
        if driver == "systemd" and config.get("pin_loaded_model") is True:
            return False
        if driver and driver != "external":
            return True
        if lifecycle.get("managed") is True or lifecycle.get("service_name"):
            return True
    if starts_on_demand(service):
        return True
    return any(config.get(flag) is True for flag in ("gateway_lifecycle", "local_lifecycle", "lifecycle_backed"))


def _receipt_timestamp_ms(receipt: Mapping[str, Any]) -> int | None:
    for key in ("updated_at_ms", "accepted_at_ms"):
        value = receipt.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    value = receipt.get("_stored_at")
    if isinstance(value, int) and not isinstance(value, bool):
        return value * 1000
    return None


def _receipt_timestamp_s(receipt: Mapping[str, Any]) -> int | None:
    timestamp_ms = _receipt_timestamp_ms(receipt)
    return timestamp_ms // 1000 if timestamp_ms is not None else None


def _receipt_proves_backend_failure(receipt: Mapping[str, Any]) -> bool:
    status = str(receipt.get("status") or "").strip().lower()
    if status in {"timed_out", "timeout", "disconnected"}:
        return True
    code = receipt.get("status_code")
    if code is None and isinstance(receipt.get("metadata"), Mapping):
        code = receipt["metadata"].get("status_code")  # type: ignore[index]
    if isinstance(code, int) and not isinstance(code, bool):
        return code >= 500
    return False


def _evidence_unknown(evidence: Mapping[str, Any]) -> bool:
    status = str(evidence.get("status") or "").strip().lower()
    return status in {"", "unknown"} and evidence.get("available") is None


def _observed_stopped(evidence: Mapping[str, Any]) -> bool:
    status = str(evidence.get("status") or evidence.get("state") or "").strip().lower()
    return status in {"stopped", "idle", "not_running"}


def _evidence_newer(incoming: Mapping[str, Any], current: Mapping[str, Any]) -> bool:
    # A recent request that failed with a server error is a more specific fact
    # than a "busy"/"degraded" status: the service answered a probe, but it is
    # failing real work. Only a later request outcome replaces that failure
    # (``evidence_from_receipts`` keeps the latest request per service).
    if _request_failure(current) and _busy_like(incoming):
        return False
    if _request_failure(incoming) and _busy_like(current):
        return True
    if incoming.get("kind") == "no_response" and current.get("source") == "lifecycle" and _observed_stopped(current):
        return False
    if current.get("kind") == "no_response" and incoming.get("source") == "lifecycle" and _observed_stopped(incoming):
        return True
    if incoming.get("source") == "request" and current.get("kind") == "no_response":
        return True
    if _evidence_unknown(incoming) and current.get("source") == "request":
        return False
    if _evidence_unknown(current) and incoming.get("source") == "request":
        return True
    incoming_ts_known = _is_epoch(incoming.get("observed_at_s"))
    current_ts_known = _is_epoch(current.get("observed_at_s"))
    # A "not measured" placeholder has no observation time. It must not mask
    # an actual observation, and an actual observation replaces it.
    if _evidence_unknown(current) and not current_ts_known and incoming_ts_known:
        return True
    if _evidence_unknown(incoming) and not incoming_ts_known and current_ts_known:
        return False
    incoming_ts = incoming.get("observed_at_s")
    current_ts = current.get("observed_at_s")
    if isinstance(incoming_ts, int) and isinstance(current_ts, int):
        if incoming_ts == current_ts:
            # Same-second tie: a check that saw the service ready is the
            # stronger fact than a busy/degraded row, whatever the merge order.
            if current.get("available") is True and _busy_like(incoming):
                return False
            if incoming.get("available") is True and _busy_like(current):
                return True
        return incoming_ts >= current_ts
    if incoming.get("source") == "request" and current.get("source") in {None, ""}:
        return True
    return False


def _request_failure(evidence: Mapping[str, Any]) -> bool:
    return evidence.get("source") == "request" and evidence.get("available") is False


def _busy_like(evidence: Mapping[str, Any]) -> bool:
    status = str(evidence.get("status") or "").strip().lower()
    return status in BUSY_STATUSES | {"degraded"} and evidence.get("available") is not True


def _is_epoch(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _public_evidence(evidence: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key in ("source", "kind", "receipt_status", *EVIDENCE_TIME_FIELDS):
        value = evidence.get(key)
        if value is not None:
            out[key] = value
    return out


__all__ = [
    "AvailabilityProjection",
    "NOT_CONNECTED",
    "needs_engine",
    "project_capabilities",
    "project_capability",
    "project_service",
    "evidence_from_receipts",
    "evidence_from_receipt_store",
    "evidence_from_status_rows",
    "availability_evidence_snapshot",
    "merge_evidence",
]
