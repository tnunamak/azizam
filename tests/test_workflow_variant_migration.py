"""The one-time step that writes the edit and mask partners a stored workflow's name used to mean."""

from __future__ import annotations

import json

import pytest
import yaml

from gateway import admin_store, extension_packages, record_integrity, registry_layers, service_registry
from gateway import workflow_variant_migration as migration
from gateway.admin_api import AdminContext
from gateway.admin_runtime import AdminSQLiteStore
from gateway.workflow_identity import compatibility_name, declared_variant
from tests.registry_test_helpers import write_legacy_registry_for_test
from tests.test_workflow_schema_migration import _install_package, _read_index

EDIT_ID = "image.edit.qwen-image-2.1-edit"


def _record(name: str, *, intent: str = "image.edit", **fields) -> dict:
    manifest = service_registry.bundled_workflow_manifests()[EDIT_ID]
    manifest.pop("edit_of")
    beside = {key: fields.pop(key) for key in ("provenance", "source") if key in fields}
    manifest.update(id=f"{intent}.{name}", intent=intent, compatibility_name=name, **fields)
    return service_registry.normalize_workflow_record(manifest["id"], {
        "source": "ui", "enabled": True, "manifest": manifest, "state": "active", "published": True,
        "incarnation": f"inc-{name}", "record_revision": 3, **beside})


def _stored(*records: dict) -> dict:
    return {**registry_layers.empty_stored(service_registry.SERVICE_REGISTRY_SCHEMA_VERSION),
            "workflows": {record["id"]: record for record in records}}


def _plan(*records: dict):
    return migration.plan(_stored(*records), service_registry.bundled_workflow_manifests())


# -- the rule of release 176, frozen: what a request for ``model`` ran, where ``None`` is "no such model" -------------------

def _old_declared(contracts, field, name):
    suffix = "-edit" if field == "edit_of" else "-inpaint"
    found = sorted((c for c in contracts if name in (c.get(field) or ())), key=lambda c: c["id"])
    chosen = next((c for c in found if compatibility_name(c) == f"{name}{suffix}"), found[0] if found else None)
    return compatibility_name(chosen) if chosen else None


def _old(contracts, model, masked):
    names = {compatibility_name(c) for c in contracts}
    target = model
    if target not in names:
        target = _old_declared(contracts, "edit_of", target) or (
            target if target.endswith(("-edit", "-inpaint")) else f"{target}-edit")
    if masked and not target.endswith("-inpaint"):
        sibling = f"{target.removesuffix('-edit')}-inpaint"
        target = (_old_declared(contracts, "inpaint_of", model) or _old_declared(contracts, "inpaint_of", target)
                  or (sibling if sibling in names else target))
    return target if target in names else None


def _new(offers, model, masked):
    def declared(field, name):
        found = declared_variant(offers, field, name)
        return compatibility_name(found) if found else None

    from gateway.frontend_shapes.shapes import OpenAIImagesMultipart
    names = {compatibility_name(contract) for contract, _shipped in offers}
    target = OpenAIImagesMultipart().refine_target(
        model, named=True, uploads=[("mask", None)] if masked else [], exists=names.__contains__, variant=declared)
    return target if target in names else None


INSTALLS = {
    "edit and mask": [("painter-edit", {}), ("painter-inpaint", {})],
    "mask alone": [("painter-inpaint", {})],
    "the model takes pictures itself": [("painter", {}), ("painter-inpaint", {})],
    "all three": [("painter", {}), ("painter-edit", {}), ("painter-inpaint", {})],
    "an unrelated name is declared": [("retouch", {"edit_of": ["painter"]}), ("painter-edit", {}), ("painter-inpaint", {})],
    "an unrelated partner with its own mask partner": [
        ("retouch", {"edit_of": ["painter"]}), ("retouch-inpaint", {}), ("painter-inpaint", {})],
    "a declared mask partner": [("painter-edit", {}), ("patch", {"inpaint_of": ["painter"]}), ("painter-inpaint", {})],
    "a mask partner of a shipped model": [("glazer-inpaint", {})],
    "a statement and a name": [("painter-edit", {"edit_of": ["sketcher"]})],
}


@pytest.mark.parametrize("install", INSTALLS)
def test_every_request_runs_the_workflow_it_ran_before(install):
    records = [_record(name, **fields) for name, fields in INSTALLS[install]]
    shipped = _record("glazer-edit", edit_of=["glazer"])["manifest"]  # stands for a workflow the release ships
    bundled = {**service_registry.bundled_workflow_manifests(), shipped["id"]: shipped}
    edits = [m for m in bundled.values() if m["intent"] == "image.edit"]
    before = [{k: v for k, v in m.items() if k != "edit_of"} for m in edits] + [r["manifest"] for r in records]
    planned, _written = migration.plan(_stored(*records), bundled)
    after = [(m, True) for m in edits] + [(r["manifest"], False) for r in planned.stored["workflows"].values()]
    models = ["painter", "sketcher", "retouch", "glazer", "qwen-image-2.1", "krea2-turbo", "unknown"]
    models += [f"{model}{ending}" for model in models for ending in ("-edit", "-inpaint")]
    for model in models:
        for masked in (False, True):
            assert _new(after, model, masked) == _old(before, model, masked), (model, masked)


def test_only_the_declaration_and_what_is_derived_from_it_change():
    record = _record("painter-inpaint")
    planned, written = _plan(record, _record("clip-edit", intent="video.edit"))
    assert written == {"image.edit.painter-inpaint": {"inpaint_of": ["painter", "painter-edit"]}}
    after = planned.stored["workflows"]["image.edit.painter-inpaint"]
    assert after["manifest"] == {**record["manifest"], "inpaint_of": ["painter", "painter-edit"]}
    assert after["record_revision"] == record["record_revision"] + 1
    assert {key for key in after if after[key] != record.get(key)} <= {"manifest", "record_revision", "identity", "summary"}
    assert migration.plan(planned.stored, service_registry.bundled_workflow_manifests())[1] == {}


def test_a_record_that_does_not_load_is_left_as_stored():
    broken = _record("painter-edit")
    broken["manifest"]["bindings"] = 5
    planned, written = _plan(broken)
    assert (planned.stored, written) == (_stored(broken), {})


def _db(tmp_path, *records):
    db = tmp_path / "admin.db"
    admin_store.init_db(db)
    write_legacy_registry_for_test(_stored(*records), path=db)
    return db


def test_a_start_writes_the_declaration_once(tmp_path):
    db = _db(tmp_path, _record("painter-inpaint"))
    registry = service_registry.ensure_service_registry(path=db, actor="test")
    assert registry["workflows"]["image.edit.painter-inpaint"]["manifest"]["inpaint_of"] == ["painter", "painter-edit"]
    assert admin_store.migration_step_recorded(migration.STEP, path=db)
    entry, = admin_store.list_audit(action_prefix=migration.AUDIT_ACTION, path=db)
    assert entry["metadata"]["workflows"] == {"image.edit.painter-inpaint": {"inpaint_of": ["painter", "painter-edit"]}}

    # A workflow the owner stores later says itself what it is for: its name declares nothing on the next start.
    later = json.loads(admin_store.get_service_registry_json_with_generation(path=db)["value_json"])
    later["workflows"]["image.edit.sketcher-edit"] = _record("sketcher-edit")
    write_legacy_registry_for_test(later, path=db)
    registry = service_registry.ensure_service_registry(path=db, actor="test")
    assert "edit_of" not in registry["workflows"]["image.edit.sketcher-edit"]["manifest"]


def test_a_package_can_still_tell_the_record_is_its_own(tmp_path):
    record = _record("painter-edit", source="imported",
                     provenance={"package_id": "acme", "package_version": "1.0.0", "package_hash": "hash-1"})
    db = _db(tmp_path, record)
    run_control = ("state", "published", "incarnation", "record_revision")  # the store adds these after an install
    _install_package(db, {record["id"]: {key: value for key, value in record.items() if key not in run_control}})
    registry = service_registry.ensure_service_registry(path=db, actor="test")
    after = registry["workflows"][record["id"]]
    assert after["manifest"]["edit_of"] == ["painter"]
    package = extension_packages.normalize_extension_package_index(_read_index(db))["packages"]["acme"]
    assert extension_packages._matches_install(after, package["installed_records"]["workflows"][record["id"]], package, None,
                                               record_integrity.install_key(db))


def test_a_graph_file_name_counts_only_for_the_one_workflow_that_has_it():
    # The served route finds a workflow by its graph's file name too. The shipped edit workflow shares its file with the copy.
    copied, own_file = _record("retouch"), _record("sketch-tool")
    own_file["manifest"]["bindings"]["comfyui"]["workflow"] = "workflows/images/sketcher-edit.json"
    assert _plan(copied, own_file)[1] == {"image.edit.sketch-tool": {"edit_of": ["sketcher"]}}


# -- a package made before the declarations, installed after the step ran --------------------------------------------------

@pytest.fixture
def packages(tmp_path, monkeypatch):
    """Install and remove one package of picture workflows through the admin store of a gateway that has run the step."""
    store = AdminSQLiteStore(_db(tmp_path))
    service_registry.ensure_service_registry(path=store.path, actor="test")
    assert admin_store.migration_step_recorded(migration.STEP, path=store.path)
    monkeypatch.setattr(store, "write_litellm_config", lambda registry: None)
    owner = AdminContext(subject="owner", roles=frozenset({"owner"}))
    folder = tmp_path / "package"

    def install(*records):
        folder.mkdir(exist_ok=True)
        for record in records:
            (folder / f"{record['id']}.yml").write_text(yaml.safe_dump({"kind": "workflow", **record["manifest"]}), encoding="utf-8")
        (folder / "extension.yml").write_text(yaml.safe_dump({
            "schema_version": 1, "kind": "extension_package", "id": "acme", "version": "1.0.0",
            "objects": {"workflows": [f"{record['id']}.yml" for record in records]}}), encoding="utf-8")
        result = store.enable_extension_package(source={"type": "local_directory", "path": str(folder)}, actor=owner,
                                                expected_generation=store.get_service_registry_snapshot()[1])
        assert result["review"]["ok"], result["review"]["errors"]
        return stored()

    def stored():
        return {key: record["manifest"] for key, record in store.get_service_registry()["workflows"].items()}

    def remove():
        store.remove_extension_package(package_id="acme", actor=owner)
        return stored()
    return install, remove


def test_an_old_package_keeps_its_partners_when_it_is_installed_after_the_step(packages):
    install, remove = packages
    old = (_record("painter-edit"), _record("painter-inpaint"))
    for _again in ("install", "install over itself"):
        found = install(*old)
        assert found["image.edit.painter-edit"]["edit_of"] == ["painter"]
        assert found["image.edit.painter-inpaint"]["inpaint_of"] == ["painter", "painter-edit"]
    # The proof is of the records as stored: a removal still knows them as the package's own.
    assert not {record["id"] for record in old} & remove().keys()
    assert install(*old)["image.edit.painter-edit"]["edit_of"] == ["painter"]


def test_a_package_that_declares_its_partners_is_installed_as_written(packages):
    install, _remove = packages
    found = install(_record("painter-edit", edit_of=["sketcher"]), _record("retouch"))
    assert found["image.edit.painter-edit"]["edit_of"] == ["sketcher"]
    assert "inpaint_of" not in found["image.edit.painter-edit"]
    assert not {"edit_of", "inpaint_of"} & found["image.edit.retouch"].keys()
