"""Policy-aware model catalog for the member Models surface.

The catalog is a view over existing gateway facts: stable aliases,
capabilities, optional OpenAI-shaped model entries, and recent receipts.  It
does not probe backends, read config files, or encode engine-specific rules.
Callers supply already-loaded data and an already-authenticated policy view.
"""

from __future__ import annotations

import asyncio
from urllib.parse import quote, urlsplit
import copy
import json
import socket
import ssl
import statistics
import inspect
import re
from datetime import date, datetime
from pathlib import Path
import time
from dataclasses import replace
from collections import defaultdict
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from typing import Any
from types import MappingProxyType

import yaml

from fastapi import APIRouter, Request, status
from fastapi.responses import JSONResponse, Response

from gateway.capabilities import Capability
from gateway.availability import FILE_MISSING, project_service
from gateway.capability_ids import CAPABILITY_ALIAS_HIDES_NAMES, MODEL_KINDS, load_ui_presentation
from gateway.local_capabilities import build_local_capabilities
from gateway.model_presentation import (CAPABILITY_LABELS, LISTED_METADATA_KEY, RECOMMENDED_ALIASES, capability_presentation, product_capability,
    declared_health_success, engine_label, model_locality, service_health_endpoint, starts_on_demand, CAPABILITY_ICON_KEYS, unclassified_capability_words)
from gateway.model_files import model_file_availability
from gateway.provider_model_catalog import (
    remote_provider_model_capabilities,
    remote_provider_model_metadata,
)
from gateway import provider_connections
from gateway.service_registry import runtime_backend_from_service
from gateway.operation_catalog import load as load_operation_catalog

CatalogProvider = Callable[[Request], Mapping[str, Any] | Response | Awaitable[Mapping[str, Any] | Response]]
MODEL_DISPLAY_NAMES: Mapping[str, str] = json.loads(
    Path(__file__).with_name("model_display_names.json").read_text(encoding="utf-8")
)


MODELS_CATALOG_OPERATIONS_PATH = (
    Path(__file__).resolve().parent.parent / "registry" / "models_catalog_operations.yml"
)


def _checked_status_example_rows(rows: Any) -> tuple[Mapping[str, Any], ...]:
    if rows is None:
        return ()
    fields = {"title", "intent", "model", "template"}
    if not isinstance(rows, list) or any(
        not isinstance(row, dict) or not fields <= set(row) or set(row) - fields - {"input_modalities"}
        or any(not isinstance(row[key], str) or not row[key].strip() for key in fields)
        or row["template"].count("$selected_model") != 1
        or not isinstance(row.get("input_modalities", []), list)
        or any(not isinstance(item, str) or not item for item in row.get("input_modalities", []))
        for row in rows
    ):
        raise ValueError("quick_tests must declare title, intent, model and a template with one model slot")
    return tuple(MappingProxyType({**row, "input_modalities": tuple(row.get("input_modalities", []))}) for row in rows)


def load_models_catalog_operations(
    path: Path = MODELS_CATALOG_OPERATIONS_PATH,
    *,
    catalog_path: Path = MODELS_CATALOG_OPERATIONS_PATH.with_name("operations.yml"),
) -> tuple[Mapping[str, tuple[str, ...]], Mapping[str, Mapping[str, Any]], str]:
    """Validate shipped catalog facts before publishing read-only maps."""
    def invalid(row: object, reason: str) -> ValueError:
        return ValueError(f"{path.name}: row {row!r} {reason}")

    def keys(value: Mapping[str, Any], allowed: set[str], row: object) -> None:
        for key in value:
            if key not in allowed:
                raise invalid(row, f"has unknown key {key!r}")

    def nonempty_string(value: Any, field: str, row: object) -> str:
        if not isinstance(value, str) or not value.strip():
            raise invalid(row, f"{field} must be a non-empty string")
        return value

    def strings(value: Any, field: str, row: object, *, allow_empty: bool = False) -> tuple[str, ...]:
        if not isinstance(value, list) or (not value and not allow_empty):
            raise invalid(row, f"{field} must be a {'possibly empty' if allow_empty else 'non-empty'} list")
        return tuple(nonempty_string(item, field, row) for item in value)

    def freeze(value: Any, row: object) -> Any:
        if isinstance(value, dict):
            if any(not isinstance(key, str) for key in value):
                raise invalid(row, "body keys must be strings")
            return MappingProxyType({key: freeze(item, row) for key, item in value.items()})
        if isinstance(value, list):
            return tuple(freeze(item, row) for item in value)
        return value

    def has_placeholder(value: Any, placeholder: str) -> bool:
        if isinstance(value, dict):
            return any(has_placeholder(item, placeholder) for item in value.values())
        if isinstance(value, list):
            return any(has_placeholder(item, placeholder) for item in value)
        return value == placeholder

    try:
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, yaml.YAMLError) as error:
        raise invalid("<document>", f"could not be loaded: {error}") from error
    if not isinstance(document, dict):
        raise invalid("<document>", "must be a mapping")
    keys(document, {"schema_version", "row_id_placeholder", "operations", "quick_tests"}, "<document>")
    if type(document.get("schema_version")) is not int or document["schema_version"] != 1:
        raise invalid("<document>", "schema_version must be the integer 1")
    _checked_status_example_rows(document.get("quick_tests"))
    placeholder = nonempty_string(document.get("row_id_placeholder"), "row_id_placeholder", "<document>")
    rows = document.get("operations")
    if not isinstance(rows, list):
        raise invalid("<document>", "operations must be a list")

    # Use the reader's folding, not the catalog's literal-word identity.
    catalog_prefixes: dict[str, tuple[str, ...]] = {}
    for spelling in load_operation_catalog(catalog_path).relations("spelling", "catalog"):
        normalized = spelling["word"].strip().lower().replace("_", ".")
        target = (spelling["operation"],)
        if normalized in catalog_prefixes and catalog_prefixes[normalized] != target:
            raise invalid(normalized, "has conflicting normalized catalog spellings")
        catalog_prefixes[normalized] = target

    prefixes: dict[str, tuple[str, ...]] = {}
    intents: dict[str, Mapping[str, Any]] = {}
    row_ids: set[str] = set()
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            raise invalid(index, "must be a mapping")
        row_id = nonempty_string(row.get("id"), "id", index)
        keys(row, {"id", "words", "intent_prefixes", "examples"}, row_id)
        if row_id in row_ids:
            raise invalid(row_id, "has a duplicate operation id")
        row_ids.add(row_id)
        row_prefixes = strings(row.get("intent_prefixes"), "intent_prefixes", row_id)
        for word in strings(row.get("words"), "words", row_id):
            normalized = word.strip().lower().replace("_", ".")
            if normalized in prefixes:
                raise invalid(row_id, f"has duplicate synonym {word!r}")
            # Keep the source vocabulary and its order; only migrate known words.
            prefixes[normalized] = catalog_prefixes.get(normalized, row_prefixes)
        examples = row.get("examples", [])
        if not isinstance(examples, list):
            raise invalid(row_id, "examples must be a list")
        for example in examples:
            if not isinstance(example, dict):
                raise invalid(row_id, "example must be a mapping")
            keys(example, {"intent", "kind", "body", "files", "path"}, row_id)
            intent = nonempty_string(example.get("intent"), "intent", row_id)
            if intent in intents:
                raise invalid(row_id, f"has duplicate example intent {intent!r}")
            kind = nonempty_string(example.get("kind"), "kind", row_id)
            route = nonempty_string(example.get("path"), "path", row_id)
            if not route.startswith("/"):
                raise invalid(row_id, "path must start with a slash")
            body = example.get("body")
            if not isinstance(body, dict):
                raise invalid(row_id, "body must be a mapping")
            try:
                json.dumps(body, allow_nan=False)
            except (TypeError, ValueError) as error:
                raise invalid(row_id, f"body must contain JSON values: {error}") from error
            if not has_placeholder(body, placeholder):
                raise invalid(row_id, "body must contain the declared row_id_placeholder")
            entry = {"kind": kind, "body": freeze(body, row_id), "path": route}
            if "files" in example:
                entry["files"] = strings(example["files"], "files", row_id, allow_empty=True)
            intents[intent] = MappingProxyType(entry)
    return MappingProxyType(prefixes), MappingProxyType(intents), placeholder


(
    _CATALOG_OPERATION_PREFIXES,
    _CATALOG_INTENT_ROWS,
    _CATALOG_ROW_ID_PLACEHOLDER,
) = load_models_catalog_operations()


_STATUS_EXAMPLE_ROWS = _checked_status_example_rows(
    yaml.safe_load(MODELS_CATALOG_OPERATIONS_PATH.read_text(encoding="utf-8"))["quick_tests"])


def status_example_rows() -> tuple[Mapping[str, Any], ...]:
    """Immutable example templates validated at import, never during rendering."""
    return _STATUS_EXAMPLE_ROWS


def _render_catalog_template(value: Any, row_id: str) -> Any:
    if isinstance(value, Mapping):
        return {key: _render_catalog_template(item, row_id) for key, item in value.items()}
    if isinstance(value, tuple):
        return [_render_catalog_template(item, row_id) for item in value]
    return row_id if value == _CATALOG_ROW_ID_PLACEHOLDER else value


def create_models_catalog_router(
    catalog_provider: CatalogProvider,
    *,
    prefix: str = "/me/api",
) -> APIRouter:
    """Create the member-facing models catalog route.

    ``catalog_provider`` is called with the request and must return a catalog
    dict.  Keeping the router thin lets proxy.py own auth/session lookup while
    this module stays pure and hermetic in tests.
    """

    router = APIRouter(prefix=prefix, tags=["user-models"], include_in_schema=False)

    @router.get("/models/catalog", response_model=None)
    async def models_catalog(request: Request):
        try:
            payload = catalog_provider(request)
            if inspect.isawaitable(payload):
                payload = await payload
            if isinstance(payload, Response):
                return payload
        except Exception as exc:  # noqa: BLE001
            status_code = int(getattr(exc, "status_code", status.HTTP_500_INTERNAL_SERVER_ERROR))
            code = str(getattr(exc, "code", "models_catalog_unavailable"))
            message = str(
                getattr(
                    exc,
                    "message",
                    "Models catalog is unavailable" if status_code >= 500 else "Models catalog request failed",
                )
            )
            return JSONResponse(
                status_code=status_code,
                content={
                    "error": {
                        "code": code,
                        "message": message,
                    }
                },
            )
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content=payload,
            headers={"cache-control": "no-store"},
        )

    return router


def registered_model_capabilities(service_records: Mapping[str, Any]) -> list[Capability]:
    """Project declared service models onto their existing protocol capabilities.

    Generic endpoint capabilities have no model ID. Bind explicit registry model
    rows before policy evaluation so restricted profiles can see their models.
    No upstream discovery, secrets, or engine-specific assumptions are needed.
    """
    out: list[Capability] = []
    for service_id, service in _services_mapping(service_records).items():
        if not service.get("enabled", True):
            continue
        remote_capabilities = remote_provider_model_capabilities(service_id, service)
        if remote_capabilities:
            out.extend(remote_capabilities)
            continue
        config = service.get("config") if isinstance(service.get("config"), Mapping) else service
        models = config.get("models")
        if isinstance(models, Mapping):
            models = [{"id": key, **(dict(value) if isinstance(value, Mapping) else {})}
                      for key, value in models.items()]
        if not isinstance(models, list):
            continue
        capabilities = build_local_capabilities(
            {},
            backends={service_id: runtime_backend_from_service(service)},
        )
        model_records = [model for model in models if isinstance(model, Mapping)]
        for model in model_records:
            if not isinstance(model, Mapping) or model.get("execution_only") is True:
                continue
            model_id = model.get("model_group") or model.get("public") or model.get("id")
            if not model_id:
                continue
            availability = model_file_availability(model, model_records, service=service)
            bound = _capabilities_for_kind(capabilities, model.get("kind"))
            out.extend(replace(capability, model=str(model_id), availability=availability)
                       for capability in bound if capability.model is None)
    return out


def _capabilities_for_kind(capabilities: Sequence[Capability], kind: Any) -> list[Capability]:
    """A model's kind is the one capability it serves. No kind, or one this gateway does not list, keeps them all."""
    if kind not in MODEL_KINDS:
        return list(capabilities)
    return [capability for capability in capabilities if product_capability(capability) == kind]


def build_models_catalog(
    *,
    alias_views: Mapping[str, Any] | None = None,
    capabilities: Iterable[Capability] = (),
    capability_sets: Iterable[Iterable[Capability]] | None = None,
    model_entries: Iterable[Mapping[str, Any]] = (),
    service_records: Mapping[str, Any] | None = None,
    recent_receipts: Iterable[Mapping[str, Any]] = (),
    health_evidence: Mapping[str, Mapping[str, Any]] | None = None,
    workflow_records: Iterable[Mapping[str, Any]] = (),
    model_metadata: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build a deterministic catalog for the Models UI.

    Capabilities must already reflect the caller's policy.  Rows denied by
    policy are omitted.  Timing is computed only from supplied receipts or
    explicit manifest/config facts; otherwise it is reported as unknown.
    ``model_metadata`` maps a row id to the `/v1/models` contract fields
    (``type``, ``architecture``, ``max_tokens``, ``tags``) so both lists agree.
    Those fields also decide the row's ``capability``, ``icon_key`` and ``io``.
    """

    capability_groups = [list(group) for group in capability_sets] if capability_sets is not None else [list(capabilities)]

    model_entry_by_id = {
        str(entry.get("id")): dict(entry)
        for entry in model_entries
        if isinstance(entry, Mapping) and entry.get("id")
    }
    service_records = service_records or {}
    health_evidence = health_evidence or {}
    workflow_metadata = _workflow_metadata(workflow_records)
    service_model_metadata = _service_model_metadata(service_records)
    receipt_stats = _receipt_stats(recent_receipts)
    listed_metadata = model_metadata or {}

    alias_rows: list[dict[str, Any]] = []
    model_rows: list[dict[str, Any]] = []
    allowed_count = 0
    for group in capability_groups:
        aliases, models, count = _rows_for_capabilities(
            group,
            alias_views=alias_views or {},
            model_entries=model_entry_by_id,
            service_records=service_records,
            receipt_stats=receipt_stats,
            health_evidence=health_evidence,
            workflow_metadata=workflow_metadata,
            service_model_metadata=service_model_metadata,
            listed_metadata=listed_metadata,
        )
        alias_rows.extend(aliases)
        model_rows.extend(models)
        allowed_count += count

    aliases = _merge_rows(alias_rows)
    model_rows = _merge_rows(model_rows)
    for row in (*aliases, *model_rows):
        listed = listed_metadata.get(row["id"])
        if listed:
            row.update(copy.deepcopy(dict(listed)))
            architecture = listed.get("architecture") or {}
            row["io"] = {"input": list(architecture.get("input_modalities") or ()),
                         "output": list(architecture.get("output_modalities") or ())}

    _mark_same_model(aliases, model_rows, alias_views or {})
    return {
        "schema_version": 1,
        "object": "models.catalog",
        "capability_presentations": load_ui_presentation(),
        "aliases": aliases,
        "models": model_rows,
        "counts": {
            "aliases": len(aliases),
            "models": len(model_rows),
            "capabilities": allowed_count,
        },
    }


def _rows_for_capabilities(
    capabilities: Iterable[Capability],
    *,
    alias_views: Mapping[str, Any],
    model_entries: Mapping[str, Mapping[str, Any]],
    service_records: Mapping[str, Any],
    receipt_stats: Mapping[str, dict[str, Any]],
    health_evidence: Mapping[str, Mapping[str, Any]],
    workflow_metadata: Mapping[str, Mapping[str, Any]],
    service_model_metadata: Mapping[str, Mapping[str, Any]],
    listed_metadata: Mapping[str, Mapping[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
    allowed_caps = [cap for cap in capabilities if cap.policy_available is not False]
    denied_targets: set[str] = set()
    for cap in capabilities:
        if cap.policy_available is not False:
            continue
        denied_targets.update(str(target) for target in (cap.model, cap.workflow) if target)
        if cap.workflow:
            denied_targets.update(_public_model_ids_for_workflow(model_entries, str(cap.workflow)))
    caps_by_model: dict[str, list[Capability]] = defaultdict(list)
    internal_workflow_ids: set[str] = set()  # No public model name: reachable only through an alias.
    for cap in allowed_caps:
        if cap.model:
            caps_by_model[str(cap.model)].append(cap)
        if cap.workflow:
            workflow_key = str(cap.workflow)
            public_ids = _public_model_ids_for_workflow(model_entries, workflow_key)
            if not public_ids:
                internal_workflow_ids.add(workflow_key)
            for public_id in public_ids or [workflow_key]:
                caps_by_model[str(public_id)].append(cap)

    aliases = _alias_rows(
        alias_views,
        caps_by_model=caps_by_model,
        denied_targets=denied_targets,
        model_entries=model_entries,
        service_records=service_records,
        receipt_stats=receipt_stats,
        health_evidence=health_evidence,
        workflow_metadata=workflow_metadata,
        service_model_metadata=service_model_metadata,
        listed_metadata=listed_metadata,
    )
    concrete_by_model = {
        model: [cap for cap in caps if "alias" not in cap.tags]
        for model, caps in caps_by_model.items()
    }
    # Every name an app can send has its own row, so a model an alias points at
    # stays listed (its row says which names reach it). Only an internal
    # spelling is hidden behind the name that stands for it: a ``role:`` id, or a
    # workflow id that has no public model name.
    covered = set()
    visible_alias_ids = {row["id"] for row in aliases}
    for operation, view in alias_views.items():
        if not isinstance(view, Mapping):
            continue
        for raw in view.get("stable") or ():
            if not isinstance(raw, Mapping) or raw.get("alias") not in visible_alias_ids:
                continue
            target = str(raw.get("resolves_to") or "")
            caps = (_capabilities_for_operation([*caps_by_model.get(target, ()), *caps_by_model.get(f"role:{target}", ())], str(operation))
                    or _capabilities_for_operation(caps_by_model.get(str(raw["alias"]), ()), str(operation)))
            backend = str(raw.get("service") or _first_backend(caps) or "")
            for cap in caps:
                if cap.backend == backend and cap.model == f"role:{target}":
                    covered.add((cap.intent, backend, cap.model))
                if cap.backend == backend and target in internal_workflow_ids:
                    covered.add((cap.intent, backend, target))
    # A registered public role name can cover its internal spelling without
    # an alias. Scope the proof to this policy group, intent, and backend.
    for model, caps in concrete_by_model.items():
        if model.startswith("role:"):
            public_caps = concrete_by_model.get(model.removeprefix("role:"), ())
            for cap in caps:
                if any(public.intent == cap.intent and public.backend == cap.backend
                       for public in public_caps):
                    covered.add((cap.intent, cap.backend, model))
    visible_models = {}
    for model, caps in concrete_by_model.items():
        if caps and not all(any((cap.intent, cap.backend, target) in covered
                                for target in (model, cap.model, cap.workflow) if target)
                            for cap in caps):
            visible_models[model] = caps
    models = _model_rows(
        model_entries,
        caps_by_model=visible_models,
        service_records=service_records,
        receipt_stats=receipt_stats,
        health_evidence=health_evidence,
        workflow_metadata=workflow_metadata,
        service_model_metadata=service_model_metadata,
        listed_metadata=listed_metadata,
    )
    return aliases, models, len(allowed_caps)


def _mark_same_model(aliases: list[dict[str, Any]], models: list[dict[str, Any]],
                     alias_views: Mapping[str, Any]) -> None:
    """Give each row ``same_model_as``: the other listed names that reach the same model.

    A name's model is what the owner's alias data says it serves: an alias
    reaches its ``resolves_to`` target, and an engine slot reaches the model it
    declares. Two names are the same model when those meet. This reads only
    alias data, so it holds for any engine and needs no per-engine rule.
    """
    slot_model: dict[str, str] = {}
    for view in alias_views.values():
        if not isinstance(view, Mapping):
            continue
        for engine in view.get("engines") or ():
            if isinstance(engine, Mapping) and engine.get("engine") and engine.get("model"):
                slot_model[str(engine["engine"])] = str(engine["model"])

    def served(name: str) -> str:
        return slot_model.get(name, name)

    reaches: dict[str, set[str]] = {}
    for row in aliases:
        reaches[row["id"]] = {served(str(target)) for target in row["resolves_to"].values() if target}
    for row in models:
        reaches.setdefault(row["id"], {served(row["id"])})
    for row in (*aliases, *models):
        mine = reaches.get(row["id"], set())
        row["same_model_as"] = sorted(
            other for other, theirs in reaches.items() if other != row["id"] and mine & theirs)


def _merge_rows(rows: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    merged: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows:
        key = (str(row.get("object") or ""), str(row.get("id") or ""))
        if key not in merged:
            merged[key] = dict(row)
            merged[key]["operations"] = list(row.get("operations") or [])
            merged[key]["resolves_to"] = dict(row.get("resolves_to") or {})
            continue
        current = merged[key]
        current["operations"] = sorted(set(current.get("operations") or []) | set(row.get("operations") or []))
        current.setdefault("resolves_to", {}).update(row.get("resolves_to") or {})
        current["capabilities"] = _merge_capability_summaries(current.get("capabilities") or [], row.get("capabilities") or [])
        current["io"] = _merge_io_summary(current.get("io") or {}, row.get("io") or {})
        if current.get("availability", {}).get("available") is not True and row.get("availability", {}).get("available") is True:
            current["availability"] = row["availability"]
    out = list(merged.values())
    for row in out:
        row["operations"] = sorted(set(row.get("operations") or []))
    return sorted(out, key=lambda r: (not r["availability"]["available"], r["id"]))


def _merge_io_summary(left: Mapping[str, Any], right: Mapping[str, Any]) -> dict[str, list[str]]:
    return {
        "input": sorted(set(left.get("input") or []) | set(right.get("input") or [])),
        "output": sorted(set(left.get("output") or []) | set(right.get("output") or [])),
    }


def _merge_capability_summaries(left: Sequence[Mapping[str, Any]], right: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    by_intent = {str(item.get("intent")): dict(item) for item in left if isinstance(item, Mapping) and item.get("intent")}
    for item in right:
        if isinstance(item, Mapping) and item.get("intent") and str(item["intent"]) not in by_intent:
            by_intent[str(item["intent"])] = dict(item)
    return [by_intent[key] for key in sorted(by_intent)]


def _public_model_ids_for_workflow(
    model_entries: Mapping[str, Mapping[str, Any]],
    workflow_id: str,
) -> list[str]:
    return [
        model_id
        for model_id, entry in model_entries.items()
        if str(entry.get("azizam_workflow_id") or "") == workflow_id
    ]


def _alias_rows(
    alias_views: Mapping[str, Any],
    *,
    caps_by_model: Mapping[str, Sequence[Capability]],
    denied_targets: set[str],
    model_entries: Mapping[str, Mapping[str, Any]],
    service_records: Mapping[str, Any],
    receipt_stats: Mapping[str, dict[str, Any]],
    health_evidence: Mapping[str, Mapping[str, Any]],
    workflow_metadata: Mapping[str, Mapping[str, Any]],
    service_model_metadata: Mapping[str, Mapping[str, Any]],
    listed_metadata: Mapping[str, Mapping[str, Any]],
) -> list[dict[str, Any]]:
    by_alias: dict[str, dict[str, Any]] = {}
    for operation, view in alias_views.items():
        if not isinstance(view, Mapping):
            continue
        for raw in view.get("stable") or ():
            if not isinstance(raw, Mapping) or not raw.get("alias"):
                continue
            alias = str(raw["alias"])
            target = str(raw.get("resolves_to") or "")
            target_caps = _capabilities_for_operation([*caps_by_model.get(target, ()), *caps_by_model.get(f"role:{target}", ())], str(operation)) if target else []
            alias_caps = _capabilities_for_operation(caps_by_model.get(alias, ()), str(operation))
            if target and not target_caps and target in denied_targets:
                continue
            if raw.get("service"):
                target_caps = [cap for cap in target_caps if cap.backend == str(raw["service"])]
                alias_caps = [cap for cap in alias_caps if cap.backend == str(raw["service"])]
            concrete_caps = [cap for cap in target_caps if "alias" not in cap.tags]
            caps = concrete_caps or target_caps or alias_caps
            if not caps:
                continue
            operation_row = _base_row(
                row_id=alias,
                display_name=alias,
                is_alias=True,
                capabilities=caps,
                service_id=str(raw.get("service") or _first_backend(caps) or ""),
                target=target or None,
                model_entry=model_entries.get(target) or model_entries.get(alias),
                service_records=service_records,
                receipt_stats=receipt_stats,
                health_evidence=health_evidence,
                workflow_metadata=workflow_metadata,
                service_model_metadata=service_model_metadata,
                listed=listed_metadata.get(alias),
            )
            presentation = capability_presentation(caps[0], {
                "capability": operation_row["capabilities"][0]["capability"], **raw,
                LISTED_METADATA_KEY: listed_metadata.get(alias)})
            operation_row.update({key: presentation[key] for key in
                                 ("capability", "title", "capability_title", "icon_key", "secondary_profile")})
            operation_row["recommended"] = alias == RECOMMENDED_ALIASES.get(presentation["capability"])
            operation_row["display_name"] = presentation["title"]
            operation_row["name"] = presentation["title"]
            if raw.get("description"):
                operation_row["description"] = presentation["summary"]
                if str(raw["description"]) != presentation["summary"]:
                    operation_row["technical_description"] = str(raw["description"])
            operation_row["use_names"] = list(dict.fromkeys([alias, *operation_row["use_names"]]))
            row = by_alias.setdefault(alias, operation_row)
            if row is not operation_row:
                row["capabilities"] = _merge_capability_summaries(row.get("capabilities") or [], operation_row.get("capabilities") or [])
                row["io"] = _merge_io_summary(row.get("io") or {}, operation_row.get("io") or {})
                if row.get("availability", {}).get("available") is not True and operation_row.get("availability", {}).get("available") is True:
                    row["availability"] = operation_row["availability"]
            row["operations"].append(str(operation))
            if target:
                row["resolves_to"][str(operation)] = target
            if raw.get("error"):
                row["availability"] = {
                    "available": False,
                    "status": "unavailable",
                    "reason": str(raw["error"]),
                    "measured": False,
                }
    rows = list(by_alias.values())
    for row in rows:
        row["operations"] = sorted(set(row["operations"]))
    return sorted(rows, key=lambda r: (not r["availability"]["available"], r["id"]))


def _capabilities_for_operation(capabilities: Sequence[Capability] | None, operation: str) -> list[Capability]:
    caps = list(capabilities or ())
    if not caps:
        return []
    prefixes = _intent_prefixes_for_operation(operation)
    if not prefixes:
        return caps
    return [cap for cap in caps if any(cap.intent.startswith(prefix) for prefix in prefixes)]


def _intent_prefixes_for_operation(operation: str) -> tuple[str, ...]:
    op = operation.strip().lower().replace("_", ".")
    return _CATALOG_OPERATION_PREFIXES.get(op, ())


def _model_rows(
    model_entries: Mapping[str, Mapping[str, Any]],
    *,
    caps_by_model: Mapping[str, Sequence[Capability]],
    service_records: Mapping[str, Any],
    receipt_stats: Mapping[str, dict[str, Any]],
    health_evidence: Mapping[str, Mapping[str, Any]],
    workflow_metadata: Mapping[str, Mapping[str, Any]],
    service_model_metadata: Mapping[str, Mapping[str, Any]],
    listed_metadata: Mapping[str, Mapping[str, Any]],
) -> list[dict[str, Any]]:
    ids = set(caps_by_model)
    rows = [
        _base_row(
            row_id=model_id,
            display_name=model_id,
            is_alias=False,
            capabilities=list(caps_by_model.get(model_id, ())),
            service_id=_first_backend(caps_by_model.get(model_id, ())),
            target=None,
            model_entry=model_entries.get(model_id),
            service_records=service_records,
            receipt_stats=receipt_stats,
            health_evidence=health_evidence,
            workflow_metadata=workflow_metadata,
            service_model_metadata=service_model_metadata,
            listed=listed_metadata.get(model_id),
        )
        for model_id in ids
    ]
    return sorted(rows, key=lambda r: (not r["availability"]["available"], r["id"]))


def _catalog_fact_valid(key: str, value: Any) -> bool:
    if key == "source_url":
        if not isinstance(value, str) or any(c.isspace() or ord(c) < 32 for c in value):
            return False
        try:
            parsed = urlsplit(value)
            return parsed.scheme in ("http", "https") and bool(parsed.hostname) and parsed.port != 0
        except ValueError:
            return False
    # Dates are ISO strings only: a manifest author writes them by hand, and a bare number carries no unit.
    if not isinstance(value, str):
        return False
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            date.fromisoformat(value)
            return True
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:\d{2})", value):
            return False
        return datetime.fromisoformat(value.replace("Z", "+00:00")).tzinfo is not None
    except ValueError:
        return False


def _base_row(
    *,
    row_id: str,
    display_name: str,
    is_alias: bool,
    capabilities: Sequence[Capability],
    service_id: str | None,
    target: str | None,
    model_entry: Mapping[str, Any] | None,
    service_records: Mapping[str, Any],
    receipt_stats: Mapping[str, dict[str, Any]],
    health_evidence: Mapping[str, Mapping[str, Any]],
    workflow_metadata: Mapping[str, Mapping[str, Any]],
    service_model_metadata: Mapping[str, Mapping[str, Any]],
    listed: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    service = {"id": service_id, **_service_record(service_records, service_id)}
    workflow_id = str((model_entry or {}).get("azizam_workflow_id") or next(
        (cap.workflow for cap in capabilities if cap.workflow), ""
    ))
    manifest = (workflow_metadata.get(row_id) or (workflow_metadata.get(target) if target else None)
                or workflow_metadata.get(workflow_id) or {})
    model_mapping = (
        service_model_metadata.get(row_id)
        or (service_model_metadata.get(target) if target else None)
        or {}
    )
    timing = (
        _timing_from_receipt_stats(receipt_stats.get(row_id))
        or (_timing_from_receipt_stats(receipt_stats.get(target)) if target else None)
        or _timing_from_receipt_stats(receipt_stats.get(workflow_id))
        or _configured_timing(manifest, service)
        or _configured_timing(model_mapping, service)
        or _configured_timing(model_entry, service)
    )
    recent_receipts = (
        _recent_from_receipt_stats(receipt_stats.get(row_id))
        or (_recent_from_receipt_stats(receipt_stats.get(target)) if target else [])
        or _recent_from_receipt_stats(receipt_stats.get(workflow_id))
    )
    locality = _locality(service, model_mapping or model_entry)
    presentation_metadata = {**(model_entry or {}), **model_mapping, **manifest, "locality": locality,
                             LISTED_METADATA_KEY: listed}
    has_declared_title = any(
        isinstance(presentation_metadata.get(field), str)
        and presentation_metadata[field].strip()
        for field in ("title", "display_name", "name")
    )
    catalog_title = MODEL_DISPLAY_NAMES.get(row_id) or (
        MODEL_DISPLAY_NAMES.get(str(target)) if target else None
    )
    if not has_declared_title and catalog_title:
        presentation_metadata["title"] = catalog_title
    raw_description = _description(presentation_metadata)
    if is_alias:
        presentation_metadata["alias"] = row_id
        if capabilities and product_capability(capabilities[0], presentation_metadata) in CAPABILITY_ALIAS_HIDES_NAMES:
            for field in ("title", "display_name", "name"):
                presentation_metadata.pop(field, None)
    presentation = capability_presentation(capabilities[0], presentation_metadata) if capabilities else {}
    cost = _cost(service, model_mapping or model_entry)
    summary = {}
    if timing is not None:
        summary["typical_seconds"] = timing["typical_seconds"]
    if locality == "local":
        summary["cost_label"] = "Local · no charge"
    elif cost["kind"] == "free":
        summary["cost_label"] = "No provider charge"
    elif cost["price"] is not None:
        summary["price"] = cost["price"]
    return {
        "id": row_id,
        **{key: presentation_metadata[key] for key in ("released_at", "added_at", "updated_at", "source_url")
           if key in presentation_metadata and _catalog_fact_valid(key, presentation_metadata[key])},
        "workflow": workflow_id or None,
        "object": "model_catalog.alias" if is_alias else "model_catalog.model",
        "display_name": presentation.get("title", display_name),
        "recommended": row_id == RECOMMENDED_ALIASES.get(presentation.get("capability")),
        **{key: presentation[key] for key in ("capability", "title", "capability_title", "icon_key", "recommended_model", "secondary_profile") if key in presentation},
        "use_names": list(dict.fromkeys([row_id, *([target] if target and not target.startswith("role:") else [])])),
        "alias": is_alias,
        "operations": [],
        "resolves_to": {},
        "description": presentation.get("summary"),
        **({"technical_description": presentation_metadata.get("technical_description") or raw_description}
           if presentation_metadata.get("technical_description")
           or raw_description and raw_description != presentation.get("summary") else {}),
        "name": presentation.get("title", display_name),
        # A manifest's own name for a kind of output that is not plain
        # text-to-picture (e.g. "texture-tile"), so a UI can keep it apart.
        **({"task": manifest["task"]} if isinstance(manifest.get("task"), str) and manifest["task"] else {}),
        "capabilities": _capability_summaries(capabilities, manifest),
        "provider": _provider(service, model_mapping or model_entry, service_id),
        "engine_label": engine_label(service, service_id),
        "locality": locality,
        "cost": cost,
        "summary": summary,
        "timing": timing or {"typical_seconds": None, "source": None},
        "availability": _availability(
            capabilities,
            target=target,
            service_records=service_records,
            service_id=service_id,
            health=_health_for_row(health_evidence, service_id=service_id, capabilities=capabilities),
        ),
        "io": _io_summary(capabilities),
        "examples": _examples(row_id, capabilities),
        "recent_receipts": recent_receipts,
        "use": _use_snippets(row_id, capabilities),
    }


def _capability_summaries(capabilities: Sequence[Capability], metadata: Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
    out = []
    fallback_label, fallback_icon = unclassified_capability_words()
    for cap in sorted(capabilities, key=lambda c: c.sort_key):
        capability = product_capability(cap, metadata)
        out.append(
            {
                "intent": cap.intent,
                "label": CAPABILITY_LABELS.get(capability, fallback_label),
                "capability": capability,
                "icon_key": CAPABILITY_ICON_KEYS.get(capability, fallback_icon),
                "input_modalities": list(cap.input_modalities),
                "output_modalities": list(cap.output_modalities),
                "streaming": cap.streaming,
                "available": cap.available,
            }
        )
    return out


def _io_summary(capabilities: Sequence[Capability]) -> dict[str, list[str]]:
    inputs: list[str] = []
    outputs: list[str] = []
    for cap in capabilities:
        inputs.extend(cap.input_modalities)
        outputs.extend(cap.output_modalities)
    return {
        "input": sorted(set(inputs)),
        "output": sorted(set(outputs)),
    }


def _availability(
    capabilities: Sequence[Capability],
    *,
    target: str | None,
    service_records: Mapping[str, Any] | None = None,
    service_id: str | None = None,
    health: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    allowed = [cap for cap in capabilities if cap.policy_available is not False]
    if allowed:
        composed = next((cap.availability for cap in allowed
                         if isinstance(cap.availability, Mapping)
                         and (cap.availability.get("evidence") or {}).get("kind") == "required"), None)
        if composed is not None:
            return dict(composed)
        projected = [cap.availability for cap in allowed
                     if isinstance(cap.availability, Mapping) and isinstance(cap.availability.get("available"), bool)]
        if len(capabilities) > 1 and projected:
            # Same presentation ordering as workflows_catalog; only already-allowed rows compete.
            rank = {"ready": 6, "idle": 5, "starting": 4, "busy": 3, "degraded": 2, "unknown": 1, "unavailable": 0}
            return dict(max(projected, key=lambda item: (
                rank.get(str(item.get("status")), 0), item.get("reason_code") == FILE_MISSING,
            )))
        unavailable = [cap.availability for cap in allowed
                       if isinstance(cap.availability, Mapping) and cap.availability.get("available") is False]
        if unavailable:
            # A missing file is what the person can repair, so it goes before an engine that is only down or off.
            return dict(next((item for item in unavailable if item.get("reason_code") == FILE_MISSING), unavailable[0]))
        projected_service_id = service_id or _first_backend(allowed) or ""
        projection = project_service(
            projected_service_id,
            service_records=service_records,
            evidence={projected_service_id: health} if health else None,
            fallback_capability=allowed[0],
        )
        return projection.to_public_dict()
    if capabilities:
        reasons = [
            reason
            for cap in capabilities
            for reason in cap.policy_reasons
            if reason
        ]
        return {
            "available": False,
            "status": "unavailable",
            "reason": reasons[0] if reasons else "Not available to your access plan",
            "measured": False,
        }
    if target:
        return {
            "available": False,
            "status": "unavailable",
            "reason": "Target is not currently visible to your access plan",
            "measured": False,
        }
    return {
        "available": False,
        "status": "unavailable",
        "reason": "No serving capability is configured",
        "measured": False,
    }


def _examples(row_id: str, capabilities: Sequence[Capability]) -> list[dict[str, Any]]:
    if not capabilities:
        return []
    intent = capabilities[0].intent
    entry = _CATALOG_INTENT_ROWS.get(intent)
    if entry is None:
        return [{"kind": intent, "body": None}]
    example = {"kind": entry["kind"], "body": _render_catalog_template(entry["body"], row_id)}
    if "files" in entry:
        example["files"] = list(entry["files"])
    return [example]


def _use_snippets(row_id: str, capabilities: Sequence[Capability]) -> dict[str, Any]:
    path = _path_for_capability(capabilities[0]) if capabilities else None
    example = _examples(row_id, capabilities)[0] if capabilities else {"body": None}
    body = example.get("body") if isinstance(example, Mapping) else None
    is_json_runnable = path is not None and isinstance(body, Mapping) and not example.get("files")
    return {
        "model": row_id,
        "path": path,
        "curl": (
            f"curl $AZIZAM_BASE{path} "
            '-H "Authorization: Bearer $AZIZAM_API_KEY" '
            '-H "Content-Type: application/json" '
            f"-d '{json.dumps(body, separators=(',', ':'))}'"
        ) if is_json_runnable else None,
        "python": {"path": path, "model": row_id} if path is not None else None,
        "javascript": {"path": path, "model": row_id} if path is not None else None,
    }


def _path_for_capability(capability: Capability) -> str | None:
    entry = _CATALOG_INTENT_ROWS.get(capability.intent)
    return entry["path"] if entry is not None else None


def _service_record(records: Mapping[str, Any], service_id: str | None) -> Mapping[str, Any]:
    if not service_id:
        return {}
    direct = records.get(service_id)
    if isinstance(direct, Mapping):
        return direct
    services = records.get("services")
    if isinstance(services, Mapping) and isinstance(services.get(service_id), Mapping):
        return services[service_id]
    return {}


def _first_backend(capabilities: Sequence[Capability] | None) -> str | None:
    for cap in capabilities or ():
        if cap.backend:
            return str(cap.backend)
    return None


def _description(*sources: Mapping[str, Any] | None) -> str | None:
    expanded: list[Mapping[str, Any]] = []
    for source in sources:
        if isinstance(source, Mapping):
            expanded.append(source)
            config = source.get("config")
            if isinstance(config, Mapping):
                expanded.append(config)
    for source in expanded:
        if isinstance(source, Mapping) and source.get("description"):
            return str(source["description"])
    return None


def _provider(service: Mapping[str, Any], model_entry: Mapping[str, Any] | None, service_id: str | None) -> str | None:
    for source in (model_entry or {}, service, service.get("config") if isinstance(service.get("config"), Mapping) else {}):
        if isinstance(source, Mapping):
            for key in ("provider", "provider_id", "owned_by"):
                if source.get(key):
                    return str(source[key])
    return service_id


def _locality(service: Mapping[str, Any], model_entry: Mapping[str, Any] | None) -> str:
    return model_locality(service, model_entry)


def _cost(service: Mapping[str, Any], model_entry: Mapping[str, Any] | None) -> dict[str, Any]:
    config = service.get("config") if isinstance(service.get("config"), Mapping) else {}
    if provider_connections.plan_billed(config):
        # A model served on a subscription is not charged per token: no price, and the plan's own name.
        return {"kind": "included", "price": None, "plan_label": provider_connections.plan_label(config)}
    for source in (model_entry or {}, service, service.get("config") if isinstance(service.get("config"), Mapping) else {}):
        if not isinstance(source, Mapping):
            continue
        price = source.get("price") or source.get("cost")
        if isinstance(price, Mapping) and isinstance(price.get("models"), Mapping):
            price = None
        if price is not None:
            return {"kind": "paid", "price": price}
        if source.get("free") is True:
            return {"kind": "free", "price": None}
    locality = _locality(service, model_entry)
    if locality == "local":
        return {"kind": "free", "price": None}
    if locality == "remote":
        return {"kind": "paid", "price": None}
    return {"kind": "unknown", "price": None}


def _configured_timing(model_entry: Mapping[str, Any] | None, service: Mapping[str, Any]) -> dict[str, Any] | None:
    for source in (model_entry or {}, service, service.get("config") if isinstance(service.get("config"), Mapping) else {}):
        if isinstance(source, Mapping) and source.get("typical_seconds") is not None:
            return {"typical_seconds": source.get("typical_seconds"), "source": "configured"}
    return None


def _workflow_metadata(records: Iterable[Mapping[str, Any]]) -> dict[str, Mapping[str, Any]]:
    out: dict[str, Mapping[str, Any]] = {}
    for record in records:
        if not isinstance(record, Mapping):
            continue
        manifest = record.get("manifest") if isinstance(record.get("manifest"), Mapping) else record
        if not isinstance(manifest, Mapping):
            continue
        keys = [
            record.get("id"),
            manifest.get("id"),
            manifest.get("model"),
            manifest.get("model_id"),
        ]
        bindings = manifest.get("bindings")
        if isinstance(bindings, Mapping):
            gateway = bindings.get("gateway")
            if isinstance(gateway, Mapping):
                keys.append(gateway.get("model_id"))
        for key in keys:
            if key:
                out[str(key)] = manifest
    return out


def _service_model_metadata(service_records: Mapping[str, Any]) -> dict[str, Mapping[str, Any]]:
    services = _services_mapping(service_records)
    out: dict[str, Mapping[str, Any]] = {}
    for service_id, service in services.items():
        remote_metadata = remote_provider_model_metadata(service_id, service)
        if remote_metadata:
            out.update(remote_metadata)
            continue
        config = service.get("config") if isinstance(service.get("config"), Mapping) else service
        models = config.get("models") if isinstance(config, Mapping) else None
        if isinstance(models, Mapping):
            models = [{"id": key, **(dict(value) if isinstance(value, Mapping) else {})}
                      for key, value in models.items()]
        if not isinstance(models, list):
            continue
        for record in models:
            if not isinstance(record, Mapping) or record.get("execution_only") is True:
                continue
            keys = [
                record.get("model_group"),
                record.get("id"),
                record.get("public"),
                record.get("model"),
                record.get("upstream_model"),
            ]
            enriched = {**record, "service_id": service_id}
            for key in keys:
                if key:
                    out[str(key)] = enriched
    return out


def _health_for_row(
    health_evidence: Mapping[str, Mapping[str, Any]],
    *,
    service_id: str | None,
    capabilities: Sequence[Capability],
) -> Mapping[str, Any] | None:
    candidates = [service_id, *(cap.backend for cap in capabilities)]
    for candidate in candidates:
        if candidate and candidate in health_evidence:
            return health_evidence[candidate]
    return None


def _services_mapping(service_records: Mapping[str, Any]) -> dict[str, Mapping[str, Any]]:
    raw = service_records.get("services") if isinstance(service_records.get("services"), Mapping) else service_records
    out: dict[str, Mapping[str, Any]] = {}
    for service_id, service in (raw or {}).items():
        if isinstance(service, Mapping):
            out[str(service_id)] = service
    return out


class HealthProbeNoResponse(Exception):
    def __init__(self, *, status_code: int | None = None) -> None:
        super().__init__(f"health probe returned HTTP {status_code}" if status_code is not None else "health probe did not respond")
        self.status_code = status_code


class HealthProbeTimedOut(Exception):
    """The health endpoint did not answer in time: slow, which is not the same as down."""


class HealthProbeRefused(Exception):
    """Nothing listens on the health endpoint: stopped, or not started yet."""


# An answer that has not come by this deadline is slow, not down. The read timeout alone does not bound a
# body that keeps trickling in, so a probe is cut off here.
HEALTH_PROBE_DEADLINE_S = 2.0


def connect_failure_kind(error: BaseException) -> str:
    """Name why a connection failed: ``refused``, ``dns``, ``tls`` or ``other``.

    httpx reports every failure to connect as a ConnectError and keeps the socket or TLS
    error it wrapped as the cause. Only a refused connection means nothing listens on the
    port. A name that does not resolve or a broken TLS handshake is another fault, so it
    must not be read as a stopped engine.
    """
    seen: set[int] = set()
    cause: BaseException | None = error
    while cause is not None and id(cause) not in seen:
        seen.add(id(cause))
        if isinstance(cause, ConnectionRefusedError):
            return "refused"
        if isinstance(cause, socket.gaierror):
            return "dns"
        if isinstance(cause, ssl.SSLError):
            return "tls"
        cause = cause.__cause__ or cause.__context__
    return "other"


# Latest successful health check per service in this process. Lost on
# restart; the evidence then omits ``last_success_at_s`` instead of guessing.
_HEALTH_LAST_SUCCESS_S: dict[str, int] = {}


async def probe_service_health(
    service_records: Mapping[str, Any],
    *,
    get_json: Callable[[str], Awaitable[Mapping[str, Any] | str | None]],
    service_ids: Iterable[str] | None = None,
    endpoint_for: Callable[[Mapping[str, Any]], str | None] | None = None,
) -> dict[str, dict[str, Any]]:
    """Probe generic service health endpoints declared as data.

    Services without ``health_endpoint`` are reported as unknown. This function
    never infers readiness from enablement alone. ``endpoint_for`` turns a service
    record into the URL to probe; the gateway passes one that puts the record's
    stored credentials back, this module never reads them.
    """

    services = _services_mapping(service_records)
    requested = set(str(service_id) for service_id in service_ids) if service_ids is not None else set(services)

    async def probe_one(service_id: str) -> tuple[str, dict[str, Any]]:
        service = services.get(service_id)
        endpoint = (endpoint_for or _health_endpoint)(service) if isinstance(service, Mapping) else None
        if not endpoint:
            # Nothing was checked, so this evidence has no observation time.
            return service_id, {
                "available": None,
                "status": "unknown",
                "reason": "Live availability is not measured for this service",
                "source": None,
            }
        attempted_at = int(time.time())
        times = {"observed_at_s": attempted_at, "last_attempt_at_s": attempted_at}
        if service_id in _HEALTH_LAST_SUCCESS_S:
            times["last_success_at_s"] = _HEALTH_LAST_SUCCESS_S[service_id]
        missing_route = starting = slow = refused = False
        try:
            payload = await asyncio.wait_for(get_json(endpoint), timeout=HEALTH_PROBE_DEADLINE_S)
        except HealthProbeNoResponse as exc:
            missing_route = exc.status_code in {404, 405}
            # 502-504 from an engine that answers: a model is still loading, or it is overloaded.
            starting = exc.status_code in {502, 503, 504}
            payload = None
        except (HealthProbeTimedOut, TimeoutError):
            slow = True
            payload = None
        except HealthProbeRefused:
            refused = True
            payload = None
        except Exception:  # noqa: BLE001
            payload = None
        if isinstance(payload, str):
            # A bare-value reply: only a declared whole-body rule can read it as up.
            payload = payload if declared_health_success(service or {}, payload) else {}
            if payload:
                _HEALTH_LAST_SUCCESS_S[service_id] = attempted_at
                times["last_success_at_s"] = attempted_at
                return service_id, {"available": True, "status": "ready", "reason": "Health endpoint responded",
                                    "source": "health", **times}
        if not isinstance(payload, Mapping):
            if missing_route:
                return service_id, {
                    "available": None,
                    "status": "unknown",
                    "reason": "Health endpoint did not respond",
                    "source": "health",
                    "kind": "no_response",
                    **times,
                }
            # The gateway starts this engine when a request needs it, so a stopped one can still take requests.
            if refused and starts_on_demand(service or {}):
                return service_id, {
                    "available": None,
                    "status": "stopped",
                    "reason": "Not running; it starts when a request needs it",
                    "source": "health",
                    "kind": "process",
                    **times,
                }
            if slow or starting:
                return service_id, {
                    "available": None,
                    "status": "degraded",
                    "reason": "Health endpoint did not answer in time" if slow else "Health endpoint is starting or busy",
                    "source": "health",
                    "kind": "no_response",
                    **times,
                }
            return service_id, {
                "available": False,
                "status": "unavailable",
                "reason": "Health endpoint did not respond",
                "source": "health",
                "kind": "no_response",
                **times,
            }
        available = _availability_from_health_payload(payload)
        status = _status_from_health_payload(payload)
        if status == "unknown" and declared_health_success(service, payload):
            available, status = True, "ready"
        if status == "degraded":
            reason = "Health endpoint reported degraded"
        elif available is False:
            reason = "Health endpoint reported unavailable"
        elif available is True:
            reason = "Health endpoint responded"
        else:
            reason = "Health endpoint responded; readiness is unknown"
        if available is True:
            _HEALTH_LAST_SUCCESS_S[service_id] = attempted_at
            times["last_success_at_s"] = attempted_at
        return service_id, {
            "available": available,
            "status": status,
            "reason": reason,
            "source": "health",
            **times,
        }

    semaphore = asyncio.Semaphore(8)

    async def limited_probe(service_id: str) -> tuple[str, dict[str, Any]]:
        async with semaphore:
            return await probe_one(service_id)

    pairs = await asyncio.gather(*(limited_probe(service_id) for service_id in requested))
    return dict(pairs)


def _health_endpoint(service: Mapping[str, Any]) -> str | None:
    return service_health_endpoint(service)


def _availability_from_health_payload(payload: Mapping[str, Any]) -> bool | None:
    for key in ("available", "ready", "ok", "healthy"):
        value = payload.get(key)
        if isinstance(value, bool):
            return value
    status_value = str(payload.get("status") or payload.get("state") or "").strip().lower()
    if status_value in {"up", "ok", "ready", "healthy", "available"}:
        return True
    if status_value in {"down", "failed", "unhealthy", "unavailable", "busy", "warming", "starting"}:
        return False
    # A nonempty OpenAI model list is a successful check of a usable route.
    # Explicit readiness fields above still take precedence.
    if not status_value and payload.get("object") == "list" and isinstance(payload.get("data"), list):
        if any(isinstance(model, Mapping) and model.get("object") == "model"
               and isinstance(model.get("id"), str) and model["id"].strip()
               for model in payload["data"]):
            return True
    return None


def _status_from_health_payload(payload: Mapping[str, Any]) -> str:
    status_value = str(payload.get("status") or payload.get("state") or "").strip().lower()
    if status_value in {"starting", "warming"}:
        return "starting"
    if status_value in {"busy"}:
        return "busy"
    if status_value == "degraded":
        return "degraded"
    if _availability_from_health_payload(payload) is True:
        return "ready"
    if _availability_from_health_payload(payload) is False:
        return "unavailable"
    return "unknown"


def auth_contexts_from_user_snapshot(
    snapshot: Mapping[str, Any],
    *,
    access_for_app: Callable[[str], Any | None],
    person_access: Any,
    context_for_access: Callable[[Any], Any],
) -> list[Any]:
    """Build fail-closed catalog auth contexts from a user portal snapshot.

    One context per distinct pair of plans the person's enabled Apps run
    under; with no App, the access a new "Same as my access plan" App would
    have. An App whose access cannot be resolved contributes nothing.
    """
    accesses: list[Any] = []
    saw_enabled_app = False
    for app_record in snapshot.get("apps") or ():
        if not isinstance(app_record, Mapping) or app_record.get("disabled_at"):
            continue
        saw_enabled_app = True
        access = access_for_app(str(app_record.get("id") or ""))
        if access is not None:
            accesses.append(access)
    if not saw_enabled_app:
        accesses.append(person_access)
    contexts: list[Any] = []
    seen: set[tuple[str, ...]] = set()
    for access in accesses:
        key = tuple(getattr(access, "plan_ids", ()))
        if not getattr(access, "complete", False) or key in seen:
            continue
        seen.add(key)
        contexts.append(context_for_access(access))
    return contexts


def _receipt_stats(receipts: Iterable[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    values: dict[str, list[float]] = defaultdict(list)
    recent: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for receipt in receipts:
        latency_ms = receipt.get("latency_ms")
        has_latency = isinstance(latency_ms, (int, float)) and not isinstance(latency_ms, bool)
        timing_eligible = has_latency and _receipt_succeeded(receipt.get("status"))
        keys = {
            str(key)
            for key in (
                receipt.get("requested_model"),
                receipt.get("resolved_model"),
                receipt.get("requested_workflow"),
                receipt.get("resolved_workflow"),
            )
            if key
        }
        for key in keys:
            if timing_eligible:
                values[key].append(float(latency_ms) / 1000.0)
            request_id = receipt.get("request_id")
            if request_id and len(recent[key]) < 3:
                recent[key].append(
                    {
                        "request_id": str(request_id),
                        "href": f"/usage/?receipt={quote(str(request_id), safe='')}",
                        "status": receipt.get("status"),
                        "latency_ms": latency_ms if has_latency else None,
                    }
                )
    return {
        key: {"latencies": values.get(key, []), "recent": recent.get(key, [])}
        for key in set(values) | set(recent)
    }


def _receipt_succeeded(status_value: Any) -> bool:
    if isinstance(status_value, int):
        return 200 <= status_value < 300
    status_text = str(status_value or "").strip().lower()
    return status_text in {"success", "succeeded", "completed", "complete", "ok", "200", "201", "202", "204"}


def _timing_from_receipt_stats(stats: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if not stats:
        return None
    samples = stats.get("latencies")
    if not samples:
        return None
    return {
        "typical_seconds": round(statistics.median(samples), 3),
        "source": "receipts",
        "sample_count": len(samples),
    }


def _recent_from_receipt_stats(stats: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    if not stats:
        return []
    rows = stats.get("recent")
    if not isinstance(rows, list):
        return []
    return [
        row
        for row in rows
        if isinstance(row, dict)
    ]
