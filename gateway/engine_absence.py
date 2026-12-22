"""Since when an engine has not answered, so a refusal can say so and ask its callers to wait longer each time.

An owner may stop the chat engine on purpose, for hours, to give the graphics card to another job. A caller that gets
the same "try again in 10 seconds" all that time keeps asking all that time. What is known here is what this process
saw: the first time the engine did not answer. It may have stopped earlier, so the sentence says "since at least".
"""
from __future__ import annotations

import time
from typing import NamedTuple

from gateway import gateway_messages

#: The first wait a caller is asked for, and the longest one. In between it is half the time the engine has been off.
FIRST_WAIT_SECONDS, LONGEST_WAIT_SECONDS = 30, 900

_since: dict[str, float] = {}


class Off(NamedTuple):
    message: str
    retry_after_s: int


def answered(engine_id: str) -> None:
    _since.pop(engine_id, None)


def unanswered(engine_id: str) -> None:
    _since.setdefault(engine_id, time.time())


def chat_off(engine_id: str | None) -> Off | None:
    """What to tell a caller while this chat engine does not answer, or None when it did the last time it was asked."""
    since = _since.get(engine_id or "")
    if since is None:
        return None
    now = time.time()
    wait = int(min(LONGEST_WAIT_SECONDS, max(FIRST_WAIT_SECONDS, (now - since) / 2)))
    at, today = time.localtime(since), time.localtime(now)
    clock = time.strftime("%-I:%M %p", at)
    if at[:3] != today[:3]:
        clock = f"{time.strftime('%B %-d', at)}, {clock}"
    words = f"{wait} seconds" if wait < 90 else f"{round(wait / 60)} minutes"
    return Off(gateway_messages.GATEWAY_MESSAGES["chat_engine_off"].format(since=clock, wait=words), wait)
