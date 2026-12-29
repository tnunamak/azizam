"""Transform engine: declarative request/response body transforms.

This module implements the six primitive transform types from
docs/design/ENGINE_TRANSFORMS_DESIGN.md §2, a named-transform registry,
and a pipeline runner.

Service and model records attach transforms as data; proxy.py runs the
attached pipelines.

Public surface
--------------
- Transform (Protocol)        — on_request / on_response
- TransformContext             — opaque bag passed through the pipeline
- TransformRegistry            — load / resolve named transforms
- REGISTRY                     — module-level singleton
- run_request_pipeline(specs, body, ctx, registry) -> body
- run_response_pipeline(specs, payload, ctx, registry) -> payload
"""

from __future__ import annotations

import copy
import json
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Optional, Protocol, TypeAlias, runtime_checkable

import jsonschema
import yaml

from .reasoning_efforts import EFFORTS, settled_effort
from .strict_yaml import safe_load_strict

# ---------------------------------------------------------------------------
# Context
# ---------------------------------------------------------------------------


class TransformContext:
    """Opaque context passed through every transform call.

    Currently a thin dict wrapper; future steps may attach backend metadata.
    """

    def __init__(self, data: dict[str, Any] | None = None) -> None:
        self._data: dict[str, Any] = data or {}
        # (asked, used), once a request's reasoning level is settled.
        self.settled_effort: tuple[str, str] | None = None

    def get(self, key: str, default: Any = None) -> Any:
        return self._data.get(key, default)

    def __repr__(self) -> str:  # pragma: no cover
        return f"TransformContext({self._data!r})"


class TransformRequestError(ValueError):
    """An attached transform rejected a request before upstream dispatch."""

    def __init__(self, message: str, *, param: str, code: str = "invalid_value") -> None:
        super().__init__(message)
        self.param = param
        self.code = code


# ---------------------------------------------------------------------------
# Transform protocol
# ---------------------------------------------------------------------------


@runtime_checkable
class Transform(Protocol):
    """A stateless, phase-pure transform step.

    Implementations must be safe to call from multiple coroutines concurrently
    (no mutable state beyond construction).
    """

    def on_request(self, body: dict[str, Any], ctx: TransformContext) -> dict[str, Any]:
        """Apply this transform to a request body.  Return the (mutated) body."""
        ...

    def on_response(
        self, payload: dict[str, Any], ctx: TransformContext
    ) -> dict[str, Any]:
        """Apply this transform to a response payload.  Return the (mutated) payload."""
        ...


# A service/model attachment is either a reviewed named built-in or one inline
# instance of the fixed declarative primitive vocabulary. This lets ordinary
# policy remain in service data rather than requiring a Python registration for
# every configuration value.
TransformSpec: TypeAlias = str | Mapping[str, Any]


# ---------------------------------------------------------------------------
# when-predicate evaluation
# ---------------------------------------------------------------------------

_MISSING = object()  # sentinel for absent path


def _get_path(obj: Any, path: str) -> Any:
    """Resolve a dotted path (no wildcard expansion at this level).

    Supports simple dot notation: "response_format.type", "extra_body.foo".
    Wildcards like "choices[*].delta" are NOT expanded here — predicates on
    wildcard paths are not required by the Step 0/1 surface.
    """
    parts = path.replace("[*]", "").split(".")
    current = obj
    for part in parts:
        if part == "":
            continue
        if not isinstance(current, dict):
            return _MISSING
        current = current.get(part, _MISSING)
        if current is _MISSING:
            return _MISSING
    return current


def _eval_when(when: list[dict[str, Any]] | None, body: dict[str, Any]) -> bool:
    """Return True if ALL clauses in `when` hold (or `when` is None/empty)."""
    if not when:
        return True
    for clause in when:
        field = clause["field"]
        op = clause["op"]
        value = clause.get("value")
        actual = _get_path(body, field)

        if op == "present":
            if actual is _MISSING:
                return False
        elif op == "absent":
            if actual is not _MISSING:
                return False
        elif op == "equals":
            if actual is _MISSING or actual != value:
                return False
        elif op == "in":
            if actual is _MISSING or actual not in (value or []):
                return False
        elif op == "non_empty":
            if actual is _MISSING or not actual:
                return False
        elif op == "gt":
            if actual is _MISSING or not (isinstance(actual, (int, float)) and actual > value):
                return False
        elif op == "lt":
            if actual is _MISSING or not (isinstance(actual, (int, float)) and actual < value):
                return False
        else:
            raise ValueError(f"Unknown when-predicate op: {op!r}")
    return True


# ---------------------------------------------------------------------------
# Nested-path helpers for set/get/delete on dicts
# ---------------------------------------------------------------------------


def _set_nested(obj: dict[str, Any], dotted_path: str, value: Any) -> None:
    """Set a value at a dotted path, creating intermediate dicts as needed."""
    parts = dotted_path.split(".")
    current = obj
    for part in parts[:-1]:
        if part not in current or not isinstance(current[part], dict):
            current[part] = {}
        current = current[part]
    current[parts[-1]] = value


def _get_nested(obj: dict[str, Any], dotted_path: str) -> Any:
    """Get a value at a dotted path; return _MISSING if any segment is absent."""
    return _get_path(obj, dotted_path)


def _del_nested(obj: dict[str, Any], dotted_path: str) -> None:
    """Delete a key at a dotted path.  No-op if the path does not exist."""
    parts = dotted_path.split(".")
    current = obj
    for part in parts[:-1]:
        if not isinstance(current, dict) or part not in current:
            return
        current = current[part]
    if isinstance(current, dict):
        current.pop(parts[-1], None)


# ---------------------------------------------------------------------------
# Primitive base
# ---------------------------------------------------------------------------


def _validate_primitive_config(cfg: dict[str, Any], kind: str) -> None:
    """Reject malformed primitive configuration before request mutation."""
    if not isinstance(cfg, Mapping):
        raise ValueError(f"{kind} config must be a mapping")

    def error(field: str, expected: str) -> None:
        raise ValueError(f"{kind} config '{field}' {expected}")

    required = {
        "value-map": ("param",), "param-map": ("from", "to"),
        "clamp": ("param",),
    }.get(kind, ())
    for field in required:
        if field not in cfg:
            error(field, "is required")
        if not isinstance(cfg[field], str):
            error(field, "must be a string")

    # Missing/null collections retain the existing empty/no-op defaults.
    for field in ({"value-map": ("map",), "default-params": ("set",)}.get(kind, ())):
        value = cfg.get(field)
        if value is not None and not isinstance(value, Mapping):
            error(field, "must be a mapping or null")
        if field == "set" and value is not None:
            if any(not isinstance(key, str) for key in value):
                error(field, "must have string paths")
    if kind == "drop-params":
        value = cfg.get("drop")
        if value is not None and (
            not isinstance(value, list) or any(not isinstance(key, str) for key in value)
        ):
            error("drop", "must be a list of strings or null")
    if kind == "message-inject":
        for field in ("role", "text", "mode"):
            if field in cfg and not isinstance(cfg[field], str):
                error(field, "must be a string")
    if kind == "clamp":
        for field in ("min", "max"):
            value = cfg.get(field)
            if value is not None and not isinstance(value, (int, float)):
                error(field, "must be a number or null")


class _Primitive:
    """Shared base for all declarative primitives."""

    def __init__(self, cfg: dict[str, Any]) -> None:
        self._phase: str = cfg.get("phase", "request")
        # "final" is the request phase's last part (see run_request_pipeline).
        self.request_phase = "final" if self._phase == "final" else "request"
        self._when: list[dict[str, Any]] | None = cfg.get("when")

    # Subclasses implement _apply(body) -> body (pure mutation)
    def _apply(self, body: dict[str, Any]) -> dict[str, Any]:  # pragma: no cover
        raise NotImplementedError

    def on_request(self, body: dict[str, Any], ctx: TransformContext) -> dict[str, Any]:
        if self._phase not in ("request", "final"):
            return body
        if not _eval_when(self._when, body):
            return body
        return self._apply(body)

    def on_response(self, payload: dict[str, Any], ctx: TransformContext) -> dict[str, Any]:
        if self._phase != "response":
            return payload
        if not _eval_when(self._when, payload):
            return payload
        return self._apply(payload)


# ---------------------------------------------------------------------------
# 2.1  value-map
# ---------------------------------------------------------------------------


class ValueMapTransform(_Primitive):
    """Discrete value lookup on one param.

    YAML::

        kind: value-map
        param: quality
        map: { hd: high, standard: medium }
        default: medium
    """

    def __init__(self, cfg: dict[str, Any]) -> None:
        _validate_primitive_config(cfg, "value-map")
        super().__init__(cfg)
        self._param: str = cfg["param"]
        self._map: dict[str, Any] = cfg.get("map") or {}
        self._default: Any = cfg.get("default")

    def _apply(self, body: dict[str, Any]) -> dict[str, Any]:
        current = body.get(self._param)
        if current is None and self._default is not None:
            body[self._param] = self._default
        elif current is not None:
            body[self._param] = self._map.get(str(current), self._default if self._default is not None else current)
        return body


# ---------------------------------------------------------------------------
# 2.2  drop-params
# ---------------------------------------------------------------------------


class DropParamsTransform(_Primitive):
    """Remove listed top-level params from the body.

    YAML::

        ollama-unsupported:
          kind: drop-params
          drop: [n, logprobs, top_logprobs]
    """

    def __init__(self, cfg: dict[str, Any]) -> None:
        _validate_primitive_config(cfg, "drop-params")
        super().__init__(cfg)
        self._drop: list[str] = cfg.get("drop") or []

    def _apply(self, body: dict[str, Any]) -> dict[str, Any]:
        for key in self._drop:
            body.pop(key, None)
        return body


# ---------------------------------------------------------------------------
# 2.3  default-params
# ---------------------------------------------------------------------------


class DefaultParamsTransform(_Primitive):
    """Set defaults on body fields using setdefault semantics (nested-path capable).

    YAML::

        sglang-separate-reasoning:
          kind: default-params
          set: { extra_body.separate_reasoning: true }
          only_if_absent: true      # always true — setdefault never overwrites
    """

    def __init__(self, cfg: dict[str, Any]) -> None:
        _validate_primitive_config(cfg, "default-params")
        super().__init__(cfg)
        self._set: dict[str, Any] = cfg.get("set") or {}
        # only_if_absent is the documented semantic; we always honour it (setdefault).

    def _apply(self, body: dict[str, Any]) -> dict[str, Any]:
        for dotted_key, default_value in self._set.items():
            existing = _get_nested(body, dotted_key)
            if existing is _MISSING:
                _set_nested(body, dotted_key, default_value)
        return body


# ---------------------------------------------------------------------------
# 2.4  param-map  (rename / move a param across a possibly nested path)
# ---------------------------------------------------------------------------


class ParamMapTransform(_Primitive):
    """Rename or move a param from one path to another.

    Handles simple top-level keys and dotted nested paths.
    Wildcard path expansion (choices[*].delta.reasoning) is NOT implemented
    in this step; it is only needed for response-phase reasoning-field renaming
    (Step 4).

    YAML::

        vllm-guided-json:
          kind: param-map
          from: response_format.json_schema.schema
          to:   guided_json

        completion-cap-canonicalize:
          kind: param-map
          from: max_completion_tokens
          to: max_tokens
          only_if_destination_absent: true
    """

    def __init__(self, cfg: dict[str, Any]) -> None:
        _validate_primitive_config(cfg, "param-map")
        super().__init__(cfg)
        self._from: str = cfg["from"]
        self._to: str = cfg["to"]
        self._only_if_destination_absent = bool(
            cfg.get("only_if_destination_absent", False)
        )

    def _apply(self, body: dict[str, Any]) -> dict[str, Any]:
        value = _get_nested(body, self._from)
        if value is _MISSING:
            return body
        _del_nested(body, self._from)
        if (
            self._only_if_destination_absent
            and _get_nested(body, self._to) is not _MISSING
        ):
            return body
        _set_nested(body, self._to, value)
        return body


# ---------------------------------------------------------------------------
# 2.5  message-inject
# ---------------------------------------------------------------------------


class MessageInjectTransform(_Primitive):
    """Prepend/append/insert a message into messages[].

    Supported modes:
    - ``prepend``          — insert {"role": role, "text": text} at index 0
    - ``append``           — append to end of messages
    - ``append-or-insert`` — if a message with ``role`` already exists, append
                             ``text`` to its content; otherwise insert at index 0.
                             This reproduces the behaviour of
                             apply_chat_completions_reasoning_effort at proxy.py:5283.

    YAML::

        qwen-no-think-soft:
          kind: message-inject
          role: system
          text: "/no_think"
          mode: append-or-insert
    """

    def __init__(self, cfg: dict[str, Any]) -> None:
        _validate_primitive_config(cfg, "message-inject")
        super().__init__(cfg)
        self._role: str = cfg.get("role", "system")
        self._text: str = cfg.get("text", "")
        self._mode: str = cfg.get("mode", "prepend")

    def _apply(self, body: dict[str, Any]) -> dict[str, Any]:
        messages: list[dict[str, Any]] = body.get("messages")
        if not isinstance(messages, list):
            return body

        if self._mode == "prepend":
            messages.insert(0, {"role": self._role, "content": self._text})

        elif self._mode == "append":
            messages.append({"role": self._role, "content": self._text})

        elif self._mode == "append-or-insert":
            # Find the LAST message with matching role and append text to it.
            # If none found, insert a new message at index 0.
            for msg in reversed(messages):
                if msg.get("role") == self._role:
                    existing_content = msg.get("content", "")
                    if existing_content:
                        msg["content"] = existing_content + "\n" + self._text
                    else:
                        msg["content"] = self._text
                    break
            else:
                messages.insert(0, {"role": self._role, "content": self._text})

        else:
            raise ValueError(f"Unknown message-inject mode: {self._mode!r}")

        body["messages"] = messages
        return body


# ---------------------------------------------------------------------------
# 2.6  clamp
# ---------------------------------------------------------------------------


class ClampTransform(_Primitive):
    """Coerce a numeric param into [min, max].

    YAML::

        penalty-clamp:
          kind: clamp
          param: frequency_penalty
          min: 0.0
    """

    def __init__(self, cfg: dict[str, Any]) -> None:
        _validate_primitive_config(cfg, "clamp")
        super().__init__(cfg)
        self._param: str = cfg["param"]
        self._min: float | None = cfg.get("min")
        self._max: float | None = cfg.get("max")

    def _apply(self, body: dict[str, Any]) -> dict[str, Any]:
        value = body.get(self._param)
        if not isinstance(value, (int, float)):
            return body
        if self._min is not None and value < self._min:
            body[self._param] = self._min
        if self._max is not None and value > self._max:
            body[self._param] = self._max
        return body


# ---------------------------------------------------------------------------
# Primitive factory
# ---------------------------------------------------------------------------

_PRIMITIVE_KINDS: dict[str, type[_Primitive]] = {
    "value-map": ValueMapTransform,
    "drop-params": DropParamsTransform,
    "default-params": DefaultParamsTransform,
    "param-map": ParamMapTransform,
    "message-inject": MessageInjectTransform,
    "clamp": ClampTransform,
}


def _build_primitive(cfg: dict[str, Any]) -> _Primitive:
    kind = cfg.get("kind")
    cls = _PRIMITIVE_KINDS.get(kind)  # type: ignore[arg-type]
    if cls is None:
        raise ValueError(f"Unknown transform kind: {kind!r}")
    return cls(cfg)


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------


class TransformRegistry:
    """Named transform registry.

    Transforms are registered either as a single primitive config dict, or as a
    list of primitive config dicts (a pipeline).  The registry resolves an id
    to the list of primitives that make up that named transform.
    """

    def __init__(self) -> None:
        self._transforms: dict[str, list[_Primitive]] = {}

    def register(self, name: str, cfg: dict[str, Any] | list[dict[str, Any]]) -> None:
        """Register a named transform from a config dict or list of dicts."""
        if isinstance(cfg, list):
            self._transforms[name] = [_build_primitive(c) for c in cfg]
        else:
            self._transforms[name] = [_build_primitive(cfg)]

    def resolve(self, name: str) -> list[_Primitive]:
        """Return the list of primitives for a named transform.

        Raises KeyError if the name is not registered.
        """
        return self._transforms[name]

    def register_builtin(self, name: str, instance: Any) -> None:
        """Register a named built-in instance (must implement on_request/on_response)."""
        self._transforms[name] = [instance]

    def names(self) -> list[str]:
        return list(self._transforms.keys())


TRANSFORM_PACKS_FILE = Path(__file__).resolve().parent.parent / "registry" / "transform_packs.yml"



_PACK_FIELDS = {
    "value-map": {"param", "map", "default"},
    "drop-params": {"drop"},
    "default-params": {"set"},
    "param-map": {"from", "to", "only_if_destination_absent"},
    "message-inject": {"role", "text", "mode"},
    "clamp": {"param", "min", "max"},
}


def _validate_pack_spec(cfg: dict[str, Any]) -> None:
    """File-only policy: do not tighten live engine-record construction."""
    kind = cfg.get("kind")
    if not isinstance(kind, str) or kind not in _PACK_FIELDS:
        raise ValueError(f"kind: unknown transform kind {kind!r}")
    allowed = {"kind", "phase", "when"} | _PACK_FIELDS[kind]
    for field in cfg:
        if field not in allowed:
            raise ValueError(f"unknown field {field!r} for {kind}")
    if "phase" in cfg and cfg["phase"] not in ("request", "final", "response"):
        raise ValueError("phase must be request, final or response")
    if "when" in cfg:
        if not isinstance(cfg["when"], list):
            raise ValueError("when must be a list")
        for index, clause in enumerate(cfg["when"]):
            label = f"when[{index}]"
            if not isinstance(clause, Mapping):
                raise ValueError(f"{label} must be a mapping")
            for field in clause:
                if field not in {"field", "op", "value"}:
                    raise ValueError(f"{label}: unknown field {field!r}")
            if not isinstance(clause.get("field"), str) or not clause["field"].strip():
                raise ValueError(f"{label}.field must be a nonempty string")
            op = clause.get("op")
            if not isinstance(op, str) or op not in {
                "present", "absent", "equals", "in", "non_empty", "gt", "lt"
            }:
                raise ValueError(f"{label}.op is missing or unsupported")

    def path_field(field: str, value: Any) -> None:
        if not isinstance(value, str) or not value or value != value.strip():
            raise ValueError(f"{field} must be a nonempty string without surrounding whitespace")

    for field in ("param", "from", "to"):
        if field in cfg:
            path_field(field, cfg[field])
    if kind == "default-params" and isinstance(cfg.get("set"), Mapping):
        for key in cfg["set"]:
            path_field("set", key)
    if kind == "drop-params" and isinstance(cfg.get("drop"), list):
        for item in cfg["drop"]:
            path_field("drop", item)
    if kind == "clamp":
        if "min" not in cfg and "max" not in cfg:
            raise ValueError("clamp requires min or max")
        lo, hi = cfg.get("min"), cfg.get("max")
        if isinstance(lo, (int, float)) and isinstance(hi, (int, float)) and lo > hi:
            raise ValueError("min must be <= max")


def _pack_yaml_error_label(text: str, exc: yaml.YAMLError) -> str:
    """Locate the enclosing pack using safe syntax nodes, never accepted data."""
    mark = getattr(exc, "problem_mark", None)
    if mark is None:
        return ""
    try:
        root = yaml.compose(text, Loader=yaml.SafeLoader)
    except yaml.YAMLError:
        return ""
    if not isinstance(root, yaml.MappingNode):
        return ""
    for key, packs in root.value:
        if not isinstance(key, yaml.ScalarNode) or key.value != "packs":
            continue
        if not isinstance(packs, yaml.SequenceNode):
            continue
        for index, row in enumerate(packs.value, 1):
            if not (row.start_mark.index <= mark.index < row.end_mark.index):
                continue
            label = f"at row {index}"
            if isinstance(row, yaml.MappingNode):
                for field, value in row.value:
                    if (isinstance(field, yaml.ScalarNode) and field.value == "id"
                            and isinstance(value, yaml.ScalarNode)):
                        label = repr(value.value)
                        break
            return f"pack {label}: "
    return ""


def load_transform_packs(path: Path, registry: TransformRegistry) -> None:
    """Validate data-defined packs through register before publishing any row."""
    path = Path(path)
    text = ""
    try:
        text = path.read_text(encoding="utf-8")
        data = safe_load_strict(text)
    except (OSError, yaml.YAMLError) as exc:
        label = _pack_yaml_error_label(text, exc) if isinstance(exc, yaml.YAMLError) else ""
        raise ValueError(f"{path}: {label}cannot load transform packs: {exc}") from exc
    if (
        not isinstance(data, Mapping)
        or set(data) != {"schema_version", "packs"}
        or data["schema_version"] != 1
        or not isinstance(data["packs"], list)
    ):
        raise ValueError(f"{path}: expected schema_version: 1 and a packs list")

    # Use the existing primitive construction/validation path, without
    # publishing a partial file if a later row is malformed.
    staged = TransformRegistry()
    names = set(registry.names())
    pending: list[tuple[str, list[dict[str, Any]]]] = []
    for index, row in enumerate(data["packs"], 1):
        pack_id = row.get("id") if isinstance(row, Mapping) else None
        label = repr(pack_id) if isinstance(pack_id, str) else f"at row {index}"
        try:
            if not isinstance(row, Mapping) or set(row) != {"id", "source", "specs"}:
                raise ValueError("expected exactly id, source and specs")
            if not isinstance(pack_id, str) or not pack_id.strip():
                raise ValueError("id must be a nonempty string")
            if not isinstance(row["source"], str) or not row["source"].strip():
                raise ValueError("source must be a nonempty string")
            specs = row["specs"]
            if not isinstance(specs, list) or not specs or any(
                not isinstance(spec, dict) for spec in specs
            ):
                raise ValueError("specs must be a nonempty list of primitive mappings")
            if pack_id in names:
                raise ValueError("duplicate or already registered pack id")
            for spec in specs:
                _validate_pack_spec(spec)
            staged.register(pack_id, specs)
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"{path}: pack {label}: {exc}") from exc
        names.add(pack_id)
        pending.append((pack_id, specs))

    for pack_id, specs in pending:
        registry.register(pack_id, specs)


# ---------------------------------------------------------------------------
# Pipeline runner
# ---------------------------------------------------------------------------


def run_request_pipeline(
    transform_specs: list[TransformSpec],
    body: dict[str, Any],
    ctx: TransformContext | None = None,
    registry: TransformRegistry | None = None,
) -> dict[str, Any]:
    """Apply request transforms in order.

    Each spec is either a named built-in id or an inline declarative primitive
    mapping from a service/model record. The input body is modified in-place.
    Steps with request_phase="final" (a built-in that declares it, or a primitive
    with "phase": "final") run after ordinary policy steps, in attachment order,
    so they can consume model/alias defaults.
    """
    if ctx is None:
        ctx = TransformContext()
    if registry is None:
        registry = REGISTRY
    final_transforms = []
    for spec in transform_specs:
        primitives = (
            registry.resolve(spec)
            if isinstance(spec, str)
            else [_build_primitive(dict(spec))]
        )
        for primitive in primitives:
            if getattr(primitive, "request_phase", "request") == "final":
                final_transforms.append(primitive)
            else:
                body = primitive.on_request(body, ctx)
    for primitive in final_transforms:
        body = primitive.on_request(body, ctx)
    return body


def run_response_pipeline(
    transform_specs: list[TransformSpec],
    payload: dict[str, Any],
    ctx: TransformContext | None = None,
    registry: TransformRegistry | None = None,
) -> dict[str, Any]:
    """Apply response transforms in order; see :func:`run_request_pipeline`."""
    if ctx is None:
        ctx = TransformContext()
    if registry is None:
        registry = REGISTRY
    for spec in transform_specs:
        primitives = (
            registry.resolve(spec)
            if isinstance(spec, str)
            else [_build_primitive(dict(spec))]
        )
        for primitive in primitives:
            payload = primitive.on_response(payload, ctx)
    return payload


# ---------------------------------------------------------------------------
# Named built-ins  (reviewed composed classes, not arbitrary-code plugins)
# ---------------------------------------------------------------------------

# The chat-template keyword that turns reasoning off — single source of truth.
def _read_thinking_controls() -> dict[str, str]:
    path = Path(__file__).resolve().parent.parent / "registry" / "thinking_controls.yml"
    data = safe_load_strict(path.read_text(encoding="utf-8"))
    fields = {"container_field", "switch_field", "open_marker", "close_marker"}
    if (not isinstance(data, dict) or set(data) != fields | {"schema_version"}
            or type(data["schema_version"]) is not int or data["schema_version"] != 1
            or any(not isinstance(data[key], str) or not data[key] for key in fields)):
        raise ValueError("Invalid thinking controls registry")
    # Existing matching folds ASCII and compares literal lowercase delimiters.
    for key in ("open_marker", "close_marker"):
        if not data[key].isascii() or data[key].lower() != data[key]:
            raise ValueError("Thinking delimiters must be lowercase ASCII")
    if data["open_marker"] == data["close_marker"]:
        raise ValueError("Thinking delimiters must be distinct")
    return {key: data[key] for key in fields}


_THINKING_CONTROLS = _read_thinking_controls()
ENABLE_THINKING_KEY: str = _THINKING_CONTROLS["switch_field"]
_THINK_OPEN_TAG = _THINKING_CONTROLS["open_marker"]
_THINK_CLOSE_TAG = _THINKING_CONTROLS["close_marker"]


def thinking_is_switched_off(body: Mapping[str, Any]) -> bool:
    """Whether *body* itself carries the switch that :func:`apply_thinking_suppression` sets."""
    switches = body.get(_THINKING_CONTROLS["container_field"])
    return isinstance(switches, Mapping) and switches.get(ENABLE_THINKING_KEY) is False


def apply_thinking_suppression(body: dict[str, Any]) -> None:
    """Suppress reasoning/thinking on *body* in-place via the standard mechanism.

    Sets ``chat_template_kwargs.enable_thinking = False`` (via setdefault). This
    is the ecosystem-standard reasoning toggle (vLLM auto-maps reasoning_effort
    to it; the model's own chat template interprets it) — engine-agnostic DATA,
    not a prompt-string hack.

    The legacy ``/no_think`` PROMPT-STRING injection was removed: it is
    non-standard AND verified non-functional on this deployment (a live
    reasoning_effort=none test showed the enable_thinking kwarg suppresses
    thinking while the /no_think tag alone did not). See
    docs/design/ENGINE_KNOWLEDGE_BOUNDARY.md D-1.
    """
    kwargs = body.setdefault(_THINKING_CONTROLS["container_field"], {})
    if isinstance(kwargs, dict):
        kwargs.setdefault(ENABLE_THINKING_KEY, False)


class ReasoningEffortTransform:
    """Translate qualitative effort into the configured backend budget.

    Registered as "reasoning-effort" in REGISTRY.

    Explicit attachments run in list order on every request path, using the
    instance policy. apply() returns an error string; the legacy on_request()
    shim only mutates the body and leaves error handling to the caller.

    Contract:
      1. Effort absent → preserve a valid concrete budget, else use the default
         effort if configured, else no-op.
      2. Pop reasoning_effort. If None → no-op (treat as absent after pop).
      3. If not str or not a known effort → return error string.
      4. Translate the configured effort to ``thinking_budget_tokens``.
      5. For zero budget, also set ``enable_thinking=False``.
    """

    _VALID: frozenset[str] = frozenset(EFFORTS)

    def __init__(self, policy: dict[str, Any] | None = None) -> None:
        policy = policy or {}
        raw_budgets = policy.get("effort_budgets")
        self._budgets: dict[str, int | str] = dict(_REASONING_DEFAULT_BUDGETS)
        if isinstance(raw_budgets, dict):
            self._budgets.update(raw_budgets)
        self._default_effort = policy.get("default_effort")

    def apply(self, body: dict[str, Any]) -> str | None:
        """Mutate body in-place.  Return an error string or None."""
        if "reasoning_effort" not in body:
            # Internal routing can pass through the gateway more than once
            # (gateway -> LiteLLM -> gateway -> engine).  A concrete budget is
            # the output of this transform, so preserve it instead of applying
            # the default policy a second time.
            if "thinking_budget_tokens" in body:
                existing_budget = body["thinking_budget_tokens"]
                if (
                    not isinstance(existing_budget, int)
                    or isinstance(existing_budget, bool)
                    or existing_budget < -1
                ):
                    return (
                        "Invalid value for 'thinking_budget_tokens': "
                        f"{existing_budget!r}. Expected an integer >= -1."
                    )
                return None
            if isinstance(self._default_effort, str):
                body["reasoning_effort"] = self._default_effort
            else:
                return None
        effort = body.pop("reasoning_effort")
        if effort is None:
            return None
        if not isinstance(effort, str) or effort not in self._VALID:
            return (
                f"Invalid value for 'reasoning_effort': {effort!r}. "
                f"Expected one of: {sorted(self._VALID)}."
            )
        budget = self._budgets.get(effort)
        if not isinstance(budget, (int, str)) or isinstance(budget, bool):
            return f"No reasoning budget configured for effort {effort!r}."
        if isinstance(budget, str) and budget != "unlimited":
            return f"Invalid reasoning budget configured for effort {effort!r}."
        body["thinking_budget_tokens"] = -1 if budget == "unlimited" else budget
        if budget == 0:
            apply_thinking_suppression(body)
        return None

    # Transform protocol shim — lets this live in the registry alongside
    # primitives even though it is not a _Primitive subclass.
    def on_request(self, body: dict[str, Any], ctx: "TransformContext") -> dict[str, Any]:
        self.apply(body)
        return body

    def on_response(self, payload: dict[str, Any], ctx: "TransformContext") -> dict[str, Any]:
        return payload


_REASONING_DEFAULTS_PATH = Path(__file__).resolve().parent.parent / "registry" / "defaults" / "reasoning.yml"


def _load_reasoning_default_budgets(
    path: Path = _REASONING_DEFAULTS_PATH,
) -> dict[str, int | str]:
    """Validate the release data once; a malformed release must not guess budgets."""
    schema_path = path.with_suffix(".schema.json")
    try:
        document = safe_load_strict(path.read_text(encoding="utf-8"))
        schema = json.loads(schema_path.read_text(encoding="utf-8"))
        jsonschema.Draft202012Validator.check_schema(schema)
        jsonschema.Draft202012Validator(schema).validate(document)
        budgets = document.get("effort_budgets")
        # The schema also accepts sparse owner overrides. Release defaults must
        # cover the full public vocabulary without another numeric fallback.
        if not isinstance(budgets, dict) or set(budgets) != ReasoningEffortTransform._VALID:
            raise ValueError("release effort_budgets must cover every accepted effort")
        return dict(budgets)
    except (OSError, UnicodeError, ValueError, yaml.YAMLError,
            jsonschema.ValidationError, jsonschema.SchemaError) as error:
        raise ValueError(f"{path} (schema {schema_path}): invalid reasoning defaults: {error}") from error


_REASONING_DEFAULT_BUDGETS = _load_reasoning_default_budgets()


class FinalChatReasoningEffortTransform(ReasoningEffortTransform):
    """The starting adjustment of a new chat engine: a level becomes a limit on thinking tokens.

    An engine may refuse a level its model does not take, so the level itself is sent only to a model that lists its
    levels. It is settled by then, and goes out together with its limit. For any other model the level is left out.

    Registered separately so existing explicit reasoning-effort attachments
    retain their ordering, path coverage, and instance policy. Runtime context
    supplies this step's policy; validation errors become HTTP 400 responses.
    """

    request_phase = "final"

    def on_request(self, body: dict[str, Any], ctx: "TransformContext") -> dict[str, Any]:
        if ctx.get("request_path", "/v1/chat/completions") != "/v1/chat/completions":
            return body
        policy = ctx.get("reasoning")
        transform = ReasoningEffortTransform(policy) if policy is not None else self
        levels = ctx.get("reasoning_efforts")
        level = body.get("reasoning_effort") if levels else None
        if levels and level is None and "thinking_budget_tokens" not in body and transform._default_effort is not None:
            level = settled_effort(transform._default_effort, levels)
        # The limits end at the policy's strongest word, and "max" is above it.
        limit = body if level is None else {"reasoning_effort": level if level in self._VALID else EFFORTS[-1]}
        error = transform.apply(limit)
        if error:
            raise TransformRequestError(error, param="reasoning_effort")
        if level is not None:
            body.update(reasoning_effort=level, thinking_budget_tokens=limit["thinking_budget_tokens"])
            if level == "none":
                # Only "none" is off. A limit of 0 for another level must not say so: a second pass would believe it.
                switches = body.setdefault(_THINKING_CONTROLS["container_field"], {})
                if isinstance(switches, dict):
                    switches[ENABLE_THINKING_KEY] = False
        return body


class SettleReasoningEffortTransform:
    """Give the request one level the model has, in the one place its API keeps it.

    ``request_adjustments`` puts it in front of a model that lists its levels. A settled level settles to itself, so a
    request that passes the gateway twice is unchanged the second time.
    """

    request_phase = "final"

    def on_request(self, body: dict[str, Any], ctx: "TransformContext") -> dict[str, Any]:
        levels = ctx.get("reasoning_efforts")
        if not levels:
            return body
        path = "reasoning.effort" if ctx.get("request_path") == "/v1/responses" else "reasoning_effort"
        asked = _get_nested(body, path)
        if asked is _MISSING:
            asked = None
        container = body.get(_THINKING_CONTROLS["container_field"])
        switch = container.get(ENABLE_THINKING_KEY) if isinstance(container, dict) else None
        # "thinking_off": the caller said off in its API's own words, which the gateway translated to a weak level.
        # "responses_off": the same wish at the Responses door, which also holds when an owner's switch turned thinking on.
        # "owner_level": the owner set this step's level, which counts whatever the caller asked.
        off = not ctx.get("owner_level") and (
            switch is False or bool(ctx.get("thinking_off")) or bool(ctx.get("responses_off")))
        if asked is None and not off:
            return body
        # Responses asks for off explicitly. Refuse a model that cannot provide it.
        if "none" not in levels and not ctx.get("owner_level") and (
            (path == "reasoning.effort" and asked == "none") or ctx.get("responses_off")
        ):
            raise TransformRequestError("This model cannot turn reasoning off.", param="reasoning.effort",
                                        code="unsupported_reasoning_effort")
        try:
            used = settled_effort("none" if asked is None else asked, levels)
            if off:
                asked, used = "none", settled_effort("none", levels)
        except ValueError as error:
            raise TransformRequestError(str(error), param=path) from error
        _set_nested(body, path, used)
        if used == "none" and switch is not None:
            container[ENABLE_THINKING_KEY] = False
        elif used != "none" and switch is False:
            # This model cannot be off: a level and "off" together would be two contrary orders.
            del container[ENABLE_THINKING_KEY]
            if not container:
                del body[_THINKING_CONTROLS["container_field"]]
        ctx.settled_effort = (asked, used)
        return body

    def on_response(self, payload: dict[str, Any], ctx: "TransformContext") -> dict[str, Any]:
        return payload


# ---------------------------------------------------------------------------
# Step 4a — reasoning-field-normalize built-in
# ---------------------------------------------------------------------------


class LeadingThinkSplitter:
    """Separate reasoning a model leaked at the very start of its answer.

    Only an exact ``<think>`` tag that is the first thing in the answer (after
    white space) opens reasoning, and only the first ``</think>`` after it
    closes it. Everything else is answer text and comes back unchanged,
    ``<thinking>`` and later tags too. The text may arrive in pieces cut
    anywhere; a whole answer is one piece.
    """

    def __init__(self) -> None:
        self.opened = False
        self._state = "start"  # start, reasoning, answer
        self._held = ""
        self._reasoning: list[str] = []

    @property
    def unclosed(self) -> bool:
        return self._state == "reasoning"

    @property
    def reasoning(self) -> str:
        return "".join(self._reasoning) + (self._held if self.unclosed else "")

    def feed(self, text: str) -> str:
        """Return the answer text that *text* completes."""
        if self._state == "answer":
            return text
        self._held += text
        if self._state == "start":
            head = self._held.lstrip()
            tag = head[: len(_THINK_OPEN_TAG)].translate(_ASCII_LOWER)
            if len(tag) < len(_THINK_OPEN_TAG) and _THINK_OPEN_TAG.startswith(tag):
                return ""  # the answer may still turn out to start with the tag
            if tag != _THINK_OPEN_TAG:
                return self.finish()
            self.opened, self._state = True, "reasoning"
            self._held = head[len(_THINK_OPEN_TAG) :]
        close = self._held.translate(_ASCII_LOWER).find(_THINK_CLOSE_TAG)
        if close < 0:
            cut = max(0, len(self._held) - len(_THINK_CLOSE_TAG) + 1)  # keep a cut close tag
            self._reasoning.append(self._held[:cut])
            self._held = self._held[cut:]
            return ""
        self._reasoning.append(self._held[:close])
        after = self._held[close + len(_THINK_CLOSE_TAG) :]
        self._held, self._state = "", "answer"
        return after

    def finish(self) -> str:
        """Return text still held because it could have begun the tag."""
        if self._state != "start":
            return ""
        text, self._held, self._state = self._held, "", "answer"
        return text


def begins_leaked_reasoning(text: str) -> bool:
    """Whether *text* starts, after white space, with the opening think tag."""
    return text.lstrip().translate(_ASCII_LOWER).startswith(_THINK_OPEN_TAG)


def _split_leading_think(content: str) -> tuple[Optional[str], Optional[str]]:
    """(reasoning, answer) when *content* starts with a closed think block that
    an answer follows; ``(None, None)`` when the content must stay as it is."""
    splitter = LeadingThinkSplitter()
    visible = (splitter.feed(content) + splitter.finish()).lstrip()
    if not splitter.opened or splitter.unclosed or not visible:
        return None, None
    return splitter.reasoning.strip() or None, visible


class ChatStreamStart:
    """Apply the whole-answer rule once per choice, across any number of deltas.

    Until an answer follows the closing tag, the prefix may be the entire
    message. Preserve it in that case, just as _split_leading_think does:
    the receiving protocol decides how to handle unfinished thinking.
    """

    def __init__(self) -> None:
        self._pending: dict[int, tuple[LeadingThinkSplitter, list[str]]] = {}
        self._answered: set[int] = set()
        self._header: dict[str, Any] = {}

    def normalize(self, payload: dict[str, Any]) -> bool:
        choices = payload.get("choices")
        if not isinstance(choices, list):
            return False
        changed = False
        self._header.update({k: payload[k] for k in ("id", "object", "model", "created") if payload.get(k) is not None})
        for place, choice in enumerate(choices):
            if not isinstance(choice, dict):
                continue
            index = choice.get("index")
            if type(index) is not int:
                index = place  # some engines leave it out or send null
            if index in self._answered:
                continue
            delta = choice.get("delta")
            if not isinstance(delta, dict):
                if index not in self._pending or choice.get("finish_reason") is None:
                    continue
                delta = choice["delta"] = {}  # the end came without a delta; the held text still goes with it
            content = delta.get("content")
            if isinstance(content, str) and content:
                if index not in self._pending:
                    self._pending[index] = LeadingThinkSplitter(), []
                splitter, pieces = self._pending[index]
                pieces.append(content)
                visible = splitter.feed(content)
                if splitter.opened:
                    visible = visible.lstrip()
                if visible:
                    if splitter.opened and not delta.get("reasoning_content"):
                        thought = splitter.reasoning.strip()
                        if thought:
                            delta["reasoning_content"] = thought
                            changed = True
                    del self._pending[index]
                    self._answered.add(index)
                if visible != content:
                    delta["content"] = visible
                    changed = True
            if choice.get("finish_reason") is not None or delta.get("refusal"):
                if index in self._pending:
                    delta["content"] = "".join(self._pending.pop(index)[1])
                    changed = True
                self._answered.add(index)
            elif index in self._pending and (delta.get("tool_calls") or delta.get("function_call")):
                # No answer came before the call: the text goes out unchanged, and in its place, before the call.
                delta["content"] = "".join(self._pending.pop(index)[1])
                self._answered.add(index)
                changed = True
        return changed

    def finish(self) -> dict[str, Any] | None:
        """The held text of a stream that ends at [DONE], in an error or in nothing, without a final choice delta."""
        if not self._pending:
            return None
        choices = [{"index": index, "delta": {"content": "".join(pieces)}, "finish_reason": None}
                   for index, (_, pieces) in self._pending.items()]
        self._pending.clear()
        return {**self._header, "choices": choices}


def split_reasoning_visible_text(text: Any) -> tuple[Optional[str], Optional[str]]:
    """Split a ``reasoning_content`` field that also carries the answer.

    Only for reasoning fields. There a ``</think>`` needs no opening tag, as
    some chat templates put the opener in the prompt. Answer text goes through
    :class:`LeadingThinkSplitter`, which never cuts at a lone close tag.

    Returns (reasoning, visible):
      - If no ``</think>`` found: (None, text)  — text is the full visible content.
      - If ``</think>`` found: (reasoning_or_None, visible_or_None).
    """
    if not isinstance(text, str) or not text:
        return None, None
    lower = text.lower()
    close = lower.rfind(_THINK_CLOSE_TAG)
    if close >= 0:
        reasoning = text[:close].strip()
        open_tag = reasoning.lower().rfind(_THINK_OPEN_TAG)
        if open_tag >= 0:
            reasoning = reasoning[open_tag + len(_THINK_OPEN_TAG):].strip()
        visible = text[close + len(_THINK_CLOSE_TAG):].strip()
        return reasoning or None, visible or None
    return None, text


def normalize_chat_completion_payload(payload: dict[str, Any], answered: Optional[set[Any]] = None) -> bool:
    """Normalize visible content in a chat-completion response payload.

    Ported verbatim from proxy.py:18884 (_normalize_chat_completion_visible_content).
    Mutates *payload* in-place; returns True iff any field was changed.

    Two cases handled for both ``message`` and ``delta`` in each choice:
      1. content starts with a closed ``<think>`` block → strip it, promote
         reasoning. Tags anywhere else are answer text and stay.
      2. ``reasoning_content`` contains ``<think>…</think>`` plus visible text
         → split the fields while preserving the visible text.

    A response with only ``reasoning_content`` and empty/absent ``content`` is
    already a valid thinking-only response.  Do not copy private reasoning
    into visible content: doing so leaks chain-of-thought to clients and makes
    streaming reasoning appear as repeated assistant output.

    A stream caller passes the same *answered* set for every chunk: once answer
    text has started, no later delta is at the start of the answer.

    This is a detect-and-normalize (Revision D) — it inspects the payload and
    acts when the canonical shape is absent, regardless of any capability flag.
    """
    changed = False
    choices = payload.get("choices")
    if not isinstance(choices, list):
        return False
    for choice in choices:
        if not isinstance(choice, dict):
            continue
        message = choice.get("message")
        if isinstance(message, dict):
            content = message.get("content")
            reasoning = message.get("reasoning_content")
            split_reasoning, visible = (
                _split_leading_think(content) if isinstance(content, str) else (None, None)
            )
            if visible is not None:
                # Case 1: think tags leaked into content — strip them out.
                message["content"] = visible.rstrip()
                if split_reasoning and not (isinstance(reasoning, str) and reasoning.strip()):
                    message["reasoning_content"] = split_reasoning
                changed = True
            elif isinstance(reasoning, str) and reasoning and not content:
                # Case 2: some backends put both reasoning and visible text in
                # reasoning_content. Recover only that explicitly marked
                # visible suffix; plain reasoning-only content stays private.
                split_r, visible = split_reasoning_visible_text(reasoning)
                if _THINK_CLOSE_TAG in reasoning.lower() and visible is not None:
                    message["content"] = visible
                    message["reasoning_content"] = split_r or reasoning
                    changed = True
        delta = choice.get("delta")
        if isinstance(delta, dict):
            content = delta.get("content")
            if isinstance(content, str) and content.strip() and choice.get("index", 0) not in (answered or ()):
                # Case 1: a whole leaked block in the first piece of the answer.
                split_reasoning, visible = _split_leading_think(content)
                if visible is not None:
                    delta["content"] = visible
                    reasoning = delta.get("reasoning_content")
                    if split_reasoning and not (isinstance(reasoning, str) and reasoning.strip()):
                        delta["reasoning_content"] = split_reasoning
                    changed = True
                if answered is not None:
                    answered.add(choice.get("index", 0))
            # A reasoning-only delta is valid. Never mirror it into visible
            # content; clients may render the two fields separately.
    return changed


class ReasoningFieldNormalizeTransform:
    """Step 4a built-in: response-phase reasoning-field normalization.

    Registered as "reasoning-field-normalize" in REGISTRY.

    Detect-and-normalize (Revision D): inspects the payload and acts when the
    canonical shape is absent, regardless of any capability flag.  Delegates to
    normalize_chat_completion_payload() which is byte-identical to the legacy
    _normalize_chat_completion_visible_content() at proxy.py:18884.
    """

    def on_request(self, body: dict[str, Any], ctx: TransformContext) -> dict[str, Any]:
        return body

    def on_response(self, payload: dict[str, Any], ctx: TransformContext) -> dict[str, Any]:
        normalize_chat_completion_payload(payload)
        return payload


# ---------------------------------------------------------------------------
# Step 4b — streaming-think-split built-in (opt-in, new capability)
# ---------------------------------------------------------------------------

# The maximum delimiter length we need to buffer across chunks.
_THINK_CLOSE_TAG_LEN = len(_THINK_CLOSE_TAG)
# str.lower() can change length (U+0130), which shifts tag offsets; fold ASCII only.
_ASCII_LOWER = {c: c + 32 for c in range(ord("A"), ord("Z") + 1)}
# An SSE line longer than this is not carried across reads; it passes through unparsed.
_MAX_CARRY_BYTES = 1 << 20


def _split_sse_lines(text: str, *, final: bool = True) -> list[tuple[str, str]]:
    """Split only CRLF, LF and CR, optionally leaving a final CR unresolved."""
    lines: list[tuple[str, str]] = []
    start = 0
    for match in re.finditer(r"\r\n|\r|\n", text):
        if not final and match.group() == "\r" and match.end() == len(text):
            break
        lines.append((text[start:match.start()], match.group()))
        start = match.end()
    if start < len(text):
        lines.append((text[start:], ""))
    return lines


class StreamingThinkSplitTransform:
    """Step 4b built-in: repair ``<think>`` / ``</think>`` tags split across SSE frames.

    Ships OPT-IN — attached only when explicitly configured.  When NOT attached,
    the existing per-chunk behavior (_normalize_chat_completion_sse_chunk) is
    byte-identical (no regression).

    A tag can be cut at any byte, either inside one network read or between two
    SSE frames (``{"content":"...</thi"}`` then ``{"content":"nk>answer"}``).  The
    transform therefore works on the decoded ``delta.content`` text, not on raw
    bytes: per choice it holds back a trailing partial tag (at most
    the longest delimiter length minus one characters), routes text inside the tags to
    ``reasoning_content`` and text outside to ``content``.  A held remainder is
    released on the choice's ``finish_reason`` frame or at ``[DONE]``.  It also
    carries an incomplete trailing SSE line to the next read.

    This is a stateful built-in; it holds mutable state and is therefore NOT safe
    to share across concurrent requests — each request must use its own instance.
    The registry stores the class; callers instantiate.

    NOTE: This transform operates on raw SSE bytes, not on the dict payload, so
    it does not fit the standard on_request/on_response protocol.  It exposes a
    separate ``process_chunk(chunk: bytes) -> bytes`` API.  The on_response shim
    is a no-op (included for registry protocol compliance).
    """

    _TAGS = (_THINK_OPEN_TAG, _THINK_CLOSE_TAG)

    def __init__(self) -> None:
        self._raw_carry: bytes = b""
        # choice index -> [held partial-tag text, currently inside <think>]
        self._choice_state: dict[int, list[Any]] = {}
        self._last_payload: dict[str, Any] | None = None

    @classmethod
    def _partial_tag_len(cls, text: str) -> int:
        """Length of the longest suffix of *text* that is a proper prefix of a tag."""
        lowered = text.translate(_ASCII_LOWER)
        max_partial = max(len(tag) for tag in cls._TAGS) - 1
        for length in range(min(max_partial, len(lowered)), 0, -1):
            suffix = lowered[-length:]
            if any(tag.startswith(suffix) and len(tag) > length for tag in cls._TAGS):
                return length
        return 0

    def _split_text(self, state: list[Any], text: str, *, final: bool) -> tuple[str, str]:
        """Return (visible, reasoning) for *text*, updating the choice *state*."""
        held, in_think = state
        text = held + text
        visible: list[str] = []
        reasoning: list[str] = []
        while text:
            lowered = text.translate(_ASCII_LOWER)
            tag = _THINK_CLOSE_TAG if in_think else _THINK_OPEN_TAG
            idx = lowered.find(tag)
            if not in_think:
                # A close tag before any opener: the text before it was reasoning.
                idx_close = lowered.find(_THINK_CLOSE_TAG)
                if idx_close >= 0 and (idx < 0 or idx_close < idx):
                    reasoning.append(text[:idx_close])
                    text = text[idx_close + _THINK_CLOSE_TAG_LEN :]
                    continue
            if idx >= 0:
                (reasoning if in_think else visible).append(text[:idx])
                text = text[idx + len(tag) :]
                in_think = not in_think
                continue
            keep = 0 if final else self._partial_tag_len(text)
            (reasoning if in_think else visible).append(text[: len(text) - keep])
            text = text[len(text) - keep :]
            break
        state[0], state[1] = text, in_think
        return "".join(visible), "".join(reasoning)

    def _rewrite_payload(self, payload: dict[str, Any]) -> bool:
        changed = False
        choices = payload.get("choices")
        if not isinstance(choices, list):
            return False
        for choice in choices:
            if not isinstance(choice, dict):
                continue
            delta = choice.get("delta")
            if not isinstance(delta, dict):
                continue
            content = delta.get("content")
            state = self._choice_state.setdefault(choice.get("index", 0), ["", False])
            finishing = choice.get("finish_reason") is not None
            if not isinstance(content, str) and not (finishing and state[0]):
                continue
            visible, reasoning = self._split_text(state, content if isinstance(content, str) else "", final=finishing)
            if visible != content or reasoning:
                delta["content"] = visible
                if reasoning:
                    delta["reasoning_content"] = (delta.get("reasoning_content") or "") + reasoning
                changed = True
        return changed

    def _flush_frame(self) -> str:
        """Frame releasing any held text when the stream ends without a finish frame."""
        template = self._last_payload
        if not template:
            return ""
        out_choices = []
        for index, state in sorted(self._choice_state.items()):
            if not state[0]:
                continue
            visible, reasoning = self._split_text(state, "", final=True)
            delta: dict[str, Any] = {"content": visible}
            if reasoning:
                delta["reasoning_content"] = reasoning
            out_choices.append({"index": index, "delta": delta, "finish_reason": None})
        if not out_choices:
            return ""
        frame = {k: v for k, v in template.items() if k in ("id", "object", "created", "model")}
        frame["choices"] = out_choices
        return f"data: {json.dumps(frame, separators=(',', ':'))}\n\n"

    def finish(self) -> bytes:
        """Release held text when the upstream closes without a finish frame or [DONE]."""
        # Only a pending CR completes a carried line at EOF; unterminated data
        # keeps the existing carry behavior.
        pending = self.process_chunk(b"", _final=True) if self._raw_carry.endswith(b"\r") else b""
        return pending + self._flush_frame().encode("utf-8")

    def process_chunk(self, chunk: bytes, *, _final: bool = False) -> bytes:
        """Process one raw SSE read, repairing tags split across reads or frames."""
        data = self._raw_carry + chunk
        # Latin-1 keeps character offsets equal to byte offsets, including
        # partial UTF-8 sequences in an unfinished data line.
        lines = _split_sse_lines(data.decode("latin-1"), final=_final)
        cut = len(data) - (len(lines[-1][0]) if lines and not lines[-1][1] else 0)
        tail = data[cut:].lstrip()
        # Only an unfinished ``data:`` line is worth carrying; anything else passes through.
        if tail and (tail.startswith(b"data:") or b"data:".startswith(tail)):
            self._raw_carry = data[cut:]
            data = data[:cut]
            if len(self._raw_carry) > _MAX_CARRY_BYTES:
                data, self._raw_carry = data + self._raw_carry, b""
        else:
            self._raw_carry = b""
        # Non-data text and oversized lines pass through immediately; only an
        # ambiguous CR delimiter waits, not the non-data or oversized line.
        if not _final and not self._raw_carry and data.endswith(b"\r"):
            data, self._raw_carry = data[:-1], b"\r"
        if not data:
            return b""
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            # An opaque prefix must not discard the held CR delimiter.
            if self._raw_carry != b"\r":
                self._raw_carry = b""
            return data

        out_lines: list[str] = []
        for line, newline in _split_sse_lines(text):
            original = line + newline
            if not line.strip().startswith("data:"):
                out_lines.append(original)
                continue
            prefix, rest = line.split("data:", 1)
            rest = rest.strip()
            if rest == "[DONE]":
                out_lines.append(self._flush_frame())
                out_lines.append(original)
                continue
            try:
                payload = json.loads(rest) if rest else None
            except json.JSONDecodeError:
                payload = None
            if not isinstance(payload, dict):
                out_lines.append(original)
                continue
            self._last_payload = payload
            changed = self._rewrite_payload(payload)
            changed = normalize_chat_completion_payload(payload) or changed
            if changed:
                out_lines.append(f"{prefix}data: {json.dumps(payload, separators=(',', ':'))}{newline}")
            else:
                out_lines.append(original)
        return "".join(out_lines).encode("utf-8")

    # Protocol shims for registry compliance
    def on_request(self, body: dict[str, Any], ctx: TransformContext) -> dict[str, Any]:
        return body

    def on_response(self, payload: dict[str, Any], ctx: TransformContext) -> dict[str, Any]:
        return payload


# ---------------------------------------------------------------------------
# Step 5 — drop-null-params (generic built-in, value-test not key-list)
# ---------------------------------------------------------------------------


class DropNullParamsTransform(_Primitive):
    """Remove top-level keys whose value is None/null.

    Registered as "drop-null-params" in REGISTRY.

    A value-based filter that cannot be expressed with drop-params (which is
    key-list only).  Iterates all top-level keys and removes those with a None
    value.  Useful for any strict backend that 422s on explicit null params
    rather than treating them as absent.

    The ``when:`` predicate and phase routing are inherited from _Primitive.

    YAML config (conceptual, for documentation):
        drop-null-params:
          kind: (built-in)
    """

    def _apply(self, body: dict[str, Any]) -> dict[str, Any]:
        null_keys = [k for k, v in body.items() if v is None]
        for k in null_keys:
            del body[k]
        return body



# ---------------------------------------------------------------------------
# Module-level registry singleton + built-in registrations
# ---------------------------------------------------------------------------

REGISTRY: TransformRegistry = TransformRegistry()

# ---- reasoning effort (reviewed opt-in built-ins) -------------------------
# Keep explicit list-order translation separate from the final chat policy.
REGISTRY.register_builtin("reasoning-effort", ReasoningEffortTransform())
REGISTRY.register_builtin("reasoning-effort-final-chat", FinalChatReasoningEffortTransform())
REGISTRY.register_builtin("settle-reasoning-effort", SettleReasoningEffortTransform())

# ---- reasoning-field-normalize (Step 4a built-in) ------------------------
# Ports _normalize_chat_completion_visible_content from proxy.py:18884.
# Default-ON, detect-and-normalize (Revision D) — registered here for
# future attach-to-backend wiring.  The legacy call site at proxy.py:18631
# is updated in Step 4a to delegate to normalize_chat_completion_payload().
REGISTRY.register_builtin("reasoning-field-normalize", ReasoningFieldNormalizeTransform())

# ---- streaming-think-split (Step 4b built-in, OPT-IN) -------------------
# Catches </think> split across SSE chunks.  Each request needs its own
# instance (stateful carry buffer) — the registry stores the CLASS, not an
# instance.  Attach only when explicitly configured for a backend.
# NOTE: not registered as a singleton — use StreamingThinkSplitTransform()
# directly at the call site when opted in.

# ---------------------------------------------------------------------------
# Step 5 — Tier-1 per-backend packs (suggested-on-add, NOT auto-attached)
# ---------------------------------------------------------------------------
# These are additive — they attach to NEW backends or are opt-in.
# They do NOT alter the current 8-service config.

# ---- drop-null-params -----------------------------------------------------
# Some strict backends 422 on keys whose value is null rather than ignoring
# them.  This is a value-test built-in (see DropNullParamsTransform above).
# Source: ENGINE_TRANSFORMS_DESIGN.md §3.3 (null-param-strip).
REGISTRY.register_builtin("drop-null-params", DropNullParamsTransform({}))

# Declarative pack instances and their source notes live in the data file.
load_transform_packs(TRANSFORM_PACKS_FILE, REGISTRY)
