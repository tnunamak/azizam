"""The sentences about work that is paused: what is paused, why, until when, and what still works.

The texts are data (``registry/gateway_messages.yml``). A kind is a capability id. A sentence promises nothing that is
not known: an end that has passed is told as passed, and a kind without a word here is not named.
"""
from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Iterable

from gateway.capability_ids import CAPABILITY_HIDDEN_BY, CAPABILITY_LABELS, capability_of_word
from gateway.gateway_messages import GATEWAY_MESSAGE_TABLES, GATEWAY_MESSAGES

_WORDS, _VERBS = GATEWAY_MESSAGE_TABLES["kind_words"], GATEWAY_MESSAGE_TABLES["kind_verbs"]
#: A sentence names this many kinds. The rest are "more".
_NAMED = 3


def kinds_of(capability_words: Iterable[object]) -> tuple[str, ...]:
    """The kinds an engine's capability words stand for, in the order people are told them."""
    found = {capability_of_word(str(word)) for word in capability_words} & set(CAPABILITY_LABELS)
    return tuple(kind for kind in _WORDS if kind in found and not found & set(CAPABILITY_HIDDEN_BY.get(kind, ())))


def _named(kinds: Iterable[str]) -> tuple[str, bool]:
    """The kinds as a sentence starts with them, and whether they are many."""
    known = [kind for kind in _WORDS if kind in set(kinds)]
    words = [_WORDS[kind] for kind in known]
    if not words:
        words = [GATEWAY_MESSAGES["paused_unknown_kind"]]
    elif len(words) > _NAMED:
        words = [*words[:_NAMED], "more"]
    text = words[0] if len(words) == 1 else f"{', '.join(words[:-1])} and {words[-1]}"
    return text[:1].upper() + text[1:], len(words) > 1 or (bool(known) and _VERBS[known[0]] == "are")


def clock(at: float) -> str:
    """The time of day as a person says it, with the date when it is not today."""
    then, today = time.localtime(at), time.localtime(time.time())
    words = time.strftime("%-I:%M %p", then)
    return words if then[:3] == today[:3] else f"{time.strftime('%B %-d', then)}, {words}"


def paused(kinds: Iterable[str], *, reason: str, since: float, ends_at: float | None = None) -> str:
    """What is paused and why; until when if an end is planned and still ahead, else since when."""
    text, many = _named(kinds)
    reason = reason.strip().rstrip(". ")
    facts = {"kinds": text, "reason": reason + ("" if reason.endswith(("!", "?")) else ".")}
    have = "have" if many else "has"
    if ends_at is None:
        return GATEWAY_MESSAGES["paused_no_end"].format(**facts, have=have, since=clock(since))
    if ends_at > time.time():
        return GATEWAY_MESSAGES["paused_until"].format(**facts, be="are" if many else "is", end=clock(ends_at))
    return GATEWAY_MESSAGES["paused_past_end"].format(**facts, have=have, since=clock(since), end=clock(ends_at))


def still_work(kinds: Iterable[str]) -> str:
    """"Pictures, video and speech still work.", or nothing when no kind is known to work."""
    kinds = [kind for kind in kinds if kind in _WORDS]
    if not kinds:
        return ""
    text, many = _named(kinds)
    return GATEWAY_MESSAGES["paused_still_work"].format(kinds=text, work="work" if many else "works")


def resumes_at(ends_at: float | None) -> str | None:
    """A planned end that is still ahead, as programs read it (ISO 8601, UTC). None when no end is known."""
    if ends_at is None or ends_at <= time.time():
        return None
    return datetime.fromtimestamp(int(ends_at), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
