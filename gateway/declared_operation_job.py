"""A public media job that runs an operation an owner's engine description declares.

The static intent table (registry/media_job_intents.yml) names the intents the gateway ships. An owner can add a kind
of engine with a description alone; the operations it declares are then jobs too. An intent outside the table is such a
job only when an enabled protocol engine's description declares it and the model names that engine's offering
(``dispatch.resolve`` checks both, including that the offering lists the task). Declared operations never enter the
table. They are listed from the engine records on every read (``declared``): the public models listing, the OpenAPI
document and a refusal's supported intents name them while an enabled engine declares them, and with no such engine
those three are what the table alone gives.

The job runs on the versioned job runner (``engine_protocol.jobs.run``). The wrapper publishes a version 1 runner's
fetched files in engine order; version 2 bundles and terminal replays already belong to the runner's completion transaction.
"""
from __future__ import annotations

import logging
import re
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from gateway import media_job_intents, media_jobs
from gateway.asset_types import kind_for_media_type
from gateway.capabilities import Capability
from gateway.engine_contract_view import connection_config
from gateway.engine_protocol import description, dispatch
from gateway.engine_protocol import jobs as protocol_jobs
from gateway.engine_protocol.errors import ProtocolError, UnknownOperation
from gateway.engine_protocol.types import AssetsResult, ResultBundle

MODE = "declared_operation"
_LOG = logging.getLogger(__name__)


def resumes(job: Mapping[str, Any] | None) -> bool:
    """Whether a new gateway can go on with this unfinished job: the engine has it, under an id that was saved. A remote
    engine's job is not resumed, because its admission ended with the gateway that made it."""
    metadata = (job or {}).get("metadata") or {}
    return bool(metadata.get("mode") == MODE and metadata.get("protocol_job") and not metadata.get("remote_binding")
                and not media_jobs.is_terminal(str(job.get("status") or "")))


def holds_up_a_restart(job_id: str) -> bool:
    """Whether a restart must wait for this running job, because it would be lost."""
    return not resumes(media_jobs.get(job_id, audience="internal", path=media_jobs.DB_PATH))


def resolve(registry: Mapping[str, Any], intent: str, model: Any) -> dispatch.Target | None:
    """The target for a declared operation, or None when no enabled engine declares it for this model.

    Only a job operation counts: the runner needs the description's submit, poll and fetch steps."""
    if any(row.intent == intent for row in media_job_intents.load_rows()):
        return None
    try:
        target = dispatch.resolve(registry, model, intent)
    except UnknownOperation:
        return None
    except ProtocolError as error:
        if error.code == "engine_disabled":
            return None
        raise
    if target is None or target.description.operations[intent].job is None:
        return None
    return target


def declared(registry: Mapping[str, Any]) -> list[tuple[str, str, str]]:
    """Every declared job operation an enabled engine serves, as ``(engine id, offering id, operation)``.

    Read from the engine records and the installed descriptions, per call, so an engine turned on or off elsewhere shows
    at once. An operation the static table already names is not listed here; ``resolve`` decides each triple, so this
    list and the job route agree. With no enabled protocol engine the result is empty."""
    found: list[tuple[str, str, str]] = []
    docs: dict[str, description.ProtocolDescription] | None = None
    # Each lookup walks every record, so one that is no record at all must be gone before the first.
    services = {name: row for name, row in (registry.get("services") or {}).items() if isinstance(row, Mapping)}
    registry = {**registry, "services": services}
    for engine_id, service in services.items():
        if not dispatch.opted_in(service) or service.get("enabled", True) is False:
            continue
        if docs is None:
            docs = description.load_registry()
        try:
            found.extend(_declared_by(registry, str(engine_id), service, docs))
        except (AttributeError, TypeError):  # a damaged record offers nothing, and never hides what the others offer
            _LOG.warning("engine %s has a damaged record; its declared jobs are not offered", engine_id)
    return found


def _declared_by(registry: Mapping[str, Any], engine_id: str, service: Mapping[str, Any],
                 docs: Mapping[str, description.ProtocolDescription]) -> list[tuple[str, str, str]]:
    doc = docs.get(connection_config(service).get("protocol"))
    if doc is None:
        return []
    found = []
    for offering in dispatch.offerings_of(engine_id, service):
        for operation in doc.operations:
            if operation in media_job_intents.SUBMITTABLE_INTENTS:
                continue
            try:
                target = resolve(registry, operation, offering.get("id"))
            except ProtocolError:
                continue  # an ambiguous or refused record is not offered; the job route refuses it the same way
            if target is not None and target.engine_id == engine_id:
                found.append((engine_id, str(offering["id"]), operation))
    return found


def offers(registry: Mapping[str, Any], *, allowed: Callable[[str, str, str], bool]) -> list[dict[str, Any]]:
    """The declared jobs a caller may run, by operation: ``{"target", "models", "files"}``.

    ``allowed(engine id, offering id, operation)`` is the caller's plan. A model is a name the public listing already
    shows; nothing here says which engine serves it. The MCP tools and the website both read this."""
    found: dict[str, dict[str, Any]] = {}
    for engine_id, model, operation in declared(registry):
        if not allowed(engine_id, model, operation):
            continue
        if operation not in found:
            files = resolve(registry, operation, model).description.operations[operation].files
            found[operation] = {"target": operation, "models": [], "files": {
                name: {"accepts": list(spec.accepts), "required": spec.required} for name, spec in files.items()}}
        found[operation]["models"].append(model)
    return [found[name] for name in sorted(found)]


def catalog_jobs(offered: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """``offers`` as the website draws them: a list of file inputs and the words for people, which are data in
    ``registry/engine_definitions.json``. A job with no words there is named from its own id."""
    from gateway.engine_definitions import load_engine_catalog
    from gateway.models_catalog import MODEL_DISPLAY_NAMES as names
    catalog = load_engine_catalog()
    rows = []
    for offer in offered:
        known = catalog.capability_for(offer["target"]) or {}
        plain = " ".join(re.split(r"[._-]+", offer["target"]))
        rows.append({"id": offer["target"], "label": known.get("label") or plain[:1].upper() + plain[1:],
                     "words": dict(known.get("job_words") or {}),
                     "models": [{"id": model, **({"name": names[model]} if model in names else {})} for model in offer["models"]],
                     "files": [{"name": name, **spec} for name, spec in offer["files"].items()]})
    return rows


def intents(registry: Mapping[str, Any]) -> list[str]:
    """The declared operations as submit intents, sorted and without repeats."""
    return sorted({operation for _engine, _model, operation in declared(registry)})


def capabilities(registry: Mapping[str, Any]) -> list[Capability]:
    """Project declared jobs for the member catalog, without inferring modalities.

    Installed descriptions currently declare no input/output modalities; leave them empty so presentation uses the
    unclassified vocabulary rather than guessing from the operation's name.
    """
    return [Capability(intent=operation, backend=engine_id, model=model, execution="async")
            for engine_id, model, operation in declared(registry)]


def model_rows(registry: Mapping[str, Any]) -> list[dict[str, Any]]:
    """One public models-listing row per offering that serves a declared operation."""
    rows: dict[str, dict[str, Any]] = {}
    for engine_id, model, operation in declared(registry):
        row = rows.setdefault(model, {"id": model, "object": "model", "created": 0, "owned_by": engine_id,
                                      "azizam_operations": []})
        row["azizam_operations"].append(operation)
    return [{**row, "azizam_operations": sorted(row["azizam_operations"])} for row in rows.values()]


async def run(runtime: dispatch.Runtime, intent: str, body: Mapping[str, Any], *, job_id: str,
              deliver: Callable[[ResultBundle], Awaitable[Any]] | None = None, caller=None) -> Any:
    """Run the job and keep each fetched file as its own asset. ``body`` is the caller's input object; the description's
    submit map decides which of its fields reach the engine.

    An optional ``deliver`` (or the prepared runtime's method of that name) consumes the published bundle and returns
    the client answer. Publication belongs to core: delivery failures propagate without undoing the succeeded job.
    A terminal replay that core has already settled performs no second delivery.
    """
    refs = await protocol_jobs.run(runtime, intent, body, job_id=job_id, caller=caller)
    if refs is None:
        return
    deliver = deliver if deliver is not None else getattr(runtime, "deliver", None)
    if isinstance(refs, ResultBundle):
        # Core published this bundle before returning it; delivery has no completion ownership.
        return await deliver(refs) if deliver is not None else None
    if getattr(runtime, "_remote_capability", None) is not None:
        # A remote engine's results commit only while its egress still holds; delivery runs after the fence.
        async with runtime._transport.fence():
            runtime.require_egress()
            _complete(refs, job_id)
    else:
        _complete(refs, job_id)
    if deliver is not None:
        from gateway.result_bundle import DEFAULT_NAME
        return await deliver(ResultBundle({DEFAULT_NAME: AssetsResult(tuple(refs))}))


def _complete(refs, job_id: str) -> None:
    if not refs:
        raise ProtocolError("The engine returned no result file.", code="malformed_response")
    media_jobs.update_status(
        job_id, media_jobs.STATUS_SUCCEEDED, progress=100, path=media_jobs.DB_PATH,
        add_assets=[{"asset_id": ref.id, "kind": kind_for_media_type(ref.content_type),
                     "media_type": ref.content_type, "size_bytes": ref.size,
                     # The handle the engine gave this file; a job with several results tells them apart by it.
                     **({"name": ref.name} if ref.name else {})} for ref in refs])
    media_jobs.append_event(job_id, "succeeded", {"status": "succeeded"}, path=media_jobs.DB_PATH)
