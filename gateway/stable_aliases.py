"""Pure two-layer model alias resolution.

Layer 1 (``openai``): OpenAI model names (``gpt-4o``, ``tts-1``,
``gpt-image-1`` ...) matched by ordered glob patterns. Each pattern points at a
layer-2 name, so re-pointing a stable alias also moves every OpenAI name that
points at it.

Layer 2 (``stable``): the gateway's own semantic names (``fast``, ``image``,
``tts-fast`` ...). They never change meaning. Each one resolves to a
concrete role, workflow, or model id, or (speech and transcription) to an
ordered list of *engines* where the first deployed engine wins. A chat name may
be an ordered list of *models*: the first that answers wins (gateway/model_fallbacks.py).

Everything lives in the ``model_aliases`` config section (release defaults in
``registry/defaults/model_aliases.yml``, the owner's changes in ``admin.db``), one
sub-section per operation::

    model_aliases:
      chat:
        stable:   {fast: default-fast, default: default}
        openai:   [{match: "gpt-4o-mini*", to: fast}, ...]
      speech:
        engines:  {omnivoice: {service: tts, model: k2-fsa/OmniVoice, ...}}
        stable:   {tts: [omnivoice], tts-fast: [supertonic, omnivoice]}
        openai:   [{match: "tts-1", to: tts-fast}]

A stable name whose target is ``null`` exists and is not configured: asking for it answers
``alias_not_configured``. The release ships its names that way, so a fresh install names no model.

This module is pure: no FastAPI, no network, no config loading. Callers pass in
the section mapping and an ``engine_available`` predicate.
"""
from __future__ import annotations

import copy
import fnmatch
import math
import re
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Mapping

from gateway import derived_engines
from gateway.compatibility import COMPATIBILITY

from gateway.config_layers import DANGLING, INVALID, Problem
from gateway.local_capabilities import alias_operation_rows
from gateway.public_failure import describe

_OPERATION_ROWS = alias_operation_rows()
OPERATIONS = tuple(row["name"] for row in _OPERATION_ROWS)
# Request operations that share another operation's alias table.
_SECTION_FOR_OPERATION = {
    operation: row["name"]
    for row in _OPERATION_ROWS
    for operation in row["shared_operations"]
}
ENGINE_OPERATIONS = tuple(row["name"] for row in _OPERATION_ROWS if row["engine_operation"])
_MAX_CHAIN = 6
# The operation whose names may list models to try in order, and how many.
STEP_OPERATION = "chat"
MIN_STEPS, MAX_STEPS = 2, 6
# The operation whose engine lists may also hold a provider's model (``provider/model``) and a time limit per entry.
DECISION_OPERATION = "decisions"
MIN_MOVE_ON_SECONDS, MAX_MOVE_ON_SECONDS = 0.1, 600.0

EngineAvailable = Callable[[str, Mapping[str, Any]], bool]


class AliasUnavailableError(Exception):
    """A known alias or engine name resolves to nothing that is deployed."""

    def __init__(self, message: str, *, code: str = "model_not_deployed", fallback_declared: bool = False,
                 details: Mapping[str, Any] | None = None):
        super().__init__(message)
        self.code = code
        self.fallback_declared = fallback_declared
        # Alias names, engine ids and candidates: for builders, not the sentence.
        self.details = dict(details or {})

    @classmethod
    def public(cls, code: str, model: str, *, fallback_declared: bool = False,
               **details: Any) -> "AliasUnavailableError":
        layer, message = describe(code, audience="api", model=model)
        return cls(message, code=code, fallback_declared=fallback_declared,
                   details={"layer": layer, **details})


@dataclass(frozen=True)
class AliasResolution:
    requested: str
    operation: str
    layer: str  # "openai" | "stable" | "engine"
    chain: tuple[str, ...]
    target: str  # concrete role/workflow/model id, or the engine id
    engine: str | None = None
    service: str | None = None
    upstream_model: str | None = None
    skipped_engines: tuple[str, ...] = ()
    engine_spec: Mapping[str, Any] | None = None
    # Deployed engines after the picked one in the same tier, as (engine id, service id), in order.
    # A caller that cannot start the picked engine may try these; empty for a name that is an engine id.
    fallbacks: tuple[tuple[str, str | None], ...] = ()
    fallback_declared: bool = False

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "requested": self.requested,
            "operation": self.operation,
            "layer": self.layer,
            "chain": list(self.chain),
            "resolves_to": self.target,
        }
        if self.engine:
            out["engine"] = self.engine
            out["service"] = self.service
            out["upstream_model"] = self.upstream_model
        if self.skipped_engines:
            out["skipped_engines"] = list(self.skipped_engines)
        if self.fallbacks:
            out["fallback_engines"] = [engine for engine, _service in self.fallbacks]
        return out


@dataclass(frozen=True)
class ModelStep:
    """One model of a name's ordered list, with what the owner set for it."""

    model: str
    reasoning_effort: str | None = None
    max_plan_use_percent: float | None = None
    cache_life_seconds: float | None = None
    # Ask the next model when this one has not begun to answer by then. The last model has no next, so it has no limit.
    move_on_after_seconds: float | None = None


# A model names its own efforts ("max" is one that no shared list holds), so only the form is checked here.
_EFFORT_WORD = re.compile(r"[a-z]{2,16}")
_STEP_FIELDS = frozenset({"model", "reasoning_effort", "max_plan_use_percent", "cache_life_seconds", "move_on_after_seconds"})
_DECISION_STEP_FIELDS = frozenset({"model", "move_on_after_seconds"})
_PROVIDER_MODEL = re.compile(r"[^\s/]+(/[^\s/]+)+")


def _model_step(raw: Any) -> ModelStep | None:
    """The step a list item describes, or None when it describes none."""
    item = {"model": raw} if isinstance(raw, str) else raw
    if not isinstance(item, Mapping) or set(item) - _STEP_FIELDS:
        return None
    model, effort, limit = item.get("model"), item.get("reasoning_effort"), item.get("max_plan_use_percent")
    if not isinstance(model, str) or not model.strip() or not (
            effort is None or (isinstance(effort, str) and _EFFORT_WORD.fullmatch(effort))):
        return None
    if limit is not None and (isinstance(limit, bool) or not isinstance(limit, (int, float)) or not 1 <= limit <= 100):
        return None
    life = item.get("cache_life_seconds")
    if life is not None:
        if isinstance(life, bool) or not isinstance(life, (int, float)) or life < 0:
            return None
        try:
            if not math.isfinite(life):
                return None
        except OverflowError:
            return None
    wait = item.get("move_on_after_seconds")
    if wait is not None and (isinstance(wait, bool) or not isinstance(wait, (int, float))
                             or not MIN_MOVE_ON_SECONDS <= wait <= MAX_MOVE_ON_SECONDS):
        return None
    return ModelStep(model.strip(), effort, None if limit is None else float(limit),
                     None if life is None else float(life), None if wait is None else float(wait))


def _decision_step(raw: Any) -> ModelStep | None:
    if isinstance(raw, Mapping) and set(raw) - _DECISION_STEP_FIELDS:
        return None
    return _model_step(raw)


def _entry_name(raw: Any) -> str:
    """The engine id or model an entry of an engine list names, however it is written."""
    return _norm(raw.get("model") if isinstance(raw, Mapping) else raw)


def has_model_steps(cfg: Mapping[str, Any] | None) -> bool:
    return any(isinstance(spec, list) for spec in _stable_map(_section(cfg, STEP_OPERATION)).values())


def model_steps(cfg: Mapping[str, Any] | None, name: Any) -> tuple[ModelStep, ...]:
    """The models a chat ``name`` tries in order; empty when it is not a list. An OpenAI pattern or another name may
    lead to the list. A broken item is left out: the config layer refuses it on write."""
    if not has_model_steps(cfg):
        return ()
    return tuple(step for step in map(_model_step, _list_behind(_section(cfg, STEP_OPERATION), name))
                 if step is not None)[:MAX_STEPS]


def decision_steps(cfg: Mapping[str, Any] | None, name: Any) -> tuple[ModelStep, ...]:
    """The entries a decision ``name`` tries one request at a time; empty for a list that holds only engine ids, which
    the decision runtime walks itself (gateway/decision_routing.py)."""
    section = _section(cfg, DECISION_OPERATION)
    entries, engines = _list_behind(section, name), _engine_map(section)
    steps = tuple(step for step in map(_decision_step, entries) if step is not None)[:MAX_STEPS]
    if all(step.move_on_after_seconds is None and (_norm(step.model) in engines or "/" not in step.model) for step in steps):
        return ()  # {model: x} says no more than x
    return steps


def _list_behind(section: Mapping[str, Any], name: Any) -> list[Any]:
    """The list a name stands for, directly, by an OpenAI pattern or by another name; empty when there is none."""
    stable, cur = _stable_map(section), _norm(name)
    if not cur:
        return []
    if cur not in stable:
        pattern = next((row for row in _patterns(section)
                        if _norm(row.get("match")) and fnmatch.fnmatchcase(cur, _norm(row["match"]))
                        and (row.get("passthrough") or _norm(row.get("to")))), None)
        if pattern is None or pattern.get("passthrough"):
            return []
        cur = _norm(pattern["to"])
    for _ in range(_MAX_CHAIN):
        spec = stable.get(cur)
        if isinstance(spec, list):
            return spec
        if not isinstance(spec, str) or _norm(spec) == cur:
            return []
        cur = _norm(spec)
    return []


def section_for_operation(operation: str) -> str:
    return _SECTION_FOR_OPERATION.get(operation, operation)


def _norm(name: Any) -> str:
    return str(name or "").strip().lower()


def _section(cfg: Mapping[str, Any] | None, operation: str) -> Mapping[str, Any]:
    if not isinstance(cfg, Mapping):
        return {}
    section = cfg.get(section_for_operation(operation))
    return section if isinstance(section, Mapping) else {}


def _stable_map(section: Mapping[str, Any]) -> dict[str, Any]:
    raw = section.get("stable")
    if not isinstance(raw, Mapping):
        return {}
    return {_norm(k): v for k, v in raw.items() if _norm(k)}


def _engine_map(section: Mapping[str, Any]) -> dict[str, Mapping[str, Any]]:
    raw = section.get("engines")
    if not isinstance(raw, Mapping):
        return {}
    return {
        _norm(k): v for k, v in raw.items() if _norm(k) and isinstance(v, Mapping)
    }


def _patterns(section: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    raw = section.get("openai")
    return [p for p in raw if isinstance(p, Mapping)] if isinstance(raw, list) else []


def _engine_resolution(
    *,
    requested: str,
    operation: str,
    layer: str,
    chain: tuple[str, ...],
    engine_id: str,
    spec: Mapping[str, Any],
    skipped: tuple[str, ...] = (),
    fallbacks: tuple[tuple[str, str | None], ...] = (),
    fallback_declared: bool = False,
) -> AliasResolution:
    return AliasResolution(
        requested=requested,
        operation=operation,
        layer=layer,
        chain=chain,
        target=engine_id,
        engine=engine_id,
        service=str(spec.get("service") or "") or None,
        upstream_model=str(spec.get("model") or "") or None,
        skipped_engines=skipped,
        engine_spec=spec,
        fallbacks=fallbacks,
        fallback_declared=fallback_declared,
    )


def _fallbacks_after(
    candidates: list[Any],
    picked: str,
    engines: Mapping[str, Mapping[str, Any]],
    available: EngineAvailable,
) -> tuple[tuple[str, str | None], ...]:
    names = [_entry_name(raw) for raw in candidates]
    rest = names[names.index(picked) + 1 :] if picked in names else []
    return tuple(
        (engine_id, str(engines[engine_id].get("service") or "") or None)
        for engine_id in rest
        if engine_id in engines and available(engine_id, engines[engine_id])
    )


def _pick_engine(
    candidates: list[Any],
    engines: Mapping[str, Mapping[str, Any]],
    available: EngineAvailable,
) -> tuple[str, Mapping[str, Any], tuple[str, ...]] | None:
    skipped: list[str] = []
    for raw in candidates:
        engine_id = _entry_name(raw)
        spec = engines.get(engine_id)
        if spec is None:
            skipped.append(engine_id)
            continue
        if available(engine_id, spec):
            return engine_id, spec, tuple(skipped)
        skipped.append(engine_id)
    return None


def owner_resolves_name(cfg: Mapping[str, Any] | None, operation: str, name: Any) -> bool:
    """Whether the owner's own section already gives ``name`` a meaning without any engine entry: a stable name, or a
    match of one of the section's OpenAI patterns (a pattern that passes the name through counts)."""
    key = _norm(name)
    section = _section(cfg, operation)
    if not key or not section:
        return False
    if key in _stable_map(section):
        return True
    return any(
        _norm(pattern.get("match")) and fnmatch.fnmatchcase(key, _norm(pattern.get("match")))
        and (pattern.get("passthrough") or _norm(pattern.get("to")))
        for pattern in _patterns(section)
    )


def same_name_written_differently(name: Any, listed: Iterable[Any]) -> list[str]:
    """The listed names that differ from ``name`` only in case or in ``.``, ``_``, ``-`` and spaces.

    Another digit or letter is another model: one version is never offered for another."""
    def plain(value: Any) -> str:
        return re.sub(r"[\s._-]+", "-", _norm(value))

    wanted = plain(name)
    return sorted({str(item) for item in listed if item and plain(item) == wanted and _norm(item) != _norm(name)})


def resolve_alias(
    cfg: Mapping[str, Any] | None,
    operation: str,
    name: Any,
    *,
    engine_available: EngineAvailable = lambda _id, _spec: True,
) -> AliasResolution | None:
    """Resolve ``name`` for ``operation``.

    Returns ``None`` when ``name`` is not an alias (the caller keeps treating it
    as a concrete model id). Raises :class:`AliasUnavailableError` when the name
    is a known alias or engine but nothing behind it is deployed, or (code
    ``alias_not_configured``) when the owner has not set its target yet.
    """
    requested = str(name or "").strip()
    key = _norm(requested)
    if not key:
        return None
    section = _section(cfg, operation)
    if not section:
        return None
    stable = _stable_map(section)
    engines = _engine_map(section)
    section_name = section_for_operation(operation)

    chain: list[str] = []
    layer = ""
    cur = key

    if cur not in stable and cur not in engines:
        for pattern in _patterns(section):
            match = _norm(pattern.get("match"))
            if not match or not fnmatch.fnmatchcase(cur, match):
                continue
            if pattern.get("passthrough"):
                return None
            target = _norm(pattern.get("to"))
            if not target:
                continue
            layer = "openai"
            chain.append(f"{requested} (matches {pattern.get('match')})")
            cur = target
            break
        else:
            return None

    for _ in range(_MAX_CHAIN):
        if cur in stable:
            layer = layer or "stable"
            spec = stable[cur]
            chain.append(cur)
            if isinstance(spec, list) and section_name == STEP_OPERATION:
                # Everyone who asks what the name is gets its first model; only a request walks the list.
                steps = [step for step in map(_model_step, spec) if step is not None]
                if not steps:
                    raise AliasUnavailableError.public("alias_misconfigured", requested, alias=cur, section=section_name)
                spec = steps[0].model
            if isinstance(spec, list):
                picked = _pick_engine(spec, engines, engine_available)
                if picked is None:
                    raise AliasUnavailableError.public(
                        ("model_not_deployed" if any(_entry_name(c) in engines for c in spec) else "alias_misconfigured"),
                        requested, fallback_declared=len(spec) > 1,
                        alias=cur, candidates=[_entry_name(c) if isinstance(c, Mapping) else str(c) for c in spec],
                    )
                engine_id, engine_spec, skipped = picked
                chain.append(engine_id)
                return _engine_resolution(
                    requested=requested,
                    operation=operation,
                    layer=layer,
                    chain=tuple(chain),
                    engine_id=engine_id,
                    spec=engine_spec,
                    skipped=skipped,
                    fallbacks=_fallbacks_after(spec, engine_id, engines, engine_available),
                    fallback_declared=len(spec) > 1,
                )
            target = str(spec or "").strip()
            if not target:
                raise AliasUnavailableError.public(
                    "alias_not_configured", requested, alias=cur, section=section_name,
                )
            target_key = _norm(target)
            if target_key != cur and (target_key in stable or target_key in engines):
                cur = target_key
                continue
            if target_key != cur:
                chain.append(target)
            return AliasResolution(
                requested=requested,
                operation=operation,
                layer=layer,
                chain=tuple(chain),
                target=target,
            )
        if cur in engines:
            spec = engines[cur]
            if not engine_available(cur, spec):
                raise AliasUnavailableError.public("model_not_deployed", requested, engine=cur)
            chain.append(cur)
            return _engine_resolution(
                requested=requested,
                operation=operation,
                layer=layer or "engine",
                chain=tuple(chain),
                engine_id=cur,
                spec=spec,
            )
        break
    raise AliasUnavailableError.public(
        "alias_misconfigured", requested, section=section_name, reason="unknown target or alias loop",
    )


def _pointer(*parts: Any) -> str:
    return "".join("/" + str(part).replace("~", "~0").replace("/", "~1") for part in parts)


# The sections whose engines a service record gives (gateway/derived_engines.py).
DERIVED_ENGINE_OPERATIONS = ("speech", "transcriptions")


def _step_faults(spec: list[Any], name: str, cfg: Mapping[str, Any]) -> Iterable[str]:
    """What is wrong with a chat name's list of models."""
    if not MIN_STEPS <= len(spec) <= MAX_STEPS:
        yield f"a list needs {MIN_STEPS} to {MAX_STEPS} models"
    seen: set[tuple[str, str | None]] = set()
    for number, raw in enumerate(spec, 1):
        step = _model_step(raw)
        if step is None:
            yield (f"step {number} must be a model name, or model with reasoning_effort (a word such as high) "
                   "and max_plan_use_percent (1 to 100), and optional cache_life_seconds (finite non-negative number) "
                   f"and move_on_after_seconds ({MIN_MOVE_ON_SECONDS:g} to {MAX_MOVE_ON_SECONDS:g})")
            continue
        if _norm(step.model) == name or model_steps(cfg, step.model):
            yield f"step {number} ({step.model}) is itself a list of models"
        key = (_norm(step.model), step.reasoning_effort)
        if key in seen:
            yield f"step {number} repeats {step.model}"
        seen.add(key)


def _decision_faults(spec: list[Any]) -> Iterable[str]:
    """What is wrong with a decision name's list, apart from an unknown engine id."""
    if len(spec) > MAX_STEPS:
        yield f"a list holds at most {MAX_STEPS} models"
    seen: set[str] = set()
    for number, raw in enumerate(spec, 1):
        if _decision_step(raw) is None:
            yield (f"step {number} must be a decision model, or model with optional move_on_after_seconds "
                   f"({MIN_MOVE_ON_SECONDS:g} to {MAX_MOVE_ON_SECONDS:g})")
            continue
        name = _entry_name(raw)
        if name in seen:
            yield f"step {number} repeats {name}"
        seen.add(name)


def _alias_issues(
    cfg: Mapping[str, Any] | None, derived: Mapping[str, Iterable[str]] | None = None, *, registry_known: bool = False,
) -> list[tuple[str, str, str]]:
    """Problems as ``(JSON Pointer, text, severity)``; the pointer is the entry the problem sits on ('' = the section).

    ``derived`` maps a section (``speech``, ``transcriptions``) to the ids of the engines the service records give
    (gateway/derived_engines.py): a tier or an OpenAI-name pattern may name one, though the stored table does not hold
    it. When the registry is known (``registry_known``), a tier or pattern of such a section naming an id that is
    neither a table entry nor derived is not a structure fault: a deleted record's engine looks the same as a typo,
    so it is shown dangling like an entry whose service is gone, and the tier skips it. With no registry the same
    name stays an unknown engine."""
    derived = derived or {}
    issues: list[tuple[str, str, str]] = []
    if not isinstance(cfg, Mapping):
        return [("", "model_aliases must be a mapping", INVALID)]
    for operation in cfg:
        if operation not in OPERATIONS:
            issues.append((_pointer(operation), f"unknown operation section: {operation}", INVALID))
    for operation in OPERATIONS:
        section = cfg.get(operation)
        if section is None:
            continue
        if not isinstance(section, Mapping):
            issues.append((_pointer(operation), f"{operation}: must be a mapping", INVALID))
            continue
        stable = _stable_map(section)
        engines = _engine_map(section)
        known = {*engines, *(_norm(engine) for engine in derived.get(operation, ()))}
        # An engine id no table entry and no record gives: dangling where a record could have given it (see above).
        absent_severity = DANGLING if registry_known and operation in DERIVED_ENGINE_OPERATIONS else INVALID
        if engines and operation not in ENGINE_OPERATIONS:
            issues.append((_pointer(operation, "engines"),
                           f"{operation}: engines are only valid for speech/transcriptions/rerank/decisions", INVALID))
        for engine_id, spec in engines.items():
            where = _pointer(operation, "engines", engine_id)
            if not spec.get("service"):
                issues.append((where, f"{operation}.engines.{engine_id}: missing service", INVALID))
            if not spec.get("model"):
                issues.append((where, f"{operation}.engines.{engine_id}: missing model", INVALID))
        for name, spec in stable.items():
            where = _pointer(operation, "stable", name)
            if spec is None:
                continue  # exists, not configured: a request answers alias_not_configured
            if isinstance(spec, list) and operation == STEP_OPERATION:
                issues.extend((where, f"{operation}.stable.{name}: {text}", INVALID) for text in _step_faults(spec, name, cfg))
                continue
            if isinstance(spec, list):
                if not spec:
                    issues.append((where, f"{operation}.stable.{name}: engine list must not be empty", INVALID))
                if operation not in ENGINE_OPERATIONS:
                    issues.append((where, f"{operation}.stable.{name}: engine list not allowed here", INVALID))
                if operation == DECISION_OPERATION:
                    issues.extend((where, f"{operation}.stable.{name}: {text}", INVALID)
                                  for text in _decision_faults(spec))
                for cand in spec:
                    if operation == DECISION_OPERATION and (
                            _decision_step(cand) is None or _PROVIDER_MODEL.fullmatch(_entry_name(cand))):
                        continue  # told above, or a provider's model: whether it is set up shows when it is asked
                    if (_entry_name(cand) if operation == DECISION_OPERATION else _norm(cand)) not in known:
                        issues.append((where, f"{operation}.stable.{name}: unknown engine {cand!r}", absent_severity))
            elif not isinstance(spec, str) or not spec.strip():
                issues.append((where, f"{operation}.stable.{name}: target must be a non-empty string", INVALID))
            elif operation in ENGINE_OPERATIONS:
                issues.append((where, f"{operation}.stable.{name}: must be an engine list", INVALID))
        for pattern in _patterns(section):
            where = _pointer(operation, "openai")
            if not pattern.get("match"):
                issues.append((where, f"{operation}.openai: entry without match", INVALID))
            elif not pattern.get("passthrough"):
                for published in pattern_names(pattern):
                    if not fnmatch.fnmatchcase(_norm(published), _norm(pattern["match"])):
                        issues.append((where, f"{operation}.openai[{pattern['match']}]: "
                                              f"name {published!r} does not match the pattern", INVALID))
                target = _norm(pattern.get("to"))
                if not target:
                    issues.append((where, f"{operation}.openai[{pattern['match']}]: missing to", INVALID))
                elif target not in stable and target not in known:
                    issues.append((where, f"{operation}.openai[{pattern['match']}]: "
                                          f"to={target!r} is not a stable alias or engine", absent_severity))
        # Loop check: follow every string chain.
        for name in stable:
            seen = {name}
            cur = name
            while isinstance(stable.get(cur), str):
                nxt = _norm(stable[cur])
                if nxt == cur or nxt not in stable:
                    break
                if nxt in seen:
                    issues.append((_pointer(operation, "stable", name), f"{operation}.stable.{name}: alias loop", INVALID))
                    break
                seen.add(nxt)
                cur = nxt
    return issues


def validate_aliases(cfg: Mapping[str, Any] | None) -> list[str]:
    """Return structural problems in a ``model_aliases`` mapping (empty = ok)."""
    return [text for _pointer_, text, _severity in _alias_issues(cfg)]


def alias_problems(candidate: Mapping[str, Any] | None, context: Mapping[str, Any] | None = None) -> list[Problem]:
    """The ``model_aliases`` section's rule for the config layer: a structure fault is invalid, a gone service dangles.

    A loop, an unknown engine or an empty target would break resolution, so the layer refuses it on write and skips it
    on load. An engine whose ``service`` the registry no longer holds is the owner's data that is true, but its
    target is gone: it is applied and shown dangling, never refused (design 3.5). A speech tier or pattern that names
    an engine no table entry and no record gives is the same case (a record deleted after the owner named its engine
    looks like a typo), so it dangles too, and the tier skips that engine. With no registry in the context
    (the release self-check at start) only the structure is judged. A stable name's string target (a role, a workflow,
    a model id) cannot be checked here: what it may name depends on the operation and on what runs.
    """
    registry = (context or {}).get("registry")
    services = registry.get("services") if isinstance(registry, Mapping) else None
    # A disabled record still defines its names (include_disabled), so a tier naming one stays valid while it is off.
    # A derived id the owner's own section already resolves is left out of the merge (derived_engines), so it is
    # not known here either: a tier naming it would name an engine that never exists.
    derived = {
        operation: [name for name in derive(services, include_disabled=True)
                    if not owner_resolves_name(candidate, operation, name)]
        for operation, derive in (("speech", derived_engines.derive_speech_engines),
                                  ("transcriptions", derived_engines.derive_transcription_engines))
    }
    problems = [
        Problem(pointer or None, "alias_invalid" if severity == INVALID else "service_gone", severity, text)
        for pointer, text, severity in _alias_issues(candidate, derived, registry_known=isinstance(services, Mapping))
    ]
    if isinstance(candidate, Mapping) and isinstance(services, Mapping):
        for operation in OPERATIONS:
            for engine_id, spec in _engine_map(_section(candidate, operation)).items():
                service = str(spec.get("service") or "")
                if service and service not in services:
                    problems.append(Problem(
                        _pointer(operation, "engines", engine_id), "service_gone", DANGLING,
                        f"{operation}.engines.{engine_id}: service {service!r} is not in the service registry",
                    ))
    return problems


def concrete_targets(cfg: Mapping[str, Any] | None, operation: str) -> dict[str, str]:
    """Map every string-valued stable alias to its final concrete target."""
    section = _section(cfg, operation)
    out: dict[str, str] = {}
    for name in _stable_map(section):
        try:
            res = resolve_alias(cfg, operation, name)
        except AliasUnavailableError:
            continue
        if res is not None and res.engine is None:
            out[name] = res.target
    return out


# (operation in model_aliases, config section that holds its legacy ``aliases`` table), in the order of the two proxy
# constants VIDEO_ALIASES and AUDIO_ALIASES.
LEGACY_ALIAS_TABLES = tuple(COMPATIBILITY.legacy_alias_tables.items())


def fold_workflow_aliases(config: dict[str, Any]) -> None:
    """Mirror video/audio-generate aliases into the legacy alias tables.

    The video and audio-generate paths, media jobs and capability builders read
    ``videos.aliases`` / ``audio.aliases``. Folding keeps those readers working
    while ``model_aliases`` stays the single place an operator edits. Exact
    names only; glob patterns are applied by the request resolver.
    """
    cfg = config.get("model_aliases")
    for operation, key in LEGACY_ALIAS_TABLES:
        section = _section(cfg, operation)
        if not section:
            continue
        target_section = config.get(key)
        if not isinstance(target_section, dict):
            continue
        aliases = dict(target_section.get("aliases") or {})
        for name, target in concrete_targets(cfg, operation).items():
            aliases[name] = target
        for pattern in _patterns(section):
            match = str(pattern.get("match") or "")
            if pattern.get("passthrough") or any(c in match for c in "*?["):
                continue
            res = resolve_alias(cfg, operation, match)
            if res is not None and res.engine is None:
                aliases[match.lower()] = res.target
        target_section["aliases"] = aliases


def pattern_names(pattern: Mapping[str, Any]) -> list[str]:
    """Literal names a wildcard pattern publishes in model lists (``names:``)."""
    raw = pattern.get("names")
    if not isinstance(raw, list):
        return []
    return [str(name).strip() for name in raw if isinstance(name, str) and name.strip()]


def _published_name_rows(
    cfg: Mapping[str, Any] | None,
    operation: str,
    pattern: Mapping[str, Any],
    engine_available: EngineAvailable,
) -> list[dict[str, Any]]:
    """One discovery row per literal name a pattern publishes, shaped like a stable row.

    A pattern such as ``jev-*`` accepts any name, so it cannot be listed. Its
    ``names`` are the ones the owner wants shown. Each is a real alias: it
    resolves through the pattern to the same place any matching request does.
    """
    rows: list[dict[str, Any]] = []
    for name in pattern_names(pattern):
        row: dict[str, Any] = {"alias": _norm(name), "via": str(pattern.get("match") or "")}
        try:
            res = resolve_alias(cfg, operation, name, engine_available=engine_available)
        except AliasUnavailableError as exc:
            row["resolves_to"] = None
            row["error"] = str(exc)
        else:
            if res is not None:
                row["resolves_to"] = res.target
                if res.engine:
                    row["engine"] = res.engine
                    row["service"] = res.service
                    row["upstream_model"] = res.upstream_model
                if res.skipped_engines:
                    row["skipped_engines"] = list(res.skipped_engines)
        rows.append(row)
    return rows


def describe_aliases(
    cfg: Mapping[str, Any] | None,
    *,
    engine_available: EngineAvailable = lambda _id, _spec: True,
    operation: str | None = None,
) -> dict[str, Any]:
    """Discovery view: what every alias currently resolves to."""
    out: dict[str, Any] = {}
    operations = (operation,) if operation else OPERATIONS
    for op in operations:
        section = _section(cfg, op)
        if not section:
            continue
        stable_rows: list[dict[str, Any]] = []
        for name, spec in _stable_map(section).items():
            row: dict[str, Any] = {"alias": name}
            try:
                res = resolve_alias(cfg, op, name, engine_available=engine_available)
            except AliasUnavailableError as exc:
                row["resolves_to"] = None
                row["error"] = str(exc)
                if exc.code == "alias_not_configured":
                    row["configured"] = False  # the name exists; no target is set (a client list leaves it out)
            else:
                if res is not None:
                    row["resolves_to"] = res.target
                    if res.engine:
                        row["engine"] = res.engine
                        row["service"] = res.service
                        row["upstream_model"] = res.upstream_model
                    if res.skipped_engines:
                        row["skipped_engines"] = list(res.skipped_engines)
            if isinstance(spec, list):
                row["candidates"] = ([step.model for step in map(_model_step, spec) if step is not None]
                                     if op == STEP_OPERATION else [_entry_name(c) for c in spec])
            stable_rows.append(row)
        openai_rows: list[dict[str, Any]] = []
        for pattern in _patterns(section):
            match = str(pattern.get("match") or "")
            if pattern.get("passthrough"):
                openai_rows.append({"match": match, "passthrough": True})
                continue
            stable_rows.extend(_published_name_rows(cfg, op, pattern, engine_available))
            row = {"match": match, "to": str(pattern.get("to") or "")}
            try:
                probe = match.replace("*", "x").replace("?", "x")
                res = resolve_alias(cfg, op, probe, engine_available=engine_available)
                row["resolves_to"] = res.target if res else None
            except AliasUnavailableError as exc:
                row["resolves_to"] = None
                row["error"] = str(exc)
            openai_rows.append(row)
        engine_rows = [
            {
                "engine": engine_id,
                "service": spec.get("service"),
                "model": spec.get("model"),
                "deployed": bool(engine_available(engine_id, spec)),
                **{
                    k: spec[k]
                    for k in ("description", "placement", "planned")
                    if k in spec
                },
            }
            for engine_id, spec in _engine_map(section).items()
        ]
        entry: dict[str, Any] = {"stable": stable_rows, "openai": openai_rows}
        if engine_rows:
            entry["engines"] = engine_rows
        out[op] = entry
    return copy.deepcopy(out)


__all__ = [
    "AliasResolution",
    "alias_problems",
    "AliasUnavailableError",
    "ENGINE_OPERATIONS",
    "OPERATIONS",
    "concrete_targets",
    "describe_aliases",
    "fold_workflow_aliases",
    "pattern_names",
    "resolve_alias",
    "section_for_operation",
    "validate_aliases",
]
