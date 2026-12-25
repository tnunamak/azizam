"""Reasoning order from the policy schema, a subscription's advertised ceiling, and the effort for a client's own words.

The Anthropic and Ollama APIs name thinking their own way (a token budget, "adaptive", "max", off). Which effort each
one gives is in the ``reasoning`` section (registry/defaults/reasoning.yml): the owner's values over the release's.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Mapping

import jsonschema

from gateway.strict_yaml import safe_load_strict

_SCHEMA = Path(__file__).resolve().parents[1] / "registry/defaults/reasoning.schema.json"
_RELEASE = _SCHEMA.with_name("reasoning.yml")
EFFORTS = tuple(value for value in json.loads(_SCHEMA.read_text())["properties"]["default_effort"]["enum"]
                if value is not None)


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
    # Some models take "max", which the shared policy list does not hold. It asks for more than every level there.
    rank = {effort: place for place, effort in enumerate((*EFFORTS, "max"))}
    if top_effort is None or requested not in rank or rank[requested] <= rank[top_effort]:
        return None
    ordered = [effort for effort in rank if effort in advertised]
    if not ordered:
        return None
    effective = [effort for effort in ordered if rank[effort] <= rank[top_effort]]
    target = effective[-1] if effective else ordered[0]
    return target if target != requested else None
