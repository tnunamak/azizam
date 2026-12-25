"""Since when an engine has not answered, so a refusal can say so and ask its callers to wait longer each time.

An owner may stop the chat engine on purpose, for hours, to give the graphics card to another job. A caller that gets
the same "try again in 10 seconds" all that time keeps asking all that time. What is known here is what this process
saw: the first time the engine did not answer. It may have stopped earlier (after a restart of the gateway in the middle of
a pause, much earlier), so the sentence says "since at least". When it comes back is not known, and the sentence says so.
"""
from __future__ import annotations

import time
from typing import Any, Mapping, NamedTuple

from gateway import gateway_messages, pause_words

#: The first wait a caller is asked for, and the longest one. In between it is half the time the engine has been off.
FIRST_WAIT_SECONDS, LONGEST_WAIT_SECONDS = 30, 900
#: The longest wait while the end is known and further away than this.
LONGEST_PLANNED_WAIT_SECONDS = 3600

_since: dict[str, float] = {}
_seen: set[str] = set()  # engines that answered since this process started


class Off(NamedTuple):
    message: str
    retry_after_s: int
    since: int | None = None


def answered(engine_id: str) -> None:
    _since.pop(engine_id, None)
    _seen.add(engine_id)


def unanswered(engine_id: str) -> None:
    _since.setdefault(engine_id, time.time())


def chat_off(*engine_ids: str) -> Off | None:
    """What to tell a caller while these chat engines do not answer, or None when they did the last time they were asked.

    With several, chat went off when the last one that worked did. When none did since this process started, it was off
    from the first look: an unused engine that is asked later says nothing about the others."""
    off = {engine_id: _since[engine_id] for engine_id in engine_ids if engine_id in _since}
    worked = [since for engine_id, since in off.items() if engine_id in _seen]
    return _off_since(max(worked) if worked else min(off.values())) if off else None


def off_in_reply(error: Any, status: int) -> Off | None:
    """The same for a chat reply of the gateway that another of its routes re-shapes. Only the number is read."""
    since = error.get("off_since") if status == 503 and isinstance(error, Mapping) else None
    return _off_since(since) if type(since) is int and 0 < since <= time.time() else None


def wait_s(since: float, ends_at: float | None = None) -> int:
    """How long a caller is asked to wait. With a planned end that is still ahead: until then, but not longer than
    ``LONGEST_PLANNED_WAIT_SECONDS``, because the owner may end it sooner. Else half the time the engine has been off,
    between the first and the longest wait."""
    now = time.time()
    if ends_at is not None and ends_at > now:
        return int(min(LONGEST_PLANNED_WAIT_SECONDS, max(FIRST_WAIT_SECONDS, ends_at - now)))
    return int(min(LONGEST_WAIT_SECONDS, max(FIRST_WAIT_SECONDS, (now - since) / 2)))


def _off_since(since: float) -> Off:
    return Off(gateway_messages.GATEWAY_MESSAGES["chat_engine_off"].format(since=pause_words.clock(since)), wait_s(since), int(since))
