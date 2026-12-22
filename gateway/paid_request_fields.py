"""Which fields a paid model request may carry, from ``registry/paid_request_fields.yml``.

The file is data and ``registry/paid_request_fields.schema.json`` is its closed schema. This module holds no field name:
a missing or broken file stops the gateway, and a field the file does not list is refused.
"""
from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from types import MappingProxyType
from typing import Any

import jsonschema
import yaml

from gateway.strict_yaml import safe_load_strict

_REGISTRY_DIR = Path(__file__).resolve().parent.parent / "registry"
BUNDLED_PATH = _REGISTRY_DIR / "paid_request_fields.yml"
SCHEMA_PATH = _REGISTRY_DIR / "paid_request_fields.schema.json"


def load(path: Path = BUNDLED_PATH) -> Mapping[str, Any]:
    try:
        document = safe_load_strict(path.read_text(encoding="utf-8"))
        jsonschema.Draft202012Validator(json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))).validate(document)
    except (OSError, ValueError, yaml.YAMLError, jsonschema.ValidationError) as error:
        raise ValueError(f"{path}: invalid paid request fields: {error}") from error
    return MappingProxyType({
        "removed": frozenset(document["removed"]),
        **{kind: MappingProxyType({name: MappingProxyType(row) for name, row in document[kind].items()})
           for kind in ("chat", "embeddings")},
    })


_FIELDS = load()
REMOVED: frozenset[str] = _FIELDS["removed"]


def fields(kind: str) -> Mapping[str, Mapping[str, Any]]:
    return _FIELDS[kind]


def output_cap(kind: str, name: str) -> bool:
    """True for a field that is itself the cap on output tokens."""
    return _FIELDS[kind].get(name, {}).get("rule") == "output_cap"


def accepts(kind: str, name: str, value: Any) -> bool:
    row = _FIELDS[kind].get(name)
    if row is None or row["class"] == "refused":
        return False
    # The type is compared too: 0 is not false.
    return "values" not in row or any(type(value) is type(allowed) and value == allowed for allowed in row["values"])


def unset(kind: str, name: str, value: Any) -> bool:
    """True for a null in a field with a closed list of values: the caller did not choose one."""
    return value is None and "values" in _FIELDS[kind].get(name, {})


def reason(kind: str, name: str) -> str | None:
    return _FIELDS[kind].get(name, {}).get("reason")
