"""Effective file requirements for readiness, without changing a saved contract."""

from __future__ import annotations

import json
from collections.abc import Mapping
from functools import lru_cache
from pathlib import Path, PurePosixPath
from typing import Any

from gateway import binding_descriptors, discovery, host_memory_admission

ROOT = Path(__file__).resolve().parents[1]


def resolve_artifact(record: Any, artifact: str) -> Path:
    if artifact.startswith("package://"):
        return resolve_package_artifact(record, artifact.removeprefix("package://").lstrip("/"))
    path = Path(artifact)
    if path.is_absolute():
        return path
    project_relative = (ROOT / path).resolve()
    if project_relative.exists():
        return project_relative
    source_path = Path(getattr(record, "source_path", "") or "")
    if str(source_path):
        base = source_path if source_path.is_dir() else source_path.parent
        return (base / path).resolve()
    return project_relative


def resolve_package_artifact(record: Any, relative: str) -> Path:
    """Resolve only under the reviewed package root, never a same-named release file."""
    source_path = Path(getattr(record, "source_path", "") or "")
    if not str(source_path) or str(source_path) == "." or not (source_path.is_dir() or source_path.is_file()):
        raise ValueError(f"package artifact {relative!r} has no package root")
    try:
        root = (source_path if source_path.is_dir() else source_path.parent).resolve()
        resolved = (root / relative).resolve()
    except (RuntimeError, OSError) as exc:
        raise ValueError(f"package artifact {relative!r} cannot be resolved ({type(exc).__name__})") from exc
    if not resolved.is_relative_to(root):
        raise ValueError(f"package artifact {relative!r} is outside its package root")
    return resolved


@lru_cache(maxsize=1)
def _release():
    """Release contracts supply the role of a file, not its presence on an engine."""
    return discovery.bundled_workflow_manifests()


@lru_cache(maxsize=1)
def _extensions():
    return host_memory_admission.load_policy({}).model_extensions


def _names(graph: Any) -> tuple[str, ...]:
    return tuple(host_memory_admission.models_of(graph, _extensions()))


@lru_cache(maxsize=512)
def _file_names(path: Path, identity: tuple[int, ...]) -> tuple[str, ...]:
    del identity  # a changed/replaced file gets a new key
    return _names(json.loads(path.read_text(encoding="utf-8")))


def _basename(path: str) -> str:
    return PurePosixPath(path.replace("\\", "/")).name


def effective_requires(contract: Mapping[str, Any], key: str, spec: Any, record: Any = None) -> Any:
    if not isinstance(spec, Mapping):
        return None
    declared = spec.get("requires")
    # A release contract is already the matching release declaration. Keep its exact listing answer.
    if not contract.get("id") or contract["id"] in _release() or (declared is not None and not isinstance(declared, Mapping)):
        return declared
    descriptor = binding_descriptors.cached_shipped_binding_descriptors().get(key)
    if descriptor is None:
        return declared
    path = binding_descriptors.template_path(descriptor, spec)
    inline = binding_descriptors.inline_template(descriptor, spec)
    try:
        if inline is not None:
            names = _names(inline[1])
        elif path:
            target = resolve_artifact(record, path)
            stat = target.stat()
            names = _file_names(target, (stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size))
        else:
            return declared
    except (OSError, ValueError, RuntimeError):
        return declared  # unreadable evidence does not replace a declaration
    if not names:
        return declared

    stored = declared.get("models") or [] if isinstance(declared, Mapping) else []
    if not isinstance(stored, (list, tuple)) or any(not isinstance(item, Mapping) for item in stored):
        return declared
    # Find the release's corresponding template and let its current declaration name the roles.
    # The graph itself, not that declaration, supplies the actual file names.
    release_models = []
    if path:
        for other in _release().values():
            candidate = (other.get("bindings") or {}).get(key)
            if isinstance(candidate, Mapping) and binding_descriptors.template_path(descriptor, candidate) == path:
                required = candidate.get("requires") or {}
                release_models.extend(required.get("models") or ())
    role_by_name = {
        _basename(item["path"]): item["role"]
        for item in release_models if isinstance(item, Mapping)
        and isinstance(item.get("path"), str) and isinstance(item.get("role"), str)
    }
    # Exact existing names also carry their owner's role, including for an inline or custom graph.
    role_by_name.update({
        _basename(item["path"]): item["role"]
        for item in stored if isinstance(item.get("path"), str) and isinstance(item.get("role"), str)
    })
    covered = {role_by_name[_basename(name)] for name in names if _basename(name) in role_by_name}
    actual = {_basename(name) for name in names}
    # Keep declarations the graph is silent about. A path for a role that the graph explicitly
    # covers is superseded by the current files for that role. Do not discard owner patterns.
    models = [dict(item) for item in stored if "path" not in item or item.get("role") not in covered
              or _basename(item["path"]) in actual]
    existing = {_basename(item["path"]) for item in models if isinstance(item.get("path"), str)}
    for name in names:
        basename = _basename(name)
        if basename not in existing:
            models.append({"role": role_by_name.get(basename, "model"), "path": name})
            existing.add(basename)
    return {**(declared or {}), "models": models}
