"""The words for a long video, by the kind of picture: what a seeing model may ask for, and what is dropped.

The rules themselves are data in the recipe (``words.kinds``, ``words.never``); this file only reads an answer,
checks each movement against those whole-word rules, and puts a spare movement in place of a dropped or doubled
one. Nothing here names an engine or a model. A broken answer, or a kind the recipe does not hold, gives ``None``
and the caller uses the recipe's own words, as before.
"""
from __future__ import annotations

import json
import re
from typing import Any

KINDS = ("person", "animal", "landscape", "product", "other")
# The two wishes that cannot be done at all: the loop rests on the picture, so nobody leaves and the camera stays.
FATAL = ("leaves", "camera")
_PHRASE = re.compile(r"[a-z*]+(?: [a-z*]+)*\Z")
_WORD = re.compile(r"[a-z]+(?:'[a-z]+)?")


def _tokens(text: str) -> list[str]:
    return _WORD.findall(text.lower())


def _names(text: str, phrases: list[str]) -> str | None:
    """The first rule phrase ``text`` names, as whole words in a row; ``None`` when it names none.

    Whole words only: "hair" does not fire on "chair", and "pan" does not fire on "panel".
    """
    tokens = _tokens(text)
    for phrase in phrases:
        wanted = phrase.split()
        if any(all(want == "*" or want == token for want, token in zip(wanted, tokens[at:]))
               for at in range(len(tokens) - len(wanted) + 1)):
            return phrase
    return None


def _same(move: str) -> str:
    """A movement for telling a double from a new one: its words, in order."""
    return " ".join(_tokens(move))


def kinds_text(words: dict[str, Any]) -> str:
    """The per-kind rules as the seeing model reads them, from the recipe data."""
    lines = []
    for kind in KINDS:
        held = words["kinds"][kind]
        leave = ", ".join(held["leave_alone"]) or "nothing in particular"
        lines.append(f"- {kind}: {held['rules']} Leave alone: {leave}.")
    return "\n".join(lines)


def wish_note(words: dict[str, Any], wish: str) -> str | None:
    """One plain sentence when the wish itself asks for what breaks the loop; ``None`` when it can be done."""
    never = words.get("never") or {}
    for name in FATAL:
        if wish and _names(wish, never.get(name) or []):
            return (words.get("wish_refused") or {}).get(name)
    return None


def read_answer(said: str) -> dict[str, Any] | None:
    """The JSON object in a seeing model's answer, wrapped in prose or a fence or not; ``None`` when broken or cut."""
    start = said.find("{")
    if start < 0:
        return None
    try:
        found, _ = json.JSONDecoder().raw_decode(said[start:])
    except ValueError:
        return None
    return found if isinstance(found, dict) else None


def clean(words: dict[str, Any], answer: dict[str, Any] | None, count: int, wish: str) -> tuple[str, list[str]] | None:
    """The scene and movements of one answer, checked; ``None`` to fall back on the recipe's own words.

    A movement that names something to leave alone for its kind, a camera movement, a new thing or person, text,
    or somebody leaving is dropped and a spare of that kind takes its place; a doubled movement too. A wish that
    names the thing to leave alone wins over the kind, because the person asked for it; it never wins over the
    rules that break the loop. Neighbours are never the same movement.
    """
    kinds = words.get("kinds")
    if not kinds or not answer:
        return None
    kind = answer.get("kind")
    kind = kind.strip().lower() if isinstance(kind, str) else ""
    if kind not in kinds:
        return None
    scene, moves = answer.get("scene"), answer.get("moves")
    if not isinstance(scene, str) or not scene.strip():
        return None
    if not isinstance(moves, list) or not moves or not all(isinstance(move, str) and move.strip() for move in moves):
        return None
    held, never = kinds[kind], words.get("never") or {}
    # What the wish asked for by name is allowed past the kind's leave-alone list, and nothing else is.
    leave = [phrase for phrase in held["leave_alone"] if not _names(wish, [phrase])]
    barred = [phrase for name in ("camera", "new", "text", "leaves") for phrase in never.get(name) or []]
    # The scene is in every clip, so it may not move the camera or let anybody leave. It may name a sign or
    # another person: it describes what the picture holds.
    if _names(scene, [phrase for name in FATAL for phrase in never.get(name) or []]):
        scene = words["scene"]
    kept: list[str] = []
    seen: set[str] = set()
    spares = list(held["spares"])

    def spare() -> str | None:
        # An unused spare first; when every spare has served, one serves again, never beside itself.
        for pool in ([one for one in spares if _same(one) not in seen], spares):
            for one in pool:
                if not kept or _same(one) != _same(kept[-1]):
                    return one
        return None

    for move in moves:
        move = " ".join(move.split())
        if _same(move) in seen or _names(move, leave) or _names(move, barred):
            move = spare() or ""
            if not move:
                continue
        kept.append(move)
        seen.add(_same(move))
    while len(kept) < min(2, count) and (one := spare()):
        kept.append(one)
        seen.add(_same(one))
    if not kept:
        return None
    return " ".join(scene.split()), kept


def check_data(words: Any) -> str | None:
    """What is wrong with the ``words`` part of a recipe, in plain words; ``None`` when it can run.

    A recipe without ``kinds`` is the old shape and is taken as it is. With kinds, every kind the seeing model
    may name needs its rules, its leave-alone words and at least two spares, and a spare must pass the very
    checks a model's movement passes, or a dropped movement would be replaced by a forbidden one.
    """
    if not isinstance(words, dict):
        return "words must hold the ask, the scene, the moves and the prompt"
    for field in ("scene", "prompt"):
        if not isinstance(words.get(field), str) or not words[field].strip():
            return f"words.{field} must be words that are not blank"
    if not isinstance(words.get("moves"), list) or not words["moves"] or not all(
            isinstance(move, str) and move.strip() for move in words["moves"]):
        return "words.moves must hold at least one movement"
    if "kinds" not in words:
        return None
    kinds, never = words["kinds"], words.get("never")
    if not isinstance(kinds, dict) or set(kinds) != set(KINDS):
        return f"words.kinds must hold exactly these kinds: {', '.join(KINDS)}"
    if not isinstance(never, dict) or set(never) != {"camera", "new", "text", "leaves"}:
        return "words.never must hold camera, new, text and leaves"
    for name, phrases in never.items():
        if not isinstance(phrases, list) or not phrases or not all(
                isinstance(phrase, str) and _PHRASE.match(phrase) for phrase in phrases):
            return f"words.never.{name} must be whole words in lower case, like \"walks away\" or \"camera * travels\""
    refused = words.get("wish_refused")
    if not isinstance(refused, dict) or set(refused) != set(FATAL) or not all(
            isinstance(refused[name], str) and refused[name].strip() for name in FATAL):
        return "words.wish_refused must say in one sentence what happens instead, for leaves and for camera"
    ask = words.get("ask")
    if not isinstance(ask, str) or not all(mark in ask for mark in ("{count}", "{wish}", "{kinds}")):
        return "words.ask must hold {count}, {wish} and {kinds}, so the seeing model is told the rules"
    barred = [phrase for phrases in never.values() for phrase in phrases]
    for kind in KINDS:
        held = kinds[kind]
        if not isinstance(held, dict) or set(held) != {"rules", "leave_alone", "spares"}:
            return f"words.kinds.{kind} must hold rules, leave_alone and spares"
        if not isinstance(held["rules"], str) or not held["rules"].strip():
            return f"words.kinds.{kind}.rules must be words that are not blank"
        if not isinstance(held["leave_alone"], list) or not all(
                isinstance(phrase, str) and _PHRASE.match(phrase) for phrase in held["leave_alone"]):
            return f"words.kinds.{kind}.leave_alone must be whole words in lower case"
        spares = held["spares"]
        if not isinstance(spares, list) or len(spares) < 2 or not all(
                isinstance(move, str) and move.strip() for move in spares):
            return f"words.kinds.{kind}.spares must hold at least two movements"
        if len({_same(move) for move in spares}) != len(spares):
            return f"words.kinds.{kind}.spares holds the same movement twice"
        for move in spares:
            named = _names(move, held["leave_alone"]) or _names(move, barred)
            if named:
                return f"words.kinds.{kind}.spares names {named!r}, which its own rules drop"
    return None
