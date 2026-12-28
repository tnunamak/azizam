"""Reasoning order from the policy schema, a subscription's advertised ceiling, and the effort for a client's own words.

The Anthropic and Ollama APIs name thinking their own way (a token budget, "adaptive", "max", off). Which effort each
one gives is in the ``reasoning`` section (registry/defaults/reasoning.yml): the owner's values over the release's.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Collection, Mapping, Sequence

import jsonschema

from gateway.strict_yaml import safe_load_strict

_SCHEMA = Path(__file__).resolve().parents[1] / "registry/defaults/reasoning.schema.json"
_RELEASE = _SCHEMA.with_name("reasoning.yml")
EFFORTS = tuple(value for value in json.loads(_SCHEMA.read_text())["properties"]["default_effort"]["enum"]
                if value is not None)
# Every known level, weakest first. Some models take "max", which the shared policy list does not hold.
LEVELS = (*EFFORTS, "max")


def load_client_policy(path: Path = _RELEASE) -> dict[str, dict[str, Any]]:
    """The release's effort budgets and client words. A missing one fails startup, so no value is guessed here."""
    schema = json.loads(_SCHEMA.read_text(encoding="utf-8"))
    document = safe_load_strict(path.read_text(encoding="utf-8"))
    try:
        jsonschema.Draft202012Validator(schema).validate(document)
    except jsonschema.ValidationError as error:
        raise ValueError(f"{path}: {error.message}") from error
    policy = {}
    for block in ("effort_budgets", "client_thinking"):
        missing = set(schema["properties"][block]["properties"]) - set(document.get(block) or {})
        if missing:
            raise ValueError(f"{path}: {block} must name {', '.join(sorted(missing))}")
        policy[block] = dict(document[block])
    return policy


_RELEASE_POLICY = load_client_policy()


def _effective(block: str, reasoning: Mapping[str, Any] | None) -> dict[str, Any]:
    return {**_RELEASE_POLICY[block], **((reasoning or {}).get(block) or {})}


def client_effort(word: str, reasoning: Mapping[str, Any] | None = None) -> str:
    """The effort for a client's own word: ``thinking_off``, ``adaptive``, ``least_when_on`` or ``max``."""
    return _effective("client_thinking", reasoning)[word]


def effort_for_budget(tokens: int, reasoning: Mapping[str, Any] | None = None) -> str:
    """The highest effort whose own budget fits in ``tokens``, and at least ``least_when_on``.

    An ``unlimited`` effort fits in no number, so a token budget never gives it.
    """
    least = EFFORTS.index(client_effort("least_when_on", reasoning))
    budgets = _effective("effort_budgets", reasoning)
    fitting = [effort for effort in EFFORTS[least:]
               if isinstance(budgets[effort], int) and budgets[effort] <= tokens]
    return fitting[-1] if fitting else EFFORTS[least]


def capped_effort(requested: str | None, advertised: list[str], top_effort: str | None) -> str | None:
    """The level a request above the ceiling is lowered to, or None when nothing changes.

    The ceiling only lowers: a request at or below it is left to the model's own checks. Above it, the request gets the
    highest level the model offers at or below the ceiling, else the model's least level.
    """
    rank = {effort: place for place, effort in enumerate(LEVELS)}
    if top_effort is None or requested not in rank or rank[requested] <= rank[top_effort]:
        return None
    ordered = [effort for effort in rank if effort in advertised]
    if not ordered:
        return None
    effective = [effort for effort in ordered if rank[effort] <= rank[top_effort]]
    target = effective[-1] if effective else ordered[0]
    return target if target != requested else None


def settled_effort(asked: Any, levels: Sequence[str]) -> str:
    """The level a local model gets for ``asked``: that one, or the nearest of its own ``levels``.

    Two equally near give the higher one, because less thinking than asked costs right answers. Off is given only when
    off was asked; a model that cannot be off gets its lowest level. Raises ``ValueError`` for a word that is no level.
    """
    if asked not in LEVELS:
        raise ValueError(f"{asked!r} is not a reasoning level. This model has: {', '.join(levels)}.")
    if asked in levels:
        return asked
    place = LEVELS.index(asked)
    return min((level for level in levels if level != "none"),
               key=lambda level: (abs(LEVELS.index(level) - place), -LEVELS.index(level)))


# It takes the level out before the final phase, so nothing is left to settle after it.
_REMOVES_THE_LEVEL = "reasoning-effort"


def level_problem(levels: Any, attached: Collection[Any]) -> str | None:
    """Why a model record's ``reasoning_efforts`` cannot be used with the adjustments ``attached`` to it, or None."""
    if levels is None:
        return None
    if (not isinstance(levels, list) or any(level not in LEVELS for level in levels)
            or len(set(levels)) != len(levels) or not set(levels) - {"none"}):
        return f"reasoning_efforts must list different levels out of {', '.join(LEVELS)}, with at least one besides none"
    if _REMOVES_THE_LEVEL in attached:
        return (f"reasoning_efforts does not work together with the adjustment {_REMOVES_THE_LEVEL!r}. "
                'Replace it with "reasoning-effort-final-chat"')
    return None


def reported_levels(reported: Any, always: Sequence[str] = ()) -> list[str]:
    """The levels an engine says its model tells apart, weakest first, and those it always takes.

    Empty when it names none besides off: such a model has no levels to choose from.
    """
    named = [level for level in LEVELS if isinstance(reported, list) and level in reported]
    return [level for level in LEVELS if level in named or level in always] if set(named) - {"none"} else []
