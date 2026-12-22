"""The release's explicit permission to treat one generated file as scratch."""
from __future__ import annotations

from collections.abc import Mapping
from functools import lru_cache
import os
from pathlib import Path
import re
from typing import Any

import yaml

from gateway.projection import ProjectionViolation, project
from gateway.strict_yaml import safe_load_strict
from gateway.workflow_kernel import digest

_POLICY = Path(__file__).resolve().parents[2] / "registry" / "output_spill_policy.yml"


@lru_cache(maxsize=1)
def _release_policy() -> tuple[str | None, dict[str, tuple[str, str]]]:
    try:
        document = safe_load_strict(_POLICY.read_text(encoding="utf-8"))
        classified = project("OutputSpillReleasePolicy", document)
    except (OSError, UnicodeError, yaml.YAMLError, ProjectionViolation):
        return None, {}
    # Do not use a projected subset: omissions, redactions or shape repairs must disable the whole policy.
    if (classified.shape_errors or classified.dropped or classified.tree != document
            or not isinstance(document, Mapping) or set(document) != {"output_root_env", "workflows"}):
        return None, {}
    setting, workflows = document["output_root_env"], document["workflows"]
    if (not isinstance(setting, str) or not re.fullmatch(r"AZIZAM_[A-Z0-9_]+_OUTPUT_ROOT", setting)
            or not isinstance(workflows, Mapping)):
        return None, {}
    rows: dict[str, tuple[str, str]] = {}
    for workflow_id, record in workflows.items():
        if not isinstance(workflow_id, str) or not workflow_id or not isinstance(record, Mapping):
            return None, {}
        if set(record) != {"definition", "output"}:
            return None, {}
        definition, output = record["definition"], record["output"]
        if (not isinstance(definition, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", definition)
                or not isinstance(output, str) or not output.strip()):
            return None, {}
        rows[workflow_id] = (definition, output)
    return (setting, rows) if rows else (None, {})


def configured_output_root() -> str | None:
    """Read the reviewed variable as a local filesystem path, never a credential."""
    setting, _ = _release_policy()
    return os.getenv(setting) if setting else None


def reviewed_output(workflow_id: str, binding: Mapping[str, Any], raw_graph: Mapping[str, Any]) -> str | None:
    """Return a logical output only for the exact definition, before run inputs are applied."""
    _, workflows = _release_policy()
    row = workflows.get(workflow_id)
    if row is None:
        return None
    expected, output = row
    try:
        actual = digest({"id": workflow_id, "binding": binding, "graph": raw_graph})
    except ValueError:
        return None
    return output if actual == expected else None
