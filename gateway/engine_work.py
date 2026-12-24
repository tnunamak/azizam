"""Which engines a request was let through to, for as long as the request lasts.

Two readers need it. A stop that waits for an engine to finish counts the open requests that were let through to it,
from the check that allowed them to the last byte of the answer, whichever client library they use to reach it. And the
check that keeps an engine from starting lets a request go on that was let through before the engine went out of use.

A background job has no open request. Its worker asks for itself, and what it was told holds for the task that asked;
jobs are counted from their stored rows, not here.
"""
from __future__ import annotations

import asyncio
import contextvars
import threading
from contextlib import contextmanager
from typing import Any, Iterator


class _Piece:
    __slots__ = ("engines", "open", "task")

    def __init__(self, task: Any = None) -> None:
        self.engines: set[str] = set()
        self.open = True
        self.task = task

    def live(self) -> bool:
        return self.open and (self.task is None or not self.task.done())


_current: contextvars.ContextVar[_Piece | None] = contextvars.ContextVar("engine_work_piece", default=None)
_requests: set[_Piece] = set()
_lock = threading.Lock()


@contextmanager
def request() -> Iterator[None]:
    """One request or socket, open until its answer has been sent."""
    piece = _Piece()
    with _lock:
        _requests.add(piece)
    token = _current.set(piece)
    try:
        yield
    finally:
        piece.open = False
        with _lock:
            _requests.discard(piece)
        _current.reset(token)


def allowed(engine_id: str) -> None:
    piece = _current.get()
    if piece is None or not piece.live():
        try:
            task = asyncio.current_task()
        except RuntimeError:
            task = None
        if task is None:
            return
        piece = _Piece(task)
        _current.set(piece)
    piece.engines.add(engine_id)


def release(engine_id: str) -> None:
    """This piece of work no longer has the engine: it was refused, or its use of it is over."""
    piece = _current.get()
    if piece is not None:
        piece.engines.discard(engine_id)


def was_allowed(engine_id: str) -> bool:
    piece = _current.get()
    return piece is not None and piece.live() and engine_id in piece.engines


def open_requests(engine_id: str) -> int:
    with _lock:
        return sum(1 for piece in _requests if engine_id in piece.engines)
