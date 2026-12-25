"""The one-time step ``workflow-variants-declared``: a stored picture workflow that was the edit or mask partner of a
model only by the ending of its name declares it.

The routes used to run ``painter-edit`` for an edit of ``painter``, and ``painter-inpaint`` for an edit with a mask of
``painter`` or ``painter-edit``. Now only ``edit_of`` and ``inpaint_of`` decide. This step writes, once, the declaration
that each stored workflow's names meant, so it keeps its partners. A name that another workflow already declares is not
written: that declaration won over the name before, and still does.

The endings are data (``migration_data/workflow_variant_names.json``). A workflow stored later declares its partners itself.
A package made before the declarations cannot, and it can be installed after this step ran: ``declare_installed`` writes the
same declarations into the records of an install, when they state neither field.
Run at start after the steps that bring a stored record to today's form. A record that does not load is left as stored.
"""
from __future__ import annotations

import copy
import json
from collections.abc import Iterable, Mapping
from functools import lru_cache
from pathlib import Path
from typing import Any

from gateway import admin_store, registry_layers, service_registry
from gateway.workflow_identity import binding_stems, public_names
from gateway.workflow_schema_migration import Plan, refresh_package_proofs

STEP = "workflow-variants-declared"
AUDIT_ACTION = "operator.service_registry.workflow_variants_declared"
DATA_PATH = Path(__file__).resolve().parent / "migration_data" / "workflow_variant_names.json"


@lru_cache(maxsize=1)
def _endings() -> dict[str, str]:
    return json.loads(DATA_PATH.read_text(encoding="utf-8"))


def _body(entry: Any) -> Mapping[str, Any]:
    body = entry.get(registry_layers.REPLACE_KEY, entry) if isinstance(entry, Mapping) else None
    return body if isinstance(body, Mapping) else {}


def _meant(workflow_id: str, contracts: Mapping[str, Mapping[str, Any]]) -> dict[str, list[str]]:
    """The declarations the names of ``workflow_id`` meant beside those it states, per field."""
    edit, mask = _endings()["edit_ending"], _endings()["mask_ending"]
    stated = contracts[workflow_id]
    others = [contract for other, contract in contracts.items() if other != workflow_id]
    # A graph's file name finds a workflow too, unless another workflow has that name or shares the file.
    own = public_names(stated) | {stem for stem in binding_stems(stated)
                                  if all(stem not in public_names(contract) | binding_stems(contract) for contract in others)}

    def free(field: str, model: str) -> bool:
        return model not in own and all(model not in (contract.get(field) or ()) for contract in others)

    def edited_elsewhere(model: str) -> bool:
        # An edit of ``model`` runs a workflow of an unrelated name, so its mask partner was never looked for under ``model``.
        return not any(model in public_names(contract) for contract in others) and any(
            model in (contract.get("edit_of") or ()) and f"{model}{edit}" not in public_names(contract) for contract in others)

    meant: dict[str, list[str]] = {"edit_of": [], "inpaint_of": []}
    for name in sorted(own):
        if name.endswith(edit):
            meant["edit_of"].append(name.removesuffix(edit))
        elif name.endswith(mask):
            model = name.removesuffix(mask)
            meant["inpaint_of"] += [f"{model}{edit}"] if edited_elsewhere(model) else [model, f"{model}{edit}"]
    return {field: added for field, models in meant.items()
            if (added := [m for m in models if m and free(field, m) and m not in (stated.get(field) or ())])}


def _named_contracts(
    workflows: Mapping[str, Any], bundled: Mapping[str, Mapping[str, Any]],
) -> tuple[set[str], dict[str, Mapping[str, Any]]]:
    """The ids of the stored contracts that a name can have meant something for, and every contract of their intent."""
    owned = {str(key): _body(entry)["manifest"] for key, entry in workflows.items()
             if key not in bundled and isinstance(_body(entry).get("manifest"), Mapping) and not _body(entry).get("migration")}
    contracts = {key: contract for key, contract in {**owned, **bundled}.items() if contract.get("intent") == _endings()["intent"]}
    return owned.keys() & contracts.keys(), contracts


def _declared_record(workflow_id: str, body: Mapping[str, Any], meant: Mapping[str, list[str]], **changes: Any) -> dict[str, Any] | None:
    """The stored record ``body`` with the declarations of ``meant``, or None when it does not load with them (a graph
    file's name can be no model name)."""
    manifest = {**body["manifest"], **{field: [*(body["manifest"].get(field) or ()), *models] for field, models in meant.items()}}
    try:
        return service_registry.normalize_workflow_record(workflow_id, {**body, "manifest": manifest, **changes})
    except Exception:  # noqa: BLE001 - it stays as it was; it must stop no start and no install
        return None


def declare_installed(registry: Mapping[str, Any], installed: Iterable[str]) -> dict[str, Any]:
    """The registry with the declarations written that the names of the ``installed`` package records meant. A record that
    states ``edit_of`` or ``inpaint_of`` says itself what it is for and is left as it is. For the caller that installs a
    package: it runs before the install proof is taken, so the proof is of the record as it is stored."""
    out = dict(registry)
    out["workflows"] = workflows = dict(registry.get("workflows") or {})
    named, contracts = _named_contracts(workflows, service_registry.bundled_workflow_manifests())
    for workflow_id in sorted(named & set(installed)):
        record = workflows[workflow_id]
        if any(field in record["manifest"] for field in ("edit_of", "inpaint_of")):
            continue
        if meant := _meant(workflow_id, contracts):
            workflows[workflow_id] = _declared_record(workflow_id, record, meant) or record
    return out


def plan(stored: Mapping[str, Any], bundled: Mapping[str, Mapping[str, Any]]) -> tuple[Plan, dict[str, dict[str, list[str]]]]:
    """The stored document with the declarations written, and what was written per workflow id. ``bundled`` holds the
    release's contracts by id. Pure, and a second run changes nothing."""
    result = Plan(stored=copy.deepcopy(dict(stored)))
    workflows = result.stored.get("workflows")
    if not isinstance(workflows, Mapping):
        return result, {}
    named, contracts = _named_contracts(workflows, bundled)
    written = {}
    for workflow_id in named:
        meant = _meant(workflow_id, contracts)
        if not meant:
            continue
        entry, body = workflows[workflow_id], _body(workflows[workflow_id])
        record = _declared_record(workflow_id, body, meant, record_revision=int(body.get("record_revision") or 1) + 1)
        if record is None:
            continue
        if (body.get("provenance") or {}).get("package_id"):
            result.package_records[workflow_id] = (copy.deepcopy(dict(body)), record)
        workflows[workflow_id] = {registry_layers.REPLACE_KEY: record} if registry_layers.REPLACE_KEY in entry else record
        written[workflow_id] = meant
    return result, written


def ensure(*, path: Path, actor: str = "system") -> dict[str, Any] | None:
    """Run the step once: the stored registry after it, or None when there is none. The step is recorded in the same
    transaction as the revision it writes. Bounded retry on a concurrent write, as the other steps."""
    for _attempt in range(3):
        done = admin_store.migration_step_recorded(STEP, path=path)
        record = admin_store.get_service_registry_json_with_generation(path=path)
        if record is None or not service_registry._parses_as_object(record["value_json"]):
            return None
        stored = service_registry._stored_document(record["value_json"])
        if done:
            return stored
        generation = int(record["operator_settings_generation"])
        result, written = plan(stored, service_registry.bundled_workflow_manifests())
        try:
            if not written:
                admin_store.record_migration_step_at_registry_generation(STEP, expected_generation=generation, path=path)
                return stored
            admin_store.write_service_registry_with_audit(
                result.stored,
                expected_generation=generation,
                updated_by=actor,
                audit_action=AUDIT_ACTION,
                audit_actor_kind="admin",
                audit_actor_id=actor,
                audit_actor_label="System",
                audit_target_kind="operator_setting",
                audit_target_id=service_registry.SERVICE_REGISTRY_SETTING_KEY,
                audit_metadata={"migration_step": STEP, "workflows": written},
                session=None,  # the gateway migrating its own registry at start: no browser sign-in asked
                path=path,
                migration_step=STEP,
                stored_form=True,
                also_in_transaction=refresh_package_proofs(result, path, actor),
            )
        except admin_store.OperatorSettingsGenerationConflict:
            continue
        return result.stored
    raise RuntimeError("service registry changed during bounded startup retry")
