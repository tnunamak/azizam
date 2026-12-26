"""Whose turn it is at a local chat engine.

One ``ChatTurns`` belongs to one engine address. First come, first served: as many chats run at once as the service
record allows (``config.concurrency_limit``), and with 1, or no number, one chat at a time.

- **The number can change while chats run or wait.** It comes with each chat, read from the saved record. A lower
  number ends nothing: the next chat waits until enough are done.
- **Records that share an address share the turns**, and the smallest number among the chats that would run together
  counts. So a record without a number still has the engine to itself.
- **Chats with different adapters never run together**, whatever the number. An engine may apply one adapter to all
  the chats it is answering, so a plain chat beside an adapter chat could get the adapter too.
"""
from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass
from typing import Any, Mapping

MAX_CHATS_AT_ONCE = 64


def is_chats_at_once(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= MAX_CHATS_AT_ONCE


def chats_at_once(record: Any) -> int:
    """The number on a saved service record; 1 when it has none."""
    config = record.get("config") if isinstance(record, Mapping) else None
    value = config.get("concurrency_limit") if isinstance(config, Mapping) else None
    return value if is_chats_at_once(value) else 1


@dataclass(eq=False)
class _Waiter:
    service: str
    adapter: Any
    turn: asyncio.Future[None]


class ChatTurns:
    """The chats that run and wait at one engine address. Use it on the event loop only."""

    def __init__(self) -> None:
        self._limits: dict[str, int] = {}  # the newest number of each service with a chat here
        self._running: list[str] = []  # the service of each running chat
        self._adapter: Any = None  # the one adapter choice of the running chats
        self._waiting: deque[_Waiter] = deque()

    def locked(self) -> bool:
        return bool(self._running)

    async def acquire(self, service: str = "", limit: int = 1, adapter: Any = None) -> None:
        """Wait for a turn. Each one is given back with ``release`` and the same service."""
        self._limits[service] = limit
        waiter = _Waiter(service, adapter, asyncio.get_running_loop().create_future())
        self._waiting.append(waiter)
        self._let_in()
        try:
            await waiter.turn
        except asyncio.CancelledError:
            if waiter.turn.cancelled():
                self._let_in()  # the one behind may fit where this one did not
            else:
                self.release(service)  # the turn came at the same moment as the cancel
            raise

    def release(self, service: str = "") -> None:
        self._running.remove(service)
        self._let_in()
        if not self._running:
            self._limits.clear()

    def _let_in(self) -> None:
        while self._waiting:
            first = self._waiting[0]
            if not first.turn.done() and not self._fits(first):
                return
            self._waiting.popleft()
            if not first.turn.done():  # done here means cancelled: it left the line
                self._running.append(first.service)
                self._adapter = first.adapter
                first.turn.set_result(None)

    def _fits(self, chat: _Waiter) -> bool:
        if not self._running:
            return True
        limit = min(self._limits[service] for service in (chat.service, *self._running))
        return len(self._running) < limit and chat.adapter == self._adapter
