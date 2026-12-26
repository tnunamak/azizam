"""Workflows that an owner saved and published, prepared once per test worker."""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from pathlib import Path

import proxy
from gateway import admin_store
from tests.registry_test_helpers import deployment_config, seed_registry_from_backends


def _stored(path: Path) -> dict:
    stored = admin_store.get_service_registry_json_with_generation(path=path)
    assert stored is not None
    return stored


def save_once(path: Path, cache: dict[tuple[str, ...], str], ids: Sequence[str], save: Callable[[], None]) -> None:
    """The first case of a worker calls ``save``, which takes the owner's real route. Later cases write the same workflow
    rows into their own freshly seeded database. Only those rows are shared, as JSON text: no database, client or snapshot."""
    key = tuple(ids)
    if key not in cache:
        save()
        workflows = json.loads(_stored(path)["value_json"])["workflows"]
        cache[key] = json.dumps({name: workflows[name] for name in key})
        return
    rows = json.loads(cache[key])
    seed_registry_from_backends(path, deployment_config())
    current = _stored(path)
    registry = json.loads(current["value_json"])
    registry["workflows"] = {**registry.get("workflows", {}), **rows}
    admin_store.write_service_registry(registry, path=path, updated_by="test",
                                       expected_generation=current["operator_settings_generation"], stored_form=True)
    persisted = json.loads(_stored(path)["value_json"])["workflows"]
    assert {name: persisted[name] for name in key} == rows
    proxy.reload_runtime_config()
